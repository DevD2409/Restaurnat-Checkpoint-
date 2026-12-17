"""SRMP Phase 5: End-to-End Staging Workflow Validation (Isolated DB + Mocked R2 Storage)."""

import io
import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.restaurant import Restaurant
from app.models.user import User, UserRole
from app.services import storage_service as storage_module
from app.services.storage_service import StorageService
from tests.test_phase3_4_r2_integration_and_media import InMemoryR2Client, VALID_JPEG, VALID_PNG, VALID_WEBP


client = TestClient(app)


def test_complete_staging_workflow_with_mocked_r2_and_tenant_isolation(tmp_path, monkeypatch):
    # Configure staging environment + mocked R2 without enabling live payments
    fake_r2 = InMemoryR2Client()
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-staging-bucket")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "staging_key")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "staging_secret")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", "https://pub-staging.r2.dev")
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: fake_r2)
    r2_service = StorageService()
    monkeypatch.setattr("app.services.storage_service.storage_service", r2_service)
    monkeypatch.setattr("app.routers.restaurants.storage_service", r2_service)
    monkeypatch.setattr("app.routers.menu.storage_service", r2_service)
    monkeypatch.setattr("app.routers.feedback.storage_service", r2_service)

    assert settings.EMERGENCY_DISABLE_PAYMENTS is True
    assert settings.FLOW_A_ENABLED is False
    assert settings.FLOW_B_ENABLED is False

    suffix = uuid.uuid4().hex[:8]

    # 1. Create a test-scoped PLATFORM_SUPER_ADMIN in isolated DB
    db = SessionLocal()
    try:
        super_admin = User(
            restaurant_id=None,
            email=f"stage_super_{suffix}@test.local",
            username=f"stage_super_{suffix}",
            hashed_password=get_password_hash("StageSuperPass123!"),
            full_name="Stage Super Admin",
            role=UserRole.PLATFORM_SUPER_ADMIN,
            is_active=True,
            must_change_password=False,
        )
        db.add(super_admin)
        db.commit()
        db.refresh(super_admin)
        super_headers = {"Authorization": f"Bearer {create_access_token(super_admin.id, super_admin.role.value, None)}"}
    finally:
        db.close()

    # 2. Restaurant onboarding (gets 14-day finite trial even if requesting ENTERPRISE)
    onb1 = client.post(
        "/api/v1/onboarding/register",
        json={
            "restaurant_name": f"Stage Bistro {suffix}",
            "slug": f"stage-bistro-{suffix}",
            "table_count": 3,
            "subscription_plan": "ENTERPRISE",
            "owner_full_name": "Bistro Owner",
            "owner_email": f"owner1_{suffix}@example.com",
            "owner_username": f"owner1_{suffix}",
            "owner_password": "OwnerStrongPass123!",
        },
    )
    assert onb1.status_code == 201
    r1_id = onb1.json()["restaurant_id"]
    r1_slug = onb1.json()["restaurant_slug"]

    # Second onboarded tenant for cross-tenant isolation assertions
    onb2 = client.post(
        "/api/v1/onboarding/register",
        json={
            "restaurant_name": f"Other Diner {suffix}",
            "slug": f"other-diner-{suffix}",
            "table_count": 2,
            "owner_full_name": "Other Owner",
            "owner_email": f"owner2_{suffix}@example.com",
            "owner_username": f"owner2_{suffix}",
            "owner_password": "Owner2StrongPass123!",
        },
    )
    assert onb2.status_code == 201
    r2_id = onb2.json()["restaurant_id"]
    owner2_headers = {"Authorization": f"Bearer {onb2.json()['access_token']}"}

    # 3. Owner authentication + subscription entitlements verification (active trial)
    login_owner = client.post(
        "/api/v1/auth/login",
        json={"username": f"owner1_{suffix}", "password": "OwnerStrongPass123!"},
    )
    assert login_owner.status_code == 200
    owner1_headers = {"Authorization": f"Bearer {login_owner.json()['access_token']}"}
    me_res = client.get("/api/v1/auth/me", headers=owner1_headers)
    assert me_res.status_code == 200
    assert me_res.json()["restaurant_id"] == r1_id

    sub_status = client.get("/api/v1/subscriptions/my-status", headers=owner1_headers)
    assert sub_status.status_code == 200
    assert sub_status.json()["subscription_plan"] == "TRIAL"
    assert sub_status.json()["subscription_status"] == "ACTIVE"

    # Platform super-admin can view platform metrics and tenants list
    stats_res = client.get("/api/v1/platform/stats", headers=super_headers)
    assert stats_res.status_code == 200
    assert stats_res.json()["total_tenants"] >= 2

    # 4. Create Kitchen, Waiter, and Cashier staff for Restaurant 1
    for role_val, uname_prefix in (("KITCHEN", "kitchen1"), ("WAITER", "waiter1"), ("CASHIER", "cashier1")):
        staff_res = client.post(
            "/api/v1/auth/staff",
            json={
                "email": f"{uname_prefix}_{suffix}@example.com",
                "username": f"{uname_prefix}_{suffix}",
                "password": "StaffStrongPass123!",
                "full_name": f"{role_val} Staff",
                "role": role_val,
            },
            headers=owner1_headers,
        )
        assert staff_res.status_code == 201

    kitchen_headers = {
        "Authorization": f"Bearer {client.post('/api/v1/auth/login', json={'username': f'kitchen1_{suffix}', 'password': 'StaffStrongPass123!'}).json()['access_token']}"
    }
    waiter_headers = {
        "Authorization": f"Bearer {client.post('/api/v1/auth/login', json={'username': f'waiter1_{suffix}', 'password': 'StaffStrongPass123!'}).json()['access_token']}"
    }
    cashier_headers = {
        "Authorization": f"Bearer {client.post('/api/v1/auth/login', json={'username': f'cashier1_{suffix}', 'password': 'StaffStrongPass123!'}).json()['access_token']}"
    }

    # 5. Restaurant branding uploads (logo & cover -> mocked R2 tenant-scoped URLs)
    logo_up = client.post(
        "/api/v1/restaurants/media/logo",
        files={"file": ("brand.png", io.BytesIO(VALID_PNG), "image/png")},
        headers=owner1_headers,
    )
    assert logo_up.status_code == 200
    assert logo_up.json()["photo_url"].startswith(f"https://pub-staging.r2.dev/uploads/tenants/{r1_id}/logos/logo_")

    cover_up = client.post(
        "/api/v1/restaurants/media/cover",
        files={"file": ("cover.webp", io.BytesIO(VALID_WEBP), "image/webp")},
        headers=owner1_headers,
    )
    assert cover_up.status_code == 200
    assert cover_up.json()["photo_url"].startswith(f"https://pub-staging.r2.dev/uploads/tenants/{r1_id}/covers/cover_")

    # 6. Menu setup + menu item image upload -> visible in public customer QR menu
    cat_res = client.post(
        "/api/v1/menu/categories",
        json={"name": "Signature Dishes", "display_order": 1, "is_active": True},
        headers=owner1_headers,
    )
    assert cat_res.status_code == 201
    cat_id = cat_res.json()["id"]

    item_res = client.post(
        "/api/v1/menu/items",
        json={
            "category_id": cat_id,
            "name": "Truffle Paneer Tikka",
            "description": "Smoked tandoori paneer",
            "price": 320.0,
            "is_veg": True,
            "is_available": True,
        },
        headers=owner1_headers,
    )
    assert item_res.status_code == 201
    item_id = item_res.json()["id"]

    dish_up = client.post(
        f"/api/v1/menu/items/{item_id}/image",
        files={"file": ("paneer.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=owner1_headers,
    )
    assert dish_up.status_code == 200
    dish_url = dish_up.json()["image_url"]
    assert dish_url.startswith(f"https://pub-staging.r2.dev/uploads/tenants/{r1_id}/menu/item_{item_id}_")

    pub_menu = client.get(f"/api/v1/menu/categories?slug={r1_slug}")
    assert pub_menu.status_code == 200
    assert any(it["image_url"] == dish_url for c in pub_menu.json() for it in c["items"])

    # Cross-tenant owner2 cannot upload or tamper with r1 menu item image
    assert client.post(
        f"/api/v1/menu/items/{item_id}/image",
        files={"file": ("hack.png", io.BytesIO(VALID_PNG), "image/png")},
        headers=owner2_headers,
    ).status_code == 403

    # 7. Customer QR validation -> active TableSession
    tables_res = client.get("/api/v1/tables/", headers=owner1_headers)
    assert tables_res.status_code == 200
    t1 = tables_res.json()[0]
    qr_val = client.post("/api/v1/tables/validate-qr", json={"qr_token": t1["qr_token"], "customer_name": "Stage Guest"})
    assert qr_val.status_code == 200
    sess_token = qr_val.json()["session_token"]
    assert qr_val.json()["restaurant_id"] == r1_id
    sess_headers = {"X-Table-Session": sess_token}

    # 8. Customer order creation & tracking
    ord_res = client.post(
        "/api/v1/orders/",
        json={
            "restaurant_id": r1_id,
            "table_id": t1["id"],
            "session_id": qr_val.json().get("session_id"),
            "customer_name": "Stage Guest",
            "items": [
                {
                    "menu_item_id": item_id,
                    "item_name": "Truffle Paneer Tikka",
                    "unit_price": 320.0,
                    "quantity": 2,
                }
            ],
        },
        headers=sess_headers,
    )
    assert ord_res.status_code == 201
    order_id = ord_res.json()["id"]
    order_item_id = ord_res.json()["items"][0]["id"]

    track_res = client.get(f"/api/v1/orders/{order_id}", headers=sess_headers)
    assert track_res.status_code == 200
    assert track_res.json()["restaurant_id"] == r1_id

    # Tenant 2 cannot read Tenant 1's order
    assert client.get(f"/api/v1/orders/{order_id}", headers=owner2_headers).status_code == 403

    # 9. Kitchen & Waiter flows
    assert client.patch(
        f"/api/v1/kitchen/item/{order_item_id}/status?status_str=COOKING",
        headers=kitchen_headers,
    ).status_code == 200
    assert client.patch(
        f"/api/v1/orders/{order_id}/status",
        json={"status": "SERVED"},
        headers=waiter_headers,
    ).status_code == 200

    sr_res = client.post(
        "/api/v1/service-requests/",
        json={"restaurant_id": r1_id, "table_id": t1["id"], "request_type": "WATER", "customer_notes": "Still water"},
    )
    assert sr_res.status_code == 201
    sr_id = sr_res.json()["id"]
    assert client.patch(
        f"/api/v1/service-requests/{sr_id}/status",
        json={"status": "RESOLVED"},
        headers=waiter_headers,
    ).status_code == 200

    # 10. Cashier billing & offline settlement (keeps online payment circuit breakers disabled)
    bill_res = client.get(f"/api/v1/billing/order/{order_id}", headers=cashier_headers)
    assert bill_res.status_code == 200
    bill_id = bill_res.json()["id"]
    final_amt = bill_res.json()["final_amount"]

    settle = client.post(
        "/api/v1/payments/offline-payment",
        json={"bill_id": bill_id, "amount": final_amt, "payment_method": "CASH"},
        headers=cashier_headers,
    )
    assert settle.status_code == 200
    assert settle.json()["bill_status"] == "PAID"

    receipt = client.get(f"/api/v1/billing/{bill_id}/receipt", headers=sess_headers)
    assert receipt.status_code == 200
    assert receipt.json()["restaurant_name"] == f"Stage Bistro {suffix}"
    assert receipt.json()["restaurant_gst"] is None  # Unregistered restaurant must not fabricate GSTIN

    # 11. Feedback photo upload (mocked R2) + verified feedback submission
    fb_up = client.post(
        "/api/v1/feedback/upload-photo",
        files={"file": ("plate.png", io.BytesIO(VALID_PNG), "image/png")},
        headers=sess_headers,
    )
    assert fb_up.status_code == 200
    fb_url = fb_up.json()["photo_url"]
    assert fb_url.startswith(f"https://pub-staging.r2.dev/uploads/tenants/{r1_id}/feedback/review_")

    fb_sub = client.post(
        "/api/v1/feedback/",
        json={
            "order_id": order_id,
            "overall_rating": 5,
            "food_rating": 5,
            "comment": "Amazing paneer and smooth service",
            "photo_urls": [fb_url],
        },
    )
    assert fb_sub.status_code == 201
    assert fb_sub.json()["photos"][0]["photo_url"] == fb_url

    # 12. Verify expired trial & super-admin suspension fail-closed entitlements
    from fastapi import HTTPException
    from app.core.dependencies import require_feature_entitlement

    db = SessionLocal()
    try:
        r2_obj = db.query(Restaurant).filter(Restaurant.id == r2_id).first()
        r2_user = db.query(User).filter(User.restaurant_id == r2_id, User.role == UserRole.RESTAURANT_OWNER).first()
        r2_obj.subscription_expires_at = datetime.now(timezone.utc) - timedelta(days=10)
        db.commit()

        exp_status = client.get("/api/v1/subscriptions/my-status", headers=owner2_headers)
        assert exp_status.status_code == 200
        assert exp_status.json()["subscription_status"] == "EXPIRED"

        try:
            require_feature_entitlement("kds_access")(tenant_id=r2_id, current_user=r2_user, db=db)
            raise AssertionError("Expired trial must not retain kds_access entitlement")
        except HTTPException as exc:
            assert exc.status_code == 403
    finally:
        db.close()

    # Platform super-admin suspends Tenant 2 cleanly
    susp_res = client.patch(
        f"/api/v1/platform/tenants/{r2_id}/status",
        json={"subscription_status": "SUSPENDED", "is_active": False},
        headers=super_headers,
    )
    assert susp_res.status_code == 200
    assert susp_res.json()["is_active"] is False
    assert client.get(f"/api/v1/restaurants/by-slug/other-diner-{suffix}").status_code == 404
