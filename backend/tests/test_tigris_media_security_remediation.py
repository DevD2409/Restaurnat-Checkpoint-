"""Regression tests for all 7 findings in the Tigris Media Security Remediation (H-01, M-01, M-02, L-01, L-02, L-03)."""

import io
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.feedback import Feedback, FeedbackDishRating, FeedbackPhoto, FeedbackPhotoUpload
from app.models.menu import MenuCategory, MenuItem
from app.models.order import Order, OrderStatus, PaymentStatus
from app.models.restaurant import Restaurant
from app.models.table import Table, TableSession, TableStatus
from app.models.user import User, UserRole
from app.services import storage_service as storage_module
from app.services.storage_service import IMMUTABLE_CACHE_CONTROL, PRIVATE_NO_STORE_CACHE_CONTROL, StorageService

client = TestClient(app)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64


class InMemoryTigrisRemediationClient:
    def __init__(self, *, fail_delete: bool = False):
        self.objects: dict[tuple[str, str], dict] = {}
        self.fail_delete = fail_delete

    def put_object(self, **kwargs):
        assert "ACL" not in kwargs
        self.objects[(kwargs["Bucket"], kwargs["Key"])] = {
            "Body": kwargs["Body"],
            "ContentType": kwargs.get("ContentType"),
            "CacheControl": kwargs.get("CacheControl"),
        }

    def head_object(self, Bucket: str, Key: str):
        if (Bucket, Key) not in self.objects:
            raise RuntimeError("NoSuchKey")
        return {"ContentLength": len(self.objects[(Bucket, Key)]["Body"])}

    def get_object(self, Bucket: str, Key: str):
        if (Bucket, Key) not in self.objects:
            raise RuntimeError("NoSuchKey")

        class _Body:
            def __init__(self, raw: bytes):
                self._raw = raw

            def read(self) -> bytes:
                return self._raw

        return {"Body": _Body(self.objects[(Bucket, Key)]["Body"])}

    def delete_object(self, Bucket: str, Key: str):
        if self.fail_delete:
            raise RuntimeError("TigrisDeleteTimeout TigrisSecretValue!")
        self.objects.pop((Bucket, Key), None)

    def generate_presigned_url(self, ClientMethod: str, Params: dict, ExpiresIn: int):
        bucket = Params["Bucket"]
        key = Params["Key"]
        return (
            f"https://{bucket}.t3.storage.dev/{key}"
            f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=mock&X-Amz-Expires={ExpiresIn}&X-Amz-Signature=deadbeef"
        )


def _install_tigris(monkeypatch, tmp_path, *, fail_delete: bool = False):
    fake_client = InMemoryTigrisRemediationClient(fail_delete=fail_delete)
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "tigris")
    monkeypatch.setattr(settings, "TIGRIS_BUCKET_NAME", "srmp-media-prod")
    monkeypatch.setattr(settings, "TIGRIS_ENDPOINT_URL", "https://t3.storage.dev")
    monkeypatch.setattr(settings, "TIGRIS_REGION", "auto")
    monkeypatch.setattr(settings, "TIGRIS_ACCESS_KEY_ID", "tid_mock_key")
    monkeypatch.setattr(settings, "TIGRIS_SECRET_ACCESS_KEY", "tsec_mock_secret")
    monkeypatch.setattr(settings, "TIGRIS_PUBLIC_BASE_URL", None)

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: fake_client)
    svc = StorageService()
    monkeypatch.setattr("app.services.storage_service.storage_service", svc)
    monkeypatch.setattr("app.routers.restaurants.storage_service", svc)
    monkeypatch.setattr("app.routers.menu.storage_service", svc)
    monkeypatch.setattr("app.routers.feedback.storage_service", svc)
    monkeypatch.setattr("app.routers.media.storage_service", svc)
    return svc, fake_client


