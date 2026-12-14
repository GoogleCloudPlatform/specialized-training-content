"""GCS MCP Server — Cloud Run deployment.

A lightweight MCP server that exposes Google Cloud Storage operations
as tools over Streamable HTTP. Deployed to Cloud Run, called by the
Intervention Agent to read/list objects and generate signed URLs for
direct uploads and downloads (bypassing the MCP layer for file content).

Endpoint: /mcp (Streamable HTTP transport)
"""

import datetime
import os
import posixpath
import re

import google.auth
import google.auth.transport.requests
import uvicorn
from fastmcp import FastMCP
from google.cloud import storage
from starlette.middleware.cors import CORSMiddleware

mcp = FastMCP("GCS Storage")

client = storage.Client()

MAX_UPLOAD_EXPIRATION_MINUTES = 15
MAX_DOWNLOAD_EXPIRATION_MINUTES = 60
ALLOWED_UPLOAD_CONTENT_TYPES = frozenset({"application/pdf"})
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")

# Credentials for signed URL generation (requires service account on Cloud Run).
# The service account must have iam.serviceAccounts.signBlob on itself
# (granted via roles/iam.serviceAccountTokenCreator on the SA resource).
_credentials, _ = google.auth.default()
_auth_request = google.auth.transport.requests.Request()


def _refresh_credentials():
    """Refresh credentials to ensure a valid access token for signing."""
    _credentials.refresh(_auth_request)


def _parse_bucket_list(env_var: str) -> set[str]:
    """Parse a comma-, semicolon-, or whitespace-separated bucket allowlist."""
    raw = os.getenv(env_var, "")
    buckets: set[str] = set()
    for token in re.split(r"[,;\s]+", raw):
        cleaned = token.strip()
        if cleaned.startswith("gs://"):
            cleaned = cleaned[len("gs://"):]
        cleaned = cleaned.strip("/")
        if cleaned and _BUCKET_RE.match(cleaned):
            buckets.add(cleaned)
    return buckets


def _get_allowed_upload_buckets() -> set[str]:
    """Return allowed destination buckets for upload signed URLs (fail-closed)."""
    return _parse_bucket_list("ALLOWED_UPLOAD_BUCKETS")


def _get_allowed_read_buckets() -> set[str]:
    """Return allowed buckets for read/list/download operations (fail-closed)."""
    return _parse_bucket_list("ALLOWED_READ_BUCKETS") | _get_allowed_upload_buckets()


def _get_allowed_upload_prefix() -> str:
    """Return the required object prefix for upload signed URLs."""
    return os.getenv("ALLOWED_UPLOAD_PREFIX", "interventions/").lstrip("/")


def _validate_bucket(bucket_name: str, allowed_buckets: set[str], operation: str) -> str:
    """Validate bucket_name against an explicit allowlist (fail-closed)."""
    if not isinstance(bucket_name, str) or not bucket_name.strip():
        raise ValueError("bucket_name must be a non-empty string.")
    cleaned = bucket_name.strip()
    if cleaned.startswith("gs://"):
        cleaned = cleaned[len("gs://"):]
    cleaned = cleaned.strip("/")
    if not allowed_buckets:
        raise ValueError(
            f"Bucket allowlist is not configured for {operation}; refusing request."
        )
    if cleaned not in allowed_buckets:
        raise ValueError(
            f"Bucket {cleaned!r} is not permitted for {operation}."
        )
    return cleaned


def _validate_object_name(object_name: str, required_prefix: str = "") -> str:
    """Validate object_name against traversal and enforce optional prefix."""
    if (
        not isinstance(object_name, str)
        or not object_name
        or "\x00" in object_name
        or "\\" in object_name
    ):
        raise ValueError("Invalid object_name.")
    if object_name.startswith("/"):
        raise ValueError("object_name must not start with '/'.")
    segments = object_name.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise ValueError("object_name must not contain empty or traversal segments.")
    normalized = posixpath.normpath(object_name)
    if normalized != object_name or normalized.startswith(".."):
        raise ValueError("object_name failed path normalization.")
    if required_prefix and not object_name.startswith(required_prefix):
        raise ValueError(
            f"object_name must start with required prefix {required_prefix!r}."
        )
    return object_name


def _validate_prefix(prefix: str) -> str:
    """Validate an optional GCS listing prefix."""
    if not isinstance(prefix, str) or "\x00" in prefix or "\\" in prefix:
        raise ValueError("Invalid prefix.")
    if prefix.startswith("/"):
        raise ValueError("prefix must not start with '/'.")
    if ".." in prefix.split("/"):
        raise ValueError("prefix must not contain '..' segments.")
    return prefix


def _clamp_expiration(expiration_minutes: int, max_minutes: int) -> int:
    """Clamp signed URL expiration minutes to [1, max_minutes]."""
    if isinstance(expiration_minutes, bool) or not isinstance(expiration_minutes, int):
        raise ValueError("expiration_minutes must be an integer.")
    return max(1, min(expiration_minutes, max_minutes))


