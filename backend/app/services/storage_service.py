import os
import re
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

# Local static base directory
STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "static")


class StorageService:
    def __init__(self):
        self.backend = (settings.STORAGE_BACKEND or "local").lower()
        self.s3_client = None
        self._s3_init_failed = False

        if self.backend == "s3":
            strict_mode = (settings.ENVIRONMENT or "").lower() in ("production", "staging")
            has_core_creds = bool(
                settings.S3_BUCKET_NAME
                and settings.S3_ACCESS_KEY_ID
                and settings.S3_SECRET_ACCESS_KEY
                and settings.S3_REGION
                and (not strict_mode or (settings.S3_ENDPOINT_URL and settings.S3_PUBLIC_BASE_URL))
            )
            if not has_core_creds:
                self._s3_init_failed = True
                if strict_mode:
                    logger.error("STORAGE_BACKEND is 's3' in %s with incomplete R2/S3 settings; failing closed.", settings.ENVIRONMENT)
                else:
                    logger.warning("STORAGE_BACKEND is 's3' but required S3 settings are missing. Falling back to local storage in %s.", settings.ENVIRONMENT)
                    self.backend = "local"
            else:
                try:
                    import boto3

                    client_kwargs = {
                        "aws_access_key_id": settings.S3_ACCESS_KEY_ID,
                        "aws_secret_access_key": settings.S3_SECRET_ACCESS_KEY,
                    }
                    if settings.S3_ENDPOINT_URL:
                        client_kwargs["endpoint_url"] = settings.S3_ENDPOINT_URL
                    if settings.S3_REGION:
                        client_kwargs["region_name"] = settings.S3_REGION
                    if BotocoreConfig is not None:
                        client_kwargs["config"] = BotocoreConfig(signature_version="s3v4")

                    self.s3_client = boto3.client("s3", **client_kwargs)
                    logger.info("S3 / Cloudflare R2 client initialized successfully.")
                except Exception as exc:
                    self._s3_init_failed = True
                    logger.error("Failed to initialize S3/R2 storage client (%s).", type(exc).__name__)
                    if strict_mode:
                        self.s3_client = None
                    else:
                        self.backend = "local"

    @staticmethod
    def _is_strict_environment() -> bool:
        return (settings.ENVIRONMENT or "").lower() in ("production", "staging")

    def is_s3_active(self) -> bool:
        configured_backend = (settings.STORAGE_BACKEND or self.backend or "local").lower()
        return self.backend == "s3" or (self._is_strict_environment() and configured_backend == "s3")

    def is_ready(self) -> bool:
        """Return True when active storage backend is initialized and able to serve media requests."""
        if self.is_s3_active():
            if not self.s3_client:
                return False
            if self._is_strict_environment():
                public_base = (settings.S3_PUBLIC_BASE_URL or "").strip().lower()
                if not public_base or "r2.cloudflarestorage.com" in public_base:
                    return False
                if not (settings.S3_BUCKET_NAME and settings.S3_ENDPOINT_URL):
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
    def extract_tenant_key_from_url(url: Optional[str], expected_restaurant_id: int) -> Optional[str]:
        """
        Extract an object key strictly belonging to `uploads/tenants/{expected_restaurant_id}/...`.
        Returns None for external URLs, cross-tenant URLs, or malformed paths.
        """
        if not url or not isinstance(url, str):
            return None
        trimmed = url.strip()
        if not trimmed or "\\" in trimmed or "\x00" in trimmed:
            return None

        parsed = urlparse(trimmed)
        raw_path = unquote(parsed.path or "")
        if ".." in raw_path.split("/") or "\\" in raw_path or "\x00" in raw_path:
            return None

        tenant_prefix = f"uploads/tenants/{expected_restaurant_id}/"
        candidate_key: Optional[str] = None
        if raw_path.startswith("/static/"):
            rel = raw_path[len("/static/"):]
            if rel.startswith(tenant_prefix):
                candidate_key = rel
        else:
            public_base = (settings.S3_PUBLIC_BASE_URL or "").strip().rstrip("/")
            if public_base:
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
            elif (settings.STORAGE_BACKEND or "").lower() == "s3" and settings.S3_BUCKET_NAME:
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
        configured_backend = (settings.STORAGE_BACKEND or self.backend or "local").lower()
        strict_mode = self._is_strict_environment()

        if self.backend == "s3" or (strict_mode and configured_backend == "s3"):
            if not self.s3_client:
                logger.error("S3/R2 upload blocked: storage client is unavailable.")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Persistent media storage is temporarily unavailable.",
                )

            key = f"uploads/{safe_folder}/{unique_filename}"
            public_url = self._resolve_public_url(key)

            try:
                put_kwargs = {
                    "Bucket": settings.S3_BUCKET_NAME,
                    "Key": key,
                    "Body": content,
                    "ContentType": file.content_type,
                    "CacheControl": IMMUTABLE_CACHE_CONTROL,
                }
                if not settings.S3_ENDPOINT_URL:
                    put_kwargs["ACL"] = "public-read"
                self.s3_client.put_object(**put_kwargs)

                return {
                    "photo_url": public_url,
                    "storage_backend": "s3",
                    "file_size_bytes": len(content),
                    "mime_type": file.content_type,
                    "key": key,
                }
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("S3/R2 upload failed (%s); failing closed.", type(exc).__name__)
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
            "storage_backend": "local",
            "file_size_bytes": len(content),
            "mime_type": file.content_type,
            "key": f"uploads/{safe_folder}/{unique_filename}",
            "folder": safe_folder,
        }

    def get_file(self, key: str, folder: str = "feedback") -> Optional[bytes]:
        """Retrieves raw file bytes from S3/R2 or local persistent storage."""
        configured_backend = (settings.STORAGE_BACKEND or self.backend or "local").lower()
        strict_mode = self._is_strict_environment()

        if self.backend == "s3" or (strict_mode and configured_backend == "s3"):
            if not self.s3_client:
                logger.error("S3/R2 retrieval failed: storage client unavailable.")
                return None
            try:
                response = self.s3_client.get_object(Bucket=settings.S3_BUCKET_NAME, Key=key)
                return response["Body"].read()
            except Exception as exc:
                logger.error("S3/R2 get_object error (%s).", type(exc).__name__)
                return None

        local_path = self._resolve_local_path_for_key(key, folder=folder)
        if local_path and local_path.exists():
            with open(local_path, "rb") as f:
                return f.read()
        return None

    def delete_file(self, key: str, folder: str = "feedback") -> bool:
        """Deletes a file from S3/R2 or local persistent storage."""
        configured_backend = (settings.STORAGE_BACKEND or self.backend or "local").lower()
        strict_mode = self._is_strict_environment()

        if self.backend == "s3" or (strict_mode and configured_backend == "s3"):
            if not self.s3_client:
                logger.error("S3/R2 delete failed: storage client unavailable.")
                return False
            try:
                self.s3_client.delete_object(Bucket=settings.S3_BUCKET_NAME, Key=key)
                return True
            except Exception as exc:
                logger.error("S3/R2 delete_object error (%s).", type(exc).__name__)
                return False

        local_path = self._resolve_local_path_for_key(key, folder=folder)
        if local_path and local_path.exists():
            try:
                os.remove(local_path)
                return True
            except OSError as exc:
                logger.error("Local media delete error (%s).", type(exc).__name__)
                return False
        return False

    def generate_presigned_url(
        self,
        key: str,
        expires_in: Optional[int] = None,
        expected_restaurant_id: Optional[int] = None,
    ) -> str:
        """Generate a short-lived S3/R2 presigned GET URL for private object access."""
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

        if not self.is_s3_active():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Presigned URLs require S3/R2 storage backend.",
            )
        if not self.s3_client:
            logger.error("S3/R2 presigned URL blocked: storage client is unavailable.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Persistent media storage is temporarily unavailable.",
            )

        try:
            return self.s3_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": settings.S3_BUCKET_NAME, "Key": clean_key},
                ExpiresIn=ttl,
            )
        except Exception as exc:
            logger.error("S3/R2 generate_presigned_url error (%s).", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Could not generate presigned media URL.",
            ) from None

    def delete_tenant_media_by_url(self, url: Optional[str], restaurant_id: int) -> bool:
        """Safely delete stored media only if its URL resolves inside the owning tenant's prefix."""
        key = self.extract_tenant_key_from_url(url, expected_restaurant_id=restaurant_id)
        if not key:
            return False
        return self.delete_file(key)


storage_service = StorageService()
