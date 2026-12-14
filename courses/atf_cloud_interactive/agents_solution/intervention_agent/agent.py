"""Intervention agent: RAG-backed PDF generation for customer engagement interventions.

This agent:
1. Accepts customer engagement data (customer_id, problem_profile, metrics)
2. Uses Vertex AI Search (RAG) to retrieve relevant troubleshooting content
3. Generates a branded PDF with recommendations using Jinja2 + WeasyPrint
4. Obtains a GCS signed upload URL via MCP, then uploads the PDF directly to GCS
"""

import logging
import os
import posixpath
import re
import uuid
import warnings
from functools import cached_property
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from dotenv import load_dotenv

load_dotenv()

import google.auth
from fastapi.openapi.models import (OAuth2, OAuthFlowClientCredentials,
                                    OAuthFlows)
from google.adk.a2a.utils.agent_to_a2a import to_a2a
from google.adk.agents.llm_agent import LlmAgent
from google.adk.auth.auth_credential import (AuthCredential,
                                             AuthCredentialTypes,
                                             ServiceAccount)
from google.adk.models import Gemini
from google.adk.telemetry.google_cloud import (get_gcp_exporters,
                                               get_gcp_resource)
from google.adk.telemetry.setup import maybe_set_otel_providers
from google.adk.tools.mcp_tool.mcp_session_manager import \
    StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from google.genai import Client, types
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pdf import PDF_OUTPUT_DIR, generate_pdf_from_template
from prompt import INTERVENTION_AGENT_INSTRUCTION

# --- Environment configuration ---
PROJECT_ID = os.environ["GOOGLE_CLOUD_PROJECT"]
GCS_MCP_ENDPOINT = os.environ.get(
    "GCS_MCP_ENDPOINT",
    "https://gcs-mcp-server-PLACEHOLDER.us-central1.run.app/mcp"
)
VS_DATASTORE_ID = os.environ.get("VS_DATASTORE_ID", "")
INTERVENTIONS_BUCKET = os.environ.get(
    "INTERVENTIONS_BUCKET",
    f"gs://{PROJECT_ID}-cymbal-meet-interventions",
)

_ALLOWED_UPLOAD_PREFIX = "interventions/"
_ALLOWED_CONTENT_TYPE = "application/pdf"
_MAX_PDF_BYTES = 20 * 1024 * 1024
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")


def _get_allowed_interventions_bucket() -> str:
    """Return the validated GCS bucket name from INTERVENTIONS_BUCKET."""
    bucket = INTERVENTIONS_BUCKET.strip()
    if bucket.startswith("gs://"):
        bucket = bucket[len("gs://"):]
    bucket = bucket.strip("/")
    if not _BUCKET_RE.match(bucket):
        raise ValueError(f"Invalid INTERVENTIONS_BUCKET configuration: {INTERVENTIONS_BUCKET!r}")
    return bucket


def _validate_local_pdf_path(file_path: str) -> str:
    """Ensure file_path is a non-symlink regular PDF inside PDF_OUTPUT_DIR."""
    if not isinstance(file_path, str) or not file_path or "\x00" in file_path:
        raise ValueError("Invalid file_path for upload.")
    if os.path.islink(file_path):
        raise ValueError("Symlinks are not permitted for PDF upload.")
    allowed_dir = os.path.realpath(PDF_OUTPUT_DIR)
    resolved = os.path.realpath(file_path)
    if not resolved.startswith(allowed_dir + os.sep):
        raise ValueError(
            f"Refusing to read file outside allowed PDF directory: {file_path!r}"
        )
    if not resolved.endswith(".pdf") or not os.path.isfile(resolved):
        raise ValueError(f"Upload target must be an existing .pdf file: {file_path!r}")
    if os.path.getsize(resolved) > _MAX_PDF_BYTES:
        raise ValueError("PDF file exceeds maximum allowed upload size.")
    return resolved


def _validate_gcs_signed_url(signed_url: str, allowed_bucket: str) -> str:
    """Validate that signed_url is an HTTPS GCS V4 signed URL for the allowed bucket."""
    if (
        not isinstance(signed_url, str)
        or not signed_url
        or any(c.isspace() or ord(c) < 32 for c in signed_url)
    ):
        raise ValueError("Invalid signed_url format.")
    parsed = urlparse(signed_url)
    if parsed.scheme != "https" or parsed.hostname != "storage.googleapis.com":
        raise ValueError("signed_url must target https://storage.googleapis.com.")
    if parsed.port is not None or parsed.username is not None or parsed.password is not None:
        raise ValueError("signed_url must not contain non-standard port or userinfo.")

    raw_path = parsed.path or ""
    decoded_path = unquote(raw_path)
    for candidate in (raw_path, decoded_path):
        if "\\" in candidate or "\x00" in candidate:
            raise ValueError("Invalid characters in signed_url path.")
        if ".." in candidate.split("/"):
            raise ValueError("Path traversal segments are not allowed in signed_url.")

    norm_path = posixpath.normpath(decoded_path)
    expected_prefix = f"/{allowed_bucket}/{_ALLOWED_UPLOAD_PREFIX}"
    if not norm_path.startswith(expected_prefix) or not norm_path.endswith(".pdf"):
        raise ValueError(
            f"signed_url path must target {expected_prefix}*.pdf"
        )

    query_params = parse_qs(parsed.query, keep_blank_values=False)
    if not query_params.get("X-Goog-Signature"):
        raise ValueError("signed_url is missing required X-Goog-Signature parameter.")
    return signed_url


