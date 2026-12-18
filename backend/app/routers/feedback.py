import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any, Tuple
from urllib.parse import unquote, urlparse
from fastapi import APIRouter, Depends, HTTPException, status, Query, UploadFile, File
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.core.database import get_db
from app.core.dependencies import (
    FEEDBACK_PRIVATE_MEDIA_ROLES,
    get_optional_current_user,
    get_optional_table_session,
    is_staff_user,
    require_roles,
    resolve_explicit_tenant_id,
    table_session_owns_feedback,
)
from app.models.user import User, UserRole
from app.models.menu import MenuItem
from app.models.feedback import Feedback, FeedbackDishRating, FeedbackPhoto, FeedbackPhotoUpload
from app.models.restaurant import Restaurant
from app.models.table import Table, TableSession
from app.models.order import Order, OrderStatus, PaymentStatus
from app.services.storage_service import PRIVATE_NO_STORE_CACHE_CONTROL, storage_service
from app.core.config import settings
from app.schemas.feedback import (
    FeedbackCreate, FeedbackResponse, DishRatingResponse, PhotoResponse,
    FeedbackModerateRequest, FeedbackReportRequest, FeedbackAnalyticsResponse,
    DishRatingAnalytics, ReviewTrendPoint
)

router = APIRouter(prefix="/feedback", tags=["Customer Feedback & Reviews"])
logger = logging.getLogger("srmp.feedback")


def _classify_feedback_integrity_error(exc: IntegrityError) -> HTTPException:
    """Map SQLAlchemy IntegrityError to safe, accurate client HTTP responses."""
    raw = str(getattr(exc, "orig", exc) or "").lower()
    if "feedback_photos" in raw or "object_key" in raw:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Feedback photo is already attached to another review.",
        )
    if "feedback_photo_uploads" in raw or "token_jti" in raw:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Feedback photo upload authorization has already been consumed.",
        )
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid feedback reference data. Submission could not be completed.",
    )


def _validate_dish_ratings(db: Session, dish_ratings, target_restaurant_id: int) -> None:
    """Verify every referenced menu_item_id exists and belongs to the target restaurant."""
    if not dish_ratings:
        return
    menu_ids = {d.menu_item_id for d in dish_ratings if getattr(d, "menu_item_id", None) is not None}
    if not menu_ids:
        return
    valid_ids = {
        row[0]
        for row in db.query(MenuItem.id)
        .filter(
            MenuItem.id.in_(menu_ids),
            MenuItem.restaurant_id == target_restaurant_id,
        )
        .all()
    }
    if not menu_ids.issubset(valid_ids):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid menu_item_id in dish ratings.",
        )


def _attach_feedback_photos_atomically(
    db: Session,
    feedback_id: int,
    validated_photo_items: List[Tuple[str, str]],
    *,
    moderation_status: str,
    existing_photo_keys: Optional[set] = None,
) -> None:
    """Consume upload tokens atomically and attach new FeedbackPhoto rows."""
    for clean_url, tenant_key in validated_photo_items:
        if existing_photo_keys and tenant_key in existing_photo_keys:
            continue
        consumed = (
            db.query(FeedbackPhotoUpload)
            .filter(
                FeedbackPhotoUpload.object_key == tenant_key,
                FeedbackPhotoUpload.is_consumed == False,
            )
            .update({"is_consumed": True}, synchronize_session=False)
        )
        if consumed != 1:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Feedback photo upload authorization has already been consumed.",
            )
        photo = FeedbackPhoto(
            feedback_id=feedback_id,
            photo_url=clean_url,
            object_key=tenant_key,
            moderation_status=moderation_status,
        )
        db.add(photo)


def _to_utc_naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt

# Helper: Anti-Spam & Content Moderation Heuristics
SUSPICIOUS_SPAM_PATTERNS = [
    r"https?://(?!g\.page|maps\.google|google\.com)[^\s]+",  # External non-Google affiliate/phishing URLs
    r"(buy\s+now|cheap\s+crypto|casino|viagra|free\s+followers|whatsapp\s+\+\d+)",
    r"(.)\1{9,}",  # 10 or more identical repeating characters e.g. "aaaaaaaaaa"
]

def check_anti_spam(comment: Optional[str]) -> Tuple[bool, Optional[str]]:
    """
    Checks text for malicious spam, external scam links, or spam patterns.
    Note: Genuine critical or negative reviews (e.g., 1-star complaints) are NEVER marked as spam.
    """
    if not comment or not comment.strip():
        return False, None

    clean_text = comment.strip()
    for pattern in SUSPICIOUS_SPAM_PATTERNS:
        if re.search(pattern, clean_text, re.IGNORECASE):
            return True, "Flagged by automated anti-spam heuristic: suspicious promotional content or characters detected"

    return False, None

