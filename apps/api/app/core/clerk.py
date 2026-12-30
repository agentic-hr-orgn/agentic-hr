"""
Clerk Authentication & JWKS Token Verification Engine for Agentic HR Core.
Complies with ADR 002, ADR 006, and Clerk OpenID Connect / JWKS specifications.
Validates RS256 JWT signatures against Clerk JWKS, enforces exp/nbf/iss/azp,
and extracts verified subject (user) and organization claims.
"""

import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from fastapi import HTTPException, status
from jwt import PyJWKClient

from app.core.config import settings
from app.core.dev_identities import DEFAULT_OWNER_EMAIL

logger = logging.getLogger("agentic_hr.clerk")

# Default seeded demo tenant and owner account for local development fallback
DEFAULT_DEV_CLERK_ORG_ID = "org_acme_tech_01"
DEFAULT_DEV_OWNER_EMAIL = DEFAULT_OWNER_EMAIL

# Global PyJWKClient cache
_jwks_client: PyJWKClient | None = None
_jwks_client_url: str | None = None
_jwks_override_keys: dict[str, Any] = {}
_clerk_email_cache: dict[str, tuple[str, float]] = {}
_CLERK_EMAIL_CACHE_TTL_SECONDS = 300.0


def _is_configured_clerk_url(url: str | None) -> bool:
    """Returns True when a Clerk URL setting is non-empty and not a placeholder."""
    return bool(url and url.strip() and "<" not in url and ">" not in url)


def _safe_log_sub(sub: object) -> str:
    """Masks email-shaped subjects from security warning logs."""
    raw = str(sub or "")
    return "<redacted-email-sub>" if "@" in raw else raw


async def resolve_clerk_user_email(clerk_user_id: str) -> str | None:
    """
    Resolves a Clerk user's primary verified email via Clerk Backend API when standard
    Clerk session JWTs omit the email claim. Cached in-memory for 5 minutes per clerk_user_id.
    Returns None if CLERK_SECRET_KEY is not configured or the lookup fails.
    """
    if not clerk_user_id or not settings.CLERK_SECRET_KEY:
        return None

    now = time.monotonic()
    cached = _clerk_email_cache.get(clerk_user_id)
    if cached and cached[1] > now:
        return cached[0]

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://api.clerk.com/v1/users/{clerk_user_id}",
                headers={"Authorization": f"Bearer {settings.CLERK_SECRET_KEY}"},
            )
            if resp.status_code != 200:
                logger.warning(
                    f"Clerk Backend API user lookup failed for '{clerk_user_id}': HTTP {resp.status_code}"
                )
                return None
            data = resp.json()
    except Exception as exc:
        logger.warning(f"Clerk Backend API user lookup error for '{clerk_user_id}': {exc}")
        return None

    primary_id = data.get("primary_email_address_id")
    email_entries = data.get("email_addresses") or []
    resolved: str | None = None
    for entry in email_entries:
        if not isinstance(entry, dict):
            continue
        addr = entry.get("email_address")
        verification = entry.get("verification") or {}
        is_verified = verification.get("status") == "verified"
        if addr and entry.get("id") == primary_id and is_verified:
            resolved = str(addr).strip().lower()
            break
    if not resolved:
        for entry in email_entries:
            if not isinstance(entry, dict):
                continue
            addr = entry.get("email_address")
            verification = entry.get("verification") or {}
            if addr and verification.get("status") == "verified":
                resolved = str(addr).strip().lower()
                break

    if resolved:
        _clerk_email_cache[clerk_user_id] = (resolved, now + _CLERK_EMAIL_CACHE_TTL_SECONDS)
    return resolved


async def revoke_clerk_org_membership(org_id: str, clerk_user_id: str) -> bool:
    """
    Best-effort removal of a user's Clerk organization membership via Clerk Backend API.
    Logs HTTP status codes or exception class names only (never tokens or PII) and never raises.
    """
    clean_org = (org_id or "").strip()
    clean_user = (clerk_user_id or "").strip()
    if not clean_org or not clean_user or not settings.CLERK_SECRET_KEY:
        return False

    encoded_org = quote(clean_org, safe="")
    encoded_user = quote(clean_user, safe="")
    url = f"https://api.clerk.com/v1/organizations/{encoded_org}/memberships/{encoded_user}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.delete(
                url,
                headers={"Authorization": f"Bearer {settings.CLERK_SECRET_KEY}"},
            )
        if resp.status_code in (200, 204, 404):
            return True
        logger.warning(
            "Clerk org membership revocation returned HTTP %d",
            resp.status_code,
        )
        return False
    except Exception as exc:
        logger.warning(
            "Clerk org membership revocation failed (%s)",
            type(exc).__name__,
        )
        return False


