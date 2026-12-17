"""Regression tests for Final Remediation Pass (Feedback tenant identity & Inactive/Suspended tenant media lifecycle)."""

import io
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.menu import MenuCategory, MenuItem
from app.models.order import Order, OrderStatus, PaymentStatus
from app.models.restaurant import Restaurant
from app.models.table import Table, TableSession, TableStatus
from app.models.user import User, UserRole
from app.services import storage_service as storage_module


client = TestClient(app)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64


@pytest.fixture
def rem_ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(storage_module.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(storage_module.settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(storage_module.settings, "S3_PUBLIC_BASE_URL", None)

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    try:
        r_active = Restaurant(
            name=f"Rem Active {suffix}",
            slug=f"rem-active-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        r_inactive = Restaurant(
            name=f"Rem Inactive {suffix}",
            slug=f"rem-inactive-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=False,
        )
        r_suspended = Restaurant(
            name=f"Rem Suspended {suffix}",
            slug=f"rem-suspended-{suffix}",
            subscription_plan="PRO",
            subscription_status="SUSPENDED",
            is_active=True,
        )
        r_other = Restaurant(
            name=f"Rem Other {suffix}",
            slug=f"rem-other-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        db.add_all([r_active, r_inactive, r_suspended, r_other])
        db.flush()

        def mk_user(rid, role, tag):
            u = User(
                restaurant_id=rid,
                email=f"{tag}_{suffix}@example.com",
                username=f"{tag}_{suffix}",
                hashed_password=get_password_hash("RemStrongPass123!"),
                full_name=f"{tag} user",
                role=role,
                is_active=True,
                must_change_password=False,
            )
            db.add(u)
            db.flush()
            return u

        super_admin = mk_user(None, UserRole.PLATFORM_SUPER_ADMIN, "rem_super")
        owner_active = mk_user(r_active.id, UserRole.RESTAURANT_OWNER, "rem_own_act")
        owner_inactive = mk_user(r_inactive.id, UserRole.RESTAURANT_OWNER, "rem_own_inact")
        mgr_suspended = mk_user(r_suspended.id, UserRole.RESTAURANT_MANAGER, "rem_mgr_susp")
        owner_other = mk_user(r_other.id, UserRole.RESTAURANT_OWNER, "rem_own_other")

        t_active = Table(
            restaurant_id=r_active.id,
            table_number="RA1",
            capacity=4,
            status=TableStatus.OCCUPIED,
            is_active=True,
        )
        t_other = Table(
            restaurant_id=r_other.id,
            table_number="RO1",
            capacity=4,
            status=TableStatus.OCCUPIED,
            is_active=True,
        )
        db.add_all([t_active, t_other])
        db.flush()

        sess_active = TableSession(
            table_id=t_active.id,
            customer_name="Active Guest",
            session_token=f"rem_sess_act_{suffix}",
            is_active=True,
        )
        sess_other = TableSession(
            table_id=t_other.id,
            customer_name="Other Guest",
            session_token=f"rem_sess_oth_{suffix}",
            is_active=True,
        )
        db.add_all([sess_active, sess_other])

        cat_active = MenuCategory(restaurant_id=r_active.id, name="Rem Act Cat", is_active=True)
        cat_inactive = MenuCategory(restaurant_id=r_inactive.id, name="Rem Inact Cat", is_active=True)
        cat_susp = MenuCategory(restaurant_id=r_suspended.id, name="Rem Susp Cat", is_active=True)
        db.add_all([cat_active, cat_inactive, cat_susp])
        db.flush()

        item_active = MenuItem(restaurant_id=r_active.id, category_id=cat_active.id, name="Act Dish", price=150.0, is_available=True)
        item_inactive = MenuItem(restaurant_id=r_inactive.id, category_id=cat_inactive.id, name="Inact Dish", price=150.0, is_available=True)
        item_susp = MenuItem(restaurant_id=r_suspended.id, category_id=cat_susp.id, name="Susp Dish", price=150.0, is_available=True)
        db.add_all([item_active, item_inactive, item_susp])

        ord_active = Order(
            order_number=f"ORD-REM-ACT-{suffix}",
            restaurant_id=r_active.id,
            table_id=t_active.id,
            session_id=sess_active.id,
            customer_name="Active Guest",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=150.0,
            tax_amount=7.5,
            service_charge=7.5,
            total_amount=165.0,
        )
        ord_other = Order(
            order_number=f"ORD-REM-OTH-{suffix}",
            restaurant_id=r_other.id,
            table_id=t_other.id,
            session_id=sess_other.id,
            customer_name="Other Guest",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=150.0,
            tax_amount=7.5,
            service_charge=7.5,
            total_amount=165.0,
        )
        db.add_all([ord_active, ord_other])
        db.commit()

        return {
            "r_active_id": r_active.id,
            "r_active_slug": r_active.slug,
            "r_inactive_id": r_inactive.id,
            "r_suspended_id": r_suspended.id,
            "r_other_id": r_other.id,
            "r_other_slug": r_other.slug,
            "t_active_id": t_active.id,
            "t_other_id": t_other.id,
            "item_active_id": item_active.id,
            "item_inactive_id": item_inactive.id,
            "item_susp_id": item_susp.id,
            "ord_active_id": ord_active.id,
            "ord_other_id": ord_other.id,
            "sess_active_token": sess_active.session_token,
            "sess_other_token": sess_other.session_token,
            "super_token": create_access_token(super_admin.id, super_admin.role.value, None),
            "owner_active_token": create_access_token(owner_active.id, owner_active.role.value, r_active.id),
            "owner_inactive_token": create_access_token(owner_inactive.id, owner_inactive.role.value, r_inactive.id),
            "mgr_susp_token": create_access_token(mgr_suspended.id, mgr_suspended.role.value, r_suspended.id),
            "owner_other_token": create_access_token(owner_other.id, owner_other.role.value, r_other.id),
        }
    finally:
        db.close()


# =============================================================================
# REMEDIATION A: FEEDBACK TENANT IDENTITY & PHOTO URL VALIDATION
# =============================================================================


def test_feedback_requires_explicit_context_and_rejects_mismatched_tenants_and_external_urls(rem_ctx):
    # 1. Missing all tenant context (no order_id, restaurant_id, restaurant_slug, or session) -> 400 (NO fallback to 1)
    missing_ctx = client.post(
        "/api/v1/feedback/",
        json={"overall_rating": 5, "comment": "Orphan review"},
    )
    assert missing_ctx.status_code == 400

    # 2. Invalid / non-existent restaurant_id -> 404
    invalid_tenant = client.post(
        "/api/v1/feedback/",
        json={"restaurant_id": 9999999, "overall_rating": 5, "comment": "Missing tenant"},
    )
    assert invalid_tenant.status_code == 404

    # 3. Inactive restaurant_id -> 404
    inactive_tenant = client.post(
        "/api/v1/feedback/",
        json={"restaurant_id": rem_ctx["r_inactive_id"], "overall_rating": 5, "comment": "Inactive tenant"},
    )
    assert inactive_tenant.status_code == 404

    # 4. Mismatched order_id vs restaurant_id -> 400
    order_mismatch = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "restaurant_id": rem_ctx["r_other_id"],
            "overall_rating": 5,
        },
    )
    assert order_mismatch.status_code == 400

    # 5. Mismatched order_id vs restaurant_slug -> 400
    slug_mismatch = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "restaurant_slug": rem_ctx["r_other_slug"],
            "overall_rating": 5,
        },
    )
    assert slug_mismatch.status_code == 400

    # 6. Active table session resolves tenant cleanly when order/slug omitted, and blocks cross-tenant mismatch (403)
    sess_cross = client.post(
        "/api/v1/feedback/",
        json={"restaurant_id": rem_ctx["r_other_id"], "overall_rating": 5},
        headers={"X-Table-Session": rem_ctx["sess_active_token"]},
    )
    assert sess_cross.status_code == 403

    sess_ok = client.post(
        "/api/v1/feedback/",
        json={"overall_rating": 5, "comment": "Submitted from active table session"},
        headers={"X-Table-Session": rem_ctx["sess_active_token"]},
    )
    assert sess_ok.status_code == 201
    assert sess_ok.json()["restaurant_id"] == rem_ctx["r_active_id"]

    # 7. Valid restaurant_slug works cleanly
    slug_ok = client.post(
        "/api/v1/feedback/",
        json={"restaurant_slug": rem_ctx["r_active_slug"], "overall_rating": 4, "comment": "Slug feedback"},
    )
    assert slug_ok.status_code == 201
    assert slug_ok.json()["restaurant_id"] == rem_ctx["r_active_id"]

    # 8. Upload valid feedback photo for active restaurant vs other restaurant
    up_act = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("act.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": rem_ctx["sess_active_token"]},
    )
    assert up_act.status_code == 200
    act_photo_url = up_act.json()["photo_url"]

    up_oth = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("oth.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"X-Table-Session": rem_ctx["sess_other_token"]},
    )
    assert up_oth.status_code == 200
    oth_photo_url = up_oth.json()["photo_url"]

    # Cross-tenant photo URL rejected with 403
    cross_photo = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "overall_rating": 5,
            "photo_urls": [oth_photo_url],
        },
    )
    assert cross_photo.status_code == 403

    # External URL rejected with 400 so external domains cannot bypass tenant prefix or become delete targets
    ext_photo = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "overall_rating": 5,
            "photo_urls": [f"https://attacker.example.com/uploads/tenants/{rem_ctx['r_active_id']}/feedback/spoof.png"],
        },
    )
    assert ext_photo.status_code == 400

    ext_arbitrary = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "overall_rating": 5,
            "photo_urls": ["https://attacker.example.com/tracker.png"],
        },
    )
    assert ext_arbitrary.status_code == 400

    # Non-feedback tenant asset URL (e.g. logos/) rejected for feedback photos
    non_fb_photo = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "overall_rating": 5,
            "photo_urls": [f"/static/uploads/tenants/{rem_ctx['r_active_id']}/logos/logo_123.png"],
        },
    )
    assert non_fb_photo.status_code == 400

    # Valid order + tenant feedback photo succeeds
    valid_order_fb = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": rem_ctx["ord_active_id"],
            "overall_rating": 5,
            "comment": "Verified order with photo",
            "photo_urls": [act_photo_url],
        },
    )
    assert valid_order_fb.status_code == 201
    assert valid_order_fb.json()["photos"][0]["photo_url"] == act_photo_url