def _seed_remediation_world():
    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    try:
        r1 = Restaurant(
            name=f"Rem R1 {suffix}",
            slug=f"rem-r1-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        r2 = Restaurant(
            name=f"Rem R2 {suffix}",
            slug=f"rem-r2-{suffix}",
            subscription_plan="PRO",
            subscription_status="ACTIVE",
            is_active=True,
        )
        r_susp = Restaurant(
            name=f"Rem Susp {suffix}",
            slug=f"rem-susp-{suffix}",
            subscription_plan="PRO",
            subscription_status="SUSPENDED",
            is_active=True,
        )
        r_canc = Restaurant(
            name=f"Rem Canc {suffix}",
            slug=f"rem-canc-{suffix}",
            subscription_plan="PRO",
            subscription_status="CANCELLED",
            is_active=True,
        )
        r_exp = Restaurant(
            name=f"Rem Exp {suffix}",
            slug=f"rem-exp-{suffix}",
            subscription_plan="TRIAL",
            subscription_status="TRIAL",
            subscription_expires_at=now - timedelta(days=20),
            grace_period_days=7,
            is_active=True,
        )
        db.add_all([r1, r2, r_susp, r_canc, r_exp])
        db.flush()

        def mk_user(rid, role, tag):
            u = User(
                restaurant_id=rid,
                email=f"{tag}_{suffix}@example.com",
                username=f"{tag}_{suffix}",
                hashed_password=get_password_hash("StrongPass123!"),
                full_name=tag,
                role=role,
                is_active=True,
                must_change_password=False,
            )
            db.add(u)
            db.flush()
            return u

        super_u = mk_user(None, UserRole.PLATFORM_SUPER_ADMIN, "sa")
        owner1 = mk_user(r1.id, UserRole.RESTAURANT_OWNER, "own1")
        mgr1 = mk_user(r1.id, UserRole.MANAGER, "mgr1")
        waiter1 = mk_user(r1.id, UserRole.WAITER, "wait1")
        kitchen1 = mk_user(r1.id, UserRole.KITCHEN, "kit1")
        owner2 = mk_user(r2.id, UserRole.RESTAURANT_OWNER, "own2")
        owner_susp = mk_user(r_susp.id, UserRole.RESTAURANT_OWNER, "ownsusp")
        owner_canc = mk_user(r_canc.id, UserRole.RESTAURANT_OWNER, "owncanc")
        owner_exp = mk_user(r_exp.id, UserRole.RESTAURANT_OWNER, "ownexp")

        t1a = Table(restaurant_id=r1.id, table_number="T1A", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        t1b = Table(restaurant_id=r1.id, table_number="T1B", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        t2a = Table(restaurant_id=r2.id, table_number="T2A", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        t_exp = Table(restaurant_id=r_exp.id, table_number="TE1", capacity=4, status=TableStatus.OCCUPIED, is_active=True)
        db.add_all([t1a, t1b, t2a, t_exp])
        db.flush()

        s1a = TableSession(table_id=t1a.id, customer_name="Guest A", session_token=f"s1a_{suffix}", is_active=True)
        s1b = TableSession(table_id=t1b.id, customer_name="Guest B", session_token=f"s1b_{suffix}", is_active=True)
        s1a_new = TableSession(
            table_id=t1a.id,
            customer_name="Later Guest A2",
            session_token=f"s1a2_{suffix}",
            is_active=True,
            started_at=now + timedelta(seconds=10),
        )
        s2a = TableSession(table_id=t2a.id, customer_name="Guest T2", session_token=f"s2a_{suffix}", is_active=True)
        s_exp = TableSession(table_id=t_exp.id, customer_name="Guest Exp", session_token=f"sexp_{suffix}", is_active=True)
        db.add_all([s1a, s1b, s1a_new, s2a, s_exp])
        db.flush()

        c1 = MenuCategory(restaurant_id=r1.id, name="Mains 1", is_active=True)
        c2 = MenuCategory(restaurant_id=r2.id, name="Mains 2", is_active=True)
        db.add_all([c1, c2])
        db.flush()

        i1 = MenuItem(restaurant_id=r1.id, category_id=c1.id, name="Paneer 1", price=250.0, is_available=True)
        i2 = MenuItem(restaurant_id=r2.id, category_id=c2.id, name="Curry 2", price=300.0, is_available=True)
        db.add_all([i1, i2])
        db.flush()

        ord1a = Order(
            order_number=f"ORD-1A-{suffix}",
            restaurant_id=r1.id,
            table_id=t1a.id,
            session_id=s1a.id,
            customer_name="Guest A",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=250.0,
            tax_amount=12.5,
            service_charge=12.5,
            total_amount=275.0,
        )
        ord1b = Order(
            order_number=f"ORD-1B-{suffix}",
            restaurant_id=r1.id,
            table_id=t1b.id,
            session_id=s1b.id,
            customer_name="Guest B",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=250.0,
            tax_amount=12.5,
            service_charge=12.5,
            total_amount=275.0,
        )
        db.add_all([ord1a, ord1b])
        db.commit()

        return {
            "r1_id": r1.id,
            "r2_id": r2.id,
            "r_susp_id": r_susp.id,
            "r_canc_id": r_canc.id,
            "r_exp_id": r_exp.id,
            "c2_id": c2.id,
            "i1_id": i1.id,
            "i2_id": i2.id,
            "ord1a_id": ord1a.id,
            "ord1b_id": ord1b.id,
            "s1a_tok": s1a.session_token,
            "s1b_tok": s1b.session_token,
            "s1a_new_tok": s1a_new.session_token,
            "s2a_tok": s2a.session_token,
            "s_exp_tok": s_exp.session_token,
            "super_tok": create_access_token(super_u.id, super_u.role.value, None),
            "owner1_tok": create_access_token(owner1.id, owner1.role.value, r1.id),
            "mgr1_tok": create_access_token(mgr1.id, mgr1.role.value, r1.id),
            "waiter1_tok": create_access_token(waiter1.id, waiter1.role.value, r1.id),
            "kitchen1_tok": create_access_token(kitchen1.id, kitchen1.role.value, r1.id),
            "owner2_tok": create_access_token(owner2.id, owner2.role.value, r2.id),
            "owner_susp_tok": create_access_token(owner_susp.id, owner_susp.role.value, r_susp.id),
            "owner_canc_tok": create_access_token(owner_canc.id, owner_canc.role.value, r_canc.id),
            "owner_exp_tok": create_access_token(owner_exp.id, owner_exp.role.value, r_exp.id),
        }
    finally:
        db.close()


def test_h01_private_feedback_photo_ownership_and_anti_enumeration(tmp_path, monkeypatch):
    _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    # Customer A at Table 1 uploads a feedback photo and attaches it to Order A
    up_a = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("guest_a.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert up_a.status_code == 200
    a_url = up_a.json()["photo_url"]
    a_upload_token = up_a.json()["upload_token"]

    sub_a = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "comment": "Customer A dining review",
            "photo_urls": [a_url],
            "photo_upload_tokens": {a_url: a_upload_token},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert sub_a.status_code == 201
    photo_id = sub_a.json()["photos"][0]["id"]

    # Owning session Customer A can retrieve via all 3 delivery paths
    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).status_code == 200
    assert client.get(
        a_url,
        headers={"X-Table-Session": ctx["s1a_tok"]},
        follow_redirects=False,
    ).status_code == 307
    assert client.get(
        "/api/v1/media/presign",
        params={"url": a_url},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).status_code == 200

    # Customer B at Table 2 of the SAME restaurant must be denied on ALL 3 endpoints without leaking existence
    b_photo_url = client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"X-Table-Session": ctx["s1b_tok"]},
    )
    b_missing_url = client.get(
        "/api/v1/feedback/photos/9999999/url",
        headers={"X-Table-Session": ctx["s1b_tok"]},
    )
    assert b_photo_url.status_code == 404
    assert b_missing_url.status_code == 404  # Indistinguishable from existing ID -> no sequential ID oracle

    assert client.get(
        a_url,
        headers={"X-Table-Session": ctx["s1b_tok"]},
        follow_redirects=False,
    ).status_code == 404
    assert client.get(
        "/api/v1/media/presign",
        params={"url": a_url},
        headers={"X-Table-Session": ctx["s1b_tok"]},
    ).status_code == 404

    # Customer A2 starting a new session later at Table 1 must ALSO be denied Customer A's earlier photo
    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"X-Table-Session": ctx["s1a_new_tok"]},
    ).status_code == 404
    assert client.get(
        a_url,
        headers={"X-Table-Session": ctx["s1a_new_tok"]},
        follow_redirects=False,
    ).status_code == 404

    # Different restaurant customer cannot enumerate photo_id either (uniform 404)
    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"X-Table-Session": ctx["s2a_tok"]},
    ).status_code == 404


