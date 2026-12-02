"""
Development-only mock authentication parser.
Strictly isolated from production code paths; refuses both import and execution
unless ENVIRONMENT is non-production AND USE_FAKE_INTEGRATIONS is enabled.
"""

from typing import Any

from fastapi import HTTPException, status

from app.core.config import settings

if not (settings.is_non_production and settings.USE_FAKE_INTEGRATIONS):
    raise RuntimeError(
        "app.core.dev_auth is strictly disabled outside non-production fake-integration mode."
    )


def parse_mock_token(token: str) -> dict[str, Any] | None:
    """
    Parses deterministic mock test tokens (e.g., 'mock:user_email:org_id' or 'mock:user_id').
    Strictly forbidden outside non-production fake-integration mode.
    """
    if not (settings.is_non_production and settings.USE_FAKE_INTEGRATIONS):
        raise RuntimeError("Mock authentication tokens are strictly disabled in this environment.")

    cleaned = token.strip()
    if not cleaned.lower().startswith("mock:"):
        return None

    parts = cleaned.split(":")
    if len(parts) < 2 or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed mock token format. Expected 'mock:<user_id_or_email>[:<org_id>]'.",
        )

    sub = parts[1].strip()
    org_id = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None

    return {
        "sub": sub,
        "org_id": org_id,
        "iss": settings.CLERK_ISSUER or "https://mock.local",
        "aud": "agentic-hr-mock",
        "mock": True,
    }