# Helper: Build FeedbackResponse schema
def format_feedback_response(
    fb: Feedback,
    google_url: Optional[str] = None,
    *,
    include_photos: bool = True,
    sign_private_media: bool = False,
) -> FeedbackResponse:
    order_num = fb.order.order_number if fb.order else None
    dish_list = [
        DishRatingResponse(
            id=d.id,
            menu_item_id=d.menu_item_id,
            dish_name=d.dish_name,
            rating=d.rating,
            comment=d.comment
        )
        for d in (fb.dish_ratings or [])
    ]
    photo_list = []
    if include_photos:
        for p in (fb.photos or []):
            signed_url = (
                storage_service.resolve_delivery_url(p.photo_url, expected_restaurant_id=fb.restaurant_id)
                if sign_private_media
                else None
            )
            photo_list.append(
                PhotoResponse(
                    id=p.id,
                    photo_url=p.photo_url,
                    signed_url=signed_url,
                    file_size_bytes=p.file_size_bytes,
                    mime_type=p.mime_type,
                    moderation_status=p.moderation_status,
                )
            )

    effective_google_url = google_url or (fb.restaurant.google_review_url if fb.restaurant else None)

    return FeedbackResponse(
        id=fb.id,
        restaurant_id=fb.restaurant_id,
        order_id=fb.order_id,
        order_number=order_num,
        table_id=fb.table_id,
        customer_name=fb.customer_name or "Dining Guest",
        customer_phone=fb.customer_phone,
        overall_rating=fb.overall_rating,
        rating=fb.overall_rating,
        food_rating=fb.food_rating,
        service_rating=fb.service_rating,
        ambience_rating=fb.ambience_rating,
        cleanliness_rating=fb.cleanliness_rating,
        comment=fb.comment,
        comments=fb.comment,
        status=fb.status or "APPROVED",
        is_published=bool(fb.is_published),
        is_verified_dining=bool(fb.is_verified_dining),
        flag_reason=fb.flag_reason,
        dish_ratings=dish_list,
        photos=photo_list,
        google_review_url=effective_google_url,
        google_review_notice="Google reviews are completely voluntary and submitted independently by you on Google. SRMP never automatically posts reviews to Google Maps.",
        created_at=fb.created_at.isoformat() if fb.created_at else "",
        updated_at=fb.updated_at.isoformat() if fb.updated_at else None
    )

