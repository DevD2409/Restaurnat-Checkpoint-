"""Focused tests for SRMP Phase 2: Tenant-Isolated Media Uploads."""

import io
import re
import time
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.feedback import Feedback, FeedbackPhoto
from app.models.menu import MenuCategory, MenuItem
from app.models.order import Order, OrderStatus, PaymentStatus
from app.models.restaurant import Restaurant
from app.models.table import Table, TableSession, TableStatus
from app.models.user import User, UserRole
from app.services import storage_service as storage_module
from app.services.storage_service import StorageService


client = TestClient(app)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 64
UUID_REGEX = re.compile(r"[0-9a-f]{32}")


def _create_isolated_tenants_and_users():
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    try:
        r1 = Restaurant(
            name=f"Media Tenant One {suffix}",
            slug=f"media-t1-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        r2 = Restaurant(
            name=f"Media Tenant Two {suffix}",
            slug=f"media-t2-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        db.add_all([r1, r2])
        db.flush()

        def make_user(restaurant_id, role, prefix):
            u = User(
                restaurant_id=restaurant_id,
                email=f"{prefix}_{suffix}@test.local",
                username=f"{prefix}_{suffix}",
                hashed_password=get_password_hash("StrongTestPass123!"),
                full_name=f"{prefix} user",
                role=role,
                is_active=True,
                must_change_password=False,
            )
            db.add(u)
            db.flush()
            return u

        owner1 = make_user(r1.id, UserRole.RESTAURANT_OWNER, "m_owner1")
        manager1 = make_user(r1.id, UserRole.RESTAURANT_MANAGER, "m_mgr1")
        waiter1 = make_user(r1.id, UserRole.WAITER, "m_waiter1")
        owner2 = make_user(r2.id, UserRole.RESTAURANT_OWNER, "m_owner2")
        customer = make_user(None, UserRole.CUSTOMER, "m_cust")

        t1 = Table(restaurant_id=r1.id, table_number="M1", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        t2 = Table(restaurant_id=r2.id, table_number="M2", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        db.add_all([t1, t2])
        db.flush()

        active_sess1 = TableSession(
            table_id=t1.id,
            customer_name="Guest One",
            session_token=f"sess_active_{suffix}",
            is_active=True,
        )
        ended_sess1 = TableSession(
            table_id=t1.id,
            customer_name="Guest Ended",
            session_token=f"sess_ended_{suffix}",
            is_active=False,
            ended_at=datetime.now(timezone.utc),
        )
        db.add_all([active_sess1, ended_sess1])

        cat1 = MenuCategory(restaurant_id=r1.id, name="T1 Starters", is_active=True)
        cat2 = MenuCategory(restaurant_id=r2.id, name="T2 Starters", is_active=True)
        db.add_all([cat1, cat2])
        db.flush()

        item1 = MenuItem(restaurant_id=r1.id, category_id=cat1.id, name="T1 Paneer", price=250.0, is_available=True)
        item2 = MenuItem(restaurant_id=r2.id, category_id=cat2.id, name="T2 Curry", price=350.0, is_available=True)
        db.add_all([item1, item2])
        db.commit()

        return {
            "r1_id": r1.id,
            "r2_id": r2.id,
            "t1_id": t1.id,
            "t2_id": t2.id,
            "item1_id": item1.id,
            "item2_id": item2.id,
            "active_sess_token": active_sess1.session_token,
            "ended_sess_token": ended_sess1.session_token,
            "owner1_token": create_access_token(owner1.id, owner1.role.value, r1.id),
            "manager1_token": create_access_token(manager1.id, manager1.role.value, r1.id),
            "waiter1_token": create_access_token(waiter1.id, waiter1.role.value, r1.id),
            "owner2_token": create_access_token(owner2.id, owner2.role.value, r2.id),
            "customer_token": create_access_token(customer.id, customer.role.value, None),
        }
    finally:
        db.close()


@pytest.fixture
def media_ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(storage_module.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(storage_module.settings, "STORAGE_BACKEND", "local")
    return _create_isolated_tenants_and_users()


def test_feedback_upload_requires_active_session_or_auth_and_uses_tenant_uuid_key(media_ctx):
    # Anonymous upload must be rejected (401)
    anon_res = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("anon.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
    )
    assert anon_res.status_code == 401

    # Invalid/ended table session must be rejected (401)
    bad_sess_res = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("ended.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"X-Table-Session": media_ctx["ended_sess_token"]},
    )
    assert bad_sess_res.status_code == 401

    # Customer JWT without active table session must be rejected (403)
    cust_no_sess = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("cust.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {media_ctx['customer_token']}"},
    )
    assert cust_no_sess.status_code == 403

    # Active table session claiming mismatched client restaurant_id must be rejected (403)
    cross_res = client.post(
        f"/api/v1/feedback/upload-photo?restaurant_id={media_ctx['r2_id']}",
        files={"file": ("cross.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"X-Table-Session": media_ctx["active_sess_token"]},
    )
    assert cross_res.status_code == 403

    # Valid active table session derives restaurant_id from session and creates tenant-scoped UUID key
    ok_res = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("../../etc/passwd.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"X-Table-Session": media_ctx["active_sess_token"]},
    )
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["restaurant_id"] == media_ctx["r1_id"]
    expected_prefix = f"uploads/tenants/{media_ctx['r1_id']}/feedback/review_"
    assert body["key"].startswith(expected_prefix)
    assert UUID_REGEX.search(body["key"])
    assert ".." not in body["key"]

    # Staff token trying to supply a mismatched restaurant_id must be rejected (403)
    staff_cross = client.post(
        f"/api/v1/feedback/upload-photo?restaurant_id={media_ctx['r2_id']}",
        files={"file": ("staff.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    )
    assert staff_cross.status_code == 403


def test_restaurant_logo_and_cover_upload_authorization_and_replacement_cleanup(media_ctx, tmp_path):
    # Unauthenticated rejected
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
    ).status_code == 401

    # Waiter / customer cannot upload restaurant branding
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['waiter1_token']}"},
    ).status_code == 403

    # Manager cannot upload into another tenant
    assert client.post(
        f"/api/v1/restaurants/media/logo?restaurant_id={media_ctx['r2_id']}",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['manager1_token']}"},
    ).status_code == 403

    # Owner uploads initial logo under uploads/tenants/{r1_id}/logos/
    res1 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo1.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    )
    assert res1.status_code == 200
    data1 = res1.json()
    assert data1["key"].startswith(f"uploads/tenants/{media_ctx['r1_id']}/logos/logo_")
    assert UUID_REGEX.search(data1["key"])
    first_file = tmp_path / data1["key"]
    assert first_file.exists()

    # Replacing logo deletes the old tenant-owned asset
    res2 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo2.webp", io.BytesIO(VALID_WEBP), "image/webp")},
        headers={"Authorization": f"Bearer {media_ctx['manager1_token']}"},
    )
    assert res2.status_code == 200
    data2 = res2.json()
    assert not first_file.exists()
    assert (tmp_path / data2["key"]).exists()

    # Cover upload succeeds under uploads/tenants/{r1_id}/covers/
    cover_res = client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    )
    assert cover_res.status_code == 200
    cover_data = cover_res.json()
    assert cover_data["key"].startswith(f"uploads/tenants/{media_ctx['r1_id']}/covers/cover_")

    # Delete endpoints remove DB URL and local/cloud file; cross-tenant delete is blocked
    assert client.delete(
        f"/api/v1/restaurants/media/cover?restaurant_id={media_ctx['r1_id']}",
        headers={"Authorization": f"Bearer {media_ctx['owner2_token']}"},
    ).status_code == 403
    assert client.delete(
        "/api/v1/restaurants/media/cover",
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    ).status_code == 200
    assert not (tmp_path / cover_data["key"]).exists()


def test_menu_item_image_upload_tenant_isolation_and_delete(media_ctx, tmp_path):
    # Waiter / unauthorized staff rejected
    assert client.post(
        f"/api/v1/menu/items/{media_ctx['item1_id']}/image",
        files={"file": ("dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['waiter1_token']}"},
    ).status_code == 403

    # Tenant 2 owner cannot upload to Tenant 1's menu item
    assert client.post(
        f"/api/v1/menu/items/{media_ctx['item1_id']}/image",
        files={"file": ("dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['owner2_token']}"},
    ).status_code == 403

    # Invalid file extension / magic bytes rejected
    assert client.post(
        f"/api/v1/menu/items/{media_ctx['item1_id']}/image",
        files={"file": ("bad.png", io.BytesIO(b"NOTPNG"), "image/png")},
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    ).status_code == 400

    # Valid owner upload saves under uploads/tenants/{r1_id}/menu/
    up = client.post(
        f"/api/v1/menu/items/{media_ctx['item1_id']}/image",
        files={"file": ("paneer.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    )
    assert up.status_code == 200
    up_data = up.json()
    assert up_data["key"].startswith(f"uploads/tenants/{media_ctx['r1_id']}/menu/item_{media_ctx['item1_id']}_")
    assert UUID_REGEX.search(up_data["key"])
    assert (tmp_path / up_data["key"]).exists()

    # Tenant 2 cannot delete Tenant 1's menu item image
    assert client.delete(
        f"/api/v1/menu/items/{media_ctx['item1_id']}/image",
        headers={"Authorization": f"Bearer {media_ctx['owner2_token']}"},
    ).status_code == 403

    # Public menu item still readable by customers
    pub_item = client.get(f"/api/v1/menu/items/{media_ctx['item1_id']}")
    assert pub_item.status_code == 200
    assert pub_item.json()["image_url"] == up_data["image_url"]

    # Deleting menu item image deletes file and clears image_url
    del_res = client.delete(
        f"/api/v1/menu/items/{media_ctx['item1_id']}/image",
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    )
    assert del_res.status_code == 200
    assert not (tmp_path / up_data["key"]).exists()


def test_feedback_submission_rejects_cross_tenant_media_url_and_verifies_photo_delete_ownership(media_ctx, tmp_path):
    db = SessionLocal()
    try:
        o1 = Order(
            order_number=f"ORD-PH2-{int(time.time() * 1000)}",
            restaurant_id=media_ctx["r1_id"],
            table_id=media_ctx["t1_id"],
            customer_name="Diner",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=250.0,
            tax_amount=12.5,
            service_charge=12.5,
            total_amount=275.0,
        )
        db.add(o1)
        db.commit()
        db.refresh(o1)
        order1_id = o1.id
    finally:
        db.close()

    # Upload a photo validly into Tenant 1
    up1 = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("meal.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": media_ctx["active_sess_token"]},
    )
    assert up1.status_code == 200
    t1_photo_url = up1.json()["photo_url"]
    t1_photo_key = up1.json()["key"]

    # Attacker cannot attach a Tenant 2 photo URL onto a Tenant 1 review
    cross_submit = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": order1_id,
            "overall_rating": 5,
            "comment": "Cross tenant url check",
            "photo_urls": [f"/static/uploads/tenants/{media_ctx['r2_id']}/feedback/review_abc.jpg"],
        },
    )
    assert cross_submit.status_code == 403

    # Valid feedback submission with Tenant 1 photo succeeds
    ok_submit = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": order1_id,
            "overall_rating": 5,
            "comment": "Great food!",
            "photo_urls": [t1_photo_url],
        },
    )
    assert ok_submit.status_code == 201
    photo_id = ok_submit.json()["photos"][0]["id"]

    # Tenant 2 owner cannot delete Tenant 1's feedback photo
    assert client.delete(
        f"/api/v1/feedback/photos/{photo_id}",
        headers={"Authorization": f"Bearer {media_ctx['owner2_token']}"},
    ).status_code == 403
    assert (tmp_path / t1_photo_key).exists()

    # Tenant 1 owner can delete Tenant 1's feedback photo and its file
    assert client.delete(
        f"/api/v1/feedback/photos/{photo_id}",
        headers={"Authorization": f"Bearer {media_ctx['owner1_token']}"},
    ).status_code == 200
    assert not (tmp_path / t1_photo_key).exists()


def test_storage_service_blocks_path_traversal_and_cross_tenant_url_deletion(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    with pytest.raises(HTTPException):
        StorageService._sanitize_folder("../secrets")
    with pytest.raises(HTTPException):
        StorageService._sanitize_folder("tenants/1/../../etc")
    with pytest.raises(HTTPException):
        StorageService.build_tenant_folder(1, "unknown_category")

    svc = StorageService()
    assert svc.extract_tenant_key_from_url("/static/uploads/tenants/2/logos/logo_123.png", expected_restaurant_id=1) is None
    assert svc.extract_tenant_key_from_url("/static/uploads/tenants/1/logos/logo_123.png", expected_restaurant_id=1) == "uploads/tenants/1/logos/logo_123.png"
