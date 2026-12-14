"""Security unit tests for ch5_lab/cloudrun-proxy (b/586644195)."""

import asyncio
import importlib.util
import json
import os
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

PROXY_DIR = Path(__file__).resolve().parent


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


def _make_request(path: str = "/api/query", headers: dict | None = None, client_host: str = "203.0.113.10"):
    return types.SimpleNamespace(
        url=types.SimpleNamespace(path=path),
        headers=headers or {},
        client=types.SimpleNamespace(host=client_host),
    )


def _load_proxy_module(env_overrides: dict | None = None):
    main_path = PROXY_DIR / "main.py"
    remote_agent = mock.MagicMock()
    overrides = {}

    dotenv_mod = types.ModuleType("dotenv")
    dotenv_mod.load_dotenv = lambda *a, **kw: None
    overrides["dotenv"] = dotenv_mod

    vertexai_mod = types.ModuleType("vertexai")
    vertexai_mod.init = lambda *a, **kw: None
    agent_engines_mod = types.ModuleType("vertexai.agent_engines")
    agent_engines_mod.get = lambda **kw: remote_agent
    vertexai_mod.agent_engines = agent_engines_mod
    overrides["vertexai"] = vertexai_mod
    overrides["vertexai.agent_engines"] = agent_engines_mod

    # Stub google.auth.transport.requests and google.oauth2.id_token if missing
    try:
        import google.auth.transport.requests  # noqa: F401
        import google.oauth2.id_token  # noqa: F401
    except ImportError:
        google_mod = types.ModuleType("google")
        google_mod.__path__ = []
        auth_mod = types.ModuleType("google.auth")
        auth_mod.__path__ = []
        auth_transport = types.ModuleType("google.auth.transport")
        auth_transport.__path__ = []
        auth_requests = types.ModuleType("google.auth.transport.requests")
        auth_requests.Request = lambda: object()
        auth_transport.requests = auth_requests
        auth_mod.transport = auth_transport

        oauth2_mod = types.ModuleType("google.oauth2")
        oauth2_mod.__path__ = []
        id_token_mod = types.ModuleType("google.oauth2.id_token")
        id_token_mod.verify_token = mock.MagicMock()
        id_token_mod.verify_oauth2_token = mock.MagicMock()
        oauth2_mod.id_token = id_token_mod
        google_mod.auth = auth_mod
        google_mod.oauth2 = oauth2_mod

        overrides.update(
            {
                "google": google_mod,
                "google.auth": auth_mod,
                "google.auth.transport": auth_transport,
                "google.auth.transport.requests": auth_requests,
                "google.oauth2": oauth2_mod,
                "google.oauth2.id_token": id_token_mod,
            }
        )

    using_fastapi_stub = False
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except ImportError:
        using_fastapi_stub = True
        fastapi_mod = types.ModuleType("fastapi")

        class StubHTTPException(Exception):
            def __init__(self, status_code: int, detail: str = "", headers: dict | None = None):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail
                self.headers = headers or {}

        class StubFastAPI:
            def __init__(self, *args, **kwargs):
                self.user_middleware = []
                self.http_middlewares = []

            def add_middleware(self, cls, **kwargs):
                self.user_middleware.append(types.SimpleNamespace(cls=cls, kwargs=kwargs))

            def middleware(self, kind: str):
                def decorator(fn):
                    self.http_middlewares.append((kind, fn))
                    return fn

                return decorator

            def get(self, *args, **kwargs):
                return lambda fn: fn

            def post(self, *args, **kwargs):
                return lambda fn: fn

            def mount(self, *args, **kwargs):
                return None

        fastapi_mod.Depends = lambda fn=None: fn
        fastapi_mod.FastAPI = StubFastAPI
        fastapi_mod.HTTPException = StubHTTPException
        fastapi_mod.Request = object

        cors_mod = types.ModuleType("fastapi.middleware.cors")
        cors_mod.CORSMiddleware = type("CORSMiddleware", (), {})
        mw_mod = types.ModuleType("fastapi.middleware")
        mw_mod.__path__ = []
        mw_mod.cors = cors_mod

        resp_mod = types.ModuleType("fastapi.responses")

        class StubStreamingResponse:
            def __init__(self, content, media_type: str = "", headers: dict | None = None):
                self.body_iterator = content
                self.media_type = media_type
                self.headers = headers or {}

        resp_mod.FileResponse = object
        resp_mod.StreamingResponse = StubStreamingResponse

        static_mod = types.ModuleType("fastapi.staticfiles")
        static_mod.StaticFiles = lambda **kw: object()

        pydantic_mod = types.ModuleType("pydantic")

        class FieldInfo:
            def __init__(self, default=..., min_length: int | None = None, max_length: int | None = None):
                self.default = default
                self.min_length = min_length
                self.max_length = max_length

        def StubField(default=..., *, min_length: int | None = None, max_length: int | None = None):
            return FieldInfo(default=default, min_length=min_length, max_length=max_length)

        class StubBaseModel:
            def __init__(self, **kwargs):
                annotations = getattr(self.__class__, "__annotations__", {})
                for field_name in annotations:
                    attr = getattr(self.__class__, field_name, ...)
                    if field_name in kwargs:
                        val = kwargs[field_name]
                    elif isinstance(attr, FieldInfo):
                        if attr.default is ...:
                            raise ValueError(f"Missing required field: {field_name}")
                        val = attr.default
                    elif attr is not ...:
                        val = attr
                    else:
                        raise ValueError(f"Missing required field: {field_name}")

                    if isinstance(attr, FieldInfo) and isinstance(val, str):
                        if attr.min_length is not None and len(val) < attr.min_length:
                            raise ValueError(f"{field_name} shorter than min_length={attr.min_length}")
                        if attr.max_length is not None and len(val) > attr.max_length:
                            raise ValueError(f"{field_name} exceeds max_length={attr.max_length}")
                    setattr(self, field_name, val)

        pydantic_mod.BaseModel = StubBaseModel
        pydantic_mod.Field = StubField

        overrides.update(
            {
                "fastapi": fastapi_mod,
                "fastapi.middleware": mw_mod,
                "fastapi.middleware.cors": cors_mod,
                "fastapi.responses": resp_mod,
                "fastapi.staticfiles": static_mod,
                "pydantic": pydantic_mod,
            }
        )

    base_env = {
        "GOOGLE_CLOUD_PROJECT": "test-proj",
        "GOOGLE_CLOUD_STAGING_BUCKET": "gs://test-proj-staging",
        "AGENT_RESOURCE_NAME": "projects/123/locations/us-central1/reasoningEngines/456",
        "IAP_AUDIENCE": "/projects/123/global/backendServices/789",
        "GOOGLE_OAUTH_CLIENT_ID": "test-client.apps.googleusercontent.com",
        "MAX_MESSAGE_LENGTH": "4000",
        "RATE_LIMIT_REQUESTS": "20",
        "RATE_LIMIT_WINDOW_SECONDS": "60",
    }
    if env_overrides:
        base_env.update(env_overrides)

    with mock.patch.dict(os.environ, base_env, clear=False):
        with _temp_sys_modules(overrides):
            spec = importlib.util.spec_from_file_location("test_cloudrun_proxy_main", str(main_path))
            mod = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            spec.loader.exec_module(mod)
    return mod, remote_agent, using_fastapi_stub