# 1. Submit Customer Feedback
@router.post("/", response_model=FeedbackResponse, status_code=status.HTTP_201_CREATED)
def submit_feedback(
    data: FeedbackCreate,
    current_user: Optional[User] = Depends(get_optional_current_user),
    table_session: Optional[TableSession] = Depends(get_optional_table_session),
    db: Session = Depends(get_db),
):
    """
    Submits customer ratings for individual dishes, food quality, service quality,
    cleanliness & ambience, and overall experience.
    Requires explicit restaurant context (order_id, restaurant_id, restaurant_slug, or active table session).
    Enforces completed & paid order eligibility and duplicate submission prevention.
    """
    # 1. Resolve and validate Order / TableSession / Slug / Explicit Restaurant ID
    target_restaurant_id = data.restaurant_id
    order = None
    is_verified_dining = False

    if data.order_id:
        order = db.query(Order).filter(Order.id == data.order_id).first()
        if not order:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

        if target_restaurant_id is not None and target_restaurant_id != order.restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Tenant mismatch: Order does not belong to the specified restaurant."
            )
        target_restaurant_id = order.restaurant_id

        # 2. Enforce Order Eligibility: Must be COMPLETED or SERVED, and PAID
        order_status_val = order.status.value if hasattr(order.status, "value") else str(order.status)
        payment_status_val = order.payment_status.value if hasattr(order.payment_status, "value") else str(order.payment_status)

        if order_status_val not in ["COMPLETED", "SERVED"] or payment_status_val != "PAID":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Feedback can only be submitted after an order has been completed and paid."
            )

        is_verified_dining = True

    if table_session is not None:
        session_table = table_session.table
        if not session_table or not session_table.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or inactive table for session",
            )
        if target_restaurant_id is not None and target_restaurant_id != session_table.restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant feedback submission forbidden: table session belongs to another restaurant.",
            )
        if data.table_id is not None and data.table_id != table_session.table_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Table mismatch: table session does not match supplied table_id.",
            )
        target_restaurant_id = session_table.restaurant_id

    # Resolve restaurant by slug when provided; reject unknown or mismatched slug
    if data.restaurant_slug is not None and data.restaurant_slug.strip():
        r = db.query(Restaurant).filter(
            Restaurant.slug == data.restaurant_slug.strip(),
            Restaurant.is_active == True,
        ).first()
        if not r:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Restaurant not found")
        if target_restaurant_id is not None and target_restaurant_id != r.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Tenant mismatch: restaurant_slug does not match target restaurant",
            )
        target_restaurant_id = r.id

    if not target_restaurant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Restaurant context is required (provide order_id, restaurant_id, restaurant_slug, or an active table session).",
        )

    # 3. Resolve Active Restaurant Profile
    restaurant = db.query(Restaurant).filter(
        Restaurant.id == target_restaurant_id,
        Restaurant.is_active == True,
    ).first()
    if not restaurant:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Restaurant not found")

    if data.table_id is not None:
        table_obj = db.query(Table).filter(Table.id == data.table_id, Table.is_active == True).first()
        if not table_obj:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active table not found")
        if table_obj.restaurant_id != target_restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant table_id is not permitted.",
            )
        if order and order.table_id is not None and order.table_id != data.table_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Table mismatch: supplied table_id does not match order table.",
            )

    # Validate attached photo URLs up front against tenant prefix, DB upload binding, and non-reattachment before DB write
    validated_photo_items: List[Tuple[str, str]] = []  # (clean_url, tenant_key)
    if data.photo_urls:
        if (
            table_session is not None
            and order is not None
            and order.session_id is not None
            and order.session_id != table_session.id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Table session does not match supplied order.",
            )

        existing_fb_for_edit = None
        if order:
            candidate_existing = db.query(Feedback).filter(Feedback.order_id == order.id).first()
            if candidate_existing and (restaurant.allow_feedback_edits or data.allow_edit_if_exists):
                existing_fb_for_edit = candidate_existing

        expected_fb_prefix = f"uploads/tenants/{target_restaurant_id}/feedback/"
        upload_tokens = data.photo_upload_tokens or {}
        seen_keys = set()
        now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)

        for p_url in data.photo_urls:
            clean_url = storage_service.validate_tenant_media_reference(
                p_url,
                expected_restaurant_id=target_restaurant_id,
                allowed_categories=frozenset({"feedback"}),
                field_name="feedback photo_url",
            )
            if not clean_url:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid feedback photo URL.",
                )
            tenant_key = storage_service.extract_tenant_key_from_url(
                clean_url,
                expected_restaurant_id=target_restaurant_id,
            )
            if not tenant_key or not tenant_key.startswith(expected_fb_prefix):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Feedback photo URL must reference valid feedback media uploaded for this restaurant.",
                )
            if tenant_key in seen_keys:
                continue
            seen_keys.add(tenant_key)

            # Reject reattaching a photo URL/key already persisted to another review
            filename_part = tenant_key.rsplit("/", 1)[-1]
            already_attached_to_edit = False
            existing_photo_by_key = (
                db.query(FeedbackPhoto)
                .filter(FeedbackPhoto.object_key == tenant_key)
                .first()
            )
            if existing_photo_by_key:
                if existing_fb_for_edit and existing_photo_by_key.feedback_id == existing_fb_for_edit.id:
                    already_attached_to_edit = True
                else:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Feedback photo is already attached to an existing review and cannot be reused.",
                    )

            existing_photo_candidates = (
                db.query(FeedbackPhoto)
                .join(Feedback, FeedbackPhoto.feedback_id == Feedback.id)
                .filter(
                    Feedback.restaurant_id == target_restaurant_id,
                    FeedbackPhoto.photo_url.contains(filename_part),
                )
                .all()
            )
            for existing_photo in existing_photo_candidates:
                if storage_service.extract_tenant_key_from_url(existing_photo.photo_url, target_restaurant_id) == tenant_key:
                    if existing_fb_for_edit and existing_photo.feedback_id == existing_fb_for_edit.id:
                        already_attached_to_edit = True
                    else:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo is already attached to an existing review and cannot be reused.",
                        )

            if already_attached_to_edit:
                validated_photo_items.append((clean_url, tenant_key))
                continue

            upload_rec = (
                db.query(FeedbackPhotoUpload)
                .filter(FeedbackPhotoUpload.object_key == tenant_key)
                .first()
            )
            supply_token = upload_tokens.get(clean_url) or upload_tokens.get(p_url)

            if supply_token is not None:
                token_payload = storage_service.verify_feedback_upload_token(
                    supply_token,
                    key=tenant_key,
                    expected_restaurant_id=target_restaurant_id,
                )
                if not token_payload:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Invalid or expired feedback photo upload authorization token.",
                    )
                tok_jti = token_payload.get("jti")
                if (
                    not upload_rec
                    or upload_rec.restaurant_id != target_restaurant_id
                    or upload_rec.token_jti != tok_jti
                    or upload_rec.is_consumed
                ):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Feedback photo upload authorization token has already been used or is invalid.",
                    )
                exp_naive = _to_utc_naive(upload_rec.expires_at)
                if exp_naive is not None and exp_naive < now_utc_naive:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Feedback photo upload authorization has expired.",
                    )

                tok_sid = token_payload.get("sid")
                tok_tid = token_payload.get("tid")
                tok_uid = token_payload.get("uid")

                if tok_sid is not None:
                    if table_session is not None and table_session.id != tok_sid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo was uploaded by a different table session.",
                        )
                    if order is not None and order.session_id is not None and order.session_id != tok_sid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo upload session does not match order session.",
                        )
                    if order is None and table_session is None:
                        raise HTTPException(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Active table session or verified order required to attach session-uploaded photos.",
                        )

                # Independent table_id check regardless of whether tok_sid is populated
                if tok_tid is not None:
                    if table_session is not None and table_session.table_id != tok_tid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo upload table does not match active table session.",
                        )
                    if order is not None and order.table_id is not None and order.table_id != tok_tid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo table does not match order table.",
                        )

                if tok_uid is not None and tok_sid is None:
                    if not current_user or (current_user.id != tok_uid and current_user.role not in FEEDBACK_PRIVATE_MEDIA_ROLES):
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo upload authorization belongs to another user.",
                        )
            else:
                has_verified_context = (
                    table_session is not None
                    or order is not None
                    or (current_user is not None and current_user.role in FEEDBACK_PRIVATE_MEDIA_ROLES)
                )
                if not has_verified_context:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Active table session, verified dining order, or upload authorization is required to attach photos.",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                if (
                    not upload_rec
                    or upload_rec.restaurant_id != target_restaurant_id
                    or upload_rec.is_consumed
                ):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Valid unconsumed server upload authorization is required to attach feedback photos.",
                    )
                exp_naive = _to_utc_naive(upload_rec.expires_at)
                if exp_naive is not None and exp_naive < now_utc_naive:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Feedback photo upload authorization has expired.",
                    )

                b_sid = upload_rec.table_session_id
                b_tid = upload_rec.table_id
                if b_sid is not None:
                    if table_session is not None and table_session.id != b_sid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo belongs to a different table session.",
                        )
                    if order is not None and order.session_id is not None and order.session_id != b_sid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo belongs to a different table session than the supplied order.",
                        )
                if b_tid is not None:
                    if table_session is not None and table_session.table_id != b_tid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo table does not match active table session.",
                        )
                    if order is not None and order.table_id is not None and order.table_id != b_tid:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="Feedback photo belongs to a different table than the supplied order.",
                        )

                if not storage_service.object_exists(tenant_key, folder="feedback"):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Feedback photo object does not exist in storage.",
                    )

            validated_photo_items.append((clean_url, tenant_key))

    _validate_dish_ratings(db, data.dish_ratings, target_restaurant_id)

    # 4. Check for Duplicate Submission on this Order (if order is provided)
    if order:
        existing = db.query(Feedback).filter(Feedback.order_id == order.id).first()
        if existing:
            # Check if edits are permitted
            allows_edit = restaurant.allow_feedback_edits or data.allow_edit_if_exists
            if not allows_edit:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A rating has already been submitted for this order. Duplicate submissions are not permitted."
                )
            
            # Update existing feedback record
            final_rating = data.overall_rating or data.rating or existing.overall_rating
            final_ambience = data.ambience_rating or data.ambiance_rating or existing.ambience_rating
            final_comment = data.comment if data.comment is not None else (data.comments or existing.comment)
            edit_is_spam, _ = check_anti_spam(final_comment)

            existing.overall_rating = final_rating
            existing.food_rating = data.food_rating or existing.food_rating
            existing.service_rating = data.service_rating or existing.service_rating
            existing.ambience_rating = final_ambience
            existing.cleanliness_rating = data.cleanliness_rating or existing.cleanliness_rating
            existing.comment = final_comment
            existing.customer_name = data.customer_name or existing.customer_name
            existing.customer_phone = data.customer_phone or existing.customer_phone
            existing.updated_at = datetime.now(timezone.utc)

            # Clear previous dish ratings and replace with new ones
            db.query(FeedbackDishRating).filter(FeedbackDishRating.feedback_id == existing.id).delete()
            if data.dish_ratings:
                for dish_item in data.dish_ratings:
                    dr = FeedbackDishRating(
                        feedback_id=existing.id,
                        menu_item_id=dish_item.menu_item_id,
                        dish_name=dish_item.dish_name,
                        rating=dish_item.rating,
                        comment=dish_item.comment
                    )
                    db.add(dr)

            if validated_photo_items:
                existing_photo_rows = (
                    db.query(FeedbackPhoto)
                    .filter(FeedbackPhoto.feedback_id == existing.id)
                    .all()
                )
                existing_photo_keys = set()
                for ep in existing_photo_rows:
                    if ep.object_key:
                        existing_photo_keys.add(ep.object_key)
                    else:
                        derived_key = storage_service.extract_tenant_key_from_url(
                            ep.photo_url,
                            expected_restaurant_id=target_restaurant_id,
                        )
                        if derived_key:
                            existing_photo_keys.add(derived_key)
                _attach_feedback_photos_atomically(
                    db,
                    existing.id,
                    validated_photo_items,
                    moderation_status="APPROVED" if not edit_is_spam else "FLAGGED",
                    existing_photo_keys=existing_photo_keys,
                )

            try:
                db.commit()
            except IntegrityError as exc:
                db.rollback()
                raise _classify_feedback_integrity_error(exc)
            db.refresh(existing)
            return format_feedback_response(
                existing,
                restaurant.google_review_url,
                include_photos=True,
                sign_private_media=True,
            )

    # 5. Create New Feedback
    final_rating = data.overall_rating or data.rating or 5
    final_ambience = data.ambience_rating or data.ambiance_rating or 5
    final_comment = data.comment if data.comment is not None else (data.comments or "")

    # Run Anti-Spam Check
    is_spam, spam_reason = check_anti_spam(final_comment)
    feedback_status = "FLAGGED" if is_spam else "APPROVED"
    is_published = False if is_spam else True

    resolved_session_id = (
        table_session.id
        if table_session is not None
        else (order.session_id if order else None)
    )
    feedback = Feedback(
        restaurant_id=target_restaurant_id,
        order_id=order.id if order else None,
        table_id=data.table_id or (order.table_id if order else (table_session.table_id if table_session else None)),
        session_id=resolved_session_id,
        customer_name=data.customer_name or (order.customer_name if order else "Dining Guest"),
        customer_phone=data.customer_phone or (order.customer_phone if order else None),
        overall_rating=final_rating,
        food_rating=data.food_rating or 5,
        service_rating=data.service_rating or 5,
        ambience_rating=final_ambience,
        cleanliness_rating=data.cleanliness_rating or 5,
        comment=final_comment,
        status=feedback_status,
        is_published=is_published,
        is_verified_dining=is_verified_dining,
        flag_reason=spam_reason
    )
    db.add(feedback)
    db.flush()

    # 6. Add Individual Dish Ratings
    if data.dish_ratings:
        for dish_item in data.dish_ratings:
            dr = FeedbackDishRating(
                feedback_id=feedback.id,
                menu_item_id=dish_item.menu_item_id,
                dish_name=dish_item.dish_name,
                rating=dish_item.rating,
                comment=dish_item.comment
            )
            db.add(dr)

    # 7. Atomically consume upload authorizations & attach uniquely constrained FeedbackPhoto rows
    if validated_photo_items:
        _attach_feedback_photos_atomically(
            db,
            feedback.id,
            validated_photo_items,
            moderation_status="APPROVED" if not is_spam else "FLAGGED",
        )

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise _classify_feedback_integrity_error(exc)
    db.refresh(feedback)

    return format_feedback_response(
        feedback,
        restaurant.google_review_url,
        include_photos=True,
        sign_private_media=True,
    )

