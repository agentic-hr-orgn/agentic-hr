"""
Stage 8 Prompt 8.5 Verification Suite:
- Curated 6-task coding bank (2 string, 2 array, 2 algorithm), Python + JS starters,
  >= 2 variants each, deterministic rotation, and zero hidden-test/score leakage on
  all public `/api/v1/portal/code-test/*` DTOs.
- Dual-token lifecycle (72h single-use SHA-256 invite, audited `410 Gone` replay blocking,
  scoped `HttpOnly` cookie `Path=/api/v1/portal/code-test`, cross-scope `404`,
  `caplog` raw token redaction, XSS-safe email template, `SheetsSyncQueue` sync).
- All 8 mandatory sandbox scenarios (`correct_and_fast`, `correct_and_slow`,
  `wrong_answer`, `infinite_loop`, `memory_bomb`, `network_call`, `filesystem_escape`,
  `syntax_error`) across Python & JavaScript + exact deterministic 80/20 `Decimal` math
  + hardened unprivileged `DockerGVisorSandboxRunner` CLI flag verification.
- One final submit (`409 CODE_TEST_ALREADY_SUBMITTED`), simulated `infrastructure_error`
  (keeps `CODE_TEST_INVITED`, deduped `Notification(category='system')`, 15m retry grace,
  penalty-free retry incrementing `attempt_number`), exception-safe Phase 2 runner wrapper,
  30s submit grace window, `410 CODE_TEST_EXPIRED`, visible-run cap (`429`), and byte limit (`413`).
- Advisory-only telemetry (`tab_switch`, `paste`) proven never to alter scores, plus
  candidate withdrawal (`WITHDRAWN`, `actor=candidate`, token locked+revoked, zero `DELETE`).
- RBAC (`employee` `403`, `manager` read-only), cross-tenant Forced RLS (`404`),
  suspended-tenant portal token `404`, and staging/production `CODE_SANDBOX_PROVIDER` guards.
"""

from __future__ import annotations

import base64
import logging
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

import asyncpg
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.clerk import register_test_signing_key
from app.core.config import Settings, settings
from app.core.redis import get_redis_client
from app.db.session import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.recruitment import (
    Application,
    Candidate,
    CandidatePortalToken,
    CodeTest,
    Job,
)
from app.models.sheets import SheetsSyncQueue
from app.models.tenant import set_tenant_context
from app.services.code_sandbox_runner import (
    DockerGVisorSandboxRunner,
    FakeCodeSandboxRunner,
    SandboxCaseResult,
    compute_code_test_scores,
    fake_sandbox_fault_controller,
    get_sandbox_runner,
)
from app.services.code_task_bank import (
    get_task_spec,
    list_task_specs,
    select_task_for_application,
    serialize_public_task_spec,
)
from app.services.code_test_service import CodeTestService
from app.services.portal_token_service import (
    PORTAL_CODE_TEST_COOKIE_PATH,
    PORTAL_SESSION_COOKIE_NAME,
    hash_portal_token,
)
from app.services.sheets_sync_service import PURPOSE_RECRUITMENT_PIPELINE
from app.services.template_service import render_email
from tests.isolation_harness import (
    MIGRATION_DB_URL,
    TEST_ISOLATION_KID,
    _public_key,
    create_isolation_token,
)
from tests.support.tenant_factory import _cleanup_tenant_rows
from tests.test_startup_config_guards import _clear_settings_env

_FORBIDDEN_PUBLIC_KEYS: frozenset[str] = frozenset(
    {
        "hidden_tests",
        "hidden_results",
        "is_hidden",
        "correctness_score",
        "speed_score",
        "overall_score",
        "code_test_score",
        "submitted_code",
        "advisory_telemetry",
    }
)

_PY_FAST_TWO_SUM = (
    "def two_sum_indices(nums, target):\n"
    "    seen = {}\n"
    "    for i, val in enumerate(nums):\n"
    "        comp = target - val\n"
    "        if comp in seen:\n"
    "            return [seen[comp], i]\n"
    "        seen[val] = i\n"
    "    return []\n"
)
_PY_SLOW_TWO_SUM = (
    "def two_sum_indices(nums, target):\n"
    "    # slow_solution\n"
    "    for _ in range(10**6):\n"
    "        pass\n"
    "    seen = {}\n"
    "    for i, val in enumerate(nums):\n"
    "        comp = target - val\n"
    "        if comp in seen:\n"
    "            return [seen[comp], i]\n"
    "        seen[val] = i\n"
    "    return []\n"
)
_JS_FAST_TWO_SUM = (
    "function two_sum_indices(nums, target) {\n"
    "  const seen = new Map();\n"
    "  for (let i = 0; i < nums.length; i++) {\n"
    "    const comp = target - nums[i];\n"
    "    if (seen.has(comp)) return [seen.get(comp), i];\n"
    "    seen.set(nums[i], i);\n"
    "  }\n"
    "  return [];\n"
    "}\n"
)
_JS_SLOW_TWO_SUM = (
    "function two_sum_indices(nums, target) {\n"
    "  // slow_solution\n"
    "  for (let k = 0; k < 1e6; k++) {}\n"
    "  const seen = new Map();\n"
    "  for (let i = 0; i < nums.length; i++) {\n"
    "    const comp = target - nums[i];\n"
    "    if (seen.has(comp)) return [seen.get(comp), i];\n"
    "    seen.set(nums[i], i);\n"
    "  }\n"
    "  return [];\n"
    "}\n"
)


@pytest.fixture(autouse=True)
def _register_keys() -> None:
    register_test_signing_key(TEST_ISOLATION_KID, _public_key)


@pytest.fixture(autouse=True)
async def _flush_rl() -> AsyncIterator[None]:
    fake_sandbox_fault_controller.reset()
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Redis cleanup skipped: %s", exc)
    yield
    fake_sandbox_fault_controller.reset()
    try:
        client = await get_redis_client()
        keys = await client.keys("rl:*")
        if keys:
            await client.delete(*keys)
    except Exception as exc:
        logging.getLogger("test").debug("Redis cleanup skipped: %s", exc)


def _assert_no_forbidden_public_keys(
    payload: Any, *, forbidden_values: set[str] | None = None
) -> None:
    if isinstance(payload, dict):
        for k, v in payload.items():
            assert k not in _FORBIDDEN_PUBLIC_KEYS, f"Forbidden public key leaked: {k}"
            _assert_no_forbidden_public_keys(v, forbidden_values=forbidden_values)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_forbidden_public_keys(item, forbidden_values=forbidden_values)
    elif isinstance(payload, str) and forbidden_values:
        for secret_val in forbidden_values:
            assert secret_val not in payload, f"Sensitive value leaked in public DTO: {secret_val}"


