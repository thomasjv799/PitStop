"""Environment-backed settings for the web tier.

Read at import time so a missing SESSION_SECRET fails at start-up rather
than on the first request that tries to set a cookie.
"""

import os
import secrets

from utils.env import env_bool, env_int, env_str

# Google's OIDC discovery document lives at a fixed, well-known address.
GOOGLE_ISSUER = "https://accounts.google.com"

# Set by the platform, not by us. On a serverless host there is no single
# long-lived process: requests land on whichever instance is warm.
SERVERLESS_MARKERS = ("VERCEL", "AWS_LAMBDA_FUNCTION_NAME", "FUNCTION_TARGET",
                      "K_SERVICE")


def on_serverless() -> bool:
    return any(os.getenv(name) for name in SERVERLESS_MARKERS)

# The five expiry columns, in the order the dashboard shows them. The short
# label is the matrix column head; the long one is what the action dialog and
# the reminder copy say.
DOCUMENTS: tuple[tuple[str, str, str], ...] = (
    ("insurance_valid_until", "Insurance", "Insurance"),
    ("pucc_valid_until", "PUCC", "Pollution (PUCC)"),
    ("fitness_valid_until", "Fitness", "Fitness / RC"),
    ("mv_tax_valid_until", "MV Tax", "MV Tax"),
    ("permit_valid_until", "Permit", "Permit"),
)

DOCUMENT_FIELDS = tuple(f for f, _, _ in DOCUMENTS)
LONG_LABELS = {f: long for f, _, long in DOCUMENTS}

# The cron sweep's escalating schedule, in cron/reminder_sweep.py order.
REMINDER_OFFSETS = (-7, -3, -1, 0, 1, 3, 7, 15, 30)
# How late the sweep will still send one, after a run that did not happen.
REMINDER_CATCH_UP_DAYS = 2

# Snooze windows offered in the UI. "forever" stores NULL in
# reminder_snooze.snoozed_until, which the schema reads as a permanent ignore.
SNOOZE_OPTIONS = (("7", "7 days"), ("14", "14 days"), ("30", "30 days"),
                  ("forever", "Indefinitely"))

# The timeline page's window, in days either side of today.
TIMELINE_PAST = 60
TIMELINE_FUTURE = 90

# The nav. Adding a page is one line here — nothing else enumerates them.
NAV = (
    ("dashboard", "/", "Dashboard"),
    ("fleet", "/fleet", "Fleet"),
    ("timeline", "/timeline", "Timeline"),
    ("costs", "/costs", "Costs"),
)

# Shown only to admins, appended to NAV.
ADMIN_NAV = (("users", "/admin/users", "People"),)

# A document this many days out or nearer counts as "due soon".
SOON_DAYS = env_int("WEB_SOON_DAYS", 30)