# 2. Upload Review Photo Endpoint with tenant-scoped authorization & persistent storage
@router.post("/upload-photo")
async def upload_review_photo(
    file: UploadFile = File(...),
    restaurant_id: Optional[int] = Query(None),
    current_user: Optional[User] = Depends(get_optional_current_user),
    table_session: Optional[TableSession] = Depends(get_optional_table_session),
    db: Session = Depends(get_db),
):
    """
    Secure photo upload for customer reviews.
    Requires a valid active table session OR an authenticated tenant staff/owner user.
    Derives restaurant_id strictly from server-side identity and rejects cross-tenant mismatches.
    """
    target_restaurant_id: Optional[int] = None

    if current_user is not None:
        if is_staff_user(current_user):
            target_restaurant_id = resolve_explicit_tenant_id(current_user, restaurant_id)
            if table_session is not None:
                session_table = table_session.table
                if not session_table or not session_table.is_active:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Invalid or inactive table for session",
                    )
                if session_table.restaurant_id != target_restaurant_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Cross-tenant upload forbidden: table session belongs to another restaurant",
                    )
        else:
            if table_session is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Active table session required for customer photo upload",
                )
    if target_restaurant_id is None and table_session is not None:
        session_table = table_session.table
        if not session_table or not session_table.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or inactive table for session",
            )
        target_restaurant_id = session_table.restaurant_id
        if restaurant_id is not None and restaurant_id != target_restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant upload forbidden: restaurant_id does not match active table session",
            )

    if target_restaurant_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid active table session required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    restaurant = (
        db.query(Restaurant)
        .filter(Restaurant.id == target_restaurant_id, Restaurant.is_active == True)
        .first()
    )
    if not restaurant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active restaurant not found",
        )
    if not (current_user and current_user.role == UserRole.PLATFORM_SUPER_ADMIN):
        live_status = (restaurant.evaluate_subscription_status() or "").strip().upper()
        if live_status in ("SUSPENDED", "CANCELLED", "EXPIRED"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Feedback photo uploads are disabled while the restaurant account is suspended, cancelled, or expired.",
            )

    tenant_folder = storage_service.build_tenant_folder(target_restaurant_id, "feedback")
    result = await storage_service.save_image(file, folder=tenant_folder, prefix="review")
    token_jti = uuid.uuid4().hex
    upload_record = FeedbackPhotoUpload(
        object_key=result["key"],
        restaurant_id=target_restaurant_id,
        table_session_id=table_session.id if table_session is not None else None,
        table_id=table_session.table_id if table_session is not None else None,
        uploaded_by_user_id=current_user.id if current_user is not None else None,
        token_jti=token_jti,
        is_consumed=False,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=7200),
    )
    try:
        db.add(upload_record)
        db.commit()
    except Exception as exc:
        db.rollback()
        cleaned_up = False
        try:
            cleaned_up = storage_service.delete_file(result["key"], folder=tenant_folder)
        except Exception as cleanup_exc:
            logger.warning(
                "Compensating object delete raised %s for tenant_id=%s key=%s",
                type(cleanup_exc).__name__,
                target_restaurant_id,
                result["key"],
            )
        logger.warning(
            "Feedback photo upload metadata commit failed (%s) for tenant_id=%s key=%s orphan_cleaned=%s",
            type(exc).__name__,
            target_restaurant_id,
            result["key"],
            cleaned_up,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to register uploaded feedback photo. Please retry.",
        )

    upload_token = storage_service.issue_feedback_upload_token(
        key=result["key"],
        restaurant_id=target_restaurant_id,
        token_jti=token_jti,
        table_session_id=table_session.id if table_session is not None else None,
        table_id=table_session.table_id if table_session is not None else None,
        user_id=current_user.id if current_user is not None else None,
    )
    result["restaurant_id"] = target_restaurant_id
    result["upload_token"] = upload_token
    return result


