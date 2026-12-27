"""Settings, read from environment variables."""
import os
from dataclasses import dataclass, field

SCOPE_PREFIX = "https://www.googleapis.com/auth/googlehealth."
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    SCOPE_PREFIX + "activity_and_fitness.readonly",
    SCOPE_PREFIX + "activity_and_fitness.writeonly",
    SCOPE_PREFIX + "ecg.readonly",
    SCOPE_PREFIX + "health_metrics_and_measurements.readonly",
    SCOPE_PREFIX + "health_metrics_and_measurements.writeonly",
    SCOPE_PREFIX + "irn.readonly",
    SCOPE_PREFIX + "logged_symptoms.writeonly",
    SCOPE_PREFIX + "mindfulness.readonly",
    SCOPE_PREFIX + "mindfulness.writeonly",
    SCOPE_PREFIX + "nutrition.readonly",
    SCOPE_PREFIX + "nutrition.writeonly",
    SCOPE_PREFIX + "profile.readonly",
    SCOPE_PREFIX + "profile.writeonly",
    SCOPE_PREFIX + "settings.readonly",
    SCOPE_PREFIX + "settings.writeonly",
    SCOPE_PREFIX + "sleep.readonly",
    SCOPE_PREFIX + "sleep.writeonly",
]


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str = field(repr=False)
    public_url: str
    allowed_emails: frozenset[str] = field(repr=False)
    signing_key: str = field(repr=False)
    encryption_key: str = field(repr=False)
    token_store: str = "firestore"
    port: int = 8080

    @classmethod
    def from_env(cls, env=os.environ):
        names = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "PUBLIC_URL",
                 "ALLOWED_EMAILS", "SIGNING_KEY", "ENCRYPTION_KEY")
        values = {name: env.get(name, "").strip() for name in names}
        missing = [name for name in names if not values[name]]
        if missing:
            raise ConfigError(f"Missing environment variables: {', '.join(missing)}")

        # An empty allowlist must stop startup, never mean "allow everyone".
        emails = frozenset(
            e.strip().lower() for e in values["ALLOWED_EMAILS"].split(",") if e.strip())
        if not emails:
            raise ConfigError("ALLOWED_EMAILS must list at least one address")
        for name in ("SIGNING_KEY", "ENCRYPTION_KEY"):
            if len(values[name]) < 32:
                raise ConfigError(f"{name} must be at least 32 characters")

        token_store = env.get("TOKEN_STORE", "firestore")
        if token_store not in ("firestore", "memory"):
            raise ConfigError("TOKEN_STORE must be 'firestore' or 'memory'")
        return cls(
            client_id=values["GOOGLE_CLIENT_ID"],
            client_secret=values["GOOGLE_CLIENT_SECRET"],
            public_url=values["PUBLIC_URL"].rstrip("/"),
            allowed_emails=emails,
            signing_key=values["SIGNING_KEY"],
            encryption_key=values["ENCRYPTION_KEY"],
            token_store=token_store,
            port=int(env.get("PORT", "8080")),
        )
