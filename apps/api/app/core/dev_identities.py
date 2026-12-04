"""
RFC 2606 Synthetic Development Identities for Agentic HR Core (P3-07).
Provides non-personal `.example` domain defaults and optional `SEED_*_EMAIL` overrides
strictly restricted to non-production environments.
"""

import os

from app.core.config import settings

DEFAULT_OWNER_EMAIL = "owner@acme-tech.example"
DEFAULT_RECRUITER_EMAIL = "recruiter@acme-tech.example"
DEFAULT_HM_EMAIL = "hm@acme-tech.example"
DEFAULT_EMPLOYEE_EMAIL = "employee@acme-tech.example"
DEFAULT_CANDIDATE1_EMAIL = "candidate1@globex-corp.example"
DEFAULT_CANDIDATE2_EMAIL = "candidate2@acme-tech.example"
DEFAULT_GLOBEX_OWNER_EMAIL = "owner@globex-corp.example"

SEED_EMAIL_ENV_VARS: tuple[str, ...] = (
    "SEED_OWNER_EMAIL",
    "SEED_RECRUITER_EMAIL",
    "SEED_HM_EMAIL",
    "SEED_EMPLOYEE_EMAIL",
    "SEED_CANDIDATE1_EMAIL",
    "SEED_CANDIDATE2_EMAIL",
    "SEED_GLOBEX_OWNER_EMAIL",
)


def enforce_seed_email_env_guard() -> None:
    """
    Fails closed if any SEED_*_EMAIL override is set outside non-production environments.
    Importing this module in staging/production when no SEED_*_EMAIL env var is set is safe.
    """
    if settings.is_non_production:
        return
    configured = [name for name in SEED_EMAIL_ENV_VARS if os.environ.get(name, "").strip()]
    if configured:
        raise RuntimeError(
            "SEED_*_EMAIL overrides are strictly forbidden outside non-production environments "
            f"-- found: {', '.join(configured)}."
        )


def _resolve_seed_email(env_var: str, default_value: str) -> str:
    enforce_seed_email_env_guard()
    override = os.environ.get(env_var, "").strip().lower()
    return override or default_value


def get_owner_email() -> str:
    return _resolve_seed_email("SEED_OWNER_EMAIL", DEFAULT_OWNER_EMAIL)


def get_recruiter_email() -> str:
    return _resolve_seed_email("SEED_RECRUITER_EMAIL", DEFAULT_RECRUITER_EMAIL)


def get_hm_email() -> str:
    return _resolve_seed_email("SEED_HM_EMAIL", DEFAULT_HM_EMAIL)


def get_employee_email() -> str:
    return _resolve_seed_email("SEED_EMPLOYEE_EMAIL", DEFAULT_EMPLOYEE_EMAIL)


def get_candidate1_email() -> str:
    return _resolve_seed_email("SEED_CANDIDATE1_EMAIL", DEFAULT_CANDIDATE1_EMAIL)


def get_candidate2_email() -> str:
    return _resolve_seed_email("SEED_CANDIDATE2_EMAIL", DEFAULT_CANDIDATE2_EMAIL)


def get_globex_owner_email() -> str:
    return _resolve_seed_email("SEED_GLOBEX_OWNER_EMAIL", DEFAULT_GLOBEX_OWNER_EMAIL)


def get_role_email(role_name: str) -> str:
    """Resolves a synthetic role identifier to its configured non-production identity."""
    normalized = role_name.strip().lower()
    mapping = {
        "owner": get_owner_email,
        "recruiter": get_recruiter_email,
        "hr_head": get_recruiter_email,
        "hm": get_hm_email,
        "manager": get_hm_email,
        "employee": get_employee_email,
        "candidate1": get_candidate1_email,
        "candidate2": get_candidate2_email,
        "globex_owner": get_globex_owner_email,
    }
    getter = mapping.get(normalized, get_owner_email)
    return getter()


enforce_seed_email_env_guard()