@router.delete("/photos/{photo_id}")
def delete_feedback_photo(
    photo_id: int,
    restaurant_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([
        UserRole.PLATFORM_SUPER_ADMIN,
        UserRole.RESTAURANT_OWNER,
        UserRole.ADMIN,
        UserRole.RESTAURANT_MANAGER,
        UserRole.MANAGER,
    ])),
):
    """Delete a feedback photo and its tenant-scoped stored object after verifying restaurant ownership."""
    photo = db.query(FeedbackPhoto).filter(FeedbackPhoto.id == photo_id).first()
    if not photo or not photo.feedback:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback photo not found")

    owner_restaurant_id = photo.feedback.restaurant_id
    if not owner_restaurant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Feedback photo is not associated with a valid restaurant tenant",
        )
    if current_user.role != UserRole.PLATFORM_SUPER_ADMIN:
        if owner_restaurant_id != current_user.restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Cannot delete media belonging to another restaurant",
            )
    elif restaurant_id is not None and restaurant_id != owner_restaurant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Feedback photo belongs to a different restaurant",
        )

    photo_url = photo.photo_url
    db.delete(photo)
    db.commit()
    storage_service.delete_tenant_media_by_url(photo_url, owner_restaurant_id)
    return {
        "message": "Feedback photo deleted",
        "photo_id": photo_id,
        "restaurant_id": owner_restaurant_id,
    }

