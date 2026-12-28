"""Runs the whole sign-in flow the way Claude does, with a stand-in for Google."""
import base64
import hashlib
import json
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
from key_value.aio.stores.memory import MemoryStore
from starlette.testclient import TestClient

from mcp_google_health import server
from mcp_google_health.auth import HashedKeys, build_auth
from mcp_google_health.config import SCOPES, Config, ConfigError

URL = "https://health.example.com"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(
    hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
ENV = {"GOOGLE_CLIENT_ID": "google-client", "GOOGLE_CLIENT_SECRET": "google-secret",
       "PUBLIC_URL": URL, "ALLOWED_EMAILS": "Me@example.com", "SIGNING_KEY": "s" * 32,
       "ENCRYPTION_KEY": "e" * 32, "TOKEN_STORE": "memory"}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


class Google:
    email, verified, scopes = "me@example.com", True, SCOPES

    def tokeninfo(self, request):
        assert request.headers["Authorization"] == "Bearer google-access"
        if "tokeninfo" not in str(request.url):
            return httpx2.Response(200, json={})
        return httpx2.Response(200, json={
            "aud": "google-client", "sub": "1", "scope": " ".join(self.scopes),
            "expires_in": "3600", "email": self.email,
            "email_verified": "true" if self.verified else "false"})

    async def fetch_token(self, **params):
        assert params["code"] == "google-code"
        return {"access_token": "google-access", "refresh_token": "google-refresh",
                "expires_in": 3600, "scope": " ".join(self.scopes)}


@pytest.fixture
def google():
    return Google()


@pytest.fixture
def raw_store():
    return MemoryStore()


@pytest.fixture
def web(google, raw_store, monkeypatch):
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    store = FernetEncryptionWrapper(raw_store, source_material="e" * 32, salt="test")

    def auth_with_fake_google(config, _):
        auth = build_auth(config, store)
        auth._token_validator._inner._http_client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(google.tokeninfo))

        @asynccontextmanager
        async def upstream():
            yield google
        auth._upstream_oauth_client = upstream
        auth.saved = []
        put = auth._upstream_token_store.put

        async def record(*args, **kwargs):
            auth.saved.append(kwargs.get("key"))
            return await put(*args, **kwargs)
        auth._upstream_token_store.put = record
        web_auth.append(auth)
        return auth

    web_auth = []
    monkeypatch.setattr(server, "build_auth", auth_with_fake_google)

    def health(request):
        assert request.headers["Authorization"] == "Bearer google-access"
        return httpx.Response(200, json={})
    app = server.build_app(Config.from_env(ENV), transport=httpx.MockTransport(health))
    with TestClient(app, base_url=URL, follow_redirects=False) as client:
        client.auth_provider = web_auth[0]
        yield client