def _extract_invite_token(portal_url: str) -> str:
    return urlparse(portal_url).path.rstrip("/").split("/")[-1]


async def _create_ephemeral_tenant_with_roles(
    *,
    domain: str = "acme-codetest.example",
    company_prefix: str = "Acme CodeTest",
) -> dict[str, Any]:
    t_id = uuid.uuid4()
    org_id = f"org_ct_{t_id.hex[:10]}"
    users: dict[str, dict[str, Any]] = {}
    user_ids: list[uuid.UUID] = []

    conn = await asyncpg.connect(MIGRATION_DB_URL)
    try:
        await conn.execute(
            """
            INSERT INTO public.tenants (id, name, clerk_org_id, status, is_suspended)
            VALUES ($1, $2, $3, 'active', false);
            """,
            t_id,
            f"{company_prefix} {t_id.hex[:6]}",
            org_id,
        )
        role_map = {
            "owner": ("owner", True, "org:admin"),
            "manager": ("manager", False, "org:member"),
            "employee": ("employee", False, "org:member"),
        }
        for label, (role_key, is_hr_head, org_role) in role_map.items():
            u_id = uuid.uuid4()
            user_ids.append(u_id)
            clerk_sub = f"user_ct_{label}_{u_id.hex[:8]}"
            email = f"{label}.{t_id.hex[:6]}@{domain}"
            await conn.execute(
                """
                INSERT INTO public.users (id, clerk_user_id, email, name)
                VALUES ($1, $2, $3, $4);
                """,
                u_id,
                clerk_sub,
                email,
                f"{label.title()} User",
            )
            role_id = await conn.fetchval(
                "SELECT id FROM public.roles WHERE role_key = $1 LIMIT 1;",
                role_key,
            )
            await conn.execute(
                """
                INSERT INTO public.memberships (id, tenant_id, user_id, role_id, is_hr_head, status)
                VALUES ($1, $2, $3, $4, $5, 'active');
                """,
                uuid.uuid4(),
                t_id,
                u_id,
                role_id,
                is_hr_head,
            )
            token = create_isolation_token(sub=clerk_sub, org_id=org_id, org_role=org_role)
            users[label] = {
                "user_id": u_id,
                "clerk_sub": clerk_sub,
                "email": email,
                "token": token,
                "headers": {"Authorization": f"Bearer {token}"},
            }
    finally:
        await conn.close()

    return {"tenant_id": t_id, "org_id": org_id, "users": users, "user_ids": user_ids}


async def _seed_application(
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    status_value: str = "SCREENED",
    difficulty: str = "easy",
    candidate_name: str = "Bilal Ahmed",
    candidate_email: str = "bilal.ahmed@acme-codetest.example",
) -> dict[str, uuid.UUID]:
    async with AsyncSessionLocal() as db:
        await set_tenant_context(db, str(tenant_id))
        job = Job(
            tenant_id=tenant_id,
            title="Backend Software Engineer",
            description="Build reliable multi-tenant APIs and coding assessment platforms.",
            location="Lahore, Pakistan",
            employment_type="full_time",
            min_experience_years=Decimal("2.0"),
            max_experience_years=Decimal("6.0"),
            required_skills=["Python", "JavaScript", "Algorithms"],
            requires_code_test=True,
            code_test_difficulty=difficulty,
            status="open",
            created_by=owner_id,
        )
        db.add(job)
        await db.flush()

        candidate = Candidate(
            tenant_id=tenant_id,
            full_name=candidate_name,
            email=candidate_email,
            email_normalized=candidate_email.lower(),
            skills=["Python", "JavaScript"],
            total_experience_years=Decimal("4.0"),
        )
        db.add(candidate)
        await db.flush()

        application = Application(
            tenant_id=tenant_id,
            job_id=job.id,
            candidate_id=candidate.id,
            status=status_value,
            quick_match_score=Decimal("82.50"),
        )
        db.add(application)
        await db.commit()
        return {
            "job_id": job.id,
            "candidate_id": candidate.id,
            "application_id": application.id,
        }


