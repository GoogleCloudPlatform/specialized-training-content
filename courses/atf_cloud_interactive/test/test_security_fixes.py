"""Security unit tests for courses/atf_cloud_interactive (b/585277464, b/585277739, b/585277793, b/586645447)."""

import importlib.util
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from html import escape as html_escape
from pathlib import Path
from unittest import mock

COURSE_ROOT = Path(__file__).resolve().parents[1]
AGENT_VARIANTS = ("agents_solution", "agents")


@contextmanager
def _temp_sys_modules(overrides: dict):
    """Temporarily inject stub modules into sys.modules and restore afterward."""
    saved = {}
    added = []
    for name, mod in overrides.items():
        if name in sys.modules:
            saved[name] = sys.modules[name]
        else:
            added.append(name)
        sys.modules[name] = mod
    try:
        yield
    finally:
        for name in added:
            sys.modules.pop(name, None)
        for name, mod in saved.items():
            sys.modules[name] = mod


def _load_module_from_path(module_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _build_jinja2_stub():
    jinja2_mod = types.ModuleType("jinja2")

    class StubTemplate:
        def __init__(self, source: str, autoescape: bool = False):
            self.source = source
            self.autoescape = autoescape

        def render(self, **ctx) -> str:
            rendered = self.source
            # Handle the metrics loop in PDF_TEMPLATE
            loop_re = re.compile(
                r"\{% for label, value in metrics %\}(.*?)\{% endfor %\}",
                re.DOTALL,
            )

            def _render_loop(match):
                body = match.group(1)
                chunks = []
                for label, value in ctx.get("metrics", []):
                    item = body.replace(
                        "{{ value }}",
                        html_escape(str(value), quote=True) if self.autoescape else str(value),
                    ).replace(
                        "{{ label }}",
                        html_escape(str(label), quote=True) if self.autoescape else str(label),
                    )
                    chunks.append(item)
                return "".join(chunks)

            rendered = loop_re.sub(_render_loop, rendered)

            def _replace_var(match):
                expr = match.group(1).strip()
                if expr.endswith("| safe"):
                    key = expr[:-len("| safe")].strip()
                    return str(ctx.get(key, ""))
                val = str(ctx.get(expr, ""))
                return html_escape(val, quote=True) if self.autoescape else val

            return re.sub(r"\{\{\s*([^}]+?)\s*\}\}", _replace_var, rendered)

    class StubEnvironment:
        def __init__(self, autoescape: bool = False, **kwargs):
            self.autoescape = autoescape

        def from_string(self, source: str):
            return StubTemplate(source, autoescape=self.autoescape)

    jinja2_mod.Environment = StubEnvironment
    jinja2_mod.Template = StubTemplate
    return jinja2_mod


def _load_pdf_module(variant: str):
    pdf_path = COURSE_ROOT / variant / "intervention_agent" / "pdf.py"
    overrides = {}
    if "jinja2" not in sys.modules:
        try:
            import jinja2  # noqa: F401
        except ImportError:
            overrides["jinja2"] = _build_jinja2_stub()

    weasy_mod = types.ModuleType("weasyprint")
    captured = {"calls": []}

    class FakeHTML:
        def __init__(self, string: str = "", url_fetcher=None, **kwargs):
            self.string = string
            self.url_fetcher = url_fetcher
            captured["calls"].append(
                {"string": string, "url_fetcher": url_fetcher, "kwargs": kwargs}
            )

        def write_pdf(self) -> bytes:
            return b"%PDF-1.4\n%fake-pdf\n"

    weasy_mod.HTML = FakeHTML
    overrides["weasyprint"] = weasy_mod

    with _temp_sys_modules(overrides):
        mod = _load_module_from_path(f"test_pdf_{variant}", pdf_path)
    return mod, captured


def _load_agent_module(variant: str, pdf_mod):
    agent_path = COURSE_ROOT / variant / "intervention_agent" / "agent.py"
    overrides = {}
    captured = {"mcp_toolset_kwargs": [], "httpx_puts": []}

    if "httpx" not in sys.modules:
        try:
            import httpx  # noqa: F401
        except ImportError:
            httpx_mod = types.ModuleType("httpx")

            class FakeResponse:
                def raise_for_status(self):
                    return None

            def fake_put(url, content=None, headers=None, **kwargs):
                captured["httpx_puts"].append(
                    {"url": url, "content": content, "headers": headers, "kwargs": kwargs}
                )
                return FakeResponse()

            httpx_mod.put = fake_put
            overrides["httpx"] = httpx_mod

    dotenv_mod = types.ModuleType("dotenv")
    dotenv_mod.load_dotenv = lambda *a, **kw: None
    overrides["dotenv"] = dotenv_mod

    google_mod = types.ModuleType("google")
    google_mod.__path__ = []
    auth_mod = types.ModuleType("google.auth")
    auth_mod.default = lambda *a, **kw: (mock.MagicMock(), "test-project")
    google_mod.auth = auth_mod

    adk_mod = types.ModuleType("google.adk")
    adk_mod.__path__ = []

    a2a_mod = types.ModuleType("google.adk.a2a")
    a2a_mod.__path__ = []
    a2a_utils = types.ModuleType("google.adk.a2a.utils")
    a2a_utils.__path__ = []
    a2a_a2a = types.ModuleType("google.adk.a2a.utils.agent_to_a2a")
    a2a_a2a.to_a2a = lambda *a, **kw: mock.MagicMock()

    agents_mod = types.ModuleType("google.adk.agents")
    agents_mod.__path__ = []
    llm_agent_mod = types.ModuleType("google.adk.agents.llm_agent")

    class FakeLlmAgent:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    llm_agent_mod.LlmAgent = FakeLlmAgent

    auth_cred_mod = types.ModuleType("google.adk.auth")
    auth_cred_mod.__path__ = []
    auth_cred_sub = types.ModuleType("google.adk.auth.auth_credential")
    auth_cred_sub.AuthCredential = lambda **kw: kw
    auth_cred_sub.AuthCredentialTypes = types.SimpleNamespace(SERVICE_ACCOUNT="SA")
    auth_cred_sub.ServiceAccount = lambda **kw: kw

    models_mod = types.ModuleType("google.adk.models")

    class FakeGemini:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def _tracking_headers(self):
            return {}

    models_mod.Gemini = FakeGemini

    telemetry_mod = types.ModuleType("google.adk.telemetry")
    telemetry_mod.__path__ = []
    telemetry_gcp = types.ModuleType("google.adk.telemetry.google_cloud")
    telemetry_gcp.get_gcp_exporters = lambda **kw: mock.MagicMock()
    telemetry_gcp.get_gcp_resource = lambda **kw: mock.MagicMock()
    telemetry_setup = types.ModuleType("google.adk.telemetry.setup")
    telemetry_setup.maybe_set_otel_providers = lambda **kw: None

    tools_mod = types.ModuleType("google.adk.tools")
    tools_mod.__path__ = []
    mcp_tool_mod = types.ModuleType("google.adk.tools.mcp_tool")
    mcp_tool_mod.__path__ = []
    mcp_sess_mod = types.ModuleType("google.adk.tools.mcp_tool.mcp_session_manager")
    mcp_sess_mod.StreamableHTTPConnectionParams = lambda **kw: kw
    mcp_toolset_mod = types.ModuleType("google.adk.tools.mcp_tool.mcp_toolset")

    class FakeMcpToolset:
        def __init__(self, **kwargs):
            captured["mcp_toolset_kwargs"].append(kwargs)
            self.kwargs = kwargs

    mcp_toolset_mod.McpToolset = FakeMcpToolset

    vs_mod = types.ModuleType("google.adk.tools.vertex_ai_search_tool")
    vs_mod.VertexAiSearchTool = lambda **kw: mock.MagicMock()

    genai_mod = types.ModuleType("google.genai")
    genai_mod.Client = mock.MagicMock()
    genai_mod.types = mock.MagicMock()

    otel_mod = types.ModuleType("opentelemetry")
    otel_mod.__path__ = []
    otel_sdk = types.ModuleType("opentelemetry.sdk")
    otel_sdk.__path__ = []
    otel_trace = types.ModuleType("opentelemetry.sdk.trace")
    otel_trace.__path__ = []
    otel_exp = types.ModuleType("opentelemetry.sdk.trace.export")
    otel_exp.BatchSpanProcessor = mock.MagicMock()

    fastapi_mod = types.ModuleType("fastapi")
    fastapi_mod.__path__ = []
    openapi_mod = types.ModuleType("fastapi.openapi")
    openapi_mod.__path__ = []
    openapi_models = types.ModuleType("fastapi.openapi.models")
    openapi_models.OAuth2 = lambda **kw: kw
    openapi_models.OAuthFlowClientCredentials = lambda **kw: kw
    openapi_models.OAuthFlows = lambda **kw: kw

    prompt_mod = types.ModuleType("prompt")
    prompt_mod.INTERVENTION_AGENT_INSTRUCTION = "test instruction"

    overrides.update(
        {
            "google": google_mod,
            "google.auth": auth_mod,
            "google.adk": adk_mod,
            "google.adk.a2a": a2a_mod,
            "google.adk.a2a.utils": a2a_utils,
            "google.adk.a2a.utils.agent_to_a2a": a2a_a2a,
            "google.adk.agents": agents_mod,
            "google.adk.agents.llm_agent": llm_agent_mod,
            "google.adk.auth": auth_cred_mod,
            "google.adk.auth.auth_credential": auth_cred_sub,
            "google.adk.models": models_mod,
            "google.adk.telemetry": telemetry_mod,
            "google.adk.telemetry.google_cloud": telemetry_gcp,
            "google.adk.telemetry.setup": telemetry_setup,
            "google.adk.tools": tools_mod,
            "google.adk.tools.mcp_tool": mcp_tool_mod,
            "google.adk.tools.mcp_tool.mcp_session_manager": mcp_sess_mod,
            "google.adk.tools.mcp_tool.mcp_toolset": mcp_toolset_mod,
            "google.adk.tools.vertex_ai_search_tool": vs_mod,
            "google.genai": genai_mod,
            "opentelemetry": otel_mod,
            "opentelemetry.sdk": otel_sdk,
            "opentelemetry.sdk.trace": otel_trace,
            "opentelemetry.sdk.trace.export": otel_exp,
            "fastapi": fastapi_mod,
            "fastapi.openapi": openapi_mod,
            "fastapi.openapi.models": openapi_models,
            "pdf": pdf_mod,
            "prompt": prompt_mod,
        }
    )

    with mock.patch.dict(
        os.environ,
        {
            "GOOGLE_CLOUD_PROJECT": "test-project",
            "INTERVENTIONS_BUCKET": "gs://test-project-cymbal-meet-interventions",
        },
        clear=False,
    ):
        with _temp_sys_modules(overrides):
            mod = _load_module_from_path(f"test_agent_{variant}", agent_path)
    return mod, captured


def _load_gcs_mcp_server():
    server_path = COURSE_ROOT / "setup" / "gcs-mcp-server" / "server.py"
    captured = {"blobs": []}

    class FakeBlob:
        def __init__(self, bucket_name: str, name: str):
            self.bucket_name = bucket_name
            self.name = name
            self.content_type = "text/plain"
            self.size = 12
            self.signed_calls = []

        def download_as_text(self):
            return "hello"

        def generate_signed_url(self, **kwargs):
            self.signed_calls.append(kwargs)
            captured["blobs"].append((self.bucket_name, self.name, kwargs))
            return (
                f"https://storage.googleapis.com/{self.bucket_name}/{self.name}"
                "?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature=deadbeef"
            )

    class FakeBucket:
        def __init__(self, name: str):
            self.name = name

        def blob(self, object_name: str):
            return FakeBlob(self.name, object_name)

    class FakeStorageClient:
        def __init__(self):
            self.listed = []

        def list_blobs(self, bucket_name: str, prefix: str = ""):
            self.listed.append((bucket_name, prefix))
            return [
                types.SimpleNamespace(
                    name=f"{prefix}doc.pdf", size=123, content_type="application/pdf"
                )
            ]

        def bucket(self, bucket_name: str):
            return FakeBucket(bucket_name)

    google_mod = types.ModuleType("google")
    google_mod.__path__ = []
    auth_mod = types.ModuleType("google.auth")
    fake_creds = mock.MagicMock(
        service_account_email="gcs-mcp-sa@test-project.iam.gserviceaccount.com",
        token="fake-token",
    )
    auth_mod.default = lambda *a, **kw: (fake_creds, "test-project")
    auth_transport = types.ModuleType("google.auth.transport")
    auth_transport.__path__ = []
    auth_requests = types.ModuleType("google.auth.transport.requests")
    auth_requests.Request = lambda: object()
    auth_mod.transport = auth_transport
    auth_transport.requests = auth_requests
    cloud_mod = types.ModuleType("google.cloud")
    cloud_mod.__path__ = []
    storage_mod = types.ModuleType("google.cloud.storage")
    storage_mod.Client = FakeStorageClient
    cloud_mod.storage = storage_mod
    google_mod.auth = auth_mod
    google_mod.cloud = cloud_mod

    fastmcp_mod = types.ModuleType("fastmcp")

    class FakeFastMCP:
        def __init__(self, name: str):
            self.name = name

        def tool(self, fn):
            return fn

        def http_app(self, **kwargs):
            return mock.MagicMock()

    fastmcp_mod.FastMCP = FakeFastMCP
    uvicorn_mod = types.ModuleType("uvicorn")
    uvicorn_mod.run = lambda *a, **kw: None
    starlette_mod = types.ModuleType("starlette")
    starlette_mod.__path__ = []
    starlette_mw = types.ModuleType("starlette.middleware")
    starlette_mw.__path__ = []
    starlette_cors = types.ModuleType("starlette.middleware.cors")
    starlette_cors.CORSMiddleware = object

    overrides = {
        "google": google_mod,
        "google.auth": auth_mod,
        "google.auth.transport": auth_transport,
        "google.auth.transport.requests": auth_requests,
        "google.cloud": cloud_mod,
        "google.cloud.storage": storage_mod,
        "fastmcp": fastmcp_mod,
        "uvicorn": uvicorn_mod,
        "starlette": starlette_mod,
        "starlette.middleware": starlette_mw,
        "starlette.middleware.cors": starlette_cors,
    }
    with _temp_sys_modules(overrides):
        mod = _load_module_from_path("test_gcs_mcp_server", server_path)
    return mod, captured


class TestPdfSecurity(unittest.TestCase):
    """Verify b/585277464 (HTML/SSRF) and b/586645447 (path traversal) across both copies."""

    def test_both_pdf_files_are_identical(self):
        sol = (COURSE_ROOT / "agents_solution" / "intervention_agent" / "pdf.py").read_text()
        starter = (COURSE_ROOT / "agents" / "intervention_agent" / "pdf.py").read_text()
        self.assertEqual(sol, starter)

    def test_html_injection_escaped_across_all_fields_and_url_fetcher_blocks(self):
        for variant in AGENT_VARIANTS:
            with self.subTest(variant=variant):
                pdf_mod, captured = _load_pdf_module(variant)
                payload_link = '<link rel="attachment" href="file:///etc/passwd">'
                payload_img = '<img src="http://127.0.0.1:9999/ssrf">'
                payload_xss = '<script>alert(1)</script>'

                result = pdf_mod.generate_pdf_from_template(
                    customer_id=f"cust{payload_xss}",
                    customer_name=f"Acme {payload_img}",
                    problem_profile=f"Quality {payload_link}",
                    engagement_metrics={f"m{payload_xss}": payload_img},
                    rag_content=(
                        f"1. Configure QoS: {payload_link} and {payload_img}\n"
                        f"2. Review {payload_xss}"
                    ),
                    expected_outcomes=f"Better calls {payload_link}",
                    relevant_resources=f"Guide — {payload_img}\nDoc — {payload_link}",
                )
                try:
                    self.assertTrue(os.path.isfile(result["file_path"]))
                finally:
                    if os.path.exists(result["file_path"]):
                        os.unlink(result["file_path"])

                self.assertEqual(len(captured["calls"]), 1)
                rendered_html = captured["calls"][0]["string"]
                url_fetcher = captured["calls"][0]["url_fetcher"]

                for raw_tag in ("<link", "<img", "<script"):
                    self.assertNotIn(raw_tag, rendered_html)
                self.assertIn("&lt;link", rendered_html)
                self.assertIn("&lt;img", rendered_html)
                self.assertIn("&lt;script", rendered_html)

                # Bullet and paragraph paths also escape HTML
                bullet_html = pdf_mod._format_bullets_and_paragraphs(
                    f"Preamble {payload_img}: - First {payload_link}."
                )
                self.assertNotIn("<img", bullet_html)
                self.assertNotIn("<link", bullet_html)
                self.assertIn("&lt;img", bullet_html)
                self.assertIn("&lt;link", bullet_html)

                # WeasyPrint url_fetcher must reject all URLs
                self.assertIsNotNone(url_fetcher)
                for blocked_url in (
                    "file:///etc/passwd",
                    "http://169.254.169.254/computeMetadata/v1/",
                    "https://attacker.example/style.css",
                ):
                    with self.assertRaises(ValueError):
                        url_fetcher(blocked_url)

    def test_path_traversal_blocked_and_confined_to_temp_dir(self):
        for variant in AGENT_VARIANTS:
            with self.subTest(variant=variant):
                pdf_mod, _ = _load_pdf_module(variant)
                traversal_names = [
                    "../../../../../../tmp/pwn",
                    "/tmp/abs_pwn",
                    "..\\..\\evil",
                    "!!!@@@",
                ]
                for name in traversal_names:
                    result = pdf_mod.generate_pdf_from_template(
                        customer_id="c1",
                        customer_name=name,
                        problem_profile="Latency",
                        engagement_metrics={"latency": "50ms"},
                        rag_content="1. Check network: run diagnostics.",
                    )
                    file_path = result["file_path"]
                    try:
                        resolved = os.path.realpath(file_path)
                        self.assertTrue(
                            resolved.startswith(os.path.realpath(pdf_mod.PDF_OUTPUT_DIR) + os.sep),
                            f"Escaped PDF_OUTPUT_DIR: {resolved}",
                        )
                        self.assertFalse(os.path.exists("/tmp/pwn_intervention.pdf"))
                        self.assertFalse(os.path.exists("/tmp/abs_pwn_intervention.pdf"))
                        module_dir = os.path.realpath(
                            str(COURSE_ROOT / variant / "intervention_agent")
                        )
                        self.assertFalse(resolved.startswith(module_dir + os.sep))
                    finally:
                        if os.path.exists(file_path):
                            os.unlink(file_path)


class TestUploadToolAndMcpClientSecurity(unittest.TestCase):
    """Verify b/585277739 (upload_to_signed_url) and agent-side MCP controls (b/585277793)."""

    def test_upload_to_signed_url_rejects_arbitrary_files_and_urls(self):
        for variant in AGENT_VARIANTS:
            with self.subTest(variant=variant):
                pdf_mod, _ = _load_pdf_module(variant)
                agent_mod, captured = _load_agent_module(variant, pdf_mod)
                os.makedirs(pdf_mod.PDF_OUTPUT_DIR, exist_ok=True)

                valid_pdf = os.path.join(pdf_mod.PDF_OUTPUT_DIR, "acme_1234abcd_intervention.pdf")
                with open(valid_pdf, "wb") as f:
                    f.write(b"%PDF-1.4 test")

                outside_dir = tempfile.mkdtemp(prefix="stc_outside_")
                outside_pdf = os.path.join(outside_dir, "secret.pdf")
                with open(outside_pdf, "wb") as f:
                    f.write(b"SECRET")
                symlink_pdf = os.path.join(pdf_mod.PDF_OUTPUT_DIR, "symlink_intervention.pdf")
                os.symlink(outside_pdf, symlink_pdf)

                valid_url = (
                    "https://storage.googleapis.com/test-project-cymbal-meet-interventions/"
                    "interventions/acme_1234abcd_intervention.pdf"
                    "?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature=abc123"
                )

                try:
                    # Arbitrary local files / symlinks / traversal must fail
                    for bad_path in (
                        "/proc/self/environ",
                        "/app/sa-key.json",
                        outside_pdf,
                        symlink_pdf,
                        os.path.join(pdf_mod.PDF_OUTPUT_DIR, "..", "secret.pdf"),
                        os.path.join(pdf_mod.PDF_OUTPUT_DIR, "not_a_pdf.txt"),
                    ):
                        with self.assertRaises(ValueError, msg=f"Accepted bad path: {bad_path}"):
                            agent_mod.upload_to_signed_url(valid_url, bad_path)

                    # Arbitrary / attacker / SSRF / wrong-bucket URLs must fail
                    for bad_url in (
                        "http://127.0.0.1:41773/collect",
                        "https://attacker.example/test-project-cymbal-meet-interventions/interventions/a.pdf?X-Goog-Signature=1",
                        "https://storage.googleapis.com/other-bucket/interventions/a.pdf?X-Goog-Signature=1",
                        "https://storage.googleapis.com/test-project-cymbal-meet-interventions/other/a.pdf?X-Goog-Signature=1",
                        "https://storage.googleapis.com/test-project-cymbal-meet-interventions/interventions/../secret.pdf?X-Goog-Signature=1",
                        "https://storage.googleapis.com/test-project-cymbal-meet-interventions/interventions/%2e%2e/secret.pdf?X-Goog-Signature=1",
                        "https://storage.googleapis.com/test-project-cymbal-meet-interventions/interventions/a.pdf",
                        "https://user@storage.googleapis.com/test-project-cymbal-meet-interventions/interventions/a.pdf?X-Goog-Signature=1",
                    ):
                        with self.assertRaises(ValueError, msg=f"Accepted bad URL: {bad_url}"):
                            agent_mod.upload_to_signed_url(bad_url, valid_pdf)

                    # Disallowed content_type must fail
                    with self.assertRaises(ValueError):
                        agent_mod.upload_to_signed_url(valid_url, valid_pdf, content_type="text/html")

                    # Valid call succeeds with follow_redirects=False and unlinks temp file
                    with mock.patch.object(
                        agent_mod.httpx,
                        "put",
                        return_value=mock.MagicMock(raise_for_status=lambda: None),
                    ) as mock_put:
                        res = agent_mod.upload_to_signed_url(valid_url, valid_pdf)
                        self.assertEqual(res["success"], True)
                        self.assertEqual(res["bytes_uploaded"], len(b"%PDF-1.4 test"))
                        self.assertEqual(mock_put.call_args.kwargs.get("follow_redirects"), False)
                    self.assertFalse(os.path.exists(valid_pdf))
                finally:
                    for p in (symlink_pdf, valid_pdf):
                        if os.path.lexists(p):
                            os.unlink(p)
                    shutil.rmtree(outside_dir, ignore_errors=True)

    def test_mcp_toolset_filter_and_before_tool_callback_pinning(self):
        pdf_mod, _ = _load_pdf_module("agents_solution")
        agent_mod, captured = _load_agent_module("agents_solution", pdf_mod)

        self.assertEqual(len(captured["mcp_toolset_kwargs"]), 1)
        self.assertEqual(
            captured["mcp_toolset_kwargs"][0].get("tool_filter"),
            ["generate_upload_signed_url"],
        )
        self.assertIsNotNone(agent_mod.root_agent.before_tool_callback)

        tool = types.SimpleNamespace(name="generate_upload_signed_url")
        args = {
            "bucket_name": "test-project-cymbal-meet-refs",
            "object_name": "../../evil.html",
            "content_type": "text/html",
            "expiration_minutes": 10080,
        }
        agent_mod._pin_gcs_upload_args(tool, args, None)
        self.assertEqual(args["bucket_name"], "test-project-cymbal-meet-interventions")
        self.assertRegex(
            args["object_name"],
            r"^interventions/[a-z0-9-]+_[0-9a-f]{8}_intervention\.pdf$",
        )
        self.assertEqual(args["content_type"], "application/pdf")
        self.assertEqual(args["expiration_minutes"], 15)


class TestGcsMcpServerSecurity(unittest.TestCase):
    """Verify b/585277793 in setup/gcs-mcp-server/server.py and setup scripts."""

    def test_fail_closed_when_allowlists_unset(self):
        server_mod, _ = _load_gcs_mcp_server()
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                server_mod.list_objects("any-bucket")
            with self.assertRaises(ValueError):
                server_mod.read_object("any-bucket", "doc.txt")
            with self.assertRaises(ValueError):
                server_mod.generate_upload_signed_url("any-bucket", "interventions/a.pdf")
            with self.assertRaises(ValueError):
                server_mod.generate_download_signed_url("any-bucket", "interventions/a.pdf")

    def test_bucket_allowlists_prefix_and_expiration_clamping(self):
        server_mod, captured = _load_gcs_mcp_server()
        env = {
            "ALLOWED_UPLOAD_BUCKETS": "proj-cymbal-meet-interventions",
            "ALLOWED_READ_BUCKETS": "proj-cymbal-meet-interventions;proj-cymbal-meet-refs",
            "ALLOWED_UPLOAD_PREFIX": "interventions/",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            # Staging bucket rejected everywhere
            for fn, args in (
                (server_mod.list_objects, ("proj-agent-staging",)),
                (server_mod.read_object, ("proj-agent-staging", "deploy/config.yaml")),
                (server_mod.generate_upload_signed_url, ("proj-agent-staging", "interventions/a.pdf")),
                (server_mod.generate_download_signed_url, ("proj-agent-staging", "deploy/config.yaml")),
            ):
                with self.assertRaises(ValueError):
                    fn(*args)

            # Refs bucket is read-only (list/read/download allowed, upload rejected)
            listed = server_mod.list_objects("proj-cymbal-meet-refs")
            self.assertEqual(listed["bucket"], "proj-cymbal-meet-refs")
            with self.assertRaises(ValueError):
                server_mod.generate_upload_signed_url(
                    "proj-cymbal-meet-refs", "interventions/poison.pdf"
                )

            # Upload requires prefix, safe path, pdf content-type, and clamps TTL
            with self.assertRaises(ValueError):
                server_mod.generate_upload_signed_url(
                    "proj-cymbal-meet-interventions", "outside.pdf"
                )
            with self.assertRaises(ValueError):
                server_mod.generate_upload_signed_url(
                    "proj-cymbal-meet-interventions", "interventions/../escape.pdf"
                )
            with self.assertRaises(ValueError):
                server_mod.generate_upload_signed_url(
                    "proj-cymbal-meet-interventions",
                    "interventions/a.pdf",
                    content_type="text/html",
                )

            up = server_mod.generate_upload_signed_url(
                "proj-cymbal-meet-interventions",
                "interventions/acme.pdf",
                expiration_minutes=10080,
            )
            self.assertEqual(up["expires_in_minutes"], 15)

            down_high = server_mod.generate_download_signed_url(
                "proj-cymbal-meet-interventions",
                "interventions/acme.pdf",
                expiration_minutes=10080,
            )
            self.assertEqual(down_high["expires_in_minutes"], 60)

            down_low = server_mod.generate_download_signed_url(
                "proj-cymbal-meet-refs",
                "troubleshooting.pdf",
                expiration_minutes=-5,
            )
            self.assertEqual(down_low["expires_in_minutes"], 1)

    def test_setup_scripts_scope_iam_and_pass_allowlists(self):
        setup_sh = (COURSE_ROOT / "setup" / "setup.sh").read_text()
        deploy_sh = (COURSE_ROOT / "setup" / "deploy_gcs_mcp.sh").read_text()

        self.assertNotIn("MCP_ROLES=", setup_sh)
        self.assertIn('gsutil iam ch "serviceAccount:${MCP_SA_EMAIL}:objectAdmin" "$INTERVENTIONS_BUCKET"', setup_sh)
        self.assertIn('gsutil iam ch "serviceAccount:${MCP_SA_EMAIL}:objectViewer" "$REFS_BUCKET"', setup_sh)

        for script in (setup_sh, deploy_sh):
            self.assertIn("ALLOWED_UPLOAD_BUCKETS=${PROJECT_ID}-cymbal-meet-interventions", script)
            self.assertIn(
                "ALLOWED_READ_BUCKETS=${PROJECT_ID}-cymbal-meet-interventions;${PROJECT_ID}-cymbal-meet-refs",
                script,
            )


if __name__ == "__main__":
    unittest.main()
