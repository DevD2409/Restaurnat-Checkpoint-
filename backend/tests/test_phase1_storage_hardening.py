"""Focused tests for SRMP Phase 1: Storage Service Hardening (Cloudflare R2 & Fail-Closed S3)."""

import asyncio
import io
import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import storage_service as storage_module
from app.services.storage_service import IMMUTABLE_CACHE_CONTROL, StorageService


VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 64


def _base_prod_kwargs(**overrides):
    data = {
        "_env_file": None,
        "ENVIRONMENT": "production",
        "SEED_DEMO_DATA": False,
        "SECRET_KEY": "a" * 48,
        "QR_SECRET": "b" * 48,
        "DATABASE_URL": "postgresql://user:pass@localhost:5432/srmp_test",
        "STORAGE_BACKEND": "s3",
        "S3_BUCKET_NAME": "srmp-media-staging",
        "S3_ENDPOINT_URL": "https://acct123.r2.cloudflarestorage.com",
        "S3_ACCESS_KEY_ID": "r2accesskey123",
        "S3_SECRET_ACCESS_KEY": "r2secretkey456",
        "S3_PUBLIC_BASE_URL": "https://pub-test123.r2.dev",
        "S3_REGION": "auto",
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize("env_name", ["production", "staging"])
@pytest.mark.parametrize(
    "missing_field",
    [
        "S3_BUCKET_NAME",
        "S3_ENDPOINT_URL",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
        "S3_PUBLIC_BASE_URL",
        "S3_REGION",
    ],
)
def test_s3_config_requires_all_r2_fields_in_prod_and_staging(env_name, missing_field):
    kwargs = _base_prod_kwargs(ENVIRONMENT=env_name)
    kwargs[missing_field] = ""
    with pytest.raises(ValidationError) as exc_info:
        Settings(**kwargs)
    assert missing_field in str(exc_info.value)


def test_s3_config_rejects_private_r2_endpoint_as_public_base_url():
    with pytest.raises(ValidationError):
        Settings(**_base_prod_kwargs(S3_PUBLIC_BASE_URL="https://acct123.r2.cloudflarestorage.com/srmp-media"))

    with pytest.raises(ValidationError):
        Settings(**_base_prod_kwargs(S3_ENDPOINT_URL="http://insecure.r2.cloudflarestorage.com"))

    valid = Settings(**_base_prod_kwargs())
    assert valid.STORAGE_BACKEND == "s3"
    assert valid.S3_PUBLIC_BASE_URL == "https://pub-test123.r2.dev"


def test_fail_closed_when_r2_init_fails_in_production_and_staging(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-media")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "SecretAccessKeyMarker")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "SuperSecretR2Value!")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", "https://pub-xyz.r2.dev")
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    import boto3

    def broken_client(*args, **kwargs):
        raise RuntimeError("boom SecretAccessKeyMarker SuperSecretR2Value!")

    monkeypatch.setattr(boto3, "client", broken_client)

    with caplog.at_level(logging.ERROR, logger="srmp.storage"):
        svc = StorageService()

    assert svc.backend == "s3"
    assert svc.s3_client is None
    assert "SuperSecretR2Value!" not in caplog.text
    assert "SecretAccessKeyMarker" not in caplog.text

    upload = UploadFile(filename="dish.png", file=io.BytesIO(VALID_PNG), headers={"content-type": "image/png"})
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(svc.save_image(upload, folder="feedback", prefix="review"))

    assert exc_info.value.status_code == 503
    assert "SuperSecretR2Value!" not in exc_info.value.detail
    assert list(tmp_path.rglob("*")) == []


def test_fail_closed_when_r2_put_object_fails_at_runtime(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-media")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "AccessLeakTest")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "SecretLeakTest999")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", "https://pub-xyz.r2.dev")
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    class FailingS3Client:
        def put_object(self, **kwargs):
            raise RuntimeError("R2 connection refused with SecretLeakTest999")

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: FailingS3Client())
    svc = StorageService()

    upload = UploadFile(filename="dish.png", file=io.BytesIO(VALID_PNG), headers={"content-type": "image/png"})
    with caplog.at_level(logging.ERROR, logger="srmp.storage"):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(svc.save_image(upload, folder="feedback", prefix="review"))

    assert exc_info.value.status_code == 503
    assert "SecretLeakTest999" not in exc_info.value.detail
    assert "SecretLeakTest999" not in caplog.text
    assert list(tmp_path.rglob("*")) == []