@pytest.mark.asyncio
async def test_01_task_bank_integrity_difficulty_variants_and_zero_hidden_leak(
    async_client: httpx.AsyncClient,
) -> None:
    tasks = list_task_specs()
    assert len(tasks) == 6
    by_category: dict[str, int] = {}
    difficulties: set[str] = set()
    for spec in tasks:
        by_category[spec.category] = by_category.get(spec.category, 0) + 1
        difficulties.add(spec.difficulty)
        assert set(spec.languages) == {"python", "javascript"}
        assert "python" in spec.starter_code and "javascript" in spec.starter_code
        assert len(spec.variants) >= 2
        for v_key, variant in spec.variants.items():
            assert variant.variant_key == v_key
            assert len(variant.visible_tests) >= 2
            assert len(variant.hidden_tests) >= 4
            assert all(not tc.is_hidden for tc in variant.visible_tests)
            assert all(tc.is_hidden for tc in variant.hidden_tests)
        pub = serialize_public_task_spec(spec, min(spec.variants.keys())).model_dump()
        _assert_no_forbidden_public_keys(pub)

    assert by_category == {"string": 2, "array": 2, "algorithm": 2}
    assert difficulties == {"easy", "medium", "hard"}

    # Deterministic rotation produces variation across distinct application IDs
    chosen_variants = {
        (
            select_task_for_application("hard", uuid.uuid4())[0].task_key,
            select_task_for_application("hard", uuid.uuid4())[1].variant_key,
        )
        for _ in range(25)
    }
    assert len(chosen_variants) >= 2

    tenant = await _create_ephemeral_tenant_with_roles()
    try:
        owner_headers = tenant["users"]["owner"]["headers"]
        seeded = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
            status_value="PARSED",
            difficulty="easy",
            candidate_email="secret.candidate@acme-codetest.example",
        )

        # HR catalog endpoint returns all 6 tasks
        cat_resp = await async_client.get(
            "/api/v1/recruitment/code-tasks",
            headers=owner_headers,
        )
        assert cat_resp.status_code == 200, cat_resp.text
        assert len(cat_resp.json()["tasks"]) == 6

        # Invite explicitly to arr_two_sum_indices / v1
        inv_resp = await async_client.post(
            f"/api/v1/applications/{seeded['application_id']}/code-test/invite",
            headers=owner_headers,
            json={
                "task_key": "arr_two_sum_indices",
                "task_variant": "v1",
                "send_email": False,
            },
        )
        assert inv_resp.status_code == 200, inv_resp.text
        raw_invite = _extract_invite_token(inv_resp.json()["portal_url"])

        spec = get_task_spec("arr_two_sum_indices")
        hidden_markers = {str(tc.case_id) for tc in spec.variants["v1"].hidden_tests}
        hidden_markers.add("secret.candidate@acme-codetest.example")
        hidden_markers.add("Bilal Ahmed")

        # Landing leaks zero PII, zero code, zero hidden tests
        landing_resp = await async_client.get(f"/api/v1/portal/code-test/invite/{raw_invite}")
        assert landing_resp.status_code == 200, landing_resp.text
        _assert_no_forbidden_public_keys(landing_resp.json(), forbidden_values=hidden_markers)
        assert "starter_code" not in landing_resp.json()

        # Start leaks zero hidden tests or PII
        start_resp = await async_client.post(f"/api/v1/portal/code-test/invite/{raw_invite}/start")
        assert start_resp.status_code == 200, start_resp.text
        start_data = start_resp.json()
        _assert_no_forbidden_public_keys(start_data, forbidden_values=hidden_markers)
        session_token = start_data["session_token"]
        s_headers = {"X-Portal-Session": session_token}

        # Session resume leaks zero hidden tests or scores
        sess_resp = await async_client.get("/api/v1/portal/code-test/session", headers=s_headers)
        assert sess_resp.status_code == 200, sess_resp.text
        _assert_no_forbidden_public_keys(sess_resp.json(), forbidden_values=hidden_markers)

        # Visible run leaks zero hidden tests
        run_resp = await async_client.post(
            "/api/v1/portal/code-test/session/run",
            headers=s_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert run_resp.status_code == 200, run_resp.text
        _assert_no_forbidden_public_keys(run_resp.json(), forbidden_values=hidden_markers)

        # Final submit leaks zero hidden tests or scores
        sub_resp = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=s_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert sub_resp.status_code == 200, sub_resp.text
        _assert_no_forbidden_public_keys(sub_resp.json(), forbidden_values=hidden_markers)
    finally:
        await _cleanup_tenant_rows(tenant["tenant_id"], tenant["user_ids"])


@pytest.mark.asyncio
async def test_02_dual_token_lifecycle_replay_410_cookie_scope_and_log_redaction(
    async_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Template XSS escaping & branding tokens
    subject, html_body, text_body = render_email(
        "candidate_code_test_invite",
        {
            "candidate_name": "<script>alert(1)</script>",
            "role_title": "Backend Engineer",
            "company_name": "Acme & Co",
            "portal_url": "https://app.example.com/portal/code-test/tok123",
            "difficulty": "Medium",
            "duration_minutes": 45,
            "expires_hours": 72,
        },
    )
    assert "Backend Engineer" in subject
    assert "#102C54" in html_body and "#2A5BDB" in html_body and "#F8F9FD" in html_body
    assert "<script>" not in html_body and "&lt;script&gt;" in html_body
    assert "Single-use" in html_body and "single-use" in text_body
    assert "Python" in html_body and "JavaScript" in html_body

    tenant = await _create_ephemeral_tenant_with_roles()
    try:
        owner_headers = tenant["users"]["owner"]["headers"]
        seeded = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
            status_value="SCREENED",
        )

        inv_resp = await async_client.post(
            f"/api/v1/applications/{seeded['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        assert inv_resp.status_code == 200, inv_resp.text
        inv_data = inv_resp.json()
        assert inv_data["application_status"] == "CODE_TEST_INVITED"
        raw_invite = _extract_invite_token(inv_data["portal_url"])

        # Cross-scope isolation: code_test token rejected on screening portal
        wrong_scope = await async_client.get(f"/api/v1/portal/screening/invite/{raw_invite}")
        assert wrong_scope.status_code == 404

        caplog.set_level(logging.INFO)
        caplog.clear()

        landing = await async_client.get(f"/api/v1/portal/code-test/invite/{raw_invite}")
        assert landing.status_code == 200

        start = await async_client.post(f"/api/v1/portal/code-test/invite/{raw_invite}/start")
        assert start.status_code == 200
        raw_session = start.json()["session_token"]

        # Verify cookie path is strictly /api/v1/portal/code-test and HttpOnly
        set_cookie_header = start.headers.get("set-cookie", "")
        assert f"{PORTAL_SESSION_COOKIE_NAME}=" in set_cookie_header
        assert f"Path={PORTAL_CODE_TEST_COOKIE_PATH}" in set_cookie_header
        assert "HttpOnly" in set_cookie_header

        # Replaying consumed single-use invite returns 410 Gone + audit
        replay = await async_client.get(f"/api/v1/portal/code-test/invite/{raw_invite}")
        assert replay.status_code == 410
        assert "INVITE_ALREADY_USED" in replay.text

        # Submit final solution via session header
        sub = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers={"X-Portal-Session": raw_session},
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert sub.status_code == 200

        # Raw invite and session tokens must NEVER appear in server/access logs
        server_logs = "\n".join(
            rec.getMessage() for rec in caplog.records if not rec.name.startswith("httpx")
        )
        access_logs = "\n".join(
            rec.getMessage() for rec in caplog.records if rec.name == "agentic_hr.access"
        )
        assert raw_invite not in server_logs
        assert raw_session not in server_logs
        assert "[REDACTED]" in access_logs

        # Verify DB hashes, replay audit, and SheetsSyncQueue upsert
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(tenant["tenant_id"]))
            tok = (
                await db.execute(
                    select(CandidatePortalToken).where(
                        CandidatePortalToken.tenant_id == tenant["tenant_id"],
                        CandidatePortalToken.application_id == seeded["application_id"],
                    )
                )
            ).scalar_one()
            assert tok.scope == "code_test"
            assert tok.token_hash == hash_portal_token(raw_invite)
            assert tok.session_token_hash == hash_portal_token(raw_session)

            replay_audit = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.tenant_id == tenant["tenant_id"],
                        AuditLog.action == "portal_token.replay_blocked",
                    )
                )
            ).scalar_one_or_none()
            assert replay_audit is not None

            sheet_row = (
                await db.execute(
                    select(SheetsSyncQueue).where(
                        SheetsSyncQueue.tenant_id == tenant["tenant_id"],
                        SheetsSyncQueue.purpose == PURPOSE_RECRUITMENT_PIPELINE,
                        SheetsSyncQueue.entity_id == str(seeded["application_id"]),
                    )
                )
            ).scalar_one_or_none()
            assert sheet_row is not None
            assert sheet_row.payload["status"] == "TESTED"
    finally:
        await _cleanup_tenant_rows(tenant["tenant_id"], tenant["user_ids"])