class Settings:
    """Resolved once at import; see .env.example for the full list."""

    def __init__(self) -> None:
        # dev    — DEV_USER is signed in by the sign-in button, no IdP, and
        #          treated as an approved admin. Local work only.
        # google — Google sign-in. Anyone with a Google account can sign in;
        #          an admin must approve them before they see any fleet data.
        # oidc   — the same flow against any other OpenID Connect provider
        #          (docs/sso.md).
        # mock   — a dummy provider served by this app, to try single sign-on
        #          without a real one. It checks no password, so it also needs
        #          ALLOW_MOCK_SSO=1 and never runs on a serverless host.
        self.auth_mode = env_str("AUTH_MODE", "dev").lower()
        self.allow_mock_sso = env_bool("ALLOW_MOCK_SSO", False)
        self.dev_user = env_str("DEV_USER", "dev")
        self.dev_user_name = env_str("DEV_USER_NAME", "Local dev")

        self.oidc_issuer = env_str("OIDC_ISSUER", GOOGLE_ISSUER).rstrip("/")
        self.oidc_client_id = env_str("OIDC_CLIENT_ID")
        self.oidc_client_secret = env_str("OIDC_CLIENT_SECRET")
        self.oidc_scopes = env_str("OIDC_SCOPES", "openid email profile")
        self.oidc_provider_name = env_str(
            "OIDC_PROVIDER_NAME",
            "Google" if self.issuer_is_google else "single sign-on",
        )

        # The callback URL registered with the provider. Normally derived
        # from the request, but behind a TLS-terminating reverse proxy that
        # yields http:// while the provider has https:// registered, and the
        # handshake fails with redirect_uri_mismatch. Set this explicitly and
        # the guesswork goes away.
        self.oidc_redirect_uri = env_str("OIDC_REDIRECT_URI")

        # The owner. On their first sign-in this address is approved as an
        # admin automatically — otherwise there would be nobody able to
        # approve the first account. Matched case-insensitively, and only
        # ever applied when creating the row.
        self.admin_email = env_str("ADMIN_EMAIL").lower()

        # Misconfiguration is collected, not raised. Raising here happens at
        # import, which on a serverless host means the function dies before it
        # can say why — an opaque 500 with the reason only in a log you have to
        # go find. The app starts, refuses to serve, and explains itself.
        # Two kinds of wrong, and they deserve different treatment.
        #   errors   — cannot serve safely at all (auth and session config).
        #              Every request is refused.
        #   warnings — will fail when it is used, not before. DATABASE_URI is
        #              read lazily, and the tests deliberately leave it unset so
        #              the integration suite skips; blocking on it would mean
        #              the app refuses to start in its own test environment.
        self.config_errors: list[str] = []
        self.config_warnings: list[str] = []

        # Generating a secret is only safe when there is exactly one process
        # that keeps it: a local run, where the cost is that sessions do not
        # survive a restart. On a serverless host every instance would
        # generate its own, so a cookie signed by one fails to verify on the
        # next and the user is bounced back to sign-in on their second page.
        # That holds in dev mode too — it is about how many processes exist,
        # not about which auth mode is configured.
        secret = env_str("SESSION_SECRET")
        self.session_secret_explicit = bool(secret)
        if not secret:
            generate = (
                'python -c "import secrets;print(secrets.token_urlsafe(32))"'
            )
            if self.auth_mode != "dev":
                self.config_errors.append(
                    f"SESSION_SECRET is required when AUTH_MODE is not 'dev'. "
                    f"Generate one with: {generate}"
                )
            elif on_serverless():
                self.config_errors.append(
                    "SESSION_SECRET is required on a serverless host. Each "
                    "instance would otherwise generate its own, so a session "
                    "cookie signed by one instance fails on the next and every "
                    "page bounces back to sign-in. "
                    f"Generate one with: {generate}"
                )
            secret = secrets.token_urlsafe(32)
        self.session_secret = secret

        if self.auth_mode not in ("dev", "google", "oidc", "mock"):
            # The value stays out of it: this list is served to every visitor,
            # and a secret pasted into the wrong box would be too.
            self.config_errors.append(
                "AUTH_MODE is not one of: dev, google, oidc, mock"
            )
        if self.auth_mode == "mock" and not self.allow_mock_sso:
            self.config_errors.append(
                "AUTH_MODE=mock also needs ALLOW_MOCK_SSO=1. The dummy "
                "provider lets anyone sign in as anyone, so one setting is "
                "not enough to turn it on"
            )
        if self.auth_mode == "mock" and on_serverless():
            self.config_errors.append(
                "AUTH_MODE=mock never runs on a serverless host, whatever "
                "else is set: it checks no password. Use AUTH_MODE=google or "
                "AUTH_MODE=oidc here"
            )
        if self.is_oidc and not self.oidc_client_id:
            self.config_errors.append(
                f"OIDC_CLIENT_ID is required when AUTH_MODE={self.auth_mode}"
            )
        if self.is_oidc and not self.oidc_client_secret:
            self.config_errors.append(
                f"OIDC_CLIENT_SECRET is required when AUTH_MODE={self.auth_mode}"
            )
        if self.is_oidc and not self.admin_email:
            self.config_errors.append(
                f"ADMIN_EMAIL is required when AUTH_MODE={self.auth_mode} — "
                "without it no account can ever be approved, because there is "
                "no admin"
            )
        if not env_str("DATABASE_URI"):
            self.config_warnings.append(
                "DATABASE_URI is not set — pages that read the fleet will fail"
            )

        self.session_https_only = env_bool("SESSION_HTTPS_ONLY", False)
        self.session_max_age = env_int("SESSION_MAX_AGE", 60 * 60 * 12)

    @property
    def is_oidc(self) -> bool:
        """True whenever a real identity provider is in play."""
        return self.auth_mode in ("google", "oidc")

    @property
    def mock_sso_active(self) -> bool:
        """Whether the dummy provider may answer at all.

        Every condition is checked again here, not just in config_errors, so
        its routes stay shut even if the configuration page is bypassed.
        """
        return (
            self.auth_mode == "mock"
            and self.allow_mock_sso
            and self.session_secret_explicit
            and not on_serverless()
        )

    @property
    def issuer_is_google(self) -> bool:
        return self.oidc_issuer == GOOGLE_ISSUER

    @property
    def issuer_host(self) -> str:
        """Just the host, for the 'you'll be redirected to …' line."""
        without_scheme = self.oidc_issuer.split("://", 1)[-1]
        return without_scheme.split("/", 1)[0]


settings = Settings()