@mcp.tool
def list_objects(bucket_name: str, prefix: str = "") -> dict:
    """List objects in an allowlisted GCS bucket, optionally filtered by prefix.

    Args:
        bucket_name: The GCS bucket name (without gs:// prefix).
        prefix: Only return objects whose names begin with this prefix.
                Use 'customer_id/' to list a specific customer's files.
    """
    bucket = _validate_bucket(bucket_name, _get_allowed_read_buckets(), "list_objects")
    safe_prefix = _validate_prefix(prefix)
    blobs = client.list_blobs(bucket, prefix=safe_prefix)
    objects = [
        {"name": b.name, "size": b.size, "content_type": b.content_type}
        for b in blobs
    ]
    return {"bucket": bucket, "prefix": safe_prefix, "count": len(objects), "objects": objects}


@mcp.tool
def read_object(bucket_name: str, object_name: str) -> dict:
    """Read the content of an allowlisted GCS object as text.

    Suitable for small text files only. For binary files (PDFs, images),
    use generate_download_signed_url instead to avoid passing content
    through the MCP layer.

    Args:
        bucket_name: The GCS bucket name (without gs:// prefix).
        object_name: Full object path within the bucket (e.g. 'config/settings.json').
    """
    bucket = _validate_bucket(bucket_name, _get_allowed_read_buckets(), "read_object")
    safe_object = _validate_object_name(object_name)
    blob = client.bucket(bucket).blob(safe_object)
    content = blob.download_as_text()
    return {
        "bucket": bucket,
        "object": safe_object,
        "content_type": blob.content_type,
        "size": blob.size,
        "content": content,
    }


@mcp.tool
def generate_upload_signed_url(
    bucket_name: str,
    object_name: str,
    content_type: str = "application/pdf",
    expiration_minutes: int = 15,
) -> dict:
    """Generate a V4 signed URL for uploading a file directly to an allowlisted GCS bucket.

    Use this for binary file uploads (PDFs) instead of passing
    file content through the MCP layer. The caller should HTTP PUT the
    file bytes to the returned signed_url with a matching Content-Type header.

    Args:
        bucket_name: The GCS bucket name (without gs:// prefix).
        object_name: Full object path under the upload prefix (e.g. 'interventions/customer_123.pdf').
        content_type: MIME type of the file to upload (default 'application/pdf').
        expiration_minutes: URL validity in minutes (default 15, max 15 for V4).

    Returns:
        dict with signed_url (PUT to this), method, content_type, gs_uri,
        public_url, and expires_in_minutes.
    """
    bucket = _validate_bucket(
        bucket_name, _get_allowed_upload_buckets(), "generate_upload_signed_url"
    )
    safe_object = _validate_object_name(
        object_name, required_prefix=_get_allowed_upload_prefix()
    )
    if content_type not in ALLOWED_UPLOAD_CONTENT_TYPES:
        raise ValueError(
            f"Unsupported content_type {content_type!r}; permitted: {sorted(ALLOWED_UPLOAD_CONTENT_TYPES)}"
        )
    clamped_expiration = _clamp_expiration(
        expiration_minutes, MAX_UPLOAD_EXPIRATION_MINUTES
    )

    _refresh_credentials()
    blob = client.bucket(bucket).blob(safe_object)
    signed_url = blob.generate_signed_url(
        version="v4",
        expiration=datetime.timedelta(minutes=clamped_expiration),
        method="PUT",
        content_type=content_type,
        service_account_email=_credentials.service_account_email,
        access_token=_credentials.token,
    )
    return {
        "signed_url": signed_url,
        "method": "PUT",
        "content_type": content_type,
        "gs_uri": f"gs://{bucket}/{safe_object}",
        "public_url": f"https://storage.googleapis.com/{bucket}/{safe_object}",
        "expires_in_minutes": clamped_expiration,
    }


@mcp.tool
def generate_download_signed_url(
    bucket_name: str,
    object_name: str,
    expiration_minutes: int = 60,
) -> dict:
    """Generate a V4 signed URL for downloading an allowlisted GCS object directly.

    Use this for binary file downloads (PDFs, images) instead of read_object,
    to avoid passing file content through the MCP layer.

    Args:
        bucket_name: The GCS bucket name (without gs:// prefix).
        object_name: Full object path (e.g. 'interventions/customer_123.pdf').
        expiration_minutes: URL validity in minutes (default 60, max 60 for V4).

    Returns:
        dict with signed_url (GET this), method, gs_uri, and expires_in_minutes.
    """
    bucket = _validate_bucket(
        bucket_name, _get_allowed_read_buckets(), "generate_download_signed_url"
    )
    safe_object = _validate_object_name(object_name)
    clamped_expiration = _clamp_expiration(
        expiration_minutes, MAX_DOWNLOAD_EXPIRATION_MINUTES
    )

    _refresh_credentials()
    blob = client.bucket(bucket).blob(safe_object)
    signed_url = blob.generate_signed_url(
        version="v4",
        expiration=datetime.timedelta(minutes=clamped_expiration),
        method="GET",
        service_account_email=_credentials.service_account_email,
        access_token=_credentials.token,
    )
    return {
        "signed_url": signed_url,
        "method": "GET",
        "gs_uri": f"gs://{bucket}/{safe_object}",
        "expires_in_minutes": clamped_expiration,
    }


if __name__ == "__main__":
    raw_origins = os.getenv("ALLOWED_ORIGINS", "")
    allowed_origins = [
        o.strip() for o in re.split(r"[,;\s]+", raw_origins) if o.strip() and o.strip() != "*"
    ] or ["http://localhost:6274", "http://127.0.0.1:6274", "http://localhost:9000"]
    app = mcp.http_app(transport="streamable-http")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