def get_jwks_client() -> PyJWKClient:
    """Returns or initializes the singleton PyJWKClient for Clerk JWKS keys."""
    global _jwks_client, _jwks_client_url
    jwks_url = settings.CLERK_JWKS_URL
    if not _is_configured_clerk_url(jwks_url):
        logger.error("Clerk JWKS client requested while CLERK_JWKS_URL is not configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AUTH_NOT_CONFIGURED: Clerk JWKS URL is not configured.",
        )
    if _jwks_client is None or _jwks_client_url != jwks_url:
        _jwks_client = PyJWKClient(
            jwks_url,
            cache_keys=True,
            max_cached_keys=16,
            cache_jwk_set=True,
            lifespan=3600,
        )
        _jwks_client_url = jwks_url
    return _jwks_client


def register_test_signing_key(kid: str, public_key: Any) -> None:
    """Allows test fixtures to register local public RSA keys for offline JWT testing."""
    if not settings.is_non_production:
        raise RuntimeError(
            "register_test_signing_key is strictly forbidden outside non-production environments."
        )
    _jwks_override_keys[kid] = public_key


def clear_test_signing_keys() -> None:
    """Clears registered test keys."""
    if not settings.is_non_production:
        raise RuntimeError(
            "clear_test_signing_keys is strictly forbidden outside non-production environments."
        )
    _jwks_override_keys.clear()


def _prepare_jwt_verification(token: str) -> tuple[str, str | None, bool, dict[str, Any] | None]:
    """Validates token format, mock-token guard, header algorithm, and Clerk config."""
    if not isinstance(token, str) or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token format: empty authentication token.",
        )

    normalized_token = token.strip()

    # 1. Check for mock token prefix (case-insensitive)
    if normalized_token.lower().startswith("mock:"):
        if not (settings.is_non_production and settings.USE_FAKE_INTEGRATIONS):
            logger.warning("Mock authentication tokens are strictly forbidden in this environment.")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Mock authentication tokens are disabled in this environment.",
            )
        from app.core.dev_auth import parse_mock_token

        mock_claims = parse_mock_token(normalized_token)
        if mock_claims is not None:
            return normalized_token, None, False, mock_claims

    # 2. Extract and inspect token header safely
    try:
        header = jwt.get_unverified_header(normalized_token)
        if not isinstance(header, dict):
            raise TypeError("JWT header must be a JSON object.")
        kid = header.get("kid")
        alg = header.get("alg")
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        logger.warning(f"Failed to decode JWT header: {exc}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token format: malformed JWT header.",
        ) from exc

    if alg != "RS256":
        logger.warning(f"Rejected unsupported JWT algorithm: {alg}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Unsupported token algorithm '{alg}'. Only RS256 is permitted.",
        )

    # 3. Ensure Clerk issuer/JWKS are configured (test override keys only allowed in non-prod)
    used_test_override_key = bool(
        settings.is_non_production and isinstance(kid, str) and kid and kid in _jwks_override_keys
    )
    issuer_ok = _is_configured_clerk_url(settings.CLERK_ISSUER)
    jwks_ok = _is_configured_clerk_url(settings.CLERK_JWKS_URL)
    if not issuer_ok or (not jwks_ok and not used_test_override_key):
        logger.error(
            "AUTH_NOT_CONFIGURED: CLERK_ISSUER or CLERK_JWKS_URL is missing during JWT verification."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AUTH_NOT_CONFIGURED: Clerk authentication is not configured.",
        )

    return normalized_token, (kid if isinstance(kid, str) else None), used_test_override_key, None


def _decode_and_verify_jwt(
    normalized_token: str,
    key: Any,
    *,
    used_test_override_key: bool,
) -> dict[str, Any]:
    """Verifies RS256 signature, required exp, nbf, iat, iss, and azp claims."""
    leeway_s = int(settings.CLERK_JWT_LEEWAY_SECONDS)
    try:
        payload = jwt.decode(
            normalized_token,
            key,
            algorithms=["RS256"],
            issuer=settings.CLERK_ISSUER,
            leeway=leeway_s,
            options={
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_iss": True,
                "require": ["exp"],
            },
        )
    except jwt.ExpiredSignatureError as exc:
        logger.info("Rejected expired JWT token (leeway_s=%d)", leeway_s)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired.",
        ) from exc
    except jwt.ImmatureSignatureError as exc:
        logger.info("Rejected immature JWT token (nbf/iat in future, leeway_s=%d)", leeway_s)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token is not yet valid.",
        ) from exc
    except jwt.InvalidIssuedAtError as exc:
        logger.info("Rejected JWT token with invalid iat claim (leeway_s=%d)", leeway_s)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has an invalid issued-at claim.",
        ) from exc
    except jwt.InvalidIssuerError as exc:
        logger.warning("Rejected JWT token with invalid issuer (leeway_s=%d)", leeway_s)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has an invalid issuer.",
        ) from exc
    except jwt.InvalidSignatureError as exc:
        logger.warning("Rejected JWT token with invalid signature (leeway_s=%d)", leeway_s)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token signature verification failed.",
        ) from exc
    except jwt.PyJWTError as exc:
        logger.warning("JWT verification error (leeway_s=%d): %s", leeway_s, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token verification failed.",
        ) from exc

    allowed_parties = settings.clerk_authorized_parties
    if allowed_parties:
        azp = payload.get("azp")
        if not isinstance(azp, str) or azp.strip() not in allowed_parties:
            logger.warning(
                "Token azp '%s' is not in configured CLERK_AUTHORIZED_PARTY allowlist.", azp
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication token authorized party mismatch.",
            )

    # Mark live Clerk JWKS tokens (distinguishing live browser Clerk dev sessions from offline unit test tokens)
    if not used_test_override_key:
        payload["_live_clerk_dev_jwt"] = True

    return payload


