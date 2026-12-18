import os
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import (
    FEEDBACK_PRIVATE_MEDIA_ROLES,
    get_optional_current_user,
    get_optional_table_session,
    resolve_explicit_tenant_id,
    table_session_owns_feedback,
)
from app.models.feedback import Feedback, FeedbackPhoto
from app.models.menu import MenuItem
from app.models.restaurant import Restaurant
from app.models.table import TableSession
from app.models.user import User, UserRole
from app.services.storage_service import (
    ALLOWED_IMAGE_EXTENSIONS,
    IMMUTABLE_CACHE_CONTROL,
    PRIVATE_NO_STORE_CACHE_CONTROL,
    PUBLIC_MEDIA_CATEGORIES,
    storage_service,
)

router = APIRouter(prefix="/media", tags=["Media Delivery & Presigned URLs"])


def _validate_media_filename(filename: str) -> str:
    if not filename or "/" in filename or "\\" in filename or "\x00" in filename or ".." in filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid media filename.")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported media file type.")
    return filename


def _compute_public_cache_control(expires_in: Optional[int], *, visibility_scope: str = "public") -> str:
    """
    Compute Cache-Control so cached redirects or presigned URL JSON payloads never outlive
    the underlying signed URL (strictly shorter than expiry, including 60-second URLs).
    """
    ttl = settings.S3_PRESIGNED_URL_EXPIRY_SECONDS if expires_in is None else expires_in
    if ttl < 60 or ttl > 604800:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Presigned URL expiry must be between 60 and 604800 seconds.",
        )
    max_age = min(60, max(0, ttl - 60))
    if max_age == 0:
        return f"{visibility_scope}, max-age=0, must-revalidate"
    return f"{visibility_scope}, max-age={max_age}"


def _get_active_restaurant_or_404(db: Session, restaurant_id: int) -> Restaurant:
    restaurant = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
    if not restaurant or not restaurant.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active restaurant not found")
    live_status = (restaurant.evaluate_subscription_status() or "").strip().upper()
    if live_status in ("SUSPENDED", "CANCELLED", "EXPIRED"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active restaurant not found")
    return restaurant


def _verify_public_media_record_exists(
    db: Session,
    *,
    restaurant_id: int,
    category: str,
    filename: str,
    key: str,
) -> None:
    """Verify the requested public restaurant asset is still referenced by an active Restaurant or MenuItem."""
    if category == "logos":
        restaurant = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
        if not restaurant or storage_service.extract_tenant_key_from_url(restaurant.logo_url, restaurant_id) != key:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
        return

    if category == "covers":
        restaurant = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
        if not restaurant or storage_service.extract_tenant_key_from_url(restaurant.cover_image_url, restaurant_id) != key:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
        return

    if category == "menu":
        candidates = (
            db.query(MenuItem)
            .filter(
                MenuItem.restaurant_id == restaurant_id,
                MenuItem.image_url.isnot(None),
                MenuItem.image_url.contains(filename),
            )
            .all()
        )
        if not any(
            storage_service.extract_tenant_key_from_url(item.image_url, restaurant_id) == key
            for item in candidates
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
        return

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")


def _find_persisted_feedback_photo(
    db: Session,
    *,
    restaurant_id: int,
    filename: str,
    key: str,
) -> Optional[FeedbackPhoto]:
    """Find an active (non-rejected) FeedbackPhoto belonging to `restaurant_id` whose stored URL maps to `key`."""
    candidates = (
        db.query(FeedbackPhoto)
        .join(Feedback, FeedbackPhoto.feedback_id == Feedback.id)
        .filter(
            Feedback.restaurant_id == restaurant_id,
            FeedbackPhoto.photo_url.contains(filename),
        )
        .all()
    )
    for photo in candidates:
        if (photo.moderation_status or "").upper() == "REJECTED":
            continue
        if storage_service.extract_tenant_key_from_url(photo.photo_url, restaurant_id) == key:
            return photo
    return None


def _authorize_private_feedback_access(
    *,
    db: Session,
    restaurant_id: int,
    filename: str,
    key: str,
    current_user: Optional[User],
    table_session: Optional[TableSession],
) -> FeedbackPhoto:
    if current_user is None and table_session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid active table session required for private customer media",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if current_user is not None:
        if current_user.role in FEEDBACK_PRIVATE_MEDIA_ROLES:
            resolve_explicit_tenant_id(current_user, restaurant_id)
            if current_user.role != UserRole.PLATFORM_SUPER_ADMIN:
                _get_active_restaurant_or_404(db, restaurant_id)
            photo = _find_persisted_feedback_photo(
                db, restaurant_id=restaurant_id, filename=filename, key=key
            )
            if not photo:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
            return photo
        if table_session is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access forbidden: private customer media requires manager/owner authorization or owning table session",
            )

    assert table_session is not None
    session_table = table_session.table
    if not session_table or not session_table.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or inactive table for session")
    if session_table.restaurant_id != restaurant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant media access forbidden",
        )
    _get_active_restaurant_or_404(db, restaurant_id)
    photo = _find_persisted_feedback_photo(
        db, restaurant_id=restaurant_id, filename=filename, key=key
    )
    if not photo or not table_session_owns_feedback(table_session, photo.feedback):
        # Identical 404 for missing and non-owned same-tenant files avoids filename enumeration oracle.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
    return photo