class TestCloudRunProxyAuthAndIdor(unittest.TestCase):
    """Verify IAP/OIDC auth, server-derived user_id, and session ownership (b/586644195)."""

    def test_unauthenticated_and_spoofed_headers_rejected(self):
        mod, _, _ = _load_proxy_module()

        with self.assertRaises(mod.HTTPException) as ctx:
            mod.verify_authenticated_user(_make_request())
        self.assertEqual(ctx.exception.status_code, 401)

        # Spoofed X-Goog-Authenticated-User-Id without signed IAP JWT must fail
        spoofed = _make_request(headers={"X-Goog-Authenticated-User-Id": "accounts.google.com:victim"})
        with self.assertRaises(mod.HTTPException) as ctx:
            mod.verify_authenticated_user(spoofed)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_fail_closed_when_auth_config_missing(self):
        mod, _, _ = _load_proxy_module({"IAP_AUDIENCE": "", "GOOGLE_OAUTH_CLIENT_ID": ""})

        with self.assertRaises(mod.HTTPException) as ctx:
            mod.verify_authenticated_user(
                _make_request(headers={"X-Goog-IAP-JWT-Assertion": "jwt-value"})
            )
        self.assertEqual(ctx.exception.status_code, 401)

        with self.assertRaises(mod.HTTPException) as ctx:
            mod.verify_authenticated_user(
                _make_request(headers={"Authorization": "Bearer token-value"})
            )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_iap_jwt_verified_and_issuer_enforced(self):
        mod, _, _ = _load_proxy_module()

        with mock.patch.object(
            mod.id_token,
            "verify_token",
            return_value={"iss": "https://cloud.google.com/iap", "sub": "accounts.google.com:1001"},
        ) as mock_verify:
            sub = mod.verify_authenticated_user(
                _make_request(headers={"X-Goog-IAP-JWT-Assertion": "valid-iap-jwt"})
            )
            self.assertEqual(sub, "accounts.google.com:1001")
            self.assertEqual(mock_verify.call_args.kwargs["audience"], mod.IAP_AUDIENCE)
            self.assertEqual(mock_verify.call_args.kwargs["certs_url"], mod.IAP_CERTS_URL)

        with mock.patch.object(
            mod.id_token,
            "verify_token",
            return_value={"iss": "https://evil.example", "sub": "victim"},
        ):
            with self.assertRaises(mod.HTTPException) as ctx:
                mod.verify_authenticated_user(
                    _make_request(headers={"X-Goog-IAP-JWT-Assertion": "bad-iss-jwt"})
                )
            self.assertEqual(ctx.exception.status_code, 401)

    def test_bearer_token_requires_verified_email_when_present(self):
        mod, _, _ = _load_proxy_module()

        with mock.patch.object(
            mod.id_token,
            "verify_oauth2_token",
            return_value={"sub": "user-123", "email": "u@example.com", "email_verified": False},
        ):
            with self.assertRaises(mod.HTTPException) as ctx:
                mod.verify_authenticated_user(
                    _make_request(headers={"Authorization": "Bearer unverified"})
                )
            self.assertEqual(ctx.exception.status_code, 401)

        with mock.patch.object(
            mod.id_token,
            "verify_oauth2_token",
            return_value={"sub": "user-123", "email": "u@example.com", "email_verified": True},
        ):
            sub = mod.verify_authenticated_user(
                _make_request(headers={"Authorization": "Bearer verified"})
            )
            self.assertEqual(sub, "user-123")

    def test_idor_blocked_and_user_id_derived_from_verified_token(self):
        mod, remote_agent, _ = _load_proxy_module()

        async def _fake_create_session(user_id: str):
            return {"id": "sess-victim-1"}

        seen_queries = []

        async def _fake_stream_query(user_id: str, session_id: str, message: str):
            seen_queries.append((user_id, session_id, message))
            yield {"text": "ok"}

        remote_agent.async_create_session = _fake_create_session
        remote_agent.async_stream_query = _fake_stream_query

        # Victim creates session; even if body contains user_id, model ignores it
        create_resp = asyncio.run(
            mod.create_session(
                _make_request("/api/sessions"),
                mod.CreateSessionRequest(),
                authenticated_user_id="victim-sub",
            )
        )
        self.assertEqual(create_resp.session_id, "sess-victim-1")
        self.assertEqual(create_resp.user_id, "victim-sub")

        # Attacker attempting to query victim's session_id is blocked with 403
        with self.assertRaises(mod.HTTPException) as ctx:
            asyncio.run(
                mod.query_agent(
                    _make_request("/api/query"),
                    mod.QueryRequest(session_id="sess-victim-1", message="summarize secrets"),
                    authenticated_user_id="attacker-sub",
                )
            )
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(seen_queries, [])

        # Victim querying own session succeeds and backend sees verified victim-sub
        async def _consume():
            resp = await mod.query_agent(
                _make_request("/api/query"),
                mod.QueryRequest(session_id="sess-victim-1", message="hello"),
                authenticated_user_id="victim-sub",
            )
            chunks = [chunk async for chunk in resp.body_iterator]
            return chunks

        chunks = asyncio.run(_consume())
        self.assertEqual(seen_queries, [("victim-sub", "sess-victim-1", "hello")])
        self.assertTrue(any('"is_final": true' in c for c in chunks))


