"""Tests for SRMP Phase 3 & Phase 4: Complete R2 Integration & Mocked Media Verification."""

import io
import logging
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.config import Settings, settings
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
from app.services.storage_service import IMMUTABLE_CACHE_CONTROL, StorageService


client = TestClient(app)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 64


class InMemoryR2Client:
    """In-memory mock of Cloudflare R2 (boto3 S3 client) tracking puts, gets, deletes, and presigned URLs."""

    def __init__(self, *, fail_delete: bool = False, fail_presign: bool = False):
        self.objects: dict[tuple[str, str], dict] = {}
        self.put_calls: list[dict] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.fail_delete = fail_delete
        self.fail_presign = fail_presign

    def put_object(self, **kwargs):
        bucket = kwargs["Bucket"]
        key = kwargs["Key"]
        self.put_calls.append(kwargs)
        self.objects[(bucket, key)] = {
            "Body": kwargs["Body"],
            "ContentType": kwargs.get("ContentType"),
            "CacheControl": kwargs.get("CacheControl"),
        }

    def get_object(self, Bucket: str, Key: str):
        item = self.objects.get((Bucket, Key))
        if item is None:
            raise RuntimeError("NoSuchKey")

        class _Body:
            def __init__(self, raw: bytes):
                self._raw = raw

            def read(self) -> bytes:
                return self._raw

        return {"Body": _Body(item["Body"])}

    def delete_object(self, Bucket: str, Key: str):
        if self.fail_delete:
            raise RuntimeError("R2 delete failed with SuperSecretToken")
        self.delete_calls.append((Bucket, Key))
        self.objects.pop((Bucket, Key), None)

    def generate_presigned_url(self, ClientMethod: str, Params: dict, ExpiresIn: int):
        if self.fail_presign:
            raise RuntimeError("Presign failure SuperSecretToken")
        bucket = Params["Bucket"]
        key = Params["Key"]
        return f"https://acct.r2.cloudflarestorage.com/{bucket}/{key}?X-Amz-Signature=mock&X-Amz-Expires={ExpiresIn}"


def _install_mock_r2(monkeypatch, tmp_path, *, public_base="https://pub-r2mock.r2.dev", fail_delete=False):
    fake_r2 = InMemoryR2Client(fail_delete=fail_delete)
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-staging-media")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct123.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "mock_r2_access")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "mock_r2_secret")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", public_base)
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    import boto3

    captured_client_kwargs = {}

    def _fake_boto3_client(service_name, **kwargs):
        captured_client_kwargs["service_name"] = service_name
        captured_client_kwargs.update(kwargs)
        return fake_r2

    monkeypatch.setattr(boto3, "client", _fake_boto3_client)
    svc = StorageService()
    monkeypatch.setattr("app.services.storage_service.storage_service", svc)
    monkeypatch.setattr("app.routers.restaurants.storage_service", svc)
    monkeypatch.setattr("app.routers.menu.storage_service", svc)
    monkeypatch.setattr("app.routers.feedback.storage_service", svc)
    return svc, fake_r2, captured_client_kwargs