def test_m01_cross_tenant_and_malformed_canonical_media_url_persistence_blocked(tmp_path, monkeypatch):
    _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    # Tenant 1 uploads valid logo, cover, and menu item image
    l1 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).json()["logo_url"]
    c1 = client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).json()["cover_image_url"]
    m1 = client.post(
        f"/api/v1/menu/items/{ctx['i1_id']}/image",
        files={"file": ("dish.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).json()["image_url"]

    # Tenant 2 cannot persist Tenant 1's logo or cover via PUT /restaurants/ or /restaurants/{id}
    assert client.put(
        "/api/v1/restaurants/",
        json={"logo_url": l1},
        headers={"Authorization": f"Bearer {ctx['owner2_tok']}"},
    ).status_code == 403
    assert client.put(
        f"/api/v1/restaurants/{ctx['r2_id']}",
        json={"cover_image_url": c1},
        headers={"Authorization": f"Bearer {ctx['owner2_tok']}"},
    ).status_code == 403

    # Tenant 2 cannot persist Tenant 1's menu image via POST /menu/items or PUT /menu/items/{id}
    assert client.post(
        "/api/v1/menu/items",
        json={"category_id": ctx["c2_id"], "name": "Stolen Img Dish", "price": 100.0, "image_url": m1},
        headers={"Authorization": f"Bearer {ctx['owner2_tok']}"},
    ).status_code == 403
    assert client.put(
        f"/api/v1/menu/items/{ctx['i2_id']}",
        json={"image_url": m1},
        headers={"Authorization": f"Bearer {ctx['owner2_tok']}"},
    ).status_code == 403

    # Disallowed category or external host hosting SRMP canonical path is rejected (400)
    assert client.put(
        "/api/v1/restaurants/",
        json={"logo_url": c1},  # covers cannot be saved as logo_url
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 400
    assert client.post(
        "/api/v1/menu/items",
        json={
            "category_id": ctx["c2_id"],
            "name": "External Spoof Dish",
            "price": 100.0,
            "image_url": f"https://attacker.example/uploads/tenants/{ctx['r2_id']}/menu/fake.jpg",
        },
        headers={"Authorization": f"Bearer {ctx['owner2_tok']}"},
    ).status_code == 400

    # Legitimate same-tenant canonical URL update succeeds
    assert client.put(
        "/api/v1/restaurants/",
        json={"logo_url": l1},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 200
    assert client.put(
        f"/api/v1/menu/items/{ctx['i1_id']}",
        json={"image_url": m1},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 200


def test_m02_deleted_and_orphaned_records_blocked_and_photo_reattachment_prevented(tmp_path, monkeypatch):
    _, fake_tigris = _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    # 1. Orphaned S3 object (not referenced by any DB record) must NOT receive signed URLs
    orphan_key = f"uploads/tenants/{ctx['r1_id']}/logos/logo_orphan123.png"
    fake_tigris.objects[("srmp-media-prod", orphan_key)] = {"Body": VALID_PNG}
    orphan_pub_url = f"/api/v1/media/public/tenants/{ctx['r1_id']}/logos/logo_orphan123.png"
    assert client.get(orphan_pub_url, follow_redirects=False).status_code == 404
    assert client.get("/api/v1/media/presign", params={"url": orphan_pub_url}).status_code == 404

    # 2. Deleted logo & deleted menu item image cannot receive presigned redirects afterwards (even if S3 delete fails)
    fake_tigris.fail_delete = True
    up_logo = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).json()["logo_url"]
    assert client.get(up_logo, follow_redirects=False).status_code == 307
    assert client.delete(
        "/api/v1/restaurants/media/logo",
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 200
    assert client.get(up_logo, follow_redirects=False).status_code == 404

    # 3. Upload photo by Guest A -> anonymous unverified feedback CANNOT attach Guest A's photo URL
    fake_tigris.fail_delete = False
    up_a = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("a.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    anon_attach = client.post(
        "/api/v1/feedback/",
        json={"restaurant_id": ctx["r1_id"], "overall_rating": 5, "photo_urls": [up_a["photo_url"]]},
    )
    assert anon_attach.status_code == 401

    # 4. Guest B CANNOT attach Guest A's unsubmitted draft photo onto Guest B's order (with or without Guest A's token)
    steal_no_tok = client.post(
        "/api/v1/feedback/",
        json={"order_id": ctx["ord1b_id"], "overall_rating": 5, "photo_urls": [up_a["photo_url"]]},
        headers={"X-Table-Session": ctx["s1b_tok"]},
    )
    assert steal_no_tok.status_code == 403

    steal_with_tok = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1b_id"],
            "overall_rating": 5,
            "photo_urls": [up_a["photo_url"]],
            "photo_upload_tokens": {up_a["photo_url"]: up_a["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1b_tok"]},
    )
    assert steal_with_tok.status_code == 403

    # 5. Guest A legitimately submits with their upload token -> 201
    ok_a = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [up_a["photo_url"]],
            "photo_upload_tokens": {up_a["photo_url"]: up_a["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert ok_a.status_code == 201
    photo_id = ok_a.json()["photos"][0]["id"]

    # 6. Already-attached photo cannot be reattached to Guest B's review even without token
    reuse_res = client.post(
        "/api/v1/feedback/",
        json={"order_id": ctx["ord1b_id"], "overall_rating": 4, "photo_urls": [up_a["photo_url"]]},
    )
    assert reuse_res.status_code == 403

    # 7. After FeedbackPhoto deletion, private media delivery and presign fail with 404 even if object remains in Tigris
    fake_tigris.fail_delete = True
    assert client.delete(
        f"/api/v1/feedback/photos/{photo_id}",
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 200
    assert client.get(
        up_a["photo_url"],
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
        follow_redirects=False,
    ).status_code == 404
    assert client.get(
        "/api/v1/media/presign",
        params={"url": up_a["photo_url"]},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 404


def test_l01_l02_l03_cache_bounds_roles_tenant_status_and_observable_delete_logs(tmp_path, monkeypatch, caplog):
    _install_tigris(monkeypatch, tmp_path, fail_delete=True)
    ctx = _seed_remediation_world()

    # Upload restaurant 1 logo & feedback photo
    l1 = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).json()["logo_url"]
    fb_up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("fb.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    sub = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [fb_up["photo_url"]],
            "photo_upload_tokens": {fb_up["photo_url"]: fb_up["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    photo_id = sub["photos"][0]["id"]

    # L-01: Redirect Cache-Control never exceeds or hits zero margin against signed URL expiry
    r60 = client.get(f"{l1}?expires_in=60", follow_redirects=False)
    assert r60.status_code == 307
    assert "max-age=0" in r60.headers["cache-control"]
    r90 = client.get(f"{l1}?expires_in=90", follow_redirects=False)
    assert r90.status_code == 307
    assert r90.headers["cache-control"] == "public, max-age=30"
    r900 = client.get(l1, follow_redirects=False)
    assert r900.status_code == 307
    assert r900.headers["cache-control"] == "public, max-age=60"

    # Private delivery preserves no-store
    priv_r = client.get(
        fb_up["photo_url"],
        headers={"Authorization": f"Bearer {ctx['mgr1_tok']}"},
        follow_redirects=False,
    )
    assert priv_r.status_code == 307
    assert priv_r.headers["cache-control"] == PRIVATE_NO_STORE_CACHE_CONTROL

    # L-02: Broad staff roles (WAITER, KITCHEN) denied private feedback photo access (403); MANAGER/OWNER allowed
    for staff_tok in (ctx["waiter1_tok"], ctx["kitchen1_tok"]):
        assert client.get(
            f"/api/v1/feedback/photos/{photo_id}/url",
            headers={"Authorization": f"Bearer {staff_tok}"},
        ).status_code == 403
        assert client.get(
            fb_up["photo_url"],
            headers={"Authorization": f"Bearer {staff_tok}"},
            follow_redirects=False,
        ).status_code == 403
        assert client.get(
            "/api/v1/media/presign",
            params={"url": fb_up["photo_url"]},
            headers={"Authorization": f"Bearer {staff_tok}"},
        ).status_code == 403

    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"Authorization": f"Bearer {ctx['mgr1_tok']}"},
    ).status_code == 200

    # L-02: SUSPENDED, CANCELLED, and EXPIRED tenants blocked from media uploads and public delivery
    for owner_tok in (ctx["owner_susp_tok"], ctx["owner_canc_tok"], ctx["owner_exp_tok"]):
        assert client.post(
            "/api/v1/restaurants/media/logo",
            files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
            headers={"Authorization": f"Bearer {owner_tok}"},
        ).status_code == 403
        assert client.post(
            "/api/v1/feedback/upload-photo",
            files={"file": ("fb.png", io.BytesIO(VALID_PNG), "image/png")},
            headers={"Authorization": f"Bearer {owner_tok}"},
        ).status_code == 403
    assert client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("fb.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s_exp_tok"]},
    ).status_code == 403

    # Seed logo directly for expired tenant & verify public delivery returns 404 while superadmin retains override
    exp_logo = client.post(
        f"/api/v1/restaurants/media/logo?restaurant_id={ctx['r_exp_id']}",
        files={"file": ("exp.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['super_tok']}"},
    ).json()["logo_url"]
    assert client.get(exp_logo, follow_redirects=False).status_code == 404
    assert client.get(
        "/api/v1/media/presign",
        params={"url": exp_logo},
        headers={"Authorization": f"Bearer {ctx['super_tok']}"},
    ).status_code == 200

    # L-03: Observable cleanup failure logs tenant_id, category, and object key without leaking credentials
    with caplog.at_level(logging.ERROR, logger="srmp.storage"):
        rep = client.post(
            "/api/v1/restaurants/media/logo",
            files={"file": ("l_new.png", io.BytesIO(VALID_PNG), "image/png")},
            headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
        )
    assert rep.status_code == 200
    assert rep.json()["logo_url"] != l1
    assert f"tenant_id={ctx['r1_id']}" in caplog.text
    assert "category=logos" in caplog.text
    assert "key=uploads/tenants/" in caplog.text
    assert "TigrisSecretValue!" not in caplog.text
    assert "X-Amz-Signature" not in caplog.text


def test_m02_independent_table_validation_and_token_tampering_replay_multiworker(tmp_path, monkeypatch):
    svc, fake_tigris = _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    # Create a legacy/POS order on Table 2 at Restaurant 1 with session_id=None
    db = SessionLocal()
    try:
        t1 = db.query(Table).filter(Table.restaurant_id == ctx["r1_id"], Table.table_number == "T1A").first()
        t2 = db.query(Table).filter(Table.restaurant_id == ctx["r1_id"], Table.table_number == "T1B").first()
        ord_t2_nosess = Order(
            order_number=f"ORD-T2-NS-{uuid.uuid4().hex[:6]}",
            restaurant_id=ctx["r1_id"],
            table_id=t2.id,
            session_id=None,
            customer_name="Legacy T2 Guest",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=120.0,
            total_amount=120.0,
        )
        ord_t1_extra = Order(
            order_number=f"ORD-T1-EX-{uuid.uuid4().hex[:6]}",
            restaurant_id=ctx["r1_id"],
            table_id=t1.id,
            session_id=None,
            customer_name="Guest T1 Extra",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=120.0,
            total_amount=120.0,
        )
        db.add_all([ord_t2_nosess, ord_t1_extra])
        db.commit()
        ord_t2_nosess_id = ord_t2_nosess.id
        ord_t1_extra_id = ord_t1_extra.id
        t1_id = t1.id
    finally:
        db.close()

    # Upload photo from Table 1 session (tok_sid populated, tok_tid=t1_id)
    up_t1 = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("t1.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert up_t1.status_code == 200
    p_url = up_t1.json()["photo_url"]
    p_tok = up_t1.json()["upload_token"]
    p_key = up_t1.json()["key"]

    # 1. Attacker attempts to attach Table 1 photo + upload_token to Table 2 order having session_id=None
    assert client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ord_t2_nosess_id,
            "overall_rating": 5,
            "photo_urls": [p_url],
            "photo_upload_tokens": {p_url: p_tok},
        },
    ).status_code == 403

    # 2. Session token table mismatch (Table 2 session presenting Table 1 token)
    assert client.post(
        "/api/v1/feedback/",
        json={
            "restaurant_id": ctx["r1_id"],
            "overall_rating": 5,
            "photo_urls": [p_url],
            "photo_upload_tokens": {p_url: p_tok},
        },
        headers={"X-Table-Session": ctx["s1b_tok"]},
    ).status_code == 403

    # 3. Altered / forged / expired / legacy no-JTI / cross-tenant upload tokens are rejected (403)
    forged_tok = p_tok[:-4] + ("0000" if not p_tok.endswith("0000") else "1111")
    expired_tok = svc.issue_feedback_upload_token(
        key=p_key,
        restaurant_id=ctx["r1_id"],
        table_session_id=None,
        table_id=t1_id,
        ttl_seconds=-30,
    )
    cross_tenant_tok = svc.issue_feedback_upload_token(
        key=p_key,
        restaurant_id=ctx["r2_id"],
        table_session_id=None,
        table_id=t1_id,
    )
    for bad_tok in (forged_tok, expired_tok, cross_tenant_tok, "not.a.valid.token"):
        assert client.post(
            "/api/v1/feedback/",
            json={
                "order_id": ctx["ord1a_id"],
                "overall_rating": 5,
                "photo_urls": [p_url],
                "photo_upload_tokens": {p_url: bad_tok},
            },
            headers={"X-Table-Session": ctx["s1a_tok"]},
        ).status_code == 403

    # 4. Simulated second independent worker process (fresh StorageService instance with empty in-memory state)
    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: fake_tigris)
    worker2_svc = StorageService()
    monkeypatch.setattr("app.services.storage_service.storage_service", worker2_svc)
    monkeypatch.setattr("app.routers.feedback.storage_service", worker2_svc)
    monkeypatch.setattr("app.routers.media.storage_service", worker2_svc)

    # Worker 2 verifies DB FeedbackPhotoUpload + token signature independently across processes
    ok_worker2 = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [p_url],
            "photo_upload_tokens": {p_url: p_tok},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert ok_worker2.status_code == 201
    photo_id = ok_worker2.json()["photos"][0]["id"]

    # 5. Replay of consumed upload_token on another order fails even after photo deletion (is_consumed=True)
    assert client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ord_t1_extra_id,
            "overall_rating": 5,
            "photo_urls": [p_url],
            "photo_upload_tokens": {p_url: p_tok},
        },
    ).status_code == 403

    fake_tigris.fail_delete = False
    assert client.delete(
        f"/api/v1/feedback/photos/{photo_id}",
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 200
    assert client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ord_t1_extra_id,
            "overall_rating": 5,
            "photo_urls": [p_url],
            "photo_upload_tokens": {p_url: p_tok},
        },
    ).status_code == 403


def test_m02_concurrent_attachment_race_and_db_unique_object_key(tmp_path, monkeypatch):
    _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    db = SessionLocal()
    try:
        t1 = db.query(Table).filter(Table.restaurant_id == ctx["r1_id"], Table.table_number == "T1A").first()
        ord_race_a = Order(
            order_number=f"ORD-RA-{uuid.uuid4().hex[:6]}",
            restaurant_id=ctx["r1_id"],
            table_id=t1.id,
            session_id=None,
            customer_name="Race A",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=100.0,
            total_amount=100.0,
        )
        ord_race_b = Order(
            order_number=f"ORD-RB-{uuid.uuid4().hex[:6]}",
            restaurant_id=ctx["r1_id"],
            table_id=t1.id,
            session_id=None,
            customer_name="Race B",
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.PAID,
            subtotal=100.0,
            total_amount=100.0,
        )
        db.add_all([ord_race_a, ord_race_b])
        db.commit()
        ord_race_a_id = ord_race_a.id
        ord_race_b_id = ord_race_b.id
    finally:
        db.close()

    up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("race.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()

    # Simulate an unconsumed DB authorization racing across two concurrent submissions
    r1 = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ord_race_a_id,
            "overall_rating": 5,
            "photo_urls": [up["photo_url"]],
            "photo_upload_tokens": {up["photo_url"]: up["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    r2 = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ord_race_b_id,
            "overall_rating": 5,
            "photo_urls": [up["photo_url"]],
            "photo_upload_tokens": {up["photo_url"]: up["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert r1.status_code == 201
    assert r2.status_code == 403

    # Verify DB-level UNIQUE constraint on FeedbackPhoto.object_key rejects duplicate attachment
    db = SessionLocal()
    try:
        fb_other = Feedback(restaurant_id=ctx["r1_id"], overall_rating=5, comment="Direct race")
        db.add(fb_other)
        db.flush()
        dup = FeedbackPhoto(
            feedback_id=fb_other.id,
            photo_url=up["photo_url"],
            object_key=up["key"],
        )
        db.add(dup)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    finally:
        db.close()


def test_h01_orderless_same_second_session_overlap_and_reversible_alembic_migration(tmp_path, monkeypatch):
    _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    # Orderless upload & review submitted by Table 1 Session 1
    up_orderless = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("orderless.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    sub_orderless = client.post(
        "/api/v1/feedback/",
        json={
            "overall_rating": 5,
            "comment": "Orderless dining review",
            "photo_urls": [up_orderless["photo_url"]],
            "photo_upload_tokens": {up_orderless["photo_url"]: up_orderless["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert sub_orderless.status_code == 201
    fb_id = sub_orderless.json()["id"]
    photo_id = sub_orderless.json()["photos"][0]["id"]

    # Create Session 2 on the EXACT SAME physical Table 1 with IDENTICAL UTC second started_at as fb.created_at
    db = SessionLocal()
    try:
        fb_row = db.query(Feedback).filter(Feedback.id == fb_id).first()
        same_sec_sess = TableSession(
            table_id=fb_row.table_id,
            customer_name="Same Second Guest",
            session_token=f"same_sec_{uuid.uuid4().hex[:8]}",
            is_active=True,
            started_at=fb_row.created_at,
        )
        # Also seed an unlinked legacy orderless/sessionless feedback on Table 1
        legacy_fb = Feedback(
            restaurant_id=ctx["r1_id"],
            table_id=fb_row.table_id,
            order_id=None,
            session_id=None,
            overall_rating=5,
            comment="Legacy orderless",
        )
        db.add_all([same_sec_sess, legacy_fb])
        db.flush()
        legacy_photo = FeedbackPhoto(
            feedback_id=legacy_fb.id,
            photo_url=f"/api/v1/media/private/tenants/{ctx['r1_id']}/feedback/legacy_{uuid.uuid4().hex[:6]}.png",
            object_key=f"uploads/tenants/{ctx['r1_id']}/feedback/legacy_{uuid.uuid4().hex[:6]}.png",
        )
        db.add(legacy_photo)
        db.commit()
        same_sec_tok = same_sec_sess.session_token
        legacy_photo_id = legacy_photo.id
        legacy_photo_url = legacy_photo.photo_url
    finally:
        db.close()

    # Originating session retains access
    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).status_code == 200

    # Same-second Session 2 on same physical table CANNOT access Session 1's orderless feedback photo (all 3 routes 404)
    assert client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"X-Table-Session": same_sec_tok},
    ).status_code == 404
    assert client.get(
        up_orderless["photo_url"],
        headers={"X-Table-Session": same_sec_tok},
        follow_redirects=False,
    ).status_code == 404
    assert client.get(
        "/api/v1/media/presign",
        params={"url": up_orderless["photo_url"]},
        headers={"X-Table-Session": same_sec_tok},
    ).status_code == 404

    # Legacy orderless & sessionless photo cannot be claimed by same-table session
    assert client.get(
        f"/api/v1/feedback/photos/{legacy_photo_id}/url",
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).status_code == 404
    assert client.get(
        legacy_photo_url,
        headers={"X-Table-Session": ctx["s1a_tok"]},
        follow_redirects=False,
    ).status_code == 404

    # Reversible Alembic migration check on isolated temp DB: upgrade -> downgrade -> upgrade
    backend_dir = Path(__file__).resolve().parents[1]
    mig_db = tmp_path / "reversible_mig.db"
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{mig_db.as_posix()}")

    command.upgrade(alembic_cfg, "head")
    conn = sqlite3.connect(mig_db)
    try:
        tables_up = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        fb_cols_up = {r[1] for r in conn.execute("PRAGMA table_info(feedbacks)").fetchall()}
        fp_cols_up = {r[1] for r in conn.execute("PRAGMA table_info(feedback_photos)").fetchall()}
        assert "feedback_photo_uploads" in tables_up
        assert "session_id" in fb_cols_up
        assert "object_key" in fp_cols_up
    finally:
        conn.close()

    command.downgrade(alembic_cfg, "bd1e5a3970b2")
    conn = sqlite3.connect(mig_db)
    try:
        tables_down = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        fb_cols_down = {r[1] for r in conn.execute("PRAGMA table_info(feedbacks)").fetchall()}
        fp_cols_down = {r[1] for r in conn.execute("PRAGMA table_info(feedback_photos)").fetchall()}
        assert "feedback_photo_uploads" not in tables_down
        assert "session_id" not in fb_cols_down
        assert "object_key" not in fp_cols_down
    finally:
        conn.close()

    command.upgrade(alembic_cfg, "head")


def test_cloud_signed_url_failure_no_canonical_fallback_and_public_presign_cache_headers(tmp_path, monkeypatch):
    _, fake_tigris = _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    # Upload restaurant logo & feedback photo cleanly first
    logo_url = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("logo.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).json()["logo_url"]

    fb_up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("fb.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    sub = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [fb_up["photo_url"]],
            "photo_upload_tokens": {fb_up["photo_url"]: fb_up["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    photo_id = sub["photos"][0]["id"]

    # L-01: GET /api/v1/media/presign public cache headers strictly shorter than TTL at 60, 90, 900 seconds
    p60 = client.get("/api/v1/media/presign", params={"url": logo_url, "expires_in": 60})
    assert p60.status_code == 200
    assert "max-age=0" in p60.headers["cache-control"]

    p90 = client.get("/api/v1/media/presign", params={"url": logo_url, "expires_in": 90})
    assert p90.status_code == 200
    assert p90.headers["cache-control"] == "private, max-age=30"

    p900 = client.get("/api/v1/media/presign", params={"url": logo_url, "expires_in": 900})
    assert p900.status_code == 200
    assert p900.headers["cache-control"] == "private, max-age=60"

    # Simulate cloud signed URL resolution failure -> /feedback/photos/{id}/url must fail closed (503), never exposing photo_url
    monkeypatch.setattr("app.routers.feedback.storage_service.resolve_delivery_url", lambda *a, **kw: None)
    fail_res = client.get(
        f"/api/v1/feedback/photos/{photo_id}/url",
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    )
    assert fail_res.status_code == 503
    assert "/api/v1/media/private/" not in fail_res.text


def test_cleanup_integrity_error_classification_fk_vs_photo_collision(tmp_path, monkeypatch):
    from sqlalchemy.orm import Session as SASession

    _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("retry.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert up.status_code == 200
    up_json = up.json()

    # 1. Up-front invalid menu_item_id -> 400 (never 403 photo error) and upload token stays unconsumed
    bad_menu = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "dish_ratings": [{"menu_item_id": 999999, "dish_name": "Missing", "rating": 4}],
            "photo_urls": [up_json["photo_url"]],
            "photo_upload_tokens": {up_json["photo_url"]: up_json["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert bad_menu.status_code == 400
    assert "Invalid menu_item_id" in bad_menu.json()["detail"]

    db = SessionLocal()
    try:
        tok_row = db.query(FeedbackPhotoUpload).filter(FeedbackPhotoUpload.object_key == up_json["key"]).first()
        assert tok_row is not None and tok_row.is_consumed is False
        assert db.query(Feedback).filter(Feedback.order_id == ctx["ord1a_id"]).count() == 0
    finally:
        db.close()

    # 2. Commit-time FK IntegrityError -> 400, sanitized error message, rollback keeps token unconsumed
    orig_commit = SASession.commit
    monkeypatch.setattr("app.routers.feedback._validate_dish_ratings", lambda *a, **kw: None)

    def _raise_fk_commit(self):
        raise IntegrityError(
            "INSERT INTO feedback_dish_ratings (menu_item_id) VALUES (?)",
            {},
            Exception("FOREIGN KEY constraint failed"),
        )

    monkeypatch.setattr(SASession, "commit", _raise_fk_commit)
    fk_res = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "dish_ratings": [{"menu_item_id": 999999, "dish_name": "Missing", "rating": 4}],
            "photo_urls": [up_json["photo_url"]],
            "photo_upload_tokens": {up_json["photo_url"]: up_json["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert fk_res.status_code == 400
    assert "feedback_dish_ratings" not in fk_res.text
    assert "FOREIGN KEY" not in fk_res.text
    assert "already attached" not in fk_res.text.lower()

    db = SessionLocal()
    try:
        tok_row = db.query(FeedbackPhotoUpload).filter(FeedbackPhotoUpload.object_key == up_json["key"]).first()
        assert tok_row is not None and tok_row.is_consumed is False
        assert db.query(Feedback).filter(Feedback.order_id == ctx["ord1a_id"]).count() == 0
        assert db.query(FeedbackPhoto).filter(FeedbackPhoto.object_key == up_json["key"]).count() == 0
        assert db.query(FeedbackDishRating).filter(FeedbackDishRating.dish_name == "Missing").count() == 0
    finally:
        db.close()

    # 3. Commit-time FeedbackPhoto.object_key IntegrityError -> 409 Conflict, sanitized, token still rolled back
    def _raise_photo_unique_commit(self):
        raise IntegrityError(
            "INSERT INTO feedback_photos (object_key) VALUES (?)",
            {},
            Exception("UNIQUE constraint failed: feedback_photos.object_key"),
        )

    monkeypatch.setattr(SASession, "commit", _raise_photo_unique_commit)
    dup_res = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [up_json["photo_url"]],
            "photo_upload_tokens": {up_json["photo_url"]: up_json["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert dup_res.status_code == 409
    assert "feedback_photos" not in dup_res.text
    assert "UNIQUE constraint" not in dup_res.text

    db = SessionLocal()
    try:
        tok_row = db.query(FeedbackPhotoUpload).filter(FeedbackPhotoUpload.object_key == up_json["key"]).first()
        assert tok_row is not None and tok_row.is_consumed is False
    finally:
        db.close()

    # 4. Subsequent clean submission succeeds using the preserved unconsumed upload token
    monkeypatch.setattr(SASession, "commit", orig_commit)
    ok_res = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [up_json["photo_url"]],
            "photo_upload_tokens": {up_json["photo_url"]: up_json["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert ok_res.status_code == 201
    assert len(ok_res.json()["photos"]) == 1


def test_cleanup_edit_feedback_attaches_new_photos_preserving_existing_and_security(tmp_path, monkeypatch):
    _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()

    up1 = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("first.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    up2 = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("second.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).json()
    up_wrong_table = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("other_table.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1b_tok"]},
    ).json()

    # Create initial review with photo 1
    created = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 4,
            "comment": "Initial comment",
            "photo_urls": [up1["photo_url"]],
            "photo_upload_tokens": {up1["photo_url"]: up1["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert created.status_code == 201
    assert len(created.json()["photos"]) == 1

    # Cross-table/cross-session new photo must still be rejected during edit
    bad_edit = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "comment": "Try inject wrong table photo",
            "allow_edit_if_exists": True,
            "photo_urls": [up_wrong_table["photo_url"]],
            "photo_upload_tokens": {up_wrong_table["photo_url"]: up_wrong_table["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert bad_edit.status_code == 403

    # Valid edit keeping existing photo 1 and attaching new photo 2 succeeds
    edited = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "comment": "Updated comment with new photo",
            "allow_edit_if_exists": True,
            "photo_urls": [up1["photo_url"], up2["photo_url"]],
            "photo_upload_tokens": {up2["photo_url"]: up2["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert edited.status_code == 201
    edited_json = edited.json()
    assert edited_json["overall_rating"] == 5
    assert edited_json["comment"] == "Updated comment with new photo"
    assert len(edited_json["photos"]) == 2

    # Replay of up2 upload token on another order must fail
    replay = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1b_id"],
            "overall_rating": 5,
            "photo_urls": [up2["photo_url"]],
            "photo_upload_tokens": {up2["photo_url"]: up2["upload_token"]},
        },
        headers={"X-Table-Session": ctx["s1b_tok"]},
    )
    assert replay.status_code == 403


def test_cleanup_upload_review_photo_db_failure_compensates_orphan_object(tmp_path, monkeypatch, caplog):
    from sqlalchemy.orm import Session as SASession

    _, fake_tigris = _install_tigris(monkeypatch, tmp_path)
    ctx = _seed_remediation_world()
    before_keys = set(fake_tigris.objects.keys())

    orig_commit = SASession.commit

    def _fail_upload_commit(self):
        if any(isinstance(obj, FeedbackPhotoUpload) for obj in self.new):
            raise RuntimeError("Simulated DB outage secret=should_not_leak")
        return orig_commit(self)

    monkeypatch.setattr(SASession, "commit", _fail_upload_commit)
    monkeypatch.setattr(logging.getLogger("srmp.feedback"), "disabled", False)

    with caplog.at_level(logging.WARNING, logger="srmp.feedback"):
        res = client.post(
            "/api/v1/feedback/upload-photo",
            files={"file": ("orphan.png", io.BytesIO(VALID_PNG), "image/png")},
            headers={"X-Table-Session": ctx["s1a_tok"]},
        )

    assert res.status_code == 503
    assert "should_not_leak" not in res.text
    assert set(fake_tigris.objects.keys()) == before_keys

    db = SessionLocal()
    try:
        assert db.query(FeedbackPhotoUpload).filter(FeedbackPhotoUpload.restaurant_id == ctx["r1_id"]).count() == 0
    finally:
        db.close()

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "orphan_cleaned=True" in joined_logs
    assert "should_not_leak" not in joined_logs
    assert "tsec_mock_secret" not in joined_logs
    assert "tid_mock_key" not in joined_logs
    assert "X-Amz-Signature" not in joined_logs


def test_cleanup_upload_review_photo_db_failure_delete_error_remains_unservable(tmp_path, monkeypatch):
    from sqlalchemy.orm import Session as SASession

    _, fake_tigris = _install_tigris(monkeypatch, tmp_path, fail_delete=True)
    ctx = _seed_remediation_world()

    orig_commit = SASession.commit

    def _fail_upload_commit(self):
        if any(isinstance(obj, FeedbackPhotoUpload) for obj in self.new):
            raise RuntimeError("Simulated DB failure")
        return orig_commit(self)

    monkeypatch.setattr(SASession, "commit", _fail_upload_commit)

    res = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("orphan_stuck.png", io.BytesIO(VALID_PNG), "image/png")},
        headers={"X-Table-Session": ctx["s1a_tok"]},
    )
    assert res.status_code == 503

    # Even if cloud delete failed leaving 1 object key in storage, no FeedbackPhotoUpload/FeedbackPhoto row exists,
    # and the object cannot be served through private media or presign endpoints or attached to feedback.
    orphan_keys = [k for (_, k) in fake_tigris.objects.keys() if "/feedback/" in k]
    assert len(orphan_keys) == 1
    orphan_url = f"/api/v1/media/private/{orphan_keys[0].removeprefix('uploads/')}"

    assert client.get(
        orphan_url,
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code == 404
    assert client.get(
        "/api/v1/media/presign",
        params={"url": orphan_url},
        headers={"Authorization": f"Bearer {ctx['owner1_tok']}"},
    ).status_code in (400, 404)
    assert client.post(
        "/api/v1/feedback/",
        json={
            "order_id": ctx["ord1a_id"],
            "overall_rating": 5,
            "photo_urls": [orphan_url],
        },
        headers={"X-Table-Session": ctx["s1a_tok"]},
    ).status_code == 403