@router.get("/photos/{photo_id}/url")
def get_feedback_photo_delivery_url(
    photo_id: int,
    expires_in: Optional[int] = Query(None),
    current_user: Optional[User] = Depends(get_optional_current_user),
    table_session: Optional[TableSession] = Depends(get_optional_table_session),
    db: Session = Depends(get_db),
):
    """Issue a short-lived signed GET URL for a private feedback photo only to authorized managers/owners or owning session."""
    if current_user is None and table_session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid active table session required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if current_user is not None and current_user.role not in FEEDBACK_PRIVATE_MEDIA_ROLES and table_session is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access forbidden: private feedback photo requires owner/manager authorization or owning table session",
        )

    photo = db.query(FeedbackPhoto).filter(FeedbackPhoto.id == photo_id).first()
    if not photo or not photo.feedback or (photo.moderation_status or "").upper() == "REJECTED":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback photo not found")

    owner_restaurant_id = photo.feedback.restaurant_id
    restaurant = photo.feedback.restaurant

    if current_user is not None and current_user.role in FEEDBACK_PRIVATE_MEDIA_ROLES:
        resolve_explicit_tenant_id(current_user, owner_restaurant_id)
        if current_user.role != UserRole.PLATFORM_SUPER_ADMIN:
            live_status = (restaurant.evaluate_subscription_status() if restaurant else "").strip().upper()
            if not restaurant or not restaurant.is_active or live_status in ("SUSPENDED", "CANCELLED", "EXPIRED"):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback photo not found")
    else:
        assert table_session is not None
        session_table = table_session.table
        if not session_table or not session_table.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive table for session")
        live_status = (restaurant.evaluate_subscription_status() if restaurant else "").strip().upper()
        if (
            not restaurant
            or not restaurant.is_active
            or live_status in ("SUSPENDED", "CANCELLED", "EXPIRED")
            or not table_session_owns_feedback(table_session, photo.feedback)
        ):
            # Return uniform 404 to prevent sequential FeedbackPhoto.id enumeration by table sessions.
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback photo not found")

    ttl = settings.S3_PRESIGNED_URL_EXPIRY_SECONDS if expires_in is None else expires_in
    signed_url = storage_service.resolve_delivery_url(
        photo.photo_url,
        expected_restaurant_id=owner_restaurant_id,
        expires_in=ttl,
    )
    if storage_service.is_cloud_active() and not signed_url:
        logger.error(
            "Failed to resolve signed delivery URL for photo_id=%s restaurant_id=%s.",
            photo.id,
            owner_restaurant_id,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Signed media delivery URL is temporarily unavailable.",
        )

    effective_delivery_url = signed_url if storage_service.is_cloud_active() else (signed_url or photo.photo_url)
    return JSONResponse(
        content={
            "photo_id": photo.id,
            "restaurant_id": owner_restaurant_id,
            "photo_url": photo.photo_url,
            "signed_url": effective_delivery_url,
            "expires_in": ttl,
        },
        headers={
            "Cache-Control": PRIVATE_NO_STORE_CACHE_CONTROL,
            "Pragma": "no-cache",
        },
    )