@router.get("/public/tenants/{restaurant_id}/{category}/{filename}")
def deliver_public_restaurant_media(
    restaurant_id: int,
    category: str,
    filename: str,
    expires_in: Optional[int] = Query(None),
    db: Session = Depends(get_db),
):
    """
    Deliver public-facing restaurant media (logos, covers, menu images) from a private Tigris bucket
    via short-lived presigned GET redirects or local static files without exposing customer feedback photos.
    """
    clean_cat = (category or "").strip().lower()
    if clean_cat == "feedback":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Private customer feedback media cannot be accessed via public media delivery.",
        )
    if clean_cat not in PUBLIC_MEDIA_CATEGORIES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported public media category.")

    clean_name = _validate_media_filename(filename)
    _get_active_restaurant_or_404(db, restaurant_id)
    key = f"uploads/tenants/{restaurant_id}/{clean_cat}/{clean_name}"
    _verify_public_media_record_exists(
        db,
        restaurant_id=restaurant_id,
        category=clean_cat,
        filename=clean_name,
        key=key,
    )

    if storage_service.is_cloud_active():
        if storage_service.uses_private_media_delivery():
            signed_url = storage_service.generate_presigned_url(
                key,
                expires_in=expires_in,
                expected_restaurant_id=restaurant_id,
            )
            return RedirectResponse(
                url=signed_url,
                status_code=status.HTTP_307_TEMPORARY_REDIRECT,
                headers={"Cache-Control": _compute_public_cache_control(expires_in, visibility_scope="public")},
            )
        public_url = storage_service._resolve_public_url(key)
        return RedirectResponse(
            url=public_url,
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
            headers={"Cache-Control": "public, max-age=60"},
        )

    local_path = storage_service._resolve_local_path_for_key(key)
    if not local_path or not local_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
    return FileResponse(
        path=str(local_path),
        headers={"Cache-Control": IMMUTABLE_CACHE_CONTROL},
    )


@router.get("/private/tenants/{restaurant_id}/feedback/{filename}")
def deliver_private_feedback_media(
    restaurant_id: int,
    filename: str,
    expires_in: Optional[int] = Query(None),
    current_user: Optional[User] = Depends(get_optional_current_user),
    table_session: Optional[TableSession] = Depends(get_optional_table_session),
    db: Session = Depends(get_db),
):
    """
    Deliver private customer feedback photos strictly to authorized tenant staff, platform admins,
    or the active dining table session for that restaurant. Never publicly cached.
    """
    clean_name = _validate_media_filename(filename)
    key = f"uploads/tenants/{restaurant_id}/feedback/{clean_name}"
    _authorize_private_feedback_access(
        db=db,
        restaurant_id=restaurant_id,
        filename=clean_name,
        key=key,
        current_user=current_user,
        table_session=table_session,
    )
    privacy_headers = {
        "Cache-Control": PRIVATE_NO_STORE_CACHE_CONTROL,
        "Pragma": "no-cache",
        "X-Robots-Tag": "noindex, nofollow",
    }

    if storage_service.is_cloud_active():
        signed_url = storage_service.generate_presigned_url(
            key,
            expires_in=expires_in,
            expected_restaurant_id=restaurant_id,
        )
        return RedirectResponse(
            url=signed_url,
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
            headers=privacy_headers,
        )

    local_path = storage_service._resolve_local_path_for_key(key)
    if not local_path or not local_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media asset not found")
    return FileResponse(
        path=str(local_path),
        headers=privacy_headers,
    )


@router.get("/presign")
def presign_tenant_media(
    url: str = Query(..., description="Canonical media path or tenant-scoped URL"),
    restaurant_id: Optional[int] = Query(None),
    expires_in: Optional[int] = Query(None),
    current_user: Optional[User] = Depends(get_optional_current_user),
    table_session: Optional[TableSession] = Depends(get_optional_table_session),
    db: Session = Depends(get_db),
):
    """
    Generate a fresh short-lived presigned GET URL on demand from a non-expiring media URL or object key.
    Enforces privacy controls for feedback photos and tenant boundaries for all media.
    """
    parsed = storage_service.parse_canonical_media_url(url)
    if not parsed:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported or invalid media reference.")

    target_rid = parsed["restaurant_id"]
    if restaurant_id is not None and restaurant_id != target_rid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant presign request forbidden.",
        )

    _validate_media_filename(parsed["filename"])

    if parsed["visibility"] == "private":
        _authorize_private_feedback_access(
            db=db,
            restaurant_id=target_rid,
            filename=parsed["filename"],
            key=parsed["key"],
            current_user=current_user,
            table_session=table_session,
        )
        cache_headers = {
            "Cache-Control": PRIVATE_NO_STORE_CACHE_CONTROL,
            "Pragma": "no-cache",
        }
    else:
        if not (current_user and current_user.role == UserRole.PLATFORM_SUPER_ADMIN):
            _get_active_restaurant_or_404(db, target_rid)
        _verify_public_media_record_exists(
            db,
            restaurant_id=target_rid,
            category=parsed["category"],
            filename=parsed["filename"],
            key=parsed["key"],
        )
        cache_headers = {
            "Cache-Control": (
                _compute_public_cache_control(expires_in, visibility_scope="private")
                if storage_service.is_cloud_active()
                else "private, max-age=60"
            )
        }

    ttl = settings.S3_PRESIGNED_URL_EXPIRY_SECONDS if expires_in is None else expires_in
    if storage_service.is_cloud_active():
        signed_url = storage_service.generate_presigned_url(
            parsed["key"],
            expires_in=ttl,
            expected_restaurant_id=target_rid,
        )
    else:
        signed_url = url

    return JSONResponse(
        content={
            "key": parsed["key"],
            "restaurant_id": target_rid,
            "visibility": parsed["visibility"],
            "signed_url": signed_url,
            "expires_in": ttl,
        },
        headers=cache_headers,
    )
