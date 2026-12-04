"""
Paired Regression Tests for seed.py Environment Guard & Lazy Engine Setup (P3-13).
Verifies seed.main() aborts with SystemExit(2) before opening any DB connection
or checking keys when ENVIRONMENT is staging or production.
"""

import importlib

import pytest

from app.core.config import settings
from scripts import seed


@pytest.mark.parametrize("restricted_env", ["staging", "production"])
def test_seed_main_aborts_before_db_in_restricted_environments(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restricted_env: str,
) -> None:
    def _fail_if_called(*args: object, **kwargs: object) -> object:
        raise AssertionError("Database engine/connection must not be touched in restricted env!")

    monkeypatch.setattr(settings, "ENVIRONMENT", restricted_env)
    monkeypatch.setattr(seed, "create_async_engine", _fail_if_called)
    monkeypatch.setattr(seed, "_build_seed_session_factory", _fail_if_called)
    monkeypatch.setattr(seed, "decode_and_validate_key", _fail_if_called)

    with pytest.raises(SystemExit) as exc_info:
        seed.main()

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert restricted_env in captured.err
    assert "cannot run" in captured.err


def test_importing_seed_does_not_create_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlalchemy.ext.asyncio as sa_async

    def _fail_engine(*args: object, **kwargs: object) -> object:
        raise AssertionError("Importing scripts.seed must not create an async DB engine!")

    monkeypatch.setattr(sa_async, "create_async_engine", _fail_engine)
    try:
        importlib.reload(seed)
    finally:
        monkeypatch.undo()
        importlib.reload(seed)
    assert seed.create_async_engine is sa_async.create_async_engine