# 3. Public Reviews for a Given Restaurant
@router.get("/restaurant/{restaurant_id}", response_model=List[FeedbackResponse])
def get_restaurant_public_feedbacks(restaurant_id: int, db: Session = Depends(get_db)):
    """Public customer reviews for a given restaurant (only approved & published; omits private customer photos)."""
    restaurant = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
    google_url = restaurant.google_review_url if restaurant else None

    feedbacks = db.query(Feedback).filter(
        Feedback.restaurant_id == restaurant_id,
        Feedback.is_published == True,
        Feedback.status == "APPROVED"
    ).order_by(Feedback.created_at.desc()).limit(50).all()

    return [format_feedback_response(f, google_url, include_photos=False) for f in feedbacks]

# 4. Authenticated Staff/Owner Reviews List
@router.get("/", response_model=List[FeedbackResponse])
def list_feedback(
    restaurant_id: Optional[int] = Query(None),
    status_filter: Optional[str] = Query(None),
    min_rating: Optional[int] = Query(None, ge=1, le=5),
    max_rating: Optional[int] = Query(None, ge=1, le=5),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([
        UserRole.PLATFORM_SUPER_ADMIN,
        UserRole.RESTAURANT_OWNER,
        UserRole.ADMIN,
        UserRole.RESTAURANT_MANAGER,
        UserRole.MANAGER
    ]))
):
    """Staff/Owner reviews customer feedback strictly scoped to their restaurant."""
    query = db.query(Feedback)
    if current_user.role != UserRole.PLATFORM_SUPER_ADMIN:
        query = query.filter(Feedback.restaurant_id == current_user.restaurant_id)
    elif restaurant_id is not None:
        query = query.filter(Feedback.restaurant_id == restaurant_id)

    if status_filter:
        query = query.filter(Feedback.status == status_filter.upper())
    if min_rating:
        query = query.filter(Feedback.overall_rating >= min_rating)
    if max_rating:
        query = query.filter(Feedback.overall_rating <= max_rating)

    feedbacks = query.order_by(Feedback.created_at.desc()).limit(100).all()
    return [format_feedback_response(f, include_photos=True, sign_private_media=True) for f in feedbacks]