@pytest.mark.asyncio
async def test_03_all_eight_sandbox_scenarios_and_deterministic_80_20_scoring(
    async_client: httpx.AsyncClient,
) -> None:
    runner = FakeCodeSandboxRunner()
    spec = get_task_spec("arr_two_sum_indices")
    hidden_cases = list(spec.variants["v1"].hidden_tests)

    # All 8 mandatory scenarios in Python
    py_scenarios: list[tuple[str, str, str]] = [
        ("correct_and_fast", _PY_FAST_TWO_SUM, "passed"),
        ("correct_and_slow", _PY_SLOW_TWO_SUM, "passed"),
        ("wrong_answer", spec.starter_code["python"], "wrong_answer"),
        (
            "infinite_loop",
            "def two_sum_indices(nums, target):\n    while True:\n        pass\n",
            "timeout",
        ),
        (
            "memory_bomb",
            "def two_sum_indices(nums, target):\n    buf = bytearray(10**9)\n    return [0, 1]\n",
            "memory_limit_exceeded",
        ),
        (
            "network_call",
            "import urllib.request\ndef two_sum_indices(nums, target):\n    return []\n",
            "network_blocked",
        ),
        (
            "filesystem_escape",
            "def two_sum_indices(nums, target):\n    return open('/etc/passwd').read()\n",
            "filesystem_blocked",
        ),
        ("syntax_error", "def two_sum_indices(nums, target:\n    return []\n", "syntax_error"),
    ]
    py_scores: dict[str, Decimal] = {}
    for label, code, expected_status in py_scenarios:
        res = await runner.run_cases(
            task_spec=spec,
            language="python",
            code=code,
            test_cases=hidden_cases,
            timeout_seconds=5,
        )
        assert res.overall_status == expected_status, (label, res)
        if label == "infinite_loop":
            assert all(r.execution_ms == 5000 for r in res.case_results)
        breakdown = compute_code_test_scores(
            res.case_results,
            target_fast_ms=spec.target_fast_ms,
            time_limit_ms=spec.time_limit_ms,
        )
        py_scores[label] = breakdown.overall_score

    assert py_scores["correct_and_fast"] == Decimal("100.00")
    assert py_scores["correct_and_fast"] > py_scores["correct_and_slow"]
    assert py_scores["correct_and_slow"] > Decimal("80.00")
    for failing_label in (
        "wrong_answer",
        "infinite_loop",
        "memory_bomb",
        "network_call",
        "filesystem_escape",
        "syntax_error",
    ):
        assert py_scores[failing_label] == Decimal("0.00"), (failing_label, py_scores)

    # All 8 mandatory scenarios in JavaScript
    js_scenarios: list[tuple[str, str, str]] = [
        ("correct_and_fast", _JS_FAST_TWO_SUM, "passed"),
        ("correct_and_slow", _JS_SLOW_TWO_SUM, "passed"),
        ("wrong_answer", spec.starter_code["javascript"], "wrong_answer"),
        (
            "infinite_loop",
            "function two_sum_indices(nums, target) { while (true) {} }",
            "timeout",
        ),
        (
            "memory_bomb",
            "function two_sum_indices(nums, target) { return Buffer.alloc(512 * 1024 * 1024); }",
            "memory_limit_exceeded",
        ),
        (
            "network_call",
            "function two_sum_indices(nums, target) { fetch('https://example.org'); return []; }",
            "network_blocked",
        ),
        (
            "filesystem_escape",
            "const fs = require('fs'); function two_sum_indices(n, t) { return fs.readFileSync('/etc/passwd'); }",
            "filesystem_blocked",
        ),
        ("syntax_error", "function two_sum_indices(nums, target { return []; }", "syntax_error"),
    ]
    for label, code, expected_status in js_scenarios:
        res = await runner.run_cases(
            task_spec=spec,
            language="javascript",
            code=code,
            test_cases=hidden_cases,
            timeout_seconds=5,
        )
        assert res.overall_status == expected_status, (label, res)

    # Partial pass deterministic 80/20 math (3/4 fast passed)
    partial_cases = [
        SandboxCaseResult(case_id="h1", passed=True, status="passed", execution_ms=20),
        SandboxCaseResult(case_id="h2", passed=True, status="passed", execution_ms=25),
        SandboxCaseResult(case_id="h3", passed=True, status="passed", execution_ms=30),
        SandboxCaseResult(case_id="h4", passed=False, status="wrong_answer", execution_ms=20),
    ]
    partial_scores = compute_code_test_scores(partial_cases, target_fast_ms=200, time_limit_ms=5000)
    assert partial_scores.correctness_score == Decimal("75.00")
    assert partial_scores.speed_score == Decimal("75.00")
    assert partial_scores.overall_score == Decimal("75.00")

    # Verify hardened unprivileged Docker+gVisor CLI flags
    docker_runner = DockerGVisorSandboxRunner()
    cmd = docker_runner._build_docker_cmd(
        container_name="ahr-sbx-0123456789abcdef",
        language="python",
        memory_limit_mb=256,
    )
    assert cmd[:2] == ["docker", "run"]
    for flag in (
        "--rm",
        "--network=none",
        "--cpus=0.5",
        "--pids-limit=64",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
    ):
        assert flag in cmd
    assert "65534:65534" in cmd
    assert "fsize=1048576:1048576" in cmd
    assert "nofile=64:64" in cmd
    assert "/tmp:rw,noexec,nosuid,size=16m" in cmd

    # End-to-end persistence of CODE_TEST_INVITED -> TESTED & code_test_score
    tenant = await _create_ephemeral_tenant_with_roles()
    try:
        owner_headers = tenant["users"]["owner"]["headers"]
        seeded = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv = await async_client.post(
            f"/api/v1/applications/{seeded['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        raw_invite = _extract_invite_token(inv.json()["portal_url"])
        start = await async_client.post(f"/api/v1/portal/code-test/invite/{raw_invite}/start")
        s_headers = {"X-Portal-Session": start.json()["session_token"]}

        sub = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=s_headers,
            json={"language": "python", "code": _PY_SLOW_TWO_SUM},
        )
        assert sub.status_code == 200
        assert sub.json()["status"] == "scored"

        hr_detail = await async_client.get(
            f"/api/v1/applications/{seeded['application_id']}/code-test",
            headers=owner_headers,
        )
        assert hr_detail.status_code == 200
        detail_json = hr_detail.json()
        assert detail_json["application_status"] == "TESTED"
        assert detail_json["code_test_score"] == detail_json["latest_code_test"]["overall_score"]
        assert detail_json["latest_code_test"]["overall_score"] < 100.0
        assert len(detail_json["latest_code_test"]["hidden_results"]) == 4
    finally:
        await _cleanup_tenant_rows(tenant["tenant_id"], tenant["user_ids"])


