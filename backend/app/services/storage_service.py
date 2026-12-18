import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
import logging
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse
from fastapi import UploadFile, HTTPException, status
from app.core.config import settings

try:
    from botocore.config import Config as BotocoreConfig
except ImportError:
    BotocoreConfig = None

logger = logging.getLogger("srmp.storage")

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}
ALLOWED_TENANT_MEDIA_CATEGORIES = frozenset({"feedback", "logos", "covers", "menu"})
SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
DEFAULT_MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
UPLOAD_READ_CHUNK_SIZE = 64 * 1024  # 64 KB bounded chunk size
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
PRIVATE_NO_STORE_CACHE_CONTROL = "private, no-store, max-age=0"
PUBLIC_MEDIA_CATEGORIES = frozenset({"logos", "covers", "menu"})
PRIVATE_MEDIA_CATEGORIES = frozenset({"feedback"})
CLOUD_BACKENDS = frozenset({"s3", "tigris"})

# Local static base directory
STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "static")


class StorageService:
    def __init__(self):
        self.backend = (settings.STORAGE_BACKEND or "local").lower()
        self.s3_client = None
        self._s3_init_failed = False

        if self.backend in CLOUD_BACKENDS:
            strict_mode = self._is_strict_environment()
            cfg = self._get_cloud_config(self.backend)
            has_core_creds = bool(
                cfg["bucket"]
                and cfg["access_key"]
                and cfg["secret_key"]
                and cfg["region"]
                and (
                    not strict_mode
                    or (
                        cfg["endpoint_url"]
                        and (self.backend != "s3" or cfg["public_base_url"])
                    )
                )
            )
            if not has_core_creds:
                self._s3_init_failed = True
                if strict_mode:
                    logger.error(
                        "STORAGE_BACKEND is '%s' in %s with incomplete settings; failing closed.",
                        self.backend,
                        settings.ENVIRONMENT,
                    )
                else:
                    logger.warning(
                        "STORAGE_BACKEND is '%s' but required settings are missing. Falling back to local storage in %s.",
                        self.backend,
                        settings.ENVIRONMENT,
                    )
                    self.backend = "local"
            else:
                try:
                    import boto3

                    client_kwargs = {
                        "aws_access_key_id": cfg["access_key"],
                        "aws_secret_access_key": cfg["secret_key"],
                    }
                    if cfg["endpoint_url"]:
                        client_kwargs["endpoint_url"] = cfg["endpoint_url"]
                    if cfg["region"]:
                        client_kwargs["region_name"] = cfg["region"]
                    if BotocoreConfig is not None:
                        client_kwargs["config"] = BotocoreConfig(signature_version="s3v4")

                    self.s3_client = boto3.client("s3", **client_kwargs)
                    logger.info("Object storage client (%s) initialized successfully.", self.backend)
                except Exception as exc:
                    self._s3_init_failed = True
                    logger.error(
                        "Failed to initialize %s storage client (%s).",
                        self.backend,
                        type(exc).__name__,
                    )
                    if strict_mode:
                        self.s3_client = None
                    else:
                        self.backend = "local"

    @staticmethod
    def _get_cloud_config(provider: str) -> dict:
        if provider == "tigris":
            return {
                "bucket": settings.TIGRIS_BUCKET_NAME,
                "endpoint_url": settings.TIGRIS_ENDPOINT_URL,
                "access_key": settings.TIGRIS_ACCESS_KEY_ID,
                "secret_key": settings.TIGRIS_SECRET_ACCESS_KEY,
                "region": settings.TIGRIS_REGION,
                "public_base_url": settings.TIGRIS_PUBLIC_BASE_URL,
            }
        return {
            "bucket": settings.S3_BUCKET_NAME,
            "endpoint_url": settings.S3_ENDPOINT_URL,
            "access_key": settings.S3_ACCESS_KEY_ID,
            "secret_key": settings.S3_SECRET_ACCESS_KEY,
            "region": settings.S3_REGION,
            "public_base_url": settings.S3_PUBLIC_BASE_URL,
        }

    @staticmethod
    def _is_strict_environment() -> bool:
        return (settings.ENVIRONMENT or "").lower() in ("production", "staging")

    def _effective_backend(self) -> str:
        configured = (settings.STORAGE_BACKEND or self.backend or "local").lower()
        if self.backend in CLOUD_BACKENDS:
            return self.backend
        if self._is_strict_environment() and configured in CLOUD_BACKENDS:
            return configured
        return self.backend

    def is_s3_active(self) -> bool:
        return self._effective_backend() in CLOUD_BACKENDS

    def is_cloud_active(self) -> bool:
        return self._effective_backend() in CLOUD_BACKENDS

    def uses_private_media_delivery(self) -> bool:
        return self._effective_backend() == "tigris"

    def is_ready(self) -> bool:
        """Return True when active storage backend is initialized and able to serve media requests."""
        eff = self._effective_backend()
        if eff in CLOUD_BACKENDS:
            if not self.s3_client:
                return False
            cfg = self._get_cloud_config(eff)
            if self._is_strict_environment():
                if not (cfg["bucket"] and cfg["endpoint_url"]):
                    return False
                if eff == "s3":
                    public_base = (cfg["public_base_url"] or "").strip().lower()
                    if not public_base or "r2.cloudflarestorage.com" in public_base:
                        return False
            return True
        return True

    @staticmethod
    def _sanitize_folder(folder: str) -> str:
        """Validate relative folder segments and block path traversal or key injection."""
        if not folder or "\\" in folder or "\x00" in folder or ":" in folder:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid storage folder path.",
            )
        segments = [seg for seg in folder.strip("/").split("/") if seg != ""]
        if not segments or any(seg in (".", "..") or not SAFE_SEGMENT_RE.match(seg) for seg in segments):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid storage folder path.",
            )
        return "/".join(segments)

    @staticmethod
    def _sanitize_prefix(prefix: str) -> str:
        if not prefix or not SAFE_SEGMENT_RE.match(prefix):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid storage filename prefix.",
            )
        return prefix

    @classmethod
    def build_tenant_folder(cls, restaurant_id: int, category: str) -> str:
        """Build a tenant-scoped relative storage folder (`tenants/{restaurant_id}/{category}`)."""
        if not isinstance(restaurant_id, int) or restaurant_id <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Valid restaurant_id is required for tenant media storage.",
            )
        clean_category = (category or "").strip().lower()
        if clean_category not in ALLOWED_TENANT_MEDIA_CATEGORIES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unsupported media category.",
            )
        return f"tenants/{restaurant_id}/{clean_category}"

    @staticmethod
    def extract_tenant_key_metadata(key: Optional[str]) -> tuple[Optional[int], Optional[str]]:
        """Extract `(restaurant_id, category)` from `uploads/tenants/{restaurant_id}/{category}/...`."""
        if not key or not isinstance(key, str):
            return None, None
        clean_key = key.strip().lstrip("/")
        parts = clean_key.split("/")
        if len(parts) >= 4 and parts[0] == "uploads" and parts[1] == "tenants" and parts[2].isdigit():
            return int(parts[2]), parts[3]
        return None, None

    @classmethod
    def validate_tenant_media_reference(
        cls,
        url: Optional[str],
        expected_restaurant_id: int,
        *,
        allowed_categories: Optional[frozenset[str]] = None,
        field_name: str = "media_url",
    ) -> Optional[str]:
        """
        Validate a media URL before database persistence:
        - Blocks expiring presigned URLs, path traversal, and dangerous schemes.
        - Rejects cross-tenant canonical/static/upload media references (HTTP 403).
        - Rejects malformed internal media references or disallowed categories (HTTP 400).
        - Preserves legitimate non-SRMP external HTTPS image URLs unless they impersonate SRMP paths/hosts.
        """
        if url is None:
            return None
        clean_url = url.strip()
        if not clean_url:
            return clean_url

        cls.ensure_no_presigned_url_persisted(clean_url)

        if ".." in clean_url or "\\" in clean_url or "\x00" in clean_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid {field_name}: malformed path characters are not allowed.",
            )

        parsed = urlparse(clean_url)
        if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported URL scheme for {field_name}.",
            )

        normalized_path = unquote(parsed.path or clean_url)
        if ".." in normalized_path.split("/") or "\\" in normalized_path or "\x00" in normalized_path:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid {field_name}: path traversal is not permitted.",
            )

        lowered_netloc = (parsed.netloc or "").lower()
        canonical_parsed = cls.parse_canonical_media_url(clean_url)

        # Reject private R2/Tigris API host references disguised as permanent URLs
        if lowered_netloc and (
            "r2.cloudflarestorage.com" in lowered_netloc
            or (
                "t3.storage.dev" in lowered_netloc
                and lowered_netloc not in {
                    urlparse((base or "").strip()).netloc.lower()
                    for base in (settings.TIGRIS_PUBLIC_BASE_URL, settings.S3_PUBLIC_BASE_URL)
                    if base
                }
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid {field_name}: private object storage endpoints cannot be saved directly.",
            )

        if canonical_parsed is not None:
            if parsed.scheme or parsed.netloc:
                # Canonical /api/v1/media/... or /static/... must be relative SRMP paths, not external hosts
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid {field_name}: external domain cannot host SRMP canonical media path.",
                )
            if canonical_parsed["restaurant_id"] != expected_restaurant_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Cross-tenant {field_name} reference is forbidden.",
                )
            if allowed_categories is not None and canonical_parsed["category"] not in allowed_categories:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid {field_name}: media category '{canonical_parsed['category']}' is not permitted here.",
                )
            return clean_url

        # Catch cross-tenant /uploads/tenants/{id}/ or malformed internal /api/v1/media/ & /static/ paths
        tenant_match = re.search(r"(?:^|/)tenants/(\d+)/", normalized_path)
        if tenant_match and int(tenant_match.group(1)) != expected_restaurant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Cross-tenant {field_name} reference is forbidden.",
            )

        is_internal_looking = (
            (not parsed.scheme and not parsed.netloc and clean_url.startswith("/"))
            or "/api/v1/media/" in normalized_path
            or "/static/uploads/" in normalized_path
            or "uploads/tenants/" in normalized_path
        )
        if is_internal_looking:
            tenant_key = cls.extract_tenant_key_from_url(clean_url, expected_restaurant_id=expected_restaurant_id)
            if not tenant_key:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid {field_name}: must reference valid media for this restaurant.",
                )
            _, category = cls.extract_tenant_key_metadata(tenant_key)
            if allowed_categories is not None and category not in allowed_categories:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid {field_name}: media category '{category}' is not permitted here.",
                )
            return clean_url

        return clean_url

    @staticmethod
    def _build_feedback_upload_payload_b64(payload: dict) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def issue_feedback_upload_token(
        self,
        *,
        key: str,
        restaurant_id: int,
        token_jti: Optional[str] = None,
        table_session_id: Optional[int] = None,
        table_id: Optional[int] = None,
        user_id: Optional[int] = None,
        ttl_seconds: int = 7200,
    ) -> str:
        """Issue a single-use HMAC-signed upload proof binding a feedback photo key to its uploader session/table."""
        jti = token_jti or uuid.uuid4().hex
        payload = {
            "jti": jti,
            "k": key,
            "rid": restaurant_id,
            "sid": table_session_id,
            "tid": table_id,
            "uid": user_id,
            "exp": int(time.time()) + ttl_seconds,
        }
        body = self._build_feedback_upload_payload_b64(payload)
        sig = hmac.new(settings.SECRET_KEY.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def verify_feedback_upload_token(
        self,
        token: str,
        *,
        key: str,
        expected_restaurant_id: int,
    ) -> Optional[dict]:
        """Verify HMAC signature, non-empty JTI, expiry, object key, and restaurant_id of a feedback upload proof."""
        if not token or "." not in token:
            return None
        try:
            body, sig = token.split(".", 1)
            expected_sig = hmac.new(
                settings.SECRET_KEY.encode("utf-8"),
                body.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(sig, expected_sig):
                return None
            padded = body + ("=" * ((4 - len(body) % 4) % 4))
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except Exception:
            return None

        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti.strip():
            return None
        if payload.get("k") != key or payload.get("rid") != expected_restaurant_id:
            return None
        return payload

    def object_exists(self, key: str, folder: str = "feedback") -> bool:
        """Return True if the stored object exists in active cloud or local storage."""
        if not key or "\\" in key or "\x00" in key:
            return False
        clean_key = key.lstrip("/")
        if ".." in clean_key.split("/"):
            return False

        eff_backend = self._effective_backend()
        if eff_backend in CLOUD_BACKENDS:
            if not self.s3_client:
                return False
            cfg = self._get_cloud_config(eff_backend)
            if hasattr(self.s3_client, "head_object"):
                try:
                    self.s3_client.head_object(Bucket=cfg["bucket"], Key=clean_key)
                    return True
                except Exception:
                    return False
            if hasattr(self.s3_client, "objects") and isinstance(self.s3_client.objects, dict):
                return (cfg["bucket"], clean_key) in self.s3_client.objects or clean_key in self.s3_client.objects
            try:
                self.s3_client.get_object(Bucket=cfg["bucket"], Key=clean_key)
                return True
            except Exception:
                return False

        local_path = self._resolve_local_path_for_key(clean_key, folder=folder)
        return bool(local_path and local_path.exists())

    @staticmethod
    def is_expiring_presigned_url(url: Optional[str]) -> bool:
        if not url or not isinstance(url, str):
            return False
        lowered = url.lower()
        return "x-amz-signature=" in lowered or "x-amz-credential=" in lowered

    @classmethod
    def ensure_no_presigned_url_persisted(cls, url: Optional[str]) -> None:
        if cls.is_expiring_presigned_url(url):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Expiring presigned URLs cannot be stored permanently.",
            )

    @staticmethod
    def _is_private_media_folder(safe_folder: str) -> bool:
        parts = safe_folder.strip("/").split("/")
        return "feedback" in parts

    @staticmethod
    def parse_canonical_media_url(url: Optional[str]) -> Optional[dict]:
        """
        Parse `/api/v1/media/{public|private}/tenants/{restaurant_id}/{category}/{filename}`
        or `/static/uploads/tenants/{restaurant_id}/{category}/{filename}` or `uploads/tenants/...`.
        Returns dict with restaurant_id, category, filename, visibility, key, or None.
        """
        if not url or not isinstance(url, str):
            return None
        trimmed = url.strip()
        if not trimmed or "\\" in trimmed or "\x00" in trimmed or StorageService.is_expiring_presigned_url(trimmed):
            return None
        parsed = urlparse(trimmed)
        raw_path = unquote(parsed.path or "")
        if ".." in raw_path.split("/") or "\\" in raw_path or "\x00" in raw_path:
            return None

        for prefix, expected_vis in (
            ("/api/v1/media/public/tenants/", "public"),
            ("/api/v1/media/private/tenants/", "private"),
            ("/static/uploads/tenants/", None),
        ):
            if raw_path.startswith(prefix):
                rest = raw_path[len(prefix):]
                parts = rest.split("/")
                if len(parts) != 3:
                    return None
                rid_str, category, filename = parts
                if not rid_str.isdigit() or category not in ALLOWED_TENANT_MEDIA_CATEGORIES:
                    return None
                if not filename or filename in (".", "..") or "/" in filename:
                    return None
                if expected_vis == "public" and category not in PUBLIC_MEDIA_CATEGORIES:
                    return None
                if expected_vis == "private" and category not in PRIVATE_MEDIA_CATEGORIES:
                    return None
                rid = int(rid_str)
                return {
                    "restaurant_id": rid,
                    "category": category,
                    "filename": filename,
                    "visibility": "private" if category in PRIVATE_MEDIA_CATEGORIES else "public",
                    "key": f"uploads/tenants/{rid}/{category}/{filename}",
                }
        return None

    @staticmethod
    def extract_tenant_key_from_url(url: Optional[str], expected_restaurant_id: int) -> Optional[str]:
        """
        Extract an object key strictly belonging to `uploads/tenants/{expected_restaurant_id}/...`.
        Supports local `/static/...`, canonical `/api/v1/media/{public|private}/...`, and R2/Tigris public URLs.
        Returns None for external URLs, presigned URLs, cross-tenant URLs, or malformed paths.
        """
        if not url or not isinstance(url, str):
            return None
        trimmed = url.strip()
        if not trimmed or "\\" in trimmed or "\x00" in trimmed or StorageService.is_expiring_presigned_url(trimmed):
            return None

        parsed_canonical = StorageService.parse_canonical_media_url(trimmed)
        if parsed_canonical:
            if parsed_canonical["restaurant_id"] != expected_restaurant_id:
                return None
            return parsed_canonical["key"]

        parsed = urlparse(trimmed)
        raw_path = unquote(parsed.path or "")
        if ".." in raw_path.split("/") or "\\" in raw_path or "\x00" in raw_path:
            return None

        tenant_prefix = f"uploads/tenants/{expected_restaurant_id}/"
        candidate_key: Optional[str] = None
        for base_candidate in (settings.S3_PUBLIC_BASE_URL, settings.TIGRIS_PUBLIC_BASE_URL):
            public_base = (base_candidate or "").strip().rstrip("/")
            if not public_base:
                continue
            pub_parsed = urlparse(public_base)
            pub_path = (pub_parsed.path or "").rstrip("/")
            path_after_base = raw_path
            if pub_path and raw_path.startswith(f"{pub_path}/"):
                path_after_base = raw_path[len(pub_path):]
            rel = path_after_base.lstrip("/")
            if (
                parsed.scheme
                and parsed.netloc
                and parsed.netloc.lower() == pub_parsed.netloc.lower()
                and rel.startswith(tenant_prefix)
            ):
                candidate_key = rel
                break

        if (
            not candidate_key
            and not (settings.S3_PUBLIC_BASE_URL or "").strip()
            and (settings.STORAGE_BACKEND or "").lower() == "s3"
            and settings.S3_BUCKET_NAME
        ):
            expected_aws_host = f"{settings.S3_BUCKET_NAME}.s3.{settings.S3_REGION}.amazonaws.com".lower()
            rel = raw_path.lstrip("/")
            if (
                parsed.scheme == "https"
                and parsed.netloc
                and parsed.netloc.lower() == expected_aws_host
                and rel.startswith(tenant_prefix)
            ):
                candidate_key = rel

        if not candidate_key:
            return None

        parts = candidate_key.split("/")
        if len(parts) < 5 or any(not part or part in (".", "..") for part in parts):
            return None
        return candidate_key

    def _resolve_local_path_for_key(self, key: str, folder: str = "feedback") -> Optional[Path]:
        static_root = Path(STATIC_DIR).resolve()
        if not key or "\\" in key or "\x00" in key:
            return None
        clean_key = key.lstrip("/")
        if clean_key.startswith("uploads/"):
            candidate = (static_root / clean_key).resolve()
        else:
            safe_folder = self._sanitize_folder(folder)
            filename = os.path.basename(clean_key)
            if not filename or filename in (".", ".."):
                return None
            candidate = (static_root / "uploads" / safe_folder / filename).resolve()

        if not candidate.is_relative_to(static_root):
            return None
        return candidate

    def _resolve_public_url(self, key: str) -> str:
        """
        Resolve a browser-accessible public URL for an S3/R2 object.
        Never exposes private R2 S3 API endpoints (r2.cloudflarestorage.com) to browsers.
        """
        public_base = (settings.S3_PUBLIC_BASE_URL or "").strip().rstrip("/")
        if public_base:
            if "r2.cloudflarestorage.com" in public_base.lower():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Media storage public URL configuration is invalid.",
                )
            return f"{public_base}/{key}"

        if settings.S3_ENDPOINT_URL:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Media storage public URL is not configured.",
            )

        return f"https://{settings.S3_BUCKET_NAME}.s3.{settings.S3_REGION}.amazonaws.com/{key}"

    async def _read_upload_bounded(self, file: UploadFile, max_size_bytes: int) -> bytes:
        """Read uploaded bytes in bounded chunks, aborting early if max_size_bytes is exceeded."""
        chunks = []
        total_bytes = 0
        max_mb = max(1, int(max_size_bytes / (1024 * 1024)))
        while True:
            chunk = await file.read(UPLOAD_READ_CHUNK_SIZE)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_size_bytes:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"File size exceeds maximum allowed limit of {max_mb}MB.",
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def validate_image_file(
        self,
        filename: str,
        content_type: str,
        content: bytes,
        max_size_bytes: int = DEFAULT_MAX_FILE_SIZE,
    ) -> str:
        """
        Validates extension, MIME type, size limit, and header magic bytes.
        Returns the sanitized file extension.
        """
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid file extension '{ext}'. Only JPEG, PNG, and WebP images are allowed.",
            )

        if content_type not in ALLOWED_IMAGE_MIME_TYPES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid MIME type '{content_type}'. Must be image/jpeg, image/png, or image/webp.",
            )

        if len(content) > max_size_bytes:
            max_mb = max(1, int(max_size_bytes / (1024 * 1024)))
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"File size exceeds maximum allowed limit of {max_mb}MB.",
            )

        # Magic Bytes Validation
        is_valid_magic = False
        if ext in [".jpg", ".jpeg"] and content.startswith(b"\xff\xd8\xff"):
            is_valid_magic = True
        elif ext == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n"):
            is_valid_magic = True
        elif ext == ".webp" and len(content) >= 12 and content.startswith(b"RIFF") and b"WEBP" in content[8:12]:
            is_valid_magic = True

        if not is_valid_magic:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Corrupted or invalid image header. File signature does not match image format.",
            )

        return ext

    async def save_image(
        self,
        file: UploadFile,
        folder: str = "feedback",
        prefix: str = "img",
        max_size_bytes: int = DEFAULT_MAX_FILE_SIZE,
    ) -> dict:
        """
        Reads, validates, and stores an uploaded image to S3/R2 or local persistent storage.
        Fails closed when S3/R2 is configured in production/staging or active at runtime.
        """
        safe_folder = self._sanitize_folder(folder)
        safe_prefix = self._sanitize_prefix(prefix)

        content = await self._read_upload_bounded(file, max_size_bytes)
        ext = self.validate_image_file(
            filename=file.filename or "",
            content_type=file.content_type or "",
            content=content,
            max_size_bytes=max_size_bytes,
        )

        unique_filename = f"{safe_prefix}_{uuid.uuid4().hex}{ext}"
        eff_backend = self._effective_backend()

        if eff_backend in CLOUD_BACKENDS:
            if not self.s3_client:
                logger.error("%s upload blocked: storage client is unavailable.", eff_backend)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Persistent media storage is temporarily unavailable.",
                )

            cfg = self._get_cloud_config(eff_backend)
            key = f"uploads/{safe_folder}/{unique_filename}"
            is_private = self._is_private_media_folder(safe_folder)
            cache_control = (
                PRIVATE_NO_STORE_CACHE_CONTROL
                if (eff_backend == "tigris" and is_private)
                else IMMUTABLE_CACHE_CONTROL
            )

            if eff_backend == "tigris":
                visibility_segment = "private" if is_private else "public"
                canonical_url = f"/api/v1/media/{visibility_segment}/{safe_folder}/{unique_filename}"
            else:
                canonical_url = self._resolve_public_url(key)

            try:
                put_kwargs = {
                    "Bucket": cfg["bucket"],
                    "Key": key,
                    "Body": content,
                    "ContentType": file.content_type,
                    "CacheControl": cache_control,
                }
                if eff_backend == "s3" and not cfg["endpoint_url"]:
                    put_kwargs["ACL"] = "public-read"
                self.s3_client.put_object(**put_kwargs)

                signed_url: Optional[str] = None
                if eff_backend == "tigris":
                    signed_url = self.generate_presigned_url(key)

                return {
                    "photo_url": canonical_url,
                    "signed_url": signed_url,
                    "visibility": "private" if is_private else "public",
                    "storage_backend": eff_backend,
                    "file_size_bytes": len(content),
                    "mime_type": file.content_type,
                    "key": key,
                }
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("%s upload failed (%s); failing closed.", eff_backend, type(exc).__name__)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Persistent media storage upload failed. Please try again later.",
                ) from None

        # Local storage (development or explicit STORAGE_BACKEND=local)
        static_root = Path(STATIC_DIR).resolve()
        local_dir = (static_root / "uploads" / safe_folder).resolve()
        if not local_dir.is_relative_to(static_root):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid storage path.")
        os.makedirs(local_dir, exist_ok=True)
        local_path = (local_dir / unique_filename).resolve()

        with open(local_path, "wb") as f:
            f.write(content)

        public_url = f"/static/uploads/{safe_folder}/{unique_filename}"
        return {
            "photo_url": public_url,
            "signed_url": None,
            "visibility": "private" if self._is_private_media_folder(safe_folder) else "public",
            "storage_backend": "local",
            "file_size_bytes": len(content),
            "mime_type": file.content_type,
            "key": f"uploads/{safe_folder}/{unique_filename}",
            "folder": safe_folder,
        }

    def get_file(self, key: str, folder: str = "feedback") -> Optional[bytes]:
        """Retrieves raw file bytes from Tigris, S3/R2, or local persistent storage."""
        eff_backend = self._effective_backend()

        if eff_backend in CLOUD_BACKENDS:
            if not self.s3_client:
                logger.error("%s retrieval failed: storage client unavailable.", eff_backend)
                return None
            cfg = self._get_cloud_config(eff_backend)
            try:
                response = self.s3_client.get_object(Bucket=cfg["bucket"], Key=key)
                return response["Body"].read()
            except Exception as exc:
                logger.error("%s get_object error (%s).", eff_backend, type(exc).__name__)
                return None

        local_path = self._resolve_local_path_for_key(key, folder=folder)
        if local_path and local_path.exists():
            with open(local_path, "rb") as f:
                return f.read()
        return None

    def delete_file(self, key: str, folder: str = "feedback") -> bool:
        """Deletes a file from Tigris, S3/R2, or local persistent storage without leaking secrets."""
        # Guard against third-party logging.config.fileConfig (e.g. Alembic) disabling existing loggers
        logger.disabled = False
        eff_backend = self._effective_backend()
        tenant_id, category = self.extract_tenant_key_metadata(key)
        log_context = f"tenant_id={tenant_id} category={category or folder} key={key}"

        if eff_backend in CLOUD_BACKENDS:
            if not self.s3_client:
                logger.error("%s delete failed: storage client unavailable (%s).", eff_backend, log_context)
                return False
            cfg = self._get_cloud_config(eff_backend)
            try:
                self.s3_client.delete_object(Bucket=cfg["bucket"], Key=key)
                return True
            except Exception as exc:
                logger.error("%s delete_object error (%s; %s).", eff_backend, type(exc).__name__, log_context)
                return False

        local_path = self._resolve_local_path_for_key(key, folder=folder)
        if local_path and local_path.exists():
            try:
                os.remove(local_path)
                return True
            except OSError as exc:
                logger.error("Local media delete error (%s; %s).", type(exc).__name__, log_context)
                return False
        logger.warning("Local media delete skipped: object not found (%s).", log_context)
        return False

    def generate_presigned_url(
        self,
        key: str,
        expires_in: Optional[int] = None,
        expected_restaurant_id: Optional[int] = None,
    ) -> str:
        """Generate a short-lived S3/R2/Tigris presigned GET URL for object access."""
        if not key or "\\" in key or "\x00" in key:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid storage key.")
        clean_key = key.lstrip("/")
        if ".." in clean_key.split("/") or not clean_key.startswith("uploads/"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid storage key.")
        if expected_restaurant_id is not None:
            expected_prefix = f"uploads/tenants/{expected_restaurant_id}/"
            if not clean_key.startswith(expected_prefix):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cross-tenant storage key access forbidden.",
                )

        ttl = settings.S3_PRESIGNED_URL_EXPIRY_SECONDS if expires_in is None else expires_in
        if ttl < 60 or ttl > 604800:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Presigned URL expiry must be between 60 and 604800 seconds.",
            )

        eff_backend = self._effective_backend()
        if eff_backend not in CLOUD_BACKENDS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Presigned URLs require S3/R2 or Tigris storage backend.",
            )
        if not self.s3_client:
            logger.error("%s presigned URL blocked: storage client is unavailable.", eff_backend)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Persistent media storage is temporarily unavailable.",
            )

        cfg = self._get_cloud_config(eff_backend)
        try:
            return self.s3_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": cfg["bucket"], "Key": clean_key},
                ExpiresIn=ttl,
            )
        except Exception as exc:
            logger.error("%s generate_presigned_url error (%s).", eff_backend, type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Could not generate presigned media URL.",
            ) from None

    def resolve_delivery_url(
        self,
        url: Optional[str],
        *,
        expected_restaurant_id: int,
        expires_in: Optional[int] = None,
    ) -> Optional[str]:
        """Resolve a non-expiring DB URL into a fresh presigned URL when Tigris is active."""
        if not url:
            return None
        key = self.extract_tenant_key_from_url(url, expected_restaurant_id=expected_restaurant_id)
        if not key:
            return None
        if self._effective_backend() == "tigris":
            return self.generate_presigned_url(
                key,
                expires_in=expires_in,
                expected_restaurant_id=expected_restaurant_id,
            )
        return url

    def delete_tenant_media_by_url(self, url: Optional[str], restaurant_id: int) -> bool:
        """Safely delete stored media only if its URL resolves inside the owning tenant's prefix."""
        key = self.extract_tenant_key_from_url(url, expected_restaurant_id=restaurant_id)
        if not key:
            if url and isinstance(url, str) and url.strip():
                logger.warning(
                    "Skipped remote media deletion: URL did not resolve inside tenant_id=%s prefix.",
                    restaurant_id,
                )
            return False
        return self.delete_file(key)


storage_service = StorageService()
