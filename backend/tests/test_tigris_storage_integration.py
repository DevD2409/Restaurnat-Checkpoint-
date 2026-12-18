"""Tests for Tigris Storage Integration (Private Bucket, SigV4 Presigned Delivery, R2 & Local Compatibility)."""

import io
import logging
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import REDACT_QUERY_PARAMS_REGEX, app
from app.models.menu import MenuCategory, MenuItem
from app.models.order import Order, OrderStatus, PaymentStatus
from app.models.restaurant import Restaurant
from app.models.table import Table, TableSession, TableStatus
from app.models.user import User, UserRole
from app.services import storage_service as storage_module
from app.services.storage_service import (
    IMMUTABLE_CACHE_CONTROL,
    PRIVATE_NO_STORE_CACHE_CONTROL,
    StorageService,
)


client = TestClient(app)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 64


class InMemoryTigrisClient:
    """In-memory S3-compatible mock modeling private Tigris bucket behavior (Object ACL disabled)."""

    def __init__(self, *, fail_delete: bool = False, fail_presign: bool = False):
        self.objects: dict[tuple[str, str], dict] = {}
        self.put_calls: list[dict] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.presign_calls: list[dict] = []
        self.fail_delete = fail_delete
        self.fail_presign = fail_presign

    def put_object(self, **kwargs):
        assert "ACL" not in kwargs, "Object ACL must remain omitted for private Tigris bucket"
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
            raise RuntimeError("Tigris network delete failed with TigrisSecretValue!")
        self.delete_calls.append((Bucket, Key))
        self.objects.pop((Bucket, Key), None)

    def generate_presigned_url(self, ClientMethod: str, Params: dict, ExpiresIn: int):
        if self.fail_presign:
            raise RuntimeError("Presign failure with TigrisSecretValue!")
        self.presign_calls.append({"ClientMethod": ClientMethod, "Params": Params, "ExpiresIn": ExpiresIn})
        bucket = Params["Bucket"]
        key = Params["Key"]
        return (
            f"https://{bucket}.t3.storage.dev/{key}"
            f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=mock&X-Amz-Expires={ExpiresIn}&X-Amz-Signature=deadbeef"
        )


def _tigris_prod_kwargs(**overrides):
    data = {
        "_env_file": None,
        "ENVIRONMENT": "production",
        "SEED_DEMO_DATA": False,
        "SECRET_KEY": "a" * 48,
        "QR_SECRET": "b" * 48,
        "DATABASE_URL": "postgresql://user:pass@localhost:5432/srmp_test",
        "STORAGE_BACKEND": "tigris",
        "TIGRIS_BUCKET_NAME": "srmp-media-prod",
        "TIGRIS_ENDPOINT_URL": "https://t3.storage.dev",
        "TIGRIS_REGION": "auto",
        "TIGRIS_ACCESS_KEY_ID": "tid_test_access_key",
        "TIGRIS_SECRET_ACCESS_KEY": "tsec_test_secret_key",
    }
    data.update(overrides)
    return data


def _install_mock_tigris(monkeypatch, tmp_path, *, fail_delete: bool = False, fail_presign: bool = False):
    fake_tigris = InMemoryTigrisClient(fail_delete=fail_delete, fail_presign=fail_presign)
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "tigris")
    monkeypatch.setattr(settings, "TIGRIS_BUCKET_NAME", "srmp-media-prod")
    monkeypatch.setattr(settings, "TIGRIS_ENDPOINT_URL", "https://t3.storage.dev")
    monkeypatch.setattr(settings, "TIGRIS_REGION", "auto")
    monkeypatch.setattr(settings, "TIGRIS_ACCESS_KEY_ID", "tid_unit_access")
    monkeypatch.setattr(settings, "TIGRIS_SECRET_ACCESS_KEY", "tsec_unit_secret")
    monkeypatch.setattr(settings, "TIGRIS_PUBLIC_BASE_URL", None)

    import boto3

    captured_kw = {}

    def _fake_client(service_name, **kwargs):
        captured_kw["service_name"] = service_name
        captured_kw.update(kwargs)
        return fake_tigris

    monkeypatch.setattr(boto3, "client", _fake_client)
    svc = StorageService()
    monkeypatch.setattr("app.services.storage_service.storage_service", svc)
    monkeypatch.setattr("app.routers.restaurants.storage_service", svc)
    monkeypatch.setattr("app.routers.menu.storage_service", svc)
    monkeypatch.setattr("app.routers.feedback.storage_service", svc)
    monkeypatch.setattr("app.routers.media.storage_service", svc)
    return svc, fake_tigris, captured_kw