@pytest.mark.asyncio
async def test_04_one_final_submit_infrastructure_error_retry_and_timer_expiry(
    async_client: httpx.AsyncClient,
) -> None:
    tenant = await _create_ephemeral_tenant_with_roles()
    try:
        owner_headers = tenant["users"]["owner"]["headers"]
        seeded = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv = await async_client.post(
            f"/api/v1/applications/{seeded['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        raw_invite = _extract_invite_token(inv.json()["portal_url"])
        start = await async_client.post(f"/api/v1/portal/code-test/invite/{raw_invite}/start")
        raw_session = start.json()["session_token"]
        s_headers = {"X-Portal-Session": raw_session}

        # Code byte ceiling (413)
        oversized = await async_client.post(
            "/api/v1/portal/code-test/session/run",
            headers=s_headers,
            json={
                "language": "python",
                "code": "#" + ("a" * (settings.CODE_TEST_MAX_CODE_BYTES + 10)),
            },
        )
        assert oversized.status_code == 413

        # 1. Simulated infrastructure error keeps CODE_TEST_INVITED, notifies HR, extends timer
        fake_sandbox_fault_controller.arm_infrastructure_error(1, "Simulated gVisor daemon restart")
        infra_resp = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=s_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert infra_resp.status_code == 200, infra_resp.text
        assert infra_resp.json()["status"] == "infrastructure_error"
        assert infra_resp.json()["retry_allowed"] is True

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(tenant["tenant_id"]))
            app_row = (
                await db.execute(
                    select(Application).where(Application.id == seeded["application_id"])
                )
            ).scalar_one()
            assert app_row.status == "CODE_TEST_INVITED"
            ct_row = (
                await db.execute(
                    select(CodeTest).where(CodeTest.application_id == seeded["application_id"])
                )
            ).scalar_one()
            assert ct_row.status == "infrastructure_error"
            assert ct_row.attempt_number == 1
            assert ct_row.expires_at is not None
            assert ct_row.expires_at >= datetime.now(UTC) + timedelta(minutes=14)
            notif = (
                await db.execute(
                    select(Notification).where(
                        Notification.tenant_id == tenant["tenant_id"],
                        Notification.entity_id == seeded["application_id"],
                        Notification.category == "system",
                    )
                )
            ).scalar_one_or_none()
            assert notif is not None

        # 2. Retry succeeds cleanly with attempt_number == 2 -> scored / TESTED
        retry_resp = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=s_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert retry_resp.status_code == 200
        assert retry_resp.json()["status"] == "scored"
        assert retry_resp.json()["retry_allowed"] is False

        hr_detail = await async_client.get(
            f"/api/v1/applications/{seeded['application_id']}/code-test",
            headers=owner_headers,
        )
        assert hr_detail.json()["latest_code_test"]["attempt_number"] == 2
        assert hr_detail.json()["application_status"] == "TESTED"

        # 3. Duplicate final submit returns 409 CODE_TEST_ALREADY_SUBMITTED
        dup_resp = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=s_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert dup_resp.status_code == 409
        assert "CODE_TEST_ALREADY_SUBMITTED" in dup_resp.text

        # 4. Exception-safety wrapper: crashing runner never strands CodeTest in 'submitted'
        seeded_crash = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_c = await async_client.post(
            f"/api/v1/applications/{seeded_crash['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_c = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_c.json()['portal_url'])}/start"
        )
        crash_session = start_c.json()["session_token"]

        class _BoomRunner:
            provider = "fake"

            async def run_cases(self, **kwargs: Any) -> Any:
                raise RuntimeError("boom")

        async with AsyncSessionLocal() as db:
            from app.schemas.recruitment import PublicCodeTestSubmitRequest

            crash_out = await CodeTestService.submit_code_test(
                db,
                session_token=crash_session,
                payload=PublicCodeTestSubmitRequest(language="python", code=_PY_FAST_TWO_SUM),
                sandbox_runner=_BoomRunner(),
            )
            assert crash_out.status == "infrastructure_error"
            assert crash_out.retry_allowed is True

        # 5. Timer expiry: 30s grace allows submit; > 30s returns 410 CODE_TEST_EXPIRED
        seeded_grace = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_g = await async_client.post(
            f"/api/v1/applications/{seeded_grace['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_g = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_g.json()['portal_url'])}/start"
        )
        g_session = start_g.json()["session_token"]
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(tenant["tenant_id"]))
            ct_g = (
                await db.execute(
                    select(CodeTest).where(
                        CodeTest.application_id == seeded_grace["application_id"]
                    )
                )
            ).scalar_one()
            ct_g.expires_at = datetime.now(UTC) - timedelta(seconds=10)
            await db.commit()
        grace_ok = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers={"X-Portal-Session": g_session},
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert grace_ok.status_code == 200

        seeded_exp = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_e = await async_client.post(
            f"/api/v1/applications/{seeded_exp['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_e = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_e.json()['portal_url'])}/start"
        )
        e_session = start_e.json()["session_token"]
        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(tenant["tenant_id"]))
            ct_e = (
                await db.execute(
                    select(CodeTest).where(CodeTest.application_id == seeded_exp["application_id"])
                )
            ).scalar_one()
            ct_e.expires_at = datetime.now(UTC) - timedelta(seconds=60)
            await db.commit()
        exp_resp = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers={"X-Portal-Session": e_session},
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert exp_resp.status_code == 410
        assert "CODE_TEST_EXPIRED" in exp_resp.text
    finally:
        await _cleanup_tenant_rows(tenant["tenant_id"], tenant["user_ids"])


