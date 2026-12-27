"""
Static & Security Hygiene Verification for Production Docker Assets (P2-55).

Proves:
- `apps/api/Dockerfile` defines pinned base images (zero `:latest`), `migrate`/`worker`/`api`
  targets, non-root UID `10001`, `WITH_OCR`, `exec "$@"` entrypoint, `--proxy-headers`,
  `${PORT:-8000}`, and stdlib `/health/live` `HEALTHCHECK`.
- `apps/web/Dockerfile` defines pinned Node 24 base image (zero `:latest`), `NEXT_PUBLIC_*`
  build ARGs, `NEXT_OUTPUT_STANDALONE=true`, `scan:bundle`, `.map` removal, non-root UID
  `10001`, and `/sign-in` `HEALTHCHECK`.
- `.dockerignore` excludes `.env*`, `apps/api/tests`, `docs`, `node_modules`, `.next*`, `.local_storage`.
- `apps/web/next.config.mjs` gates `output: "standalone"` behind `NEXT_OUTPUT_STANDALONE`.
- `.github/workflows/ci.yml` defines `docker-build` with SHA-pinned `node24` Docker actions.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_01_api_dockerfile_security_and_targets() -> None:
    dockerfile = (REPO_ROOT / "apps" / "api" / "Dockerfile").read_text(encoding="utf-8")
    assert ":latest" not in dockerfile
    for expected in (
        "python:3.13.18-slim-bookworm@",
        "ghcr.io/astral-sh/uv:0.13.17@",
        "uv sync --frozen --no-dev --package agentic-hr-api",
        "AS migrate",
        "AS worker",
        "AS api",
        "WITH_OCR=true",
        "tesseract-ocr",
        "tesseract-ocr-urd",
        "USER 10001:10001",
        "WORKDIR /app/apps/api",
        'exec "$@"',
        "python -m app.core.preflight",
        "--proxy-headers",
        "${PORT:-8000}",
        "/health/live",
        "ENV PREFLIGHT=false",
    ):
        assert expected in dockerfile, (
            f"Missing expected directive in apps/api/Dockerfile: {expected}"
        )


def test_02_web_dockerfile_and_next_config_standalone_gate() -> None:
    dockerfile = (REPO_ROOT / "apps" / "web" / "Dockerfile").read_text(encoding="utf-8")
    assert ":latest" not in dockerfile
    for expected in (
        "node:24.24.0-bookworm-slim@",
        "corepack prepare pnpm@12.16.1 --activate",
        "NEXT_PUBLIC_API_URL",
        "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY",
        "NEXT_PUBLIC_FEATURE_RECRUITMENT",
        "NEXT_OUTPUT_STANDALONE=true",
        "scan:bundle -- .next",
        "find apps/web/.next -name '*.map' -delete",
        "USER 10001:10001",
        "/sign-in",
        'CMD ["node", "apps/web/server.js"]',
    ):
        assert expected in dockerfile, (
            f"Missing expected directive in apps/web/Dockerfile: {expected}"
        )
    assert "apps/web/public" not in dockerfile

    next_cfg = (REPO_ROOT / "apps" / "web" / "next.config.mjs").read_text(encoding="utf-8")
    assert (
        'output: process.env.NEXT_OUTPUT_STANDALONE === "true" ? "standalone" : undefined'
        in next_cfg
    )


def test_03_dockerignore_excludes_secrets_tests_and_artifacts() -> None:
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (
        ".git",
        "**/node_modules",
        "**/.next*",
        "**/.venv",
        ".env",
        ".env.*",
        "!.env.example",
        "eval-*.md",
        "playwright-report",
        "**/test-results",
        "apps/api/tests",
        "docs",
        ".local_storage",
    ):
        assert required in lines, f"Missing .dockerignore entry: {required}"


def test_04_ci_docker_build_job_and_nightly_no_fallback() -> None:
    ci_raw = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_raw)
    assert "docker-build" in ci["jobs"]
    job = ci["jobs"]["docker-build"]
    assert job["timeout-minutes"] == 30

    sha_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
    uses_refs = [s["uses"] for s in job["steps"] if "uses" in s]
    assert any(u.startswith("docker/setup-buildx-action@") for u in uses_refs)
    assert any(u.startswith("docker/build-push-action@") for u in uses_refs)
    for ref in uses_refs:
        assert sha_re.match(ref), f"Unpinned action ref: {ref}"

    nightly_raw = (REPO_ROOT / ".github" / "workflows" / "nightly-real-eval.yml").read_text(
        encoding="utf-8"
    )
    assert "--no-fallback" in nightly_raw