# =============================================================================
# REMEDIATION B: INACTIVE / SUSPENDED RESTAURANT MEDIA OPERATIONS
# =============================================================================


def test_inactive_and_suspended_tenant_media_blocked_for_owners_and_allowed_for_super_admin(rem_ctx):
    # 1. Active tenant owner can upload & delete logo, cover, and menu item image
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['owner_active_token']}"},
    ).status_code == 200
    assert client.post(
        f"/api/v1/menu/items/{rem_ctx['item_active_id']}/image",
        files={"file": ("dish.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {rem_ctx['owner_active_token']}"},
    ).status_code == 200

    # 2. Inactive tenant owner blocked (403) from logo, cover, and menu image upload & delete
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['owner_inactive_token']}"},
    ).status_code == 403
    assert client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['owner_inactive_token']}"},
    ).status_code == 403
    assert client.delete(
        "/api/v1/restaurants/media/logo",
        headers={"Authorization": f"Bearer {rem_ctx['owner_inactive_token']}"},
    ).status_code == 403
    assert client.post(
        f"/api/v1/menu/items/{rem_ctx['item_inactive_id']}/image",
        files={"file": ("dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['owner_inactive_token']}"},
    ).status_code == 403
    assert client.delete(
        f"/api/v1/menu/items/{rem_ctx['item_inactive_id']}/image",
        headers={"Authorization": f"Bearer {rem_ctx['owner_inactive_token']}"},
    ).status_code == 403

    # 3. Suspended tenant manager blocked (403) from logo, cover, and menu image upload & delete
    assert client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['mgr_susp_token']}"},
    ).status_code == 403
    assert client.delete(
        "/api/v1/restaurants/media/cover",
        headers={"Authorization": f"Bearer {rem_ctx['mgr_susp_token']}"},
    ).status_code == 403
    assert client.post(
        f"/api/v1/menu/items/{rem_ctx['item_susp_id']}/image",
        files={"file": ("dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['mgr_susp_token']}"},
    ).status_code == 403
    assert client.delete(
        f"/api/v1/menu/items/{rem_ctx['item_susp_id']}/image",
        headers={"Authorization": f"Bearer {rem_ctx['mgr_susp_token']}"},
    ).status_code == 403

    # 4. PLATFORM_SUPER_ADMIN retains administrative upload/cleanup access for inactive & suspended tenants
    assert client.post(
        f"/api/v1/restaurants/media/logo?restaurant_id={rem_ctx['r_inactive_id']}",
        files={"file": ("sa_logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['super_token']}"},
    ).status_code == 200
    assert client.delete(
        f"/api/v1/restaurants/media/logo?restaurant_id={rem_ctx['r_inactive_id']}",
        headers={"Authorization": f"Bearer {rem_ctx['super_token']}"},
    ).status_code == 200

    assert client.post(
        f"/api/v1/menu/items/{rem_ctx['item_susp_id']}/image",
        files={"file": ("sa_dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {rem_ctx['super_token']}"},
    ).status_code == 200
    assert client.delete(
        f"/api/v1/menu/items/{rem_ctx['item_susp_id']}/image",
        headers={"Authorization": f"Bearer {rem_ctx['super_token']}"},
    ).status_code == 200