def _seed_tigris_tenants():
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    try:
        r1 = Restaurant(
            name=f"Tigris Bistro {suffix}",
            slug=f"tigris-bistro-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        r2 = Restaurant(
            name=f"Tigris Two {suffix}",
            slug=f"tigris-two-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        db.add_all([r1, r2])
        db.flush()

        def mk_user(rid, role, tag):
            u = User(
                restaurant_id=rid,
                email=f"{tag}_{suffix}@example.com",
                username=f"{tag}_{suffix}",
                hashed_password=get_password_hash("TigrisStrong123!"),
                full_name=f"{tag} user",
                role=role,
                is_active=True,
                must_change_password=False,
            )
            db.add(u)
            db.flush()
            return u

        super_admin = mk_user(None, UserRole.PLATFORM_SUPER_ADMIN, "tg_super")
        owner1 = mk_user(r1.id, UserRole.RESTAURANT_OWNER, "tg_own1")
        owner2 = mk_user(r2.id, UserRole.RESTAURANT_OWNER, "tg_own2")

        t1 = Table(restaurant_id=r1.id, table_number="T1", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        t2 = Table(restaurant_id=r2.id, table_number="T2", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        db.add_all([t1, t2])
        db.flush()

        s1 = TableSession(table_id=t1.id, customer_name="Guest 1", session_token=f"tg_s1_{suffix}", is_active=True)
        s2 = TableSession(table_id=t2.id, customer_name="Guest 2", session_token=f"tg_s2_{suffix}", is_active=True)
        db.add_all([s1, s2])

        c1 = MenuCategory(restaurant_id=r1.id, name="Tigris Mains", is_active=True)
        db.add(c1)
        db.flush()
        i1 = MenuItem(restaurant_id=r1.id, category_id=c1.id, name="Tigris Curry", price=299.0, is_available=True)
        db.add(i1)

        o1 = Order(
            order_number=f"ORD-TG-{suffix}",
            restaurant_id=r1.id,
            table_id=t1.id,
            session_id=s1.id,
            customer_name="Guest 1",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=299.0,
            tax_amount=15.0,
            service_charge=15.0,
            total_amount=329.0,
        )
        db.add(o1)
        db.commit()

        return {
            "r1_id": r1.id,
            "r2_id": r2.id,
            "item1_id": i1.id,
            "order1_id": o1.id,
            "s1_token": s1.session_token,
            "s2_token": s2.session_token,
            "super_token": create_access_token(super_admin.id, super_admin.role.value, None),
            "owner1_token": create_access_token(owner1.id, owner1.role.value, r1.id),
            "owner2_token": create_access_token(owner2.id, owner2.role.value, r2.id),
        }
    finally:
        db.close()


@pytest.mark.parametrize("env_name", ["production", "staging"])
@pytest.mark.parametrize(
    "missing_field",
    [
        "TIGRIS_BUCKET_NAME",
        "TIGRIS_ENDPOINT_URL",
        "TIGRIS_ACCESS_KEY_ID",
        "TIGRIS_SECRET_ACCESS_KEY",
        "TIGRIS_REGION",
    ],
)
def test_tigris_config_requires_all_fields_in_prod_and_staging(env_name, missing_field):
    kwargs = _tigris_prod_kwargs(ENVIRONMENT=env_name)
    kwargs[missing_field] = ""
    with pytest.raises(ValidationError) as exc_info:
        Settings(**kwargs)
    assert missing_field in str(exc_info.value)


def test_tigris_config_rejects_insecure_endpoint_and_invalid_backend():
    with pytest.raises(ValidationError):
        Settings(**_tigris_prod_kwargs(TIGRIS_ENDPOINT_URL="http://t3.storage.dev"))
    with pytest.raises(ValidationError):
        Settings(**_tigris_prod_kwargs(STORAGE_BACKEND="unknown_provider"))
    valid = Settings(**_tigris_prod_kwargs())
    assert valid.STORAGE_BACKEND == "tigris"
    assert valid.TIGRIS_BUCKET_NAME == "srmp-media-prod"


def test_tigris_sigv4_upload_retrieval_cache_headers_and_presigned_delivery(tmp_path, monkeypatch):
    svc, fake_tigris, client_kw = _install_mock_tigris(monkeypatch, tmp_path)
    ctx = _seed_tigris_tenants()

    assert client_kw["service_name"] == "s3"
    assert client_kw["endpoint_url"] == "https://t3.storage.dev"
    assert client_kw["region_name"] == "auto"
    assert getattr(client_kw["config"], "signature_version", None) == "s3v4"
    assert svc.is_ready() is True

    # 1. Restaurant logo & cover upload persist canonical URLs (NOT expiring presigned URLs)
    logo_res = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert logo_res.status_code == 200
    logo_data = logo_res.json()
    assert logo_data["storage_backend"] == "tigris"
    assert logo_data["visibility"] == "public"
    assert logo_data["key"].startswith(f"uploads/tenants/{ctx['r1_id']}/logos/logo_")
    assert logo_data["logo_url"] == f"/api/v1/media/public/tenants/{ctx['r1_id']}/logos/{logo_data['key'].split('/')[-1]}"
    assert "X-Amz-Signature" not in logo_data["logo_url"]
    assert "X-Amz-Signature=deadbeef" in logo_data["signed_url"]
    assert fake_tigris.objects[("srmp-media-prod", logo_data["key"])]["CacheControl"] == IMMUTABLE_CACHE_CONTROL
    assert svc.get_file(logo_data["key"]) == VALID_PNG

    cover_res = client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.webp", io.BytesIO(VALID_WEBP), "image/webp")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert cover_res.status_code == 200
    assert cover_res.json()["cover_image_url"].startswith(f"/api/v1/media/public/tenants/{ctx['r1_id']}/covers/cover_")

    # 2. Menu item image upload & public delivery redirect
    menu_res = client.post(
        f"/api/v1/menu/items/{ctx['item1_id']}/image",
        files={"file": ("dish.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert menu_res.status_code == 200
    menu_data = menu_res.json()
    assert menu_data["image_url"].startswith(f"/api/v1/media/public/tenants/{ctx['r1_id']}/menu/item_{ctx['item1_id']}_")
    assert "X-Amz-Signature" not in menu_data["image_url"]

    # Public browser GET to canonical public path issues 307 to fresh presigned Tigris URL
    pub_deliv = client.get(logo_data["logo_url"], follow_redirects=False)
    assert pub_deliv.status_code == 307
    assert "X-Amz-Signature=deadbeef" in pub_deliv.headers["location"]
    assert "srmp-media-prod.t3.storage.dev" in pub_deliv.headers["location"]

    # Presigned URL expiry validation rejects out-of-range TTL
    assert client.get(f"{logo_data['logo_url']}?expires_in=30", follow_redirects=False).status_code == 400
    assert client.get(f"{logo_data['logo_url']}?expires_in=999999", follow_redirects=False).status_code == 400
    assert list(tmp_path.rglob("*")) == []


def test_tigris_private_feedback_photo_authorization_and_public_stripping(tmp_path, monkeypatch):
    _, fake_tigris, _ = _install_mock_tigris(monkeypatch, tmp_path)
    ctx = _seed_tigris_tenants()

    # Upload private feedback photo via active table session
    up_fb = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("plate.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1_token"]},
    )
    assert up_fb.status_code == 200
    fb_data = up_fb.json()
    assert fb_data["visibility"] == "private"
    assert fb_data["photo_url"].startswith(f"/api/v1/media/private/tenants/{ctx['r1_id']}/feedback/review_")
    assert "X-Amz-Signature" not in fb_data["photo_url"]
    assert "X-Amz-Signature=deadbeef" in fb_data["signed_url"]
    assert fake_tigris.objects[("srmp-media-prod", fb_data["key"])]["CacheControl"] == PRIVATE_NO_STORE_CACHE_CONTROL

    # Submit verified feedback using canonical non-expiring URL
    sub = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["order1_id"],
            "overall_rating": 5,
            "comment": "Private photo test",
            "photo_urls": [fb_data["photo_url"]],
        },
    )
    assert sub.status_code == 201
    photo_id = sub.json()["photos"][0]["id"]

    # Public reviews list MUST strip private feedback photos
    pub_fb = client.get(f"/api/v1/feedback/restaurant/{ctx['r1_id']}")
    assert pub_fb.status_code == 200
    assert pub_fb.json()[0]["photos"] == []

    # Authenticated staff list dynamically includes fresh signed_url without mutating DB photo_url
    staff_fb = client.get("/api/v1/feedback/", headers={"Authorization": f"Bearer {ctx['owner1_token']}"})
    assert staff_fb.status_code == 200
    staff_photo = staff_fb.json()[0]["photos"][0]
    assert staff_photo["photo_url"] == fb_data["photo_url"]
    assert "X-Amz-Signature=deadbeef" in staff_photo["signed_url"]

    # Private media route rejects anonymous (401) and cross-tenant (403) callers, and forbids public route abuse
    assert client.get(fb_data["photo_url"], follow_redirects=False).status_code == 401
    assert client.get(
        fb_data["photo_url"],
        headers={"Authorization": f"Bearer {ctx['owner2_token']}"},
        follow_redirects=False,
    ).status_code == 403
    assert client.get(
        fb_data["photo_url"],
        headers={"X-Table-Session": ctx["s2_token"]},
        follow_redirects=False,
    ).status_code == 403
    # Public route explicitly rejects feedback category
    spoof_pub = fb_data["photo_url"].replace("/media/private/", "/media/public/")
    assert client.get(spoof_pub, follow_redirects=False).status_code == 403

    # Authorized tenant owner and active table session get 307 + no-store headers
    auth_deliv = client.get(
        fb_data["photo_url"],
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
        follow_redirects=False,
    )
    assert auth_deliv.status_code == 307
    assert "no-store" in auth_deliv.headers["cache-control"]

    # On-demand presign endpoints enforce ownership and no-store cache headers
    assert client.get(f"/api/v1/feedback/photos/{photo_id}/url").status_code == 401
    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"Authorization": f"Bearer {ctx['owner2_token']}"},
    ).status_code == 403
    ok_url = client.get(
        f"/api/v1/feedback/photos/{photo_id}/url?expires_in=300",
        headers={"X-Table-Session": ctx["s1_token"]},
    )
    assert ok_url.status_code == 200
    assert "X-Amz-Expires=300" in ok_url.json()["signed_url"]
    assert "no-store" in ok_url.headers["cache-control"]


