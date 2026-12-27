"""Google sign-in, limited to an allowlist of accounts."""
import hashlib
import logging

from fastmcp.server.auth import TokenVerifier
from fastmcp.server.auth.providers.google import GoogleProvider
from key_value.aio._utils.sanitization import SanitizationStrategy
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.provider import TokenError

from .config import SCOPES, Config

logger = logging.getLogger(__name__)

# Where sign-in may return to. Keep these narrow, since each receives a sign-in code.
CLIENT_REDIRECTS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    # Gemini adds the user and server to the end. Other apps share this host, so the
    # prefix is required.
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-*",
    # Claude Code, then Gemini CLI.
    "http://localhost:*/callback",
    "http://127.0.0.1:*/callback",
    "http://localhost:*/oauth/callback",
    "http://127.0.0.1:*/oauth/callback",
]
CLIENT_REGISTRATION_TTL = 30 * 24 * 3600


class HashedKeys(SanitizationStrategy):
    """Store every key as a SHA-256 hash.

    Client IDs can be URLs, which Firestore rejects as document IDs. The library's
    own strategy refuses keys starting with "S_" or "H_", which random tokens
    sometimes do.
    """

    def sanitize(self, value):
        return hashlib.sha256(value.encode()).hexdigest()

    def validate(self, value):
        pass


class AllowlistVerifier(TokenVerifier):
    """Accept a Google token only if it belongs to an allowed, verified email."""

    def __init__(self, inner, allowed_emails):
        super().__init__(required_scopes=inner.required_scopes)
        self._inner = inner
        self._allowed_emails = allowed_emails

    async def verify_token(self, token):
        access = await self._inner.verify_token(token)
        if access is None:
            return None
        email = str(access.claims.get("email") or "").lower()
        verified = access.claims.get("email_verified") in (True, "true")
        if not verified or email not in self._allowed_emails:
            logger.warning("Rejected a Google account that is not on the allowlist")
            return None
        return access


class AllowlistedGoogleProvider(GoogleProvider):
    def __init__(self, *, allowed_emails, **kwargs):
        super().__init__(**kwargs)
        self._token_validator = AllowlistVerifier(self._token_validator, allowed_emails)

    async def exchange_authorization_code(self, client, authorization_code):
        # The parent stores Google's tokens before validating them, so check first.
        code = await self._code_store.get(key=authorization_code.code)
        if code is None:
            raise TokenError("invalid_grant", "Authorization code not found")
        if await self._token_validator.verify_token(code.idp_tokens["access_token"]) is None:
            await self._code_store.delete(key=authorization_code.code)
            raise TokenError(
                "invalid_grant",
                "This account is not allowed, or a requested permission was not granted.")
        return await super().exchange_authorization_code(client, authorization_code)


def build_store(config: Config):
    if config.token_store == "memory":
        store = MemoryStore()
    else:
        from key_value.aio.stores.firestore import FirestoreStore

        store = FirestoreStore(key_sanitization_strategy=HashedKeys())
    return FernetEncryptionWrapper(
        store, source_material=config.encryption_key, salt="mcp-google-health-oauth")


def build_auth(config: Config, store=None):
    return AllowlistedGoogleProvider(
        allowed_emails=config.allowed_emails,
        client_id=config.client_id,
        client_secret=config.client_secret,
        base_url=config.public_url,
        required_scopes=SCOPES,
        allowed_client_redirect_uris=CLIENT_REDIRECTS,
        client_storage=store or build_store(config),
        jwt_signing_key=config.signing_key,
        client_registration_ttl_seconds=CLIENT_REGISTRATION_TTL,
        cache_ttl_seconds=300,
        token_expiry_threshold_seconds=60,
    )