def test_r2_upload_sets_cache_control_omits_acl_and_uses_public_base_url(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-media")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "key123")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "secret456")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", "https://pub-xyz.r2.dev/")
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    captured_puts = []

    class FakeR2Client:
        def put_object(self, **kwargs):
            captured_puts.append(kwargs)

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: FakeR2Client())
    svc = StorageService()

    for fname, ctype, raw in (
        ("a.png", "image/png", VALID_PNG),
        ("b.jpg", "image/jpeg", VALID_JPEG),
        ("c.webp", "image/webp", VALID_WEBP),
    ):
        upload = UploadFile(filename=fname, file=io.BytesIO(raw), headers={"content-type": ctype})
        res = asyncio.run(svc.save_image(upload, folder="feedback", prefix="review"))
        assert res["storage_backend"] == "s3"
        assert res["photo_url"].startswith("https://pub-xyz.r2.dev/uploads/feedback/review_")
        assert "r2.cloudflarestorage.com" not in res["photo_url"]

    assert len(captured_puts) == 3
    for put_kwargs in captured_puts:
        assert "ACL" not in put_kwargs
        assert put_kwargs["CacheControl"] == IMMUTABLE_CACHE_CONTROL
        assert put_kwargs["Bucket"] == "srmp-media"


def test_r2_never_exposes_private_api_url_when_public_base_missing(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET_NAME", "srmp-media")
    monkeypatch.setattr(settings, "S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setattr(settings, "S3_ACCESS_KEY_ID", "key123")
    monkeypatch.setattr(settings, "S3_SECRET_ACCESS_KEY", "secret456")
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", "https://pub-xyz.r2.dev")
    monkeypatch.setattr(settings, "S3_REGION", "auto")

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: SimpleNamespace(put_object=lambda **kw: None))
    svc = StorageService()

    # Mutate S3_PUBLIC_BASE_URL to None or private endpoint after init
    monkeypatch.setattr(settings, "S3_PUBLIC_BASE_URL", None)
    upload = UploadFile(filename="x.png", file=io.BytesIO(VALID_PNG), headers={"content-type": "image/png"})
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(svc.save_image(upload))
    assert exc_info.value.status_code == 503


def test_chunked_upload_aborts_early_when_exceeding_max_size(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    svc = StorageService()

    class HugeStreamUpload:
        filename = "huge.png"
        content_type = "image/png"

        def __init__(self):
            self.reads = 0

        async def read(self, size: int = -1) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return VALID_PNG + b"\x00" * (size - len(VALID_PNG))
            if self.reads > 200:
                raise AssertionError("Stream read did not abort early at max_size_bytes!")
            return b"\x00" * size

    fake_upload = HugeStreamUpload()
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(svc.save_image(fake_upload, max_size_bytes=512 * 1024))  # 512 KB cap

    assert exc_info.value.status_code == 400
    assert fake_upload.reads < 20


def test_local_storage_behavior_preserved_in_development(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "STATIC_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    svc = StorageService()

    upload = UploadFile(filename="dev.webp", file=io.BytesIO(VALID_WEBP), headers={"content-type": "image/webp"})
    res = asyncio.run(svc.save_image(upload, folder="menu", prefix="item"))

    assert res["storage_backend"] == "local"
    assert res["photo_url"].startswith("/static/uploads/menu/item_")
    assert svc.get_file(res["key"], folder="menu") == VALID_WEBP
    assert svc.delete_file(res["key"], folder="menu") is True
    assert svc.get_file(res["key"], folder="menu") is None