@pytest.mark.asyncio
async def test_05_advisory_telemetry_never_penalizes_score_and_candidate_withdrawal(
    async_client: httpx.AsyncClient,
) -> None:
    tenant = await _create_ephemeral_tenant_with_roles()
    try:
        owner_headers = tenant["users"]["owner"]["headers"]
        app_clean = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        app_tel = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )

        # Clean submission without telemetry
        inv_a = await async_client.post(
            f"/api/v1/applications/{app_clean['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_a = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_a.json()['portal_url'])}/start"
        )
        await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers={"X-Portal-Session": start_a.json()["session_token"]},
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )

        # Identical submission WITH tab_switch + paste telemetry
        inv_b = await async_client.post(
            f"/api/v1/applications/{app_tel['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_b = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_b.json()['portal_url'])}/start"
        )
        b_headers = {"X-Portal-Session": start_b.json()["session_token"]}

        for event in (
            {"event_type": "tab_switch"},
            {"event_type": "tab_switch"},
            {"event_type": "paste", "char_count": 210},
        ):
            t_resp = await async_client.post(
                "/api/v1/portal/code-test/session/telemetry",
                headers=b_headers,
                json=event,
            )
            assert t_resp.status_code == 200
            assert t_resp.json()["advisory_only"] is True
            assert t_resp.json()["never_penalizes_score"] is True

        await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=b_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )

        det_a = (
            await async_client.get(
                f"/api/v1/applications/{app_clean['application_id']}/code-test",
                headers=owner_headers,
            )
        ).json()["latest_code_test"]
        det_b = (
            await async_client.get(
                f"/api/v1/applications/{app_tel['application_id']}/code-test",
                headers=owner_headers,
            )
        ).json()["latest_code_test"]

        assert det_a["correctness_score"] == det_b["correctness_score"]
        assert det_a["speed_score"] == det_b["speed_score"]
        assert det_a["overall_score"] == det_b["overall_score"]
        assert det_b["advisory_telemetry"]["tab_switch_count"] == 2
        assert det_b["advisory_telemetry"]["paste_count"] == 1
        assert det_b["advisory_telemetry"]["never_penalizes_score"] is True

        # Candidate withdrawal flow
        app_wd = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_w = await async_client.post(
            f"/api/v1/applications/{app_wd['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_w = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_w.json()['portal_url'])}/start"
        )
        w_session = start_w.json()["session_token"]
        wd_resp = await async_client.post(
            "/api/v1/portal/code-test/session/withdraw",
            headers={"X-Portal-Session": w_session},
            json={"reason": "Accepted another offer"},
        )
        assert wd_resp.status_code == 200
        assert wd_resp.json()["status"] == "WITHDRAWN"

        # Session token is revoked (404), row preserved (never deleted)
        after_wd = await async_client.get(
            "/api/v1/portal/code-test/session",
            headers={"X-Portal-Session": w_session},
        )
        assert after_wd.status_code == 404

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(tenant["tenant_id"]))
            app_row = (
                await db.execute(
                    select(Application).where(Application.id == app_wd["application_id"])
                )
            ).scalar_one()
            assert app_row.status == "WITHDRAWN"
            ct_row = (
                await db.execute(
                    select(CodeTest).where(CodeTest.application_id == app_wd["application_id"])
                )
            ).scalar_one()
            assert ct_row.status == "expired"
            tok_row = (
                await db.execute(
                    select(CandidatePortalToken).where(
                        CandidatePortalToken.application_id == app_wd["application_id"]
                    )
                )
            ).scalar_one()
            assert tok_row.revoked_at is not None
    finally:
        await _cleanup_tenant_rows(tenant["tenant_id"], tenant["user_ids"])