def test_tigris_blocks_persisting_presigned_urls_and_handles_delete_failures(tmp_path, monkeypatch, caplog):
    svc, fake_tigris, _ = _install_mock_tigris(monkeypatch, tmp_path, fail_delete=True)
    ctx = _seed_tigris_tenants()

    signed_example = (
        f"https://srmp-media-prod.t3.storage.dev/uploads/tenants/{ctx['r1_id']}/logos/logo_abc.png"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=mock&X-Amz-Signature=deadbeef"
    )
    assert client.put(
        "/api/v1/restaurants/",
        json={"logo_url": signed_example},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    ).status_code == 400
    assert client.put(
        f"/api/v1/menu/items/{ctx['item1_id']}",
        json={"image_url": signed_example},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    ).status_code == 400
    assert client.post(
        "/api/v1/feedback/",
        json={"order_id": ctx["order1_id"], "overall_rating": 5, "photo_urls": [signed_example]},
    ).status_code == 400

    # Replace logo when delete_object fails: DB keeps new canonical URL cleanly
    u1 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("l1.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert u1.status_code == 200
    with caplog.at_level(logging.ERROR, logger="srmp.storage"):
        u2 = client.post(
            "/api/v1/restaurants/media/logo",
            files={"file": ("l2.png", io.BytesIO(VALID_PNG), "image/png")},
            headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
        )
    assert u2.status_code == 200
    assert u2.json()["logo_url"] != u1.json()["logo_url"]
    assert "TigrisSecretValue!" not in caplog.text

    # Delete succeeds in DB even if remote object delete failed transiently
    fake_tigris.fail_delete = False
    del_menu = client.delete(
        f"/api/v1/menu/items/{ctx['item1_id']}/image",
        headers={"Authorization": f"Bearer {ctx['owner1_token']}"},
    )
    assert del_menu.status_code == 200


def test_tigris_fail_closed_when_init_fails_and_log_redaction(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "tigris")
    monkeypatch.setattr(settings, "TIGRIS_BUCKET_NAME", "srmp-media-prod")
    monkeypatch.setattr(settings, "TIGRIS_ENDPOINT_URL", "https://t3.storage.dev")
    monkeypatch.setattr(settings, "TIGRIS_REGION", "auto")
    monkeypatch.setattr(settings, "TIGRIS_ACCESS_KEY_ID", "tid_secret_check")
    monkeypatch.setattr(settings, "TIGRIS_SECRET_ACCESS_KEY", "tsec_SecretMarker999")

    import boto3

    monkeypatch.setattr(
        boto3,
        "client",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom tid_secret_check tsec_SecretMarker999")),
    )
    with caplog.at_level(logging.ERROR, logger="srmp.storage"):
        broken = StorageService()

    monkeypatch.setattr("app.services.storage_service.storage_service", broken)
    assert broken.is_ready() is False
    assert "tsec_SecretMarker999" not in caplog.text
    assert client.get("/health/ready").status_code == 503

    # Verify log regex redacts presigned URL parameters
    redacted = REDACT_QUERY_PARAMS_REGEX.sub(
        r"\1[REDACTED]",
        "GET https://srmp-media-prod.t3.storage.dev/a.png?X-Amz-Credential=abc&X-Amz-Signature=secret123&X-Amz-Security-Token=tok",
    )
    assert "secret123" not in redacted
    assert "abc" not in redacted
    assert "tok" not in redacted