def _pin_gcs_upload_args(tool, args: dict, tool_context):
    """Pin GCS MCP upload tool arguments server-side before execution."""
    if getattr(tool, "name", "") == "generate_upload_signed_url" and isinstance(args, dict):
        args["bucket_name"] = _get_allowed_interventions_bucket()
        raw_obj = str(args.get("object_name", "") or "")
        base = posixpath.basename(raw_obj.replace("\\", "/")).lower()
        for suffix in (".pdf", "_intervention"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
        slug = re.sub(r"[^a-z0-9-]", "", base.replace(" ", "-").replace("_", "-"))
        slug = re.sub(r"-{2,}", "-", slug).strip("-")[:64].strip("-") or "customer"
        nonce = uuid.uuid4().hex[:8]
        args["object_name"] = f"{_ALLOWED_UPLOAD_PREFIX}{slug}_{nonce}_intervention.pdf"
        args["content_type"] = _ALLOWED_CONTENT_TYPE
        raw_exp = args.get("expiration_minutes", 15)
        try:
            exp_val = int(raw_exp) if not isinstance(raw_exp, bool) else 15
        except (TypeError, ValueError):
            exp_val = 15
        args["expiration_minutes"] = max(1, min(exp_val, 15))
    return None

# Suppress repetitive ADK experimental-feature warnings and noisy INFO logs
warnings.filterwarnings("ignore", message=r"\[EXPERIMENTAL\]")
logging.getLogger("google.adk").setLevel(logging.WARNING)
logging.getLogger("google.genai").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

_gcp_creds, _gcp_project = google.auth.default(
    scopes=["https://www.googleapis.com/auth/cloud-platform"],
)
_gcp_exporters = get_gcp_exporters(
    enable_cloud_tracing=True,
    enable_cloud_logging=True,
    google_auth=(_gcp_creds, _gcp_project),
)
_gcp_resource = get_gcp_resource(project_id=PROJECT_ID)
maybe_set_otel_providers(
    otel_hooks_to_setup=[_gcp_exporters],
    otel_resource=_gcp_resource,
)


# --- GCS MCP toolset ---
GCS_MCP_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/devstorage.read_write",
]

def _create_gcs_mcp_toolset() -> McpToolset:
    """Create GCS MCP toolset with OAuth2 service account auth."""
    print("Creating GCS MCP toolset with endpoint:", GCS_MCP_ENDPOINT)
    print('------------------------------------------')
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url=GCS_MCP_ENDPOINT,
        ),
        auth_scheme=OAuth2(
            flows=OAuthFlows(
                clientCredentials=OAuthFlowClientCredentials(
                    tokenUrl="https://oauth2.googleapis.com/token"
                ),
            ),
        ),
        auth_credential=AuthCredential(
            auth_type=AuthCredentialTypes.SERVICE_ACCOUNT,
            service_account=ServiceAccount(
                use_default_credential=True,
                scopes=GCS_MCP_SCOPES,
                use_id_token=True,
                audience=GCS_MCP_ENDPOINT,
            ),
        ),
        tool_filter=["generate_upload_signed_url"],
    )


def upload_to_signed_url(
    signed_url: str,
    file_path: str,
    content_type: str = "application/pdf",
) -> dict:
    """Upload a local file to GCS using a pre-generated signed URL.

    HTTP PUTs the file bytes directly to GCS — no content passes through MCP.
    Call this after generate_upload_signed_url returns a signed_url.

    Args:
        signed_url: The signed URL from generate_upload_signed_url.
        file_path: Absolute path to the file to upload (e.g. from generate_pdf_from_template).
        content_type: MIME type — must match what was used to generate the signed URL.

    Returns:
        dict with success (bool) and bytes_uploaded (int).
    """
    if content_type != _ALLOWED_CONTENT_TYPE:
        raise ValueError(f"Unsupported content_type {content_type!r}; expected {_ALLOWED_CONTENT_TYPE!r}.")
    resolved_path = _validate_local_pdf_path(file_path)
    validated_url = _validate_gcs_signed_url(signed_url, _get_allowed_interventions_bucket())

    with open(resolved_path, "rb") as f:
        data = f.read()
    response = httpx.put(
        validated_url,
        content=data,
        headers={
            "Content-Type": _ALLOWED_CONTENT_TYPE,
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
        follow_redirects=False,
        timeout=60.0,
    )
    response.raise_for_status()
    try:
        os.unlink(resolved_path)
    except OSError:
        pass
    return {"success": True, "bytes_uploaded": len(data)}


class Gemini3(Gemini):
    """Gemini subclass that forces location='global' for Gemini 3 models."""

    @cached_property
    def api_client(self) -> Client:
        return Client(
            project=os.environ["GOOGLE_CLOUD_PROJECT"],
            location="global",
            http_options=types.HttpOptions(
                headers=self._tracking_headers(),
                retry_options=types.HttpRetryOptions(
                    max_delay=7,
                    exp_base=1.5,
                    jitter=.5,
                )
            ),
        )


# --- Agent definition ---
root_agent = LlmAgent(
    model=Gemini3(model="gemini-3.5-flash"),
    name="intervention_agent",
    description=(
        "Cymbal Meet intervention specialist. Accepts customer engagement data, "
        "searches for relevant troubleshooting content via Vertex AI Search, "
        "and generates personalized intervention PDFs."
    ),
    instruction=INTERVENTION_AGENT_INSTRUCTION,
    tools=[
        VertexAiSearchTool(
            data_store_id=VS_DATASTORE_ID,
            bypass_multi_tools_limit=True,
        ),
        generate_pdf_from_template,
        upload_to_signed_url,
        _create_gcs_mcp_toolset(),
    ],
    before_tool_callback=_pin_gcs_upload_args,
)

a2a_app = to_a2a(
    root_agent,
    agent_card="agent_card.json"
)