def register(web, redirect=CALLBACK):
    return web.post("/register", json={
        "client_name": "Claude", "redirect_uris": [redirect],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none"})


def sign_in(web, callback=CALLBACK):
    """Complete the flow and return the token endpoint's response."""
    client_id = register(web, callback).json()["client_id"]
    step = web.get("/authorize", params={
        "client_id": client_id, "redirect_uri": callback, "response_type": "code",
        "state": "claude-state", "code_challenge": CHALLENGE, "code_challenge_method": "S256",
        "resource": URL + "/mcp"})
    page = web.get(step.headers["location"])
    fields = dict(re.findall(r'name="([^"]+)"[^>]*value="([^"]*)"', page.text))
    approved = web.post(
        urlparse(step.headers["location"]).path, data={**fields, "action": "approve"})
    to_google = urlparse(approved.headers["location"])
    assert to_google.netloc == "accounts.google.com"
    query = parse_qs(to_google.query)
    assert query["access_type"] == ["offline"]
    assert set(query["scope"][0].split()) == set(SCOPES)
    back = web.get("/auth/callback", params={"code": "google-code", "state": query["state"][0]})
    assert back.headers["location"].startswith(callback)
    code = parse_qs(urlparse(back.headers["location"]).query)["code"][0]
    return web.post("/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": callback, "code_verifier": VERIFIER, "resource": URL + "/mcp"})


def call(web, method, params=None, token=None):
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return web.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def test_claude_can_discover_sign_in(web):
    denied = call(web, "tools/list")
    assert denied.status_code == 401
    metadata_url = re.search(r'resource_metadata="([^"]+)"', denied.headers["www-authenticate"])[1]
    resource = web.get(metadata_url).json()
    assert resource["resource"] == URL + "/mcp"
    server_metadata = web.get("/.well-known/oauth-authorization-server").json()
    assert server_metadata["code_challenge_methods_supported"] == ["S256"]
    assert server_metadata["registration_endpoint"] == URL + "/register"
    assert server_metadata["client_id_metadata_document_supported"] is True
    assert "none" in server_metadata["token_endpoint_auth_methods_supported"]


def test_allowed_account_can_use_tools(web):
    response = sign_in(web)
    assert response.status_code == 200, response.text
    tokens = response.json()
    assert "google-access" not in response.text and tokens["refresh_token"]

    tools = call(web, "tools/list", token=tokens["access_token"]).json()["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "log_meal", "log_water", "log_measurement", "log_exercise", "log_sleep", "log_mood",
        "log_symptoms", "search_foods", "log_found_food", "list_entries", "update_entry",
        "delete_entries", "get_daily_summary", "get_daily_metrics", "get_timeline",
        "analyze_relationship", "get_profile", "update_settings", "list_devices"}
    result = call(web, "tools/call", {
        "name": "get_daily_summary",
        "arguments": {"start_date": "2026-03-01", "end_date": "2026-03-02"}},
        tokens["access_token"]).json()["result"]
    assert not result.get("isError")
    assert len(json.loads(result["content"][0]["text"])["days"]) == 2


GEMINI = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-"


@pytest.mark.parametrize("callback", [
    "https://chatgpt.com/connector_platform_oauth_redirect",
    GEMINI + "123456789-health_example_com",
    "http://localhost:53124/callback",
    "http://localhost:53124/oauth/callback",
], ids=["ChatGPT", "Gemini", "Claude Code", "Gemini CLI"])
def test_other_agents_can_sign_in(web, callback):
    token = sign_in(web, callback).json()["access_token"]
    assert call(web, "tools/list", token=token).status_code == 200


@pytest.mark.parametrize("callback", [
    "https://chatgpt.com/other",
    "https://chatgpt.com.evil.example/connector_platform_oauth_redirect",
    "https://oauth-redirect.googleusercontent.com/r/another-project",
    "https://oauth-redirect.googleusercontent.com.evil.example/r/user_bound_custom-mcp-1",
    "https://x@oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-1",
    GEMINI + "1/../../another-project",
    GEMINI + "1/%2e%2e/another-project",
    GEMINI.replace("https", "http") + "1",
    "http://localhost.evil.example:80/oauth/callback",
])
def test_lookalike_return_addresses_are_refused(web, callback):
    assert register(web, callback).status_code == 400


def test_time_without_offset_is_refused(web):
    token = sign_in(web).json()["access_token"]
    result = call(web, "tools/call", {"name": "log_meal", "arguments": {
        "foods": [{"name": "Egg", "calories": 70, "protein_g": 6, "carbs_g": 0, "fat_g": 5}],
        "meal_type": "BREAKFAST", "eaten_at": "2026-01-31T08:00:00"}}, token).json()["result"]
    assert result["isError"]


@pytest.mark.parametrize("change", [
    {"email": "stranger@example.com"},
    {"verified": False},
    {"scopes": SCOPES[:-1]},
], ids=["stranger", "unverified email", "permission withheld"])
def test_others_are_refused_before_tokens_are_stored(web, google, change):
    for name, value in change.items():
        setattr(google, name, value)
    response = sign_in(web)
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_grant"
    assert web.auth_provider.saved == []


def test_removed_account_loses_access(web):
    token = sign_in(web).json()["access_token"]
    assert web.auth_provider.saved
    web.auth_provider._token_validator._allowed_emails = frozenset({"other@example.com"})
    assert call(web, "tools/list", token=token).status_code == 401


def test_unknown_redirects_are_refused(web):
    response = register(web, "https://evil.example.com/callback")
    if response.status_code < 400:
        response = web.get("/authorize", params={
            "client_id": response.json()["client_id"], "response_type": "code",
            "redirect_uri": "https://evil.example.com/callback", "state": "x",
            "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
        assert response.status_code == 400
        assert "location" not in response.headers


async def test_stored_tokens_are_encrypted(web, raw_store):
    sign_in(web)
    contents = str(vars(raw_store)) + "".join(
        str(vars(entry)) for name in dir(raw_store) if name == "_cache"
        for entry in getattr(raw_store, name).values() if hasattr(entry, "__dict__"))
    collection = web.auth_provider._upstream_token_store
    assert web.auth_provider.saved
    stored = await raw_store.get(
        key=web.auth_provider.saved[0], collection=collection._default_collection)
    assert stored and "google-refresh" not in json.dumps(stored) + contents


def test_storage_keys_are_safe_for_firestore():
    for key in ("https://claude.ai/oauth/metadata", "S_abc", "H_abc", ".."):
        HashedKeys().validate(key)
        assert re.fullmatch(r"[0-9a-f]{64}", HashedKeys().sanitize(key))


@pytest.mark.parametrize("change", [
    {"ALLOWED_EMAILS": ""}, {"ALLOWED_EMAILS": " , "}, {"SIGNING_KEY": "short"},
    {"TOKEN_STORE": "disk"}])
def test_unsafe_config_stops_startup(change):
    with pytest.raises(ConfigError):
        Config.from_env({**ENV, **change})


def test_config_does_not_print_secrets():
    text = repr(Config.from_env(ENV))
    assert "google-secret" not in text and "ssss" not in text and "me@" not in text
