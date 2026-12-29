"""
Paired regression & adversarial tests for P3-50:
- python-dotenv explicitly declared in apps/api/pyproject.toml
- seed.py main() loads repo-root .env with override=False strictly in non-production
- staging/production exit 2 before touching .env
- Neutral synthetic names across seed.py, ephemeral_db.py, synthetic_service.py,
  fake_sheets.py, verify_stage3_connectors.py, and Google contract fixtures.
"""

import json
import os
import tomllib
from pathlib import Path

import pytest

import scripts.seed as seed_mod
from app.core.config import settings
from app.core.dev_identities import get_owner_email
from app.integrations.fake.fake_sheets import FakeSheetsService
from app.services.synthetic_service import SyntheticDataService

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_FORBIDDEN_NAME = "ub" + "aid"


def test_python_dotenv_explicitly_declared_in_api_pyproject() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "apps" / "api" / "pyproject.toml").read_text("utf-8"))
    deps: list[str] = list(pyproject["project"]["dependencies"])
    assert any(dep.lower().startswith("python-dotenv") for dep in deps), deps


def test_seed_main_loads_dotenv_in_non_prod_without_overriding_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "SEED_OWNER_EMAIL=owner@other.example\n"
        "FIELD_ENCRYPTION_KEY=MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=\n",
        encoding="utf-8",
    )

    observed_emails: list[str] = []

    async def _fake_async_main() -> None:
        observed_emails.append(get_owner_email())

    monkeypatch.setattr(seed_mod, "REPO_DOTENV_PATH", dotenv_file)
    monkeypatch.setattr(seed_mod, "async_main", _fake_async_main)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")

    orig_seed_owner = os.environ.get("SEED_OWNER_EMAIL")
    orig_field_key = os.environ.get("FIELD_ENCRYPTION_KEY")

    try:
        # 1. When unset in os.environ, .env value is loaded
        os.environ.pop("SEED_OWNER_EMAIL", None)
        seed_mod.main()
        assert observed_emails == ["owner@other.example"]

        # 2. When already set in os.environ, process env wins (override=False)
        observed_emails.clear()
        os.environ["SEED_OWNER_EMAIL"] = "process-winner@acme-tech.example"
        seed_mod.main()
        assert observed_emails == ["process-winner@acme-tech.example"]
    finally:
        # Restore pre-test env directly so monkeypatch.undo() cannot restore .env values
        if orig_seed_owner is None:
            os.environ.pop("SEED_OWNER_EMAIL", None)
        else:
            os.environ["SEED_OWNER_EMAIL"] = orig_seed_owner
        if orig_field_key is None:
            os.environ.pop("FIELD_ENCRYPTION_KEY", None)
        else:
            os.environ["FIELD_ENCRYPTION_KEY"] = orig_field_key


def test_seed_dotenv_test_does_not_leak_seed_owner_email_after_monkeypatch_undo(
    tmp_path: Path,
) -> None:
    outer_mp = pytest.MonkeyPatch()
    inner_mp = pytest.MonkeyPatch()
    outer_mp.delenv("SEED_OWNER_EMAIL", raising=False)
    try:
        test_seed_main_loads_dotenv_in_non_prod_without_overriding_process_env(tmp_path, inner_mp)
    finally:
        inner_mp.undo()
    try:
        assert "SEED_OWNER_EMAIL" not in os.environ
    finally:
        outer_mp.undo()


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_seed_main_exits_2_before_loading_dotenv_in_restricted_envs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text("SEED_OWNER_EMAIL=should-not-load@other.example\n", encoding="utf-8")

    monkeypatch.delenv("SEED_OWNER_EMAIL", raising=False)
    monkeypatch.setattr(seed_mod, "REPO_DOTENV_PATH", dotenv_file)
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)

    load_called = False

    def _spy_load_dotenv(*_args: object, **_kwargs: object) -> bool:
        nonlocal load_called
        load_called = True
        return True

    monkeypatch.setattr(seed_mod, "load_dotenv", _spy_load_dotenv)

    with pytest.raises(SystemExit) as exc_info:
        seed_mod.main()

    assert exc_info.value.code == 2
    assert load_called is False
    assert "SEED_OWNER_EMAIL" not in os.environ


def test_neutral_synthetic_names_replace_personal_names() -> None:
    # SyntheticDataService (uses default Acme Tech dataset without hardcoded seed org literal)
    emps = SyntheticDataService.get_synthetic_employees()
    owner_emp = next(e for e in emps if e.employee_id == "EMP-001")
    assert owner_emp.name == "Amna Khan"
    assert all(_FORBIDDEN_NAME not in e.name.lower() for e in emps)

    # FakeSheetsService
    fake_sheets = FakeSheetsService()
    owner_sheet_row = next(
        r for r in fake_sheets._synthetic_employees if r["employee_id"] == "EMP-001"
    )
    assert owner_sheet_row["name"] == "Amna Khan (Owner)"

    # Contract fixture
    fixture_path = (
        REPO_ROOT
        / "apps"
        / "api"
        / "tests"
        / "fixtures"
        / "google_contracts"
        / "sheets"
        / "values_get_200.json"
    )
    fixture_data = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert fixture_data["values"][1][1] == "Amna Khan (Owner)"
    assert _FORBIDDEN_NAME not in fixture_path.read_text(encoding="utf-8").lower()

    # seed.py, ephemeral_db.py, verify_stage3_connectors.py text checks
    seed_src = (REPO_ROOT / "apps" / "api" / "scripts" / "seed.py").read_text(encoding="utf-8")
    for expected in (
        "Amna Khan",
        "Executive Employment Agreement - Amna Khan",
        "Amna Owner",
        "Bilal Recruiter",
        "Sana Hiring Manager",
        "Hamza Staff Employee",
        "Zara Candidate One",
    ):
        assert expected in seed_src, f"Missing '{expected}' in seed.py"
    assert _FORBIDDEN_NAME not in seed_src.lower()

    ephem_src = (REPO_ROOT / "apps" / "api" / "scripts" / "ephemeral_db.py").read_text("utf-8")
    assert "Imran Cross-Company Candidate Two" in ephem_src
    assert _FORBIDDEN_NAME not in ephem_src.lower()

    verify_src = (REPO_ROOT / "scripts" / "verify_stage3_connectors.py").read_text("utf-8")
    assert '"recipient_name": "Amna Khan"' in verify_src
    assert _FORBIDDEN_NAME not in verify_src.lower()