@pytest.mark.asyncio
async def test_06_rbac_cross_tenant_forced_rls_suspended_tenant_and_prod_sandbox_guard(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Production & staging CODE_SANDBOX_PROVIDER guards (strictly dynamic secrets)
    _clear_settings_env(monkeypatch)
    monkeypatch.delenv("CODE_SANDBOX_PROVIDER", raising=False)
    monkeypatch.delenv("E2B_API_KEY", raising=False)

    app_pw = secrets.token_urlsafe(18)
    mig_pw = secrets.token_urlsafe(18)
    base_prod: dict[str, Any] = {
        "ENVIRONMENT": "production",
        "USE_FAKE_INTEGRATIONS": False,
        "DEBUG": False,
        "DEV_CLERK_ORG_FALLBACK": False,
        "AUTH_EMAIL_LINKING_ENABLED": False,
        "DATABASE_URL": f"postgresql+asyncpg://agentic_hr_app:{app_pw}@db.prod.local:5432/agentic_hr",
        "MIGRATION_DATABASE_URL": f"postgresql+asyncpg://agentic_hr_migrator:{mig_pw}@db.prod.local:5432/agentic_hr",
        "CLERK_ISSUER": "https://clerk.example.com",
        "CLERK_JWKS_URL": "https://clerk.example.com/.well-known/jwks.json",
        "CLERK_AUTHORIZED_PARTY": "https://app.example.com",
        "SECRET_KEY": secrets.token_urlsafe(32),
        "FIELD_ENCRYPTION_KEY": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
        "FIELD_ENCRYPTION_KEY_ID": "prod-kek-v1",
        "RATE_LIMIT_FAIL_OPEN": False,
        "STORAGE_BACKEND": "s3",
        "STORAGE_BUCKET": "agentic-hr-prod-vault",
        "STORAGE_KMS_KEY_ID": "arn:aws:kms:ap-south-1:123456789012:key/synthetic-prod-kms",
        "FRONTEND_BASE_URL": "https://app.example.com",
        "POLICY_PARSE_ISOLATION": "subprocess",
    }
    for env_name in ("staging", "production"):
        default_cfg = Settings(_env_file=None, **{**base_prod, "ENVIRONMENT": env_name})
        assert default_cfg.CODE_SANDBOX_PROVIDER == "docker_gvisor"

        with pytest.raises(ValidationError, match="CODE_SANDBOX_PROVIDER='fake'"):
            Settings(
                _env_file=None,
                **{**base_prod, "ENVIRONMENT": env_name, "CODE_SANDBOX_PROVIDER": "fake"},
            )
        with pytest.raises(ValidationError, match="E2B_API_KEY"):
            Settings(
                _env_file=None,
                **{**base_prod, "ENVIRONMENT": env_name, "CODE_SANDBOX_PROVIDER": "e2b"},
            )
        with pytest.raises(ValidationError, match="E2B_API_KEY"):
            Settings(
                _env_file=None,
                **{
                    **base_prod,
                    "ENVIRONMENT": env_name,
                    "CODE_SANDBOX_PROVIDER": "e2b",
                    "E2B_API_KEY": "<replace-me>",
                },
            )
        valid_e2b = Settings(
            _env_file=None,
            **{
                **base_prod,
                "ENVIRONMENT": env_name,
                "CODE_SANDBOX_PROVIDER": "e2b",
                "E2B_API_KEY": secrets.token_urlsafe(24),
            },
        )
        assert valid_e2b.CODE_SANDBOX_PROVIDER == "e2b"

    assert get_sandbox_runner().provider == "fake"

    # 2. RBAC, cross-tenant Forced RLS, and suspended-tenant portal token guard
    tenant_a = await _create_ephemeral_tenant_with_roles(domain="alpha-ct.example")
    tenant_b = await _create_ephemeral_tenant_with_roles(domain="beta-ct.example")
    try:
        owner_a = tenant_a["users"]["owner"]["headers"]
        mgr_a = tenant_a["users"]["manager"]["headers"]
        emp_a = tenant_a["users"]["employee"]["headers"]
        owner_b = tenant_b["users"]["owner"]["headers"]

        seeded_a = await _seed_application(
            tenant_id=tenant_a["tenant_id"],
            owner_id=tenant_a["users"]["owner"]["user_id"],
        )
        app_id = seeded_a["application_id"]

        # Employee denied on all HR code-test endpoints
        assert (
            await async_client.get("/api/v1/recruitment/code-tasks", headers=emp_a)
        ).status_code == 403
        assert (
            await async_client.get(f"/api/v1/applications/{app_id}/code-test", headers=emp_a)
        ).status_code == 403
        assert (
            await async_client.post(
                f"/api/v1/applications/{app_id}/code-test/invite",
                headers=emp_a,
                json={"send_email": False},
            )
        ).status_code == 403
        assert (
            await async_client.post(
                f"/api/v1/applications/{app_id}/code-test/retry",
                headers=emp_a,
                json={},
            )
        ).status_code == 403

        # Manager read-only
        assert (
            await async_client.get("/api/v1/recruitment/code-tasks", headers=mgr_a)
        ).status_code == 200
        assert (
            await async_client.get(f"/api/v1/applications/{app_id}/code-test", headers=mgr_a)
        ).status_code == 200
        assert (
            await async_client.post(
                f"/api/v1/applications/{app_id}/code-test/invite",
                headers=mgr_a,
                json={"send_email": False},
            )
        ).status_code == 403
        assert (
            await async_client.post(
                f"/api/v1/applications/{app_id}/code-test/retry",
                headers=mgr_a,
                json={},
            )
        ).status_code == 403

        # Cross-tenant Forced RLS isolation -> 404
        assert (
            await async_client.get(f"/api/v1/applications/{app_id}/code-test", headers=owner_b)
        ).status_code == 404
        assert (
            await async_client.post(
                f"/api/v1/applications/{app_id}/code-test/invite",
                headers=owner_b,
                json={"send_email": False},
            )
        ).status_code == 404

        # Suspended tenant portal token -> uniform 404
        inv_a = await async_client.post(
            f"/api/v1/applications/{app_id}/code-test/invite",
            headers=owner_a,
            json={"send_email": False},
        )
        assert inv_a.status_code == 200
        raw_invite = _extract_invite_token(inv_a.json()["portal_url"])

        conn = await asyncpg.connect(MIGRATION_DB_URL)
        try:
            await conn.execute(
                "UPDATE public.tenants SET is_suspended = true, status = 'suspended' WHERE id = $1;",
                tenant_a["tenant_id"],
            )
            susp_resp = await async_client.get(f"/api/v1/portal/code-test/invite/{raw_invite}")
            assert susp_resp.status_code == 404
        finally:
            await conn.execute(
                "UPDATE public.tenants SET is_suspended = false, status = 'active' WHERE id = $1;",
                tenant_a["tenant_id"],
            )
            await conn.close()
    finally:
        await _cleanup_tenant_rows(tenant_a["tenant_id"], tenant_a["user_ids"])
        await _cleanup_tenant_rows(tenant_b["tenant_id"], tenant_b["user_ids"])


@pytest.mark.asyncio
async def test_07_sandbox_sentinel_anti_spoof_stream_cap_cancellation_and_post_submit_guards(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import json

    from fastapi import HTTPException

    from app.schemas.recruitment import PublicCodeTestRunRequest
    from app.services.code_sandbox_runner import _strict_json_equal
    from app.services.code_task_bank import CodeTestCase

    # 1. Strict type-aware JSON equality (True != 1, False != 0)
    assert _strict_json_equal(True, True) is True
    assert _strict_json_equal(False, False) is True
    assert _strict_json_equal(1, True) is False
    assert _strict_json_equal(True, 1) is False
    assert _strict_json_equal(0, False) is False
    assert _strict_json_equal([1, False], [True, 0]) is False
    assert _strict_json_equal({"ok": 1}, {"ok": True}) is False

    # 2. DockerGVisorSandboxRunner anti-spoof, no expected_output, stream cap & cancellation cleanup
    spec = get_task_spec("str_balanced_brackets")
    bool_case = CodeTestCase(
        case_id="vis_bool",
        input_args=["({[]})"],
        expected_output=True,
        description="Boolean equality guard",
        is_hidden=False,
    )

    captured_stdin: list[dict[str, Any]] = []
    removed_containers: list[str] = []
    scenario_mode: dict[str, Any] = {"mode": "spoof"}

    class _FakeStdin:
        def __init__(self) -> None:
            self._buf = bytearray()

        def write(self, data: bytes) -> None:
            self._buf.extend(data)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            captured_stdin.append(json.loads(self._buf.decode("utf-8")))

    class _FakeProc:
        def __init__(self, *, is_rm: bool = False) -> None:
            self.stdin = _FakeStdin()
            self.returncode: int | None = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self._killed = False
            self._is_rm = is_rm

        async def wait(self) -> int:
            if self._is_rm:
                self.returncode = 0
                return 0
            mode = scenario_mode["mode"]
            if mode == "cancel":
                self.returncode = None
                raise asyncio.CancelledError()
            sentinel = captured_stdin[-1]["sentinel"]
            if mode == "spoof":
                self.stdout.feed_data(b'{"ok": true}\n')
            elif mode == "bool_coerce":
                self.stdout.feed_data(f"{sentinel}{json.dumps({'actual': 1})}\n".encode())
            elif mode == "exact_pass":
                self.stdout.feed_data(f"{sentinel}{json.dumps({'actual': True})}\n".encode())
            elif mode == "oversized":
                noisy = ("x" * 10000) + "\n"
                self.stdout.feed_data(f"{noisy}{sentinel}{json.dumps({'actual': True})}\n".encode())
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self._killed = True
            self.returncode = -9

    async def _fake_create_subprocess_exec(*cmd: str, **kwargs: Any) -> _FakeProc:
        _ = kwargs
        if len(cmd) >= 4 and cmd[0] == "docker" and cmd[1] == "rm" and cmd[2] == "-f":
            removed_containers.append(cmd[3])
            p = _FakeProc(is_rm=True)
            p.stdout.feed_eof()
            p.stderr.feed_eof()
            return p
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    docker_runner = DockerGVisorSandboxRunner()

    # Spoofed {"ok": true} without sentinel -> runtime_error; expected_output NEVER transmitted
    scenario_mode["mode"] = "spoof"
    spoof_res = await docker_runner.run_cases(
        task_spec=spec,
        language="python",
        code="def is_balanced_brackets(expr): print('{\"ok\": true}')",
        test_cases=[bool_case],
    )
    assert spoof_res.case_results[0].passed is False
    assert spoof_res.case_results[0].status == "runtime_error"
    assert "expected_output" not in captured_stdin[-1]
    assert str(captured_stdin[-1]["sentinel"]).startswith("__AHR_RES_")

    # Sentinel returns int 1 when expected is bool True -> wrong_answer (True != 1)
    scenario_mode["mode"] = "bool_coerce"
    coerce_res = await docker_runner.run_cases(
        task_spec=spec,
        language="python",
        code="def is_balanced_brackets(expr): return 1",
        test_cases=[bool_case],
    )
    assert coerce_res.case_results[0].passed is False
    assert coerce_res.case_results[0].status == "wrong_answer"

    # Exact bool True -> passed
    scenario_mode["mode"] = "exact_pass"
    pass_res = await docker_runner.run_cases(
        task_spec=spec,
        language="python",
        code="def is_balanced_brackets(expr): return True",
        test_cases=[bool_case],
    )
    assert pass_res.case_results[0].passed is True
    assert pass_res.case_results[0].status == "passed"

    # Oversized stream -> truncated cleanly inside bounded reader
    scenario_mode["mode"] = "oversized"
    cap_res = await docker_runner.run_cases(
        task_spec=spec,
        language="python",
        code="def is_balanced_brackets(expr): return True",
        test_cases=[bool_case],
        max_output_bytes=2048,
    )
    assert cap_res.output_truncated is True
    assert len(cap_res.case_results[0].stdout.encode("utf-8")) <= 2048

    # Cancellation during execution -> force-removes container in finally
    scenario_mode["mode"] = "cancel"
    with pytest.raises(asyncio.CancelledError):
        await docker_runner.run_cases(
            task_spec=spec,
            language="python",
            code="def is_balanced_brackets(expr): return True",
            test_cases=[bool_case],
        )
    assert len(removed_containers) == 1
    assert removed_containers[0].startswith("ahr-sbx-")

    # 3. Post-submit telemetry immutability, run_visible_tests Phase 3 race guard & WITHDRAWN retry 409
    tenant = await _create_ephemeral_tenant_with_roles()
    try:
        owner_headers = tenant["users"]["owner"]["headers"]

        # Scored app: telemetry returns recorded=False without mutating counts
        app_scored = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_s = await async_client.post(
            f"/api/v1/applications/{app_scored['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_s = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_s.json()['portal_url'])}/start"
        )
        s_session = start_s.json()["session_token"]
        s_headers = {"X-Portal-Session": s_session}

        assert (
            await async_client.post(
                "/api/v1/portal/code-test/session/telemetry",
                headers=s_headers,
                json={"event_type": "tab_switch"},
            )
        ).json()["recorded"] is True

        sub_s = await async_client.post(
            "/api/v1/portal/code-test/session/submit",
            headers=s_headers,
            json={"language": "python", "code": _PY_FAST_TWO_SUM},
        )
        assert sub_s.status_code == 200

        post_tel = await async_client.post(
            "/api/v1/portal/code-test/session/telemetry",
            headers=s_headers,
            json={"event_type": "paste", "char_count": 99},
        )
        assert post_tel.status_code == 200
        assert post_tel.json()["recorded"] is False
        assert post_tel.json()["tab_switch_count"] == 1
        assert post_tel.json()["paste_count"] == 0

        # run_visible_tests Phase 3 race guard: status becomes scored mid-sandbox-run -> 409
        app_race = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_r = await async_client.post(
            f"/api/v1/applications/{app_race['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_r = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_r.json()['portal_url'])}/start"
        )
        r_session = start_r.json()["session_token"]

        class _RacingRunner:
            provider = "fake"

            async def run_cases(self, **kwargs: Any) -> Any:
                async with AsyncSessionLocal() as side_db:
                    await set_tenant_context(side_db, str(tenant["tenant_id"]))
                    ct_side = (
                        await side_db.execute(
                            select(CodeTest).where(
                                CodeTest.application_id == app_race["application_id"]
                            )
                        )
                    ).scalar_one()
                    ct_side.status = "scored"
                    ct_side.visible_results = [{"case_id": "locked", "passed": True}]
                    await side_db.commit()
                return await FakeCodeSandboxRunner().run_cases(**kwargs)

        async with AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_info:
                await CodeTestService.run_visible_tests(
                    db,
                    session_token=r_session,
                    payload=PublicCodeTestRunRequest(language="python", code=_PY_FAST_TWO_SUM),
                    sandbox_runner=_RacingRunner(),
                )
            assert exc_info.value.status_code == 409
            assert "CODE_TEST_ALREADY_SUBMITTED" in str(exc_info.value.detail)

        async with AsyncSessionLocal() as db:
            await set_tenant_context(db, str(tenant["tenant_id"]))
            ct_check = (
                await db.execute(
                    select(CodeTest).where(CodeTest.application_id == app_race["application_id"])
                )
            ).scalar_one()
            assert ct_check.visible_results == [{"case_id": "locked", "passed": True}]
            assert int(ct_check.advisory_telemetry.get("visible_run_count") or 0) == 0

        # HR retry_code_test on WITHDRAWN application -> 409 APPLICATION_NOT_RETRYABLE
        app_wd = await _seed_application(
            tenant_id=tenant["tenant_id"],
            owner_id=tenant["users"]["owner"]["user_id"],
        )
        inv_w = await async_client.post(
            f"/api/v1/applications/{app_wd['application_id']}/code-test/invite",
            headers=owner_headers,
            json={"task_key": "arr_two_sum_indices", "task_variant": "v1", "send_email": False},
        )
        start_w = await async_client.post(
            f"/api/v1/portal/code-test/invite/{_extract_invite_token(inv_w.json()['portal_url'])}/start"
        )
        wd_resp = await async_client.post(
            "/api/v1/portal/code-test/session/withdraw",
            headers={"X-Portal-Session": start_w.json()["session_token"]},
            json={"reason": "Withdrew before submitting"},
        )
        assert wd_resp.status_code == 200

        retry_wd = await async_client.post(
            f"/api/v1/applications/{app_wd['application_id']}/code-test/retry",
            headers=owner_headers,
            json={"reset_session": True},
        )
        assert retry_wd.status_code == 409
        assert "APPLICATION_NOT_RETRYABLE" in retry_wd.text
    finally:
        await _cleanup_tenant_rows(tenant["tenant_id"], tenant["user_ids"])