class TestCostAmplificationAndHardening(unittest.TestCase):
    """Verify message size cap, rate limiting, CORS, security headers, and client/docs."""

    def test_oversized_message_rejected(self):
        mod, _, _ = _load_proxy_module({"MAX_MESSAGE_LENGTH": "4000"})
        oversized = "A" * 50000
        with self.assertRaises(Exception):
            mod.QueryRequest(session_id="sess-1", message=oversized)

    def test_rate_limit_enforced_with_retry_after(self):
        mod, remote_agent, _ = _load_proxy_module({"RATE_LIMIT_REQUESTS": "2", "RATE_LIMIT_WINDOW_SECONDS": "60"})

        async def _fake_create_session(user_id: str):
            return {"id": f"sess-{user_id}"}

        remote_agent.async_create_session = _fake_create_session

        req = _make_request("/api/sessions", client_host="198.51.100.5")
        asyncio.run(mod.create_session(req, None, authenticated_user_id="user-a"))
        asyncio.run(mod.create_session(req, None, authenticated_user_id="user-a"))
        with self.assertRaises(mod.HTTPException) as ctx:
            asyncio.run(mod.create_session(req, None, authenticated_user_id="user-a"))
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Retry-After", ctx.exception.headers)

    def test_cors_never_uses_wildcard_and_security_headers_added(self):
        mod, _, using_stub = _load_proxy_module({"ALLOWED_ORIGINS": "*, https://app.example.com"})
        self.assertEqual(mod.ALLOWED_ORIGINS, ["https://app.example.com"])

        cors_entries = [
            mw for mw in mod.app.user_middleware if mw.cls.__name__ == "CORSMiddleware"
        ]
        self.assertEqual(len(cors_entries), 1)
        cors_opts = getattr(cors_entries[0], "kwargs", {})
        self.assertNotIn("*", cors_opts.get("allow_origins", []))

        # Verify security headers middleware sets nosniff, DENY, CSP, and no-store on /api/
        dummy_resp = types.SimpleNamespace(headers={"Content-Type": "application/json"})

        async def _call_next(_req):
            return dummy_resp

        res = asyncio.run(mod.add_security_headers(_make_request("/api/sessions"), _call_next))
        self.assertEqual(res.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("Content-Security-Policy", res.headers)
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")

        # When real FastAPI TestClient is installed, also verify end-to-end HTTP routing
        if not using_stub:
            from fastapi.testclient import TestClient

            client = TestClient(mod.app)
            r = client.post("/api/query", json={"session_id": "s1", "message": "hi"})
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r.headers.get("Cache-Control"), "no-store")

            r_big = client.post(
                "/api/query",
                headers={"X-Goog-IAP-JWT-Assertion": "tok"},
                json={"session_id": "s1", "message": "x" * 50000},
            )
            # Pydantic validation or auth rejects oversized request before remote_agent
            self.assertIn(r_big.status_code, (401, 422))

    def test_frontend_and_readme_hardened(self):
        app_jsx = (PROXY_DIR / "client-react" / "src" / "App.jsx").read_text()
        readme = (PROXY_DIR / "README.md").read_text()

        self.assertNotIn("web_user_001", app_jsx)
        self.assertNotIn("dangerouslySetInnerHTML", app_jsx)
        self.assertNotIn("--allow-unauthenticated", readme)
        self.assertIn("--no-allow-unauthenticated", readme)


if __name__ == "__main__":
    unittest.main()
