import logging
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

# Base directory for locating .env at repository root
BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent
ENV_PATH = BASE_DIR / ".env"
if not ENV_PATH.exists():
    ENV_PATH = Path(__file__).resolve().parent.parent.parent.parent / ".env"

_ALLOWED_ENVIRONMENTS: tuple[str, ...] = ("development", "test", "staging", "production")
_LEGACY_ROLE_SECRETS: frozenset[str] = frozenset(
    f"{role}_secret" for role in ("agentic_hr_app", "agentic_hr_migrator")
)
WEAK_DB_PASSWORDS: frozenset[str] = _LEGACY_ROLE_SECRETS | frozenset(
    {"postgres", "password", "changeme", "change_me", "CHANGE_ME"}
)
_WEAK_DB_PASSWORDS_LOWER: frozenset[str] = frozenset(p.lower() for p in WEAK_DB_PASSWORDS)


def _validate_db_url_credentials(raw_url: str, label: str) -> None:
    """Rejects missing, placeholder, or known-weak DB passwords in staging/production."""
    if "<" in raw_url or ">" in raw_url:
        raise ValueError(f"{label} must not contain placeholder tokens in staging/production.")
    try:
        parsed = make_url(raw_url)
    except Exception as exc:
        raise ValueError(f"{label} is not a valid SQLAlchemy database URL: {exc}") from exc

    password = parsed.password
    if password is None or not password.strip():
        raise ValueError(f"{label} must include a non-empty password in staging/production.")
    if password in WEAK_DB_PASSWORDS or password.lower() in _WEAK_DB_PASSWORDS_LOWER:
        raise ValueError(f"{label} must not use a known weak or default password.")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_PATH) if ENV_PATH.exists() else None,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    PROJECT_NAME: str = "Agentic HR Core"
    ENVIRONMENT: Literal["development", "test", "staging", "production"]
    DEBUG: bool = True
    API_PORT: int = 8000
    FRONTEND_BASE_URL: str = "http://localhost:3000"
    CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
    ]

    # ADR 006: Fake integrations & dev-only fallbacks
    USE_FAKE_INTEGRATIONS: bool = True
    DEV_CLERK_ORG_FALLBACK: bool = False
    AUTH_EMAIL_LINKING_ENABLED: bool = False

    # ADR 002: Infrastructure (Postgres + pgvector, Redis, Temporal)
    MIGRATION_DATABASE_URL: str | None = None
    MIGRATION_LOCK_TIMEOUT_MS: int = Field(default=5000, ge=0)
    DATABASE_URL: str
    DB_STATEMENT_TIMEOUT_MS: int = Field(default=30000, ge=1000, le=300000)
    REDIS_URL: str = "redis://localhost:6379/0"
    TEMPORAL_ADDRESS: str = "localhost:7233"
    TEMPORAL_TASK_QUEUE: str = "agentic-hr-task-queue"
    TEMPORAL_NAMESPACE: str = "default"
    TEMPORAL_TLS_ENABLED: bool = False
    TEMPORAL_API_KEY: str | None = None
    TEMPORAL_TLS_CA_CERT_PATH: str | None = None
    TEMPORAL_TLS_CLIENT_CERT_PATH: str | None = None
    TEMPORAL_TLS_CLIENT_KEY_PATH: str | None = None

    # ADR 003, ADR 007 & ADR 008: Model Routing Tiers & Stage 5 Embeddings
    STRONG_MODEL: str = "gemini-3.8-flash"
    CHEAP_MODEL: str = "gemini-3.5-flash-lite"
    REASONING_MODEL: str = "claude-opus-5-5"
    EMBEDDING_MODEL: str = "gemini-embedding-001"
    EMBEDDING_DIM: int = 768
    EMBEDDING_BATCH_SIZE: int = Field(default=32, ge=1)
    EMBEDDING_MAX_INPUT_TOKENS: int = Field(default=2000, ge=1)
    INGEST_INLINE: bool = False
    STRONG_MODEL_API_KEY: str | None = None
    CHEAP_MODEL_API_KEY: str | None = None
    REASONING_MODEL_API_KEY: str | None = None
    EMBEDDING_MODEL_API_KEY: str | None = None

    # Stage 2 Phase 11 & ADR 007: Central Model Gateway Configuration
    CHEAP_MODEL_PROVIDER: str | None = None
    CHEAP_MODEL_ID: str | None = None
    STRONG_MODEL_PROVIDER: str | None = None
    STRONG_MODEL_ID: str | None = None
    REASONING_MODEL_PROVIDER: str | None = None
    REASONING_MODEL_ID: str | None = None
    PRIVATE_MODEL_PROVIDER: str | None = None
    PRIVATE_MODEL_ID: str | None = None
    PRIVATE_MODEL_API_KEY: str | None = None
    PRIVATE_MODEL_ENDPOINT: str | None = None
    # Secondary-provider failover trios & circuit breaker (P2-56 / ADR 018; PRIVATE & embeddings excluded)
    CHEAP_FALLBACK_PROVIDER: str | None = None
    CHEAP_FALLBACK_MODEL_ID: str | None = None
    CHEAP_FALLBACK_API_KEY: str | None = None
    STRONG_FALLBACK_PROVIDER: str | None = None
    STRONG_FALLBACK_MODEL_ID: str | None = None
    STRONG_FALLBACK_API_KEY: str | None = None
    REASONING_FALLBACK_PROVIDER: str | None = None
    REASONING_FALLBACK_MODEL_ID: str | None = None
    REASONING_FALLBACK_API_KEY: str | None = None
    MODEL_FALLBACK_DATA_PROCESSING_ACK: bool = False
    MODEL_FALLBACK_MAX_RETRIES: int = Field(default=1, ge=0, le=3)
    MODEL_PRIMARY_CIRCUIT_THRESHOLD: int = Field(default=5, ge=1, le=50)
    MODEL_PRIMARY_CIRCUIT_COOLDOWN_SECONDS: float = Field(default=60.0, ge=1.0, le=600.0)
    MODEL_GATEWAY_TIMEOUT_SECONDS: float = 30.0
    MODEL_GATEWAY_MAX_RETRIES: int = 2
    MODEL_GATEWAY_RETRY_BASE_DELAY: float = 0.5
    LANGFUSE_TRACING_ENABLED: bool = False
    LANGFUSE_SAMPLE_RATE: float = Field(default=1.0, ge=0.0, le=1.0)

    # Stage 5 / Sprint 3.4 (P1-02): Multi-Tenant Vector Recall & HNSW Tuning
    VECTOR_HNSW_EF_SEARCH: int = Field(default=100, ge=1, le=1000)
    VECTOR_HNSW_MAX_SCAN_TUPLES: int = Field(default=20000, ge=100)
    VECTOR_EXACT_SCAN_MAX_ROWS: int = Field(default=5000, ge=0)

    # API Keys & Third-party integrations
    GROQ_API_KEY: str | None = None
    GOOGLE_API_KEY: str | None = None
    OPENROUTER_API_KEY: str | None = None

    # Clerk
    NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: str | None = None
    CLERK_SECRET_KEY: str | None = None
    CLERK_ISSUER: str | None = None
    CLERK_JWKS_URL: str | None = None
    CLERK_AUTHORIZED_PARTY: str | None = None
    CLERK_JWT_LEEWAY_SECONDS: int = Field(default=15, ge=0, le=60)

    # Langfuse
    LANGFUSE_PUBLIC_KEY: str | None = None
    LANGFUSE_SECRET_KEY: str | None = None
    LANGFUSE_BASE_URL: str = "https://us.cloud.langfuse.com"

    # Sentry & E2B
    SENTRY_DSN: str | None = None
    E2B_API_KEY: str | None = None

    # Stage 8 Recruitment Posting Channels (optional; absent keys trigger manual_required fallback)
    LINKEDIN_ACCESS_TOKEN: str | None = None
    LINKEDIN_ORG_URN: str | None = None
    ROZEE_API_KEY: str | None = None

    # Stage 8 Prompt 8.3: Bulk CV Intake, Malware Boundary & DocuVerify Parser Limits
    MALWARE_SCANNER_BACKEND: Literal["fake", "clamav"] = "clamav"
    CLAMAV_HOST: str | None = None
    CLAMAV_PORT: int = Field(default=3310, ge=1, le=65535)
    CLAMAV_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0.0, le=60.0)
    CV_MAX_PAGES: int = Field(default=20, ge=1, le=100)
    CV_MAX_EXTRACTED_CHARS: int = Field(default=250_000, ge=1000)
    CV_PARSE_TIMEOUT_SECONDS: int = Field(default=45, ge=1, le=300)
    CV_PARSE_MAX_MEMORY_MB: int = Field(default=512, ge=64, le=4096)
    CV_PARSE_MAX_CONCURRENCY: int = Field(default=10, ge=1, le=32)

    # Stage 8 Prompt 8.4: Enterprise HR Screener & Candidate Portal Lifecycle
    SCREENER_INVITE_TTL_HOURS: int = Field(default=72, ge=1, le=336)
    SCREENER_SESSION_TTL_HOURS: int = Field(default=24, ge=1, le=72)
    SCREENER_MAX_DURATION_MINUTES: int = Field(default=30, ge=5, le=120)
    SCREENER_MAX_FOLLOWUPS_PER_QUESTION: int = Field(default=2, ge=0, le=3)
    SCREENER_CONSENT_VERSION: str = Field(default="v1.0-2026")
    CANDIDATE_DATA_RETENTION_DAYS: int = Field(default=180, ge=30, le=1825)

    # Stage 8 Prompt 8.5: Enterprise Code Tester & Pluggable Sandboxed Runner
    CODE_SANDBOX_PROVIDER: Literal["fake", "e2b", "docker_gvisor"] = "docker_gvisor"
    CODE_SANDBOX_DOCKER_IMAGE_PYTHON: str = "python:3.12-alpine"
    CODE_SANDBOX_DOCKER_IMAGE_NODE: str = "node:20-alpine"
    CODE_SANDBOX_DOCKER_RUNTIME: str = "runsc"
    CODE_TEST_INVITE_TTL_HOURS: int = Field(default=72, ge=1, le=336)
    CODE_TEST_SESSION_TTL_HOURS: int = Field(default=24, ge=1, le=72)
    CODE_TEST_DURATION_MINUTES: int = Field(default=45, ge=10, le=180)
    CODE_TEST_PER_TEST_TIMEOUT_SECONDS: int = Field(default=5, ge=1, le=15)
    CODE_TEST_MEMORY_LIMIT_MB: int = Field(default=256, ge=64, le=512)
    CODE_TEST_MAX_OUTPUT_BYTES: int = Field(default=65536, ge=4096, le=262144)
    CODE_TEST_MAX_CODE_BYTES: int = Field(default=32768, ge=1024, le=65536)
    CODE_TEST_MAX_VISIBLE_RUNS: int = Field(default=25, ge=5, le=100)

    # Google OAuth (Send, Drive File, Calendar Events)
    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: str | None = None
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/connectors/google/oauth/callback"
    SECRET_KEY: str = "agentic-hr-development-secret-key-at-least-32-bytes-long"

    # Sensitive Field Encryption (Stage 2 Phase 9: AES-256-GCM Envelope Encryption)
    FIELD_ENCRYPTION_KEY: str | None = None
    FIELD_ENCRYPTION_KEY_ID: str = "dev-kek-v1"
    FIELD_ENCRYPTION_SECONDARY_KEYS: str | None = None
    FIELD_ENCRYPTION_PREVIOUS_KEYS: str | None = None

    # Redis Rate Limiting (Stage 2 Phase 10)
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_DEFAULT_REQUESTS: int = 60
    RATE_LIMIT_DEFAULT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_FAIL_OPEN: bool = True

    # Stage 5 / Sprint 3: Policy Parsing, Bounded Isolation & Optional Local OCR (ADR 008)
    ENABLE_LOCAL_OCR: bool = False
    OCR_LANGUAGES: str = "urd+eng"
    OCR_MAX_PIXELS: int = Field(default=25_000_000, ge=10_000)
    OCR_PAGE_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    OCR_DOCUMENT_BUDGET_SECONDS: int = Field(default=180, ge=1)
    POLICY_MAX_PAGES: int = Field(default=300, ge=1)
    POLICY_MAX_EXTRACTED_CHARS: int = Field(default=2_000_000, ge=1)
    POLICY_PARSE_TIMEOUT_SECONDS: int = Field(default=120, ge=1)
    POLICY_PARSE_MAX_MEMORY_MB: int = Field(default=1024, ge=64)
    POLICY_DOCX_MAX_UNCOMPRESSED_MB: int = Field(default=100, ge=1)
    POLICY_DOCX_MAX_ENTRIES: int = Field(default=2000, ge=1)
    POLICY_DOCX_MAX_RATIO: int = Field(default=200, ge=1)
    POLICY_PARSE_MAX_CONCURRENCY: int = Field(default=2, ge=1)
    POLICY_PARSE_ISOLATION: Literal["subprocess", "inline"] = "subprocess"

    # Sprint 2 (P2-31 / ADR 013): Object Storage, SSE-KMS & App-Layer Identity Encryption
    STORAGE_BACKEND: Literal["local", "s3", "gcs", "memory"] = "local"
    STORAGE_BUCKET: str | None = None
    STORAGE_PREFIX: str = ""
    STORAGE_REGION: str | None = None
    STORAGE_ENDPOINT_URL: str | None = None
    STORAGE_KMS_KEY_ID: str | None = None
    STORAGE_ENCRYPT_IDENTITY_DOCS: bool = True
    STORAGE_ENCRYPT_ALL_EMPLOYEE_DOCS: bool = False

    # Sprint 3 (P1-05, P1-09, P2-12, P2-11): Policy Brain Verifier, Classifier, Flood Guard & Budgets
    POLICY_BRAIN_LLM_SUPPORT_CHECK_ENABLED: bool = False
    POLICY_BRAIN_LLM_INTENT_ENABLED: bool = True
    POLICY_BRAIN_MAX_AUTO_TICKETS_PER_HOUR: int = Field(default=5, ge=0)
    POLICY_BRAIN_P95_BUDGET_MS: int = Field(default=20000, ge=1000)
    POLICY_BRAIN_TURN_DEADLINE_SECONDS: int = Field(default=30, ge=1)
    POLICY_BRAIN_MAX_REFORMULATIONS: int = Field(default=2, ge=0, le=5)
    POLICY_BRAIN_FORCE_MODEL_NODES: bool = False

    # Sprint 4 (P2-19, P3-27): Stuck-Leave Sweeper & Monthly Accrual Catch-Up
    LEAVE_SWEEPER_GRACE_HOURS: int = Field(default=2, ge=0)
    LEAVE_SWEEPER_ENABLED: bool = True
    LEAVE_ACCRUAL_CATCHUP_MONTHS: int = Field(default=3, ge=0, le=12)

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def _normalize_environment(cls, value: object) -> str:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned in _ALLOWED_ENVIRONMENTS:
                return cleaned
        raise ValueError(
            "ENVIRONMENT must be explicitly set to one of: 'development', 'test', 'staging', 'production'."
        )

    @field_validator("DATABASE_URL")
    @classmethod
    def _validate_non_empty_database_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("DATABASE_URL must be a non-empty database URL.")
        return cleaned

    @field_validator(
        "MIGRATION_DATABASE_URL",
        "TEMPORAL_API_KEY",
        "TEMPORAL_TLS_CA_CERT_PATH",
        "TEMPORAL_TLS_CLIENT_CERT_PATH",
        "TEMPORAL_TLS_CLIENT_KEY_PATH",
        "CLERK_ISSUER",
        "CLERK_JWKS_URL",
        "STORAGE_BUCKET",
        "STORAGE_REGION",
        "STORAGE_ENDPOINT_URL",
        "STORAGE_KMS_KEY_ID",
        "FIELD_ENCRYPTION_SECONDARY_KEYS",
        "FIELD_ENCRYPTION_PREVIOUS_KEYS",
        "CHEAP_FALLBACK_PROVIDER",
        "CHEAP_FALLBACK_MODEL_ID",
        "CHEAP_FALLBACK_API_KEY",
        "STRONG_FALLBACK_PROVIDER",
        "STRONG_FALLBACK_MODEL_ID",
        "STRONG_FALLBACK_API_KEY",
        "REASONING_FALLBACK_PROVIDER",
        "REASONING_FALLBACK_MODEL_ID",
        "REASONING_FALLBACK_API_KEY",
        "LINKEDIN_ACCESS_TOKEN",
        "LINKEDIN_ORG_URN",
        "ROZEE_API_KEY",
        "CLAMAV_HOST",
        "E2B_API_KEY",
        mode="before",
    )
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("STORAGE_BACKEND", mode="before")
    @classmethod
    def _normalize_storage_backend(cls, value: object) -> str:
        if value is None:
            return "local"
        if isinstance(value, str):
            return value.strip().lower()
        return str(value).strip().lower()

    @field_validator("POLICY_PARSE_ISOLATION", mode="before")
    @classmethod
    def _normalize_policy_parse_isolation(cls, value: object) -> str:
        if value is None:
            return "subprocess"
        if isinstance(value, str):
            return value.strip().lower()
        return str(value).strip().lower()

    @field_validator("MALWARE_SCANNER_BACKEND", mode="before")
    @classmethod
    def _normalize_malware_scanner_backend(cls, value: object) -> str:
        if value is None:
            return "clamav"
        if isinstance(value, str):
            return value.strip().lower()
        return str(value).strip().lower()

    @field_validator("CODE_SANDBOX_PROVIDER", mode="before")
    @classmethod
    def _normalize_code_sandbox_provider(cls, value: object) -> str:
        if value is None:
            return "docker_gvisor"
        if isinstance(value, str):
            return value.strip().lower()
        return str(value).strip().lower()

    @field_validator("STORAGE_PREFIX", mode="before")
    @classmethod
    def _normalize_storage_prefix(cls, value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip().strip("/")
        return str(value).strip().strip("/")

    @field_validator(
        "REDIS_URL",
        "TEMPORAL_ADDRESS",
        "TEMPORAL_NAMESPACE",
        "FRONTEND_BASE_URL",
        mode="before",
    )
    @classmethod
    def _strip_infra_endpoint(cls, value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return str(value).strip()

    @field_validator("CLERK_AUTHORIZED_PARTY", mode="before")
    @classmethod
    def _normalize_authorized_party(cls, value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            if not value.strip() and "," not in value:
                return None
            parts = [part.strip() for part in value.split(",")]
            if not parts or any(not part for part in parts):
                raise ValueError(
                    "CLERK_AUTHORIZED_PARTY must be a comma-separated list with no empty entries."
                )
            return ",".join(parts)
        raise ValueError("CLERK_AUTHORIZED_PARTY must be a string or None.")

    @property
    def clerk_authorized_parties(self) -> list[str]:
        """Returns configured Clerk authorized party (azp) allowlist."""
        if not self.CLERK_AUTHORIZED_PARTY:
            return []
        return [part.strip() for part in self.CLERK_AUTHORIZED_PARTY.split(",") if part.strip()]

    @property
    def is_non_production(self) -> bool:
        """Returns True strictly when running in development or test environments."""
        return self.ENVIRONMENT in ("development", "test")

    @property
    def should_ingest_inline(self) -> bool:
        """Returns True when policy ingestion should execute synchronously in-process."""
        return (
            bool(self.INGEST_INLINE)
            or self.ENVIRONMENT == "test"
            or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        )

    @model_validator(mode="after")
    def _enforce_production_security_guards(self) -> "Settings":
        """Enforces strict fail-closed configuration guards outside non-production environments."""
        from app.core.encryption import (
            KeyConfigurationError,
            KeyRegistry,
            decode_and_validate_key,
            parse_secondary_keys_json,
            validate_key_id,
        )

        # P2-50: Validate FIELD_ENCRYPTION_PREVIOUS_KEYS alias & historical KEK syntax across all envs
        sec_keys = self.FIELD_ENCRYPTION_SECONDARY_KEYS
        prev_keys = self.FIELD_ENCRYPTION_PREVIOUS_KEYS
        if sec_keys is not None and prev_keys is not None and sec_keys != prev_keys:
            raise ValueError(
                "FIELD_ENCRYPTION_SECONDARY_KEYS and FIELD_ENCRYPTION_PREVIOUS_KEYS cannot both be set with differing values."
            )
        if sec_keys is None and prev_keys is not None:
            self.FIELD_ENCRYPTION_SECONDARY_KEYS = prev_keys

        try:
            validate_key_id(self.FIELD_ENCRYPTION_KEY_ID, setting_name="FIELD_ENCRYPTION_KEY_ID")
            parsed_secondary = parse_secondary_keys_json(
                self.FIELD_ENCRYPTION_SECONDARY_KEYS,
                setting_name="FIELD_ENCRYPTION_SECONDARY_KEYS",
            )
            if parsed_secondary and self.FIELD_ENCRYPTION_KEY and self.FIELD_ENCRYPTION_KEY.strip():
                KeyRegistry(
                    active_key_id=self.FIELD_ENCRYPTION_KEY_ID,
                    active_key_bytes=decode_and_validate_key(
                        self.FIELD_ENCRYPTION_KEY, "FIELD_ENCRYPTION_KEY"
                    ),
                    historical_keys=parsed_secondary,
                )
        except KeyConfigurationError as exc:
            raise ValueError(str(exc)) from exc

        # P2-56: Validate optional per-tier fallback trios (all-3-or-none; distinct from primary)
        any_fallback_configured = False
        for tier in ("CHEAP", "STRONG", "REASONING"):
            fb_provider = getattr(self, f"{tier}_FALLBACK_PROVIDER")
            fb_model_id = getattr(self, f"{tier}_FALLBACK_MODEL_ID")
            fb_api_key = getattr(self, f"{tier}_FALLBACK_API_KEY")
            present = (fb_provider is not None, fb_model_id is not None, fb_api_key is not None)
            if any(present) and not all(present):
                raise ValueError(
                    f"{tier}_FALLBACK_PROVIDER, {tier}_FALLBACK_MODEL_ID, and "
                    f"{tier}_FALLBACK_API_KEY must all be set together or all omitted."
                )
            if all(present):
                any_fallback_configured = True
                prim_provider = getattr(self, f"{tier}_MODEL_PROVIDER")
                prim_model_id = getattr(self, f"{tier}_MODEL_ID")
                if not prim_provider and self.USE_FAKE_INTEGRATIONS:
                    prim_provider = "fake"
                if not prim_model_id and self.USE_FAKE_INTEGRATIONS:
                    prim_model_id = f"fake-{tier.lower()}-model"
                if (
                    prim_provider
                    and prim_model_id
                    and str(fb_provider).strip().lower() == str(prim_provider).strip().lower()
                    and str(fb_model_id).strip().lower() == str(prim_model_id).strip().lower()
                ):
                    raise ValueError(
                        f"{tier} fallback route must differ from primary route by provider or model_id."
                    )

        if self.STORAGE_BACKEND == "memory" and self.ENVIRONMENT != "test":
            raise ValueError(
                "STORAGE_BACKEND='memory' is strictly restricted to ENVIRONMENT='test'."
            )

        # Temporal mTLS cert/key pair validation across all environments
        if bool(self.TEMPORAL_TLS_CLIENT_CERT_PATH) != bool(self.TEMPORAL_TLS_CLIENT_KEY_PATH):
            raise ValueError(
                "TEMPORAL_TLS_CLIENT_CERT_PATH and TEMPORAL_TLS_CLIENT_KEY_PATH must both "
                "be set together or both omitted."
            )

        if self.is_non_production:
            if not self.REDIS_URL:
                self.REDIS_URL = "redis://localhost:6379/0"
            if not self.TEMPORAL_ADDRESS:
                self.TEMPORAL_ADDRESS = "localhost:7233"
            if not self.TEMPORAL_NAMESPACE:
                self.TEMPORAL_NAMESPACE = "default"
        else:
            if not self.REDIS_URL or not self.REDIS_URL.startswith(
                ("redis://", "rediss://", "unix://")
            ):
                raise ValueError(
                    "REDIS_URL must be non-empty and use redis://, rediss://, or unix:// in staging/production."
                )
            if not self.TEMPORAL_ADDRESS:
                raise ValueError(
                    "TEMPORAL_ADDRESS must be non-empty in staging/production environments."
                )
            if (
                not self.TEMPORAL_NAMESPACE
                or "<" in self.TEMPORAL_NAMESPACE
                or ">" in self.TEMPORAL_NAMESPACE
            ):
                raise ValueError(
                    "TEMPORAL_NAMESPACE must be non-empty (no placeholders) in staging/production environments."
                )
            if self.TEMPORAL_API_KEY:
                if "<" in self.TEMPORAL_API_KEY or ">" in self.TEMPORAL_API_KEY:
                    raise ValueError(
                        "TEMPORAL_API_KEY must not contain placeholders in staging/production environments."
                    )
                if not self.TEMPORAL_TLS_ENABLED:
                    raise ValueError(
                        "TEMPORAL_TLS_ENABLED=true is required when TEMPORAL_API_KEY is configured "
                        "in staging/production environments."
                    )
            frontend_url = (self.FRONTEND_BASE_URL or "").strip()
            parsed_frontend = urlparse(frontend_url)
            frontend_host = (parsed_frontend.hostname or "").lower()
            if (
                not frontend_url
                or "<" in frontend_url
                or ">" in frontend_url
                or parsed_frontend.scheme != "https"
                or not frontend_host
                or frontend_host in {"localhost", "127.0.0.1", "::1"}
                or frontend_host.endswith(".localhost")
            ):
                raise ValueError(
                    "FRONTEND_BASE_URL must use https:// with a non-localhost hostname in staging/production."
                )
            if self.POLICY_BRAIN_FORCE_MODEL_NODES:
                raise ValueError(
                    "POLICY_BRAIN_FORCE_MODEL_NODES=true is strictly forbidden in staging/production environments."
                )
            if self.LANGFUSE_TRACING_ENABLED:
                if self.USE_FAKE_INTEGRATIONS:
                    raise ValueError(
                        "LANGFUSE_TRACING_ENABLED=true is strictly forbidden when USE_FAKE_INTEGRATIONS=true in staging/production."
                    )
                if (
                    not self.LANGFUSE_PUBLIC_KEY
                    or not self.LANGFUSE_PUBLIC_KEY.strip()
                    or "<" in self.LANGFUSE_PUBLIC_KEY
                    or ">" in self.LANGFUSE_PUBLIC_KEY
                ):
                    raise ValueError(
                        "LANGFUSE_PUBLIC_KEY must be non-empty (no placeholders) when LANGFUSE_TRACING_ENABLED=true in staging/production."
                    )
                if (
                    not self.LANGFUSE_SECRET_KEY
                    or not self.LANGFUSE_SECRET_KEY.strip()
                    or "<" in self.LANGFUSE_SECRET_KEY
                    or ">" in self.LANGFUSE_SECRET_KEY
                ):
                    raise ValueError(
                        "LANGFUSE_SECRET_KEY must be non-empty (no placeholders) when LANGFUSE_TRACING_ENABLED=true in staging/production."
                    )
                lf_url = (self.LANGFUSE_BASE_URL or "").strip()
                if (
                    not lf_url.startswith("https://")
                    or not urlparse(lf_url).netloc
                    or "<" in lf_url
                    or ">" in lf_url
                ):
                    raise ValueError(
                        "LANGFUSE_BASE_URL must use https:// with a valid host when LANGFUSE_TRACING_ENABLED=true in staging/production."
                    )
            if self.USE_FAKE_INTEGRATIONS:
                raise ValueError(
                    "USE_FAKE_INTEGRATIONS=true is strictly forbidden when ENVIRONMENT=production or staging."
                )
            if self.DEBUG:
                raise ValueError(
                    "DEBUG=true is strictly forbidden in production/staging environments."
                )
            if self.DEV_CLERK_ORG_FALLBACK:
                raise ValueError(
                    "DEV_CLERK_ORG_FALLBACK=true is strictly forbidden in staging/production environments."
                )
            default_secret = "agentic-hr-development-secret-key-at-least-32-bytes-long"
            if (
                not self.SECRET_KEY
                or self.SECRET_KEY.strip() == default_secret
                or len(self.SECRET_KEY.strip()) < 32
            ):
                raise ValueError(
                    "A strong non-default SECRET_KEY (>= 32 characters) is required in production."
                )
            if not self.FIELD_ENCRYPTION_KEY or not self.FIELD_ENCRYPTION_KEY.strip():
                raise ValueError(
                    "FIELD_ENCRYPTION_KEY is required in production for AES-256-GCM PII encryption."
                )
            if self.RATE_LIMIT_FAIL_OPEN:
                raise ValueError(
                    "RATE_LIMIT_FAIL_OPEN=true is strictly forbidden in production; rate limiting must fail closed."
                )
            _validate_db_url_credentials(self.DATABASE_URL, "DATABASE_URL")
            if self.MIGRATION_DATABASE_URL:
                _validate_db_url_credentials(self.MIGRATION_DATABASE_URL, "MIGRATION_DATABASE_URL")

            if not self.CLERK_ISSUER or not self.CLERK_JWKS_URL or not self.CLERK_AUTHORIZED_PARTY:
                raise ValueError(
                    "CLERK_ISSUER, CLERK_JWKS_URL, and CLERK_AUTHORIZED_PARTY are required in staging/production."
                )
            for label, val in (
                ("CLERK_ISSUER", self.CLERK_ISSUER),
                ("CLERK_JWKS_URL", self.CLERK_JWKS_URL),
                ("CLERK_AUTHORIZED_PARTY", self.CLERK_AUTHORIZED_PARTY),
            ):
                if "<" in val or ">" in val:
                    raise ValueError(
                        f"{label} must not contain placeholder values in staging/production."
                    )
            if not self.CLERK_ISSUER.startswith("https://") or not self.CLERK_JWKS_URL.startswith(
                "https://"
            ):
                raise ValueError(
                    "CLERK_ISSUER and CLERK_JWKS_URL must use https:// in staging/production."
                )
            issuer_host = urlparse(self.CLERK_ISSUER).netloc.lower()
            jwks_host = urlparse(self.CLERK_JWKS_URL).netloc.lower()
            if not issuer_host or not jwks_host or issuer_host != jwks_host:
                raise ValueError(
                    "CLERK_JWKS_URL host must match CLERK_ISSUER host in staging/production."
                )
            if not self.clerk_authorized_parties:
                raise ValueError(
                    "CLERK_AUTHORIZED_PARTY must contain at least one valid authorized party."
                )
            if self.CLERK_JWT_LEEWAY_SECONDS > 30:
                raise ValueError(
                    "CLERK_JWT_LEEWAY_SECONDS must be <= 30 in staging/production environments."
                )
            if self.STORAGE_BACKEND not in ("s3", "gcs"):
                raise ValueError(
                    "STORAGE_BACKEND must be 's3' or 'gcs' in staging/production environments; "
                    f"got '{self.STORAGE_BACKEND}'."
                )
            if not self.STORAGE_BUCKET or "<" in self.STORAGE_BUCKET or ">" in self.STORAGE_BUCKET:
                raise ValueError(
                    "STORAGE_BUCKET must be a non-empty bucket name (no placeholders) in staging/production."
                )
            if (
                not self.STORAGE_KMS_KEY_ID
                or "<" in self.STORAGE_KMS_KEY_ID
                or ">" in self.STORAGE_KMS_KEY_ID
            ):
                raise ValueError(
                    "STORAGE_KMS_KEY_ID must be a non-empty KMS key ID (no placeholders) in staging/production."
                )
            if self.POLICY_PARSE_ISOLATION != "subprocess":
                raise ValueError(
                    "POLICY_PARSE_ISOLATION must be 'subprocess' in staging/production environments."
                )
            if self.MALWARE_SCANNER_BACKEND == "fake":
                raise ValueError(
                    "MALWARE_SCANNER_BACKEND='fake' is strictly forbidden in staging/production environments."
                )
            if self.CODE_SANDBOX_PROVIDER == "fake":
                raise ValueError(
                    "CODE_SANDBOX_PROVIDER='fake' is strictly forbidden in staging/production environments."
                )
            if self.CODE_SANDBOX_PROVIDER == "e2b" and (
                not self.E2B_API_KEY
                or not self.E2B_API_KEY.strip()
                or "<" in self.E2B_API_KEY
                or ">" in self.E2B_API_KEY
            ):
                raise ValueError(
                    "E2B_API_KEY must be a non-empty API key (no placeholders) when "
                    "CODE_SANDBOX_PROVIDER='e2b' in staging/production environments."
                )
            if self.FIELD_ENCRYPTION_KEY_ID == "dev-kek-v1":
                raise ValueError(
                    "FIELD_ENCRYPTION_KEY_ID must not use default 'dev-kek-v1' in staging/production environments."
                )
            try:
                KeyRegistry(
                    active_key_id=self.FIELD_ENCRYPTION_KEY_ID,
                    active_key_bytes=decode_and_validate_key(
                        self.FIELD_ENCRYPTION_KEY, "FIELD_ENCRYPTION_KEY"
                    ),
                    historical_keys=parsed_secondary,
                )
            except KeyConfigurationError as exc:
                raise ValueError(str(exc)) from exc
            if any_fallback_configured and not self.MODEL_FALLBACK_DATA_PROCESSING_ACK:
                raise ValueError(
                    "MODEL_FALLBACK_DATA_PROCESSING_ACK=true is required in staging/production "
                    "when any AI fallback tier is configured (ADR 018)."
                )
            if self.AUTH_EMAIL_LINKING_ENABLED:
                logging.getLogger("agentic_hr.config").warning(
                    "AUTH_EMAIL_LINKING_ENABLED=true in %s: verified-email login linking is opted in.",
                    self.ENVIRONMENT,
                )
        return self


settings = Settings()