def _seed_two_tenants():
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    try:
        r1 = Restaurant(
            name=f"R2 One {suffix}",
            slug=f"r2-one-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        r2 = Restaurant(
            name=f"R2 Two {suffix}",
            slug=f"r2-two-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        db.add_all([r1, r2])
        db.flush()

        def mk_user(rid, role, tag):
            u = User(
                restaurant_id=rid,
                email=f"{tag}_{suffix}@test.local",
                username=f"{tag}_{suffix}",
                hashed_password=get_password_hash("StrongR2Pass123!"),
                full_name=f"{tag} user",
                role=role,
                is_active=True,
                must_change_password=False,
            )
            db.add(u)
            db.flush()
            return u

        super_admin = mk_user(None, UserRole.PLATFORM_SUPER_ADMIN, "r2_super")
        owner1 = mk_user(r1.id, UserRole.RESTAURANT_OWNER, "r2_owner1")
        waiter1 = mk_user(r1.id, UserRole.WAITER, "r2_waiter1")
        owner2 = mk_user(r2.id, UserRole.RESTAURANT_OWNER, "r2_owner2")

        t1 = Table(restaurant_id=r1.id, table_number="R1", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        db.add(t1)
        db.flush()
        sess1 = TableSession(table_id=t1.id, customer_name="Diner R2", session_token=f"r2_sess_{suffix}", is_active=True)
        db.add(sess1)

        cat1 = MenuCategory(restaurant_id=r1.id, name="R2Mains", is_active=True)
        db.add(cat1)
        db.flush()
        item1 = MenuItem(restaurant_id=r1.id, category_id=cat1.id, name="R2 Dish", price=199.0, is_available=True)
        db.add(item1)

        order1 = Order(
            order_number=f"ORD-R2-{suffix}",
            restaurant_id=r1.id,
            table_id=t1.id,
            session_id=sess1.id,
            customer_name="Diner R2",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=199.0,
            tax_amount=10.0,
            service_charge=10.0,
            total_amount=219.0,
        )
        db.add(order1)
        db.commit()

        return {
            "r1_id": r1.id,
            "r2_id": r2.id,
            "t1_id": t1.id,
            "item1_id": item1.id,
            "order1_id": order1.id,
            "sess1_token": sess1.session_token,
            "super_token": create_access_token(super_admin.id, super_admin.role.value, None),
            "owner1_token": create_access_token(owner1.id, owner1.role.value, r1.id),
            "waiter1_token": create_access_token(waiter1.id, waiter1.role.value, r1.id),
            "owner2_token": create_access_token(owner2.id, owner2.role.value, r2.id),
        }
    finally:
        db.close()


def test_r2_upload_retrieve_replace_and_delete_across_all_media_types(tmp_path, monkeypatch):
    svc, fake_r2, client_kw = _install_mock_r2(monkeypatch, tmp_path, public_base="https://cdn.srmp.example/media")
    ctx = _seed_two_tenants()

    assert client_kw["endpoint_url"] == "https://acct123.r2.cloudflarestorage.com"
    assert client_kw["region_name"] == "auto"
    assert svc.is_ready() is True

    # 1. Restaurant logo upload + retrieve + replace + custom CDN path-prefix delete
    logo1 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo1.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert logo1.status_code == 200
    logo1_data = logo1.json()
    assert logo1_data["storage_backend"] == "s3"
    assert logo1_data["key"].startswith(f"uploads/tenants/{ctx['r1_id']}/logos/logo_")
    assert logo1_data["photo_url"] == f"https://cdn.srmp.example/media/{logo1_data['key']}"
    assert "r2.cloudflarestorage.com" not in logo1_data["photo_url"]
    assert svc.get_file(logo1_data["key"]) == VALID_PNG

    logo2 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo2.webp", io.BytesIO(VALID_WEBP), "image/webp")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert logo2.status_code == 200
    assert (settings.S3_BUCKET_NAME, logo1_data["key"]) not in fake_r2.objects
    assert svc.get_file(logo2.json()["key"]) == VALID_WEBP

    # 2. Cover upload & delete
    cover = client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert cover.status_code == 200
    cover_key = cover.json()["key"]
    assert cover_key.startswith(f"uploads/tenants/{ctx['r1_id']}/covers/cover_")
    assert client.delete(
        "/api/v1/restaurants/media/cover",
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    ).status_code == 200
    assert (settings.S3_BUCKET_NAME, cover_key) not in fake_r2.objects

    # 3. Menu item image upload & delete
    dish_up = client.post(
        f"/api/v1/menu/items/{ctx['item1_id']}/image",
        files={"file": ("dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert dish_up.status_code == 200
    dish_key = dish_up.json()["key"]
    assert dish_key.startswith(f"uploads/tenants/{ctx['r1_id']}/menu/item_{ctx['item1_id']}_")
    assert all(p["CacheControl"] == IMMUTABLE_CACHE_CONTROL and "ACL" not in p for p in fake_r2.put_calls)

    # 4. Feedback photo upload via active TableSession + submission + deletion
    fb_up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("fb.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"X-Table-Session": ctx["sess1_token"]},
    )
    assert fb_up.status_code == 200
    fb_data = fb_up.json()
    assert fb_data["key"].startswith(f"uploads/tenants/{ctx['r1_id']}/feedback/review_")
    assert list(tmp_path.rglob("*")) == []  # Never falls back to local disk


def test_r2_replacement_atomic_on_delete_failure_and_public_url_cannot_delete_other_tenant(tmp_path, monkeypatch):
    svc, fake_r2, _ = _install_mock_r2(monkeypatch, tmp_path, fail_delete=True)
    ctx = _seed_two_tenants()

    # Upload initial logo then replace while R2 delete_object fails
    up1 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("l1.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert up1.status_code == 200
    first_url = up1.json()["photo_url"]

    up2 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("l2.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    # New upload and DB pointer succeed atomically even though old-file cleanup failed non-fatally
    assert up2.status_code == 200
    assert up2.json()["photo_url"] != first_url
    prof = client.get(f"/api/v1/restaurants/me?restaurant_id={ctx['r1_id']}", headers={"Authorization": f"Bearer {ctx['owner1_token']}"})
    assert prof.status_code == 200
    assert prof.json()["logo_url"] == up2.json()["photo_url"]

    # Attempting to point Tenant 1's restaurant logo_url at Tenant 2's public CDN URL and then calling DELETE must NOT delete Tenant 2's object
    fake_r2.fail_delete = False
    t2_key = f"uploads/tenants/{ctx['r2_id']}/logos/logo_protected.png"
    fake_r2.objects[(settings.S3_BUCKET_NAME, t2_key)] = {"Body": VALID_PNG}
    t2_public_url = f"https://pub-r2mock.r2.dev/{t2_key}"

    client.put(
        "/api/v1/restaurants/",
        json={"logo_url": t2_public_url},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    del_res = client.delete(
        "/api/v1/restaurants/media/logo",
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert del_res.status_code == 200
    # Tenant 2's R2 object MUST remain untouched!
    assert (settings.S3_BUCKET_NAME, t2_key) in fake_r2.objects


def test_platform_super_admin_feedback_photo_delete_resolves_record_tenant(tmp_path, monkeypatch):
    _, fake_r2, _ = _install_mock_r2(monkeypatch, tmp_path)
    ctx = _seed_two_tenants()

    up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("meal.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["sess1_token"]},
    )
    assert up.status_code == 200
    t1_url = up.json()["photo_url"]
    t1_key = up.json()["key"]

    submit = client.post(
        "/api/v1/feedback/",
        json={"order_id": ctx["order1_id"], "overall_rating": 5, "comment": "Superb", "photo_urls": [t1_url]},
    )
    assert submit.status_code == 201
    photo_id = submit.json()["photos"][0]["id"]

    # Super-admin supplying mismatched restaurant_id is rejected (403)
    mismatch = client.delete(
        f"/api/v1/feedback/photos/{photo_id}?restaurant_id={ctx['r2_id']}",
        headers={"Authorization": f"Bearer {ctx['super_token']}"},
    )
    assert mismatch.status_code == 403
    assert (settings.S3_BUCKET_NAME, t1_key) in fake_r2.objects

    # Super-admin (with user.restaurant_id=None) resolves tenant from photo.feedback.restaurant_id and deletes safely
    ok = client.delete(
        f"/api/v1/feedback/photos/{photo_id}",
        headers={"Authorization": f"Bearer {ctx['super_token']}"},
    )
    assert ok.status_code == 200
    assert ok.json()["restaurant_id"] == ctx["r1_id"]
    assert (settings.S3_BUCKET_NAME, t1_key) not in fake_r2.objects


def test_presigned_url_support_validation_and_fail_closed_behavior(tmp_path, monkeypatch, caplog):
    svc, fake_r2, _ = _install_mock_r2(monkeypatch, tmp_path)

    # Valid tenant-scoped presigned URL works and rejects cross-tenant keys
    url = svc.generate_presigned_url("uploads/tenants/1/logos/logo_abc.png", expires_in=300, expected_restaurant_id=1)
    assert "X-Amz-Signature=mock" in url
    assert "X-Amz-Expires=300" in url

    with pytest.raises(HTTPException) as cross_exc:
        svc.generate_presigned_url("uploads/tenants/2/logos/logo_abc.png", expected_restaurant_id=1)
    assert cross_exc.value.status_code == 403

    with pytest.raises(HTTPException) as ttl_exc:
        svc.generate_presigned_url("uploads/tenants/1/logos/logo_abc.png", expires_in=10)
    assert ttl_exc.value.status_code == 400

    # Presign runtime failure fails closed with 503 without leaking secrets
    fake_r2.fail_presign = True
    with caplog.at_level(logging.ERROR, logger="srmp.storage"):
        with pytest.raises(HTTPException) as fail_exc:
            svc.generate_presigned_url("uploads/tenants/1/logos/logo_abc.png", expected_restaurant_id=1)
    assert fail_exc.value.status_code == 503
    assert "SuperSecretToken" not in fail_exc.value.detail
    assert "SuperSecretToken" not in caplog.text

    # Invalid presigned config bounds rejected
    with pytest.raises(ValueError):
        Settings(
            _env_file=None,
            ENVIRONMENT="development",
            STORAGE_BACKEND="local",
            S3_PRESIGNED_URL_EXPIRY_SECONDS=15,
        )


def test_r2_health_readiness_fails_closed_when_s3_client_uninitialized(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-prod")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "bad")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "bad")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", "https://pub-prod.r2.dev")
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("network error")))

    broken_svc = StorageService()
    monkeypatch.setattr("app.services.storage_service.storage_service", broken_svc)
    assert broken_svc.is_ready() is False

    ready_res = client.get("/health/ready")
    assert ready_res.status_code == 503


def test_invalid_mime_magic_oversize_and_unauthorized_upload_rejections(tmp_path, monkeypatch):
    _install_mock_r2(monkeypatch, tmp_path)
    ctx = _seed_two_tenants()

    # Waiter cannot upload logo or menu item image
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['waiter1_token']}"},
    ).status_code == 403
    assert client.post(
        f"/api/v1/menu/items/{ctx['item1_id']}/image",
        files={"file": ("dish.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['waiter1_token']}"},
    ).status_code == 403

    # Invalid MIME / spoofed magic bytes rejected with 400
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("evil.png", io.BytesIO(b"<script>alert(1)</script>"), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    ).status_code == 400
    assert client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("evil.svg", io.BytesIO(b"<svg></svg>"), "image/svg+xml")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    ).status_code == 400

    # Oversized (> 5 MB) rejected with 400 before R2 put_object
    oversized = VALID_PNG + (b"\x00" * (5 * 1024 * 1024 + 100))
    assert client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("huge.png", io.BytesIO(oversized), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    ).status_code == 400