def verify_clerk_token(token: str) -> dict[str, Any]:
    """
    Cryptographically verifies a Clerk JWT session token synchronously.
    1. Checks for mock tokens strictly in non-production fake-integration mode.
    2. Fails closed with 503 AUTH_NOT_CONFIGURED when Clerk issuer/JWKS are unconfigured.
    3. Validates RS256 signature against Clerk JWKS or non-production registered test key.
    4. Validates required expiration (exp), not-before (nbf), issuer (iss), and azp.
    5. Returns verified claims payload dictionary.
    """
    normalized_token, kid, used_test_override_key, mock_claims = _prepare_jwt_verification(token)
    if mock_claims is not None:
        return mock_claims

    key: Any = None
    if used_test_override_key and kid is not None:
        key = _jwks_override_keys[kid]
    else:
        try:
            jwks = get_jwks_client()
            signing_key = jwks.get_signing_key_from_jwt(normalized_token)
            key = signing_key.key
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(f"Failed to resolve signing key from Clerk JWKS: {exc}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to verify token signature: public key resolution failed.",
            ) from exc

    return _decode_and_verify_jwt(
        normalized_token,
        key,
        used_test_override_key=used_test_override_key,
    )


async def verify_clerk_token_async(token: str) -> dict[str, Any]:
    """
    Async variant of `verify_clerk_token` that offloads blocking JWKS HTTP resolution
    to a worker thread via `asyncio.to_thread` so the FastAPI event loop never stalls.
    """
    normalized_token, kid, used_test_override_key, mock_claims = _prepare_jwt_verification(token)
    if mock_claims is not None:
        return mock_claims

    key: Any = None
    if used_test_override_key and kid is not None:
        key = _jwks_override_keys[kid]
    else:
        try:
            jwks = get_jwks_client()
            signing_key = await asyncio.to_thread(jwks.get_signing_key_from_jwt, normalized_token)
            key = signing_key.key
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(f"Failed to resolve signing key from Clerk JWKS: {exc}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to verify token signature: public key resolution failed.",
            ) from exc

    return _decode_and_verify_jwt(
        normalized_token,
        key,
        used_test_override_key=used_test_override_key,
    )


def require_active_organization_claim(claims: dict[str, Any]) -> str:
    """
    Enforces presence of an active Clerk organization claim (org_id).
    - Outside non-production + DEV_CLERK_ORG_FALLBACK, strictly fails closed with HTTP 403.
    - When non-production, DEV_CLERK_ORG_FALLBACK=True, and USE_FAKE_INTEGRATIONS=True,
      maps a live Clerk dev JWT without an org_id claim (Personal Account) to DEFAULT_DEV_CLERK_ORG_ID.
    """
    org_id = claims.get("org_id")
    if org_id and str(org_id).strip():
        return str(org_id).strip()

    if (
        settings.is_non_production
        and settings.DEV_CLERK_ORG_FALLBACK
        and settings.USE_FAKE_INTEGRATIONS
        and claims.get("_live_clerk_dev_jwt")
    ):
        logger.info(
            "Local dev Clerk session (sub='%s') has no active org_id; mapping to demo tenant '%s'.",
            _safe_log_sub(claims.get("sub")),
            DEFAULT_DEV_CLERK_ORG_ID,
        )
        claims["org_id"] = DEFAULT_DEV_CLERK_ORG_ID
        return DEFAULT_DEV_CLERK_ORG_ID

    logger.warning(
        "User sub='%s' attempted access without an active organization",
        _safe_log_sub(claims.get("sub")),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="No active organization selected. Please select an organization to proceed.",
    )