# 5. Restaurant Owner Feedback Analytics Dashboard
@router.get("/analytics", response_model=FeedbackAnalyticsResponse)
def get_feedback_analytics(
    restaurant_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([
        UserRole.PLATFORM_SUPER_ADMIN,
        UserRole.RESTAURANT_OWNER,
        UserRole.ADMIN,
        UserRole.RESTAURANT_MANAGER,
        UserRole.MANAGER
    ]))
):
    """
    Computes comprehensive feedback analytics: overall average, multi-attribute scores,
    dish-level ratings, review distribution, trends, moderation stats, and Google review configuration.
    """
    target_id = resolve_explicit_tenant_id(current_user, restaurant_id)

    restaurant = db.query(Restaurant).filter(Restaurant.id == target_id).first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    feedbacks = db.query(Feedback).filter(Feedback.restaurant_id == target_id).all()
    total_reviews = len(feedbacks)

    if total_reviews == 0:
        return FeedbackAnalyticsResponse(
            restaurant_id=restaurant.id,
            restaurant_name=restaurant.name,
            total_reviews=0,
            verified_dining_percentage=100.0,
            average_overall=5.0,
            average_food=5.0,
            average_service=5.0,
            average_ambience=5.0,
            average_cleanliness=5.0,
            rating_breakdown={"5": 0, "4": 0, "3": 0, "2": 0, "1": 0},
            dish_ratings=[],
            top_rated_dishes=[],
            low_rated_dishes=[],
            review_trends=[],
            google_review_url=restaurant.google_review_url,
            allow_feedback_edits=bool(restaurant.allow_feedback_edits),
            moderation_counts={"APPROVED": 0, "FLAGGED": 0, "REJECTED": 0}
        )

    # Multi-attribute averages
    avg_overall = sum(f.overall_rating for f in feedbacks) / total_reviews
    avg_food = sum(f.food_rating or 5 for f in feedbacks) / total_reviews
    avg_service = sum(f.service_rating or 5 for f in feedbacks) / total_reviews
    avg_ambience = sum(f.ambience_rating or 5 for f in feedbacks) / total_reviews
    avg_cleanliness = sum(f.cleanliness_rating or 5 for f in feedbacks) / total_reviews

    # Rating breakdown
    breakdown = {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0}
    for f in feedbacks:
        star_str = str(f.overall_rating)
        if star_str in breakdown:
            breakdown[star_str] += 1

    # Moderation counts
    mod_counts = {"APPROVED": 0, "FLAGGED": 0, "REJECTED": 0}
    for f in feedbacks:
        st = f.status or "APPROVED"
        mod_counts[st] = mod_counts.get(st, 0) + 1

    # Dish-level aggregation
    feedback_ids = [f.id for f in feedbacks]
    dish_ratings_raw = db.query(FeedbackDishRating).filter(
        FeedbackDishRating.feedback_id.in_(feedback_ids)
    ).all() if feedback_ids else []

    dish_map: Dict[str, Dict[str, Any]] = {}
    for dr in dish_ratings_raw:
        name = dr.dish_name
        if name not in dish_map:
            dish_map[name] = {
                "menu_item_id": dr.menu_item_id,
                "dish_name": name,
                "ratings": []
            }
        dish_map[name]["ratings"].append(dr.rating)

    dish_analytics_list: List[DishRatingAnalytics] = []
    for d_name, d_data in dish_map.items():
        ratings = d_data["ratings"]
        count = len(ratings)
        avg = sum(ratings) / count
        pos = (sum(1 for r in ratings if r >= 4) / count) * 100.0
        dish_analytics_list.append(
            DishRatingAnalytics(
                menu_item_id=d_data["menu_item_id"],
                dish_name=d_name,
                average_rating=round(avg, 2),
                review_count=count,
                positive_percentage=round(pos, 1)
            )
        )

    # Sort dish analytics
    dish_analytics_list.sort(key=lambda x: (x.average_rating, x.review_count), reverse=True)
    top_dishes = dish_analytics_list[:5]
    low_dishes = [d for d in dish_analytics_list if d.average_rating < 3.5]

    # Review Trends (past 30 days)
    trends_map: Dict[str, List[int]] = {}
    for f in feedbacks:
        if f.created_at:
            date_key = f.created_at.strftime("%Y-%m-%d")
            trends_map.setdefault(date_key, []).append(f.overall_rating)

    review_trends: List[ReviewTrendPoint] = []
    for d_str in sorted(trends_map.keys())[-30:]:
        ratings = trends_map[d_str]
        review_trends.append(
            ReviewTrendPoint(
                date=d_str,
                average_rating=round(sum(ratings) / len(ratings), 2),
                review_count=len(ratings)
            )
        )

    return FeedbackAnalyticsResponse(
        restaurant_id=restaurant.id,
        restaurant_name=restaurant.name,
        total_reviews=total_reviews,
        verified_dining_percentage=100.0,
        average_overall=round(avg_overall, 2),
        average_food=round(avg_food, 2),
        average_service=round(avg_service, 2),
        average_ambience=round(avg_ambience, 2),
        average_cleanliness=round(avg_cleanliness, 2),
        rating_breakdown=breakdown,
        dish_ratings=dish_analytics_list,
        top_rated_dishes=top_dishes,
        low_rated_dishes=low_dishes,
        review_trends=review_trends,
        google_review_url=restaurant.google_review_url,
        allow_feedback_edits=bool(restaurant.allow_feedback_edits),
        moderation_counts=mod_counts
    )

# 6. Moderate Review (Staff/Owner/Admin)
@router.patch("/{feedback_id}/moderate", response_model=FeedbackResponse)
def moderate_feedback(
    feedback_id: int,
    data: FeedbackModerateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([
        UserRole.PLATFORM_SUPER_ADMIN,
        UserRole.RESTAURANT_OWNER,
        UserRole.ADMIN,
        UserRole.RESTAURANT_MANAGER,
        UserRole.MANAGER
    ]))
):
    """Moderate a review: change status, flag reason, and publication state."""
    feedback = db.query(Feedback).filter(Feedback.id == feedback_id).first()
    if not feedback:
        raise HTTPException(status_code=404, detail="Feedback not found")

    # Tenant boundary enforcement
    if current_user.role != UserRole.PLATFORM_SUPER_ADMIN and feedback.restaurant_id != current_user.restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden: Cannot moderate feedback for another restaurant")

    feedback.status = data.status
    if data.flag_reason is not None:
        feedback.flag_reason = data.flag_reason
    if data.is_published is not None:
        feedback.is_published = data.is_published
    else:
        feedback.is_published = (data.status == "APPROVED")

    feedback.moderated_by_id = current_user.id
    feedback.moderated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(feedback)

    return format_feedback_response(feedback)

# 7. Report Review for Spam or Abuse
@router.post("/{feedback_id}/report")
def report_feedback(
    feedback_id: int,
    data: FeedbackReportRequest,
    db: Session = Depends(get_db)
):
    """Allows diners or staff to report an inappropriate or spam review for moderator review."""
    feedback = db.query(Feedback).filter(Feedback.id == feedback_id).first()
    if not feedback:
        raise HTTPException(status_code=404, detail="Feedback not found")

    feedback.status = "FLAGGED"
    feedback.flag_reason = f"Reported: {data.reason.strip()}"
    feedback.is_published = False
    db.commit()

    return {
        "message": "Feedback has been flagged and submitted for moderator inspection.",
        "feedback_id": feedback.id,
        "status": feedback.status
    }
