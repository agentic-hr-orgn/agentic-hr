"""
Production Temporal Worker & FastAPI OpenAPI Registry Hygiene Tests (P3-15).

Proves:
1. Production worker registration lists (`PRODUCTION_WORKFLOWS`, `PRODUCTION_ACTIVITIES`)
   and `app.workflows.__all__` contain zero demo/dummy/sample/greeting/welcome symbols.
2. Every registered production activity is referenced by at least one registered
   production workflow module or explicitly listed in `ACTIVITIES_CALLED_FROM_SERVICES`.
3. The demo `/api/v1/workflows` routes are absent from FastAPI routes and OpenAPI schemas
   in every environment (`test`, `development`, `staging`, `production`).
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

import app.workflows as workflows_pkg
from app.core.config import settings
from app.main import create_app
from app.worker import ACTIVITIES_CALLED_FROM_SERVICES, PRODUCTION_ACTIVITIES, PRODUCTION_WORKFLOWS

FORBIDDEN_DEMO_PATTERN = re.compile(r"(dummy|demo|sample|greeting|welcome)", re.IGNORECASE)


def _worker_source_path() -> Path:
    return Path(__file__).resolve().parent.parent / "app" / "worker.py"


def test_production_worker_contains_no_demo_symbols() -> None:
    """Asserts zero demo workflows, activities, or exports ship in production worker/package."""
    workflow_names = [wf.__name__ for wf in PRODUCTION_WORKFLOWS]
    activity_names = [act.__name__ for act in PRODUCTION_ACTIVITIES]

    assert len(workflow_names) > 0
    assert len(activity_names) > 0

    for sym in [*workflow_names, *activity_names, *workflows_pkg.__all__]:
        assert not FORBIDDEN_DEMO_PATTERN.search(sym), (
            f"Demo/sample symbol '{sym}' must not be exported or registered in production!"
        )

    # AST-verify app/worker.py passes PRODUCTION_WORKFLOWS & PRODUCTION_ACTIVITIES directly
    worker_source = _worker_source_path().read_text(encoding="utf-8")
    tree = ast.parse(worker_source, filename=str(_worker_source_path()))
    worker_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Worker"
    ]
    assert len(worker_calls) == 1, "Expected exactly one Worker(...) construction in worker.py"
    kw_map = {kw.arg: kw.value for kw in worker_calls[0].keywords if kw.arg}
    assert "workflows" in kw_map and "activities" in kw_map

    def _is_list_wrapping(node: ast.AST, expected_name: str) -> bool:
        if isinstance(node, ast.Name) and node.id == expected_name:
            return True
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "list"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == expected_name
        )

    assert _is_list_wrapping(kw_map["workflows"], "PRODUCTION_WORKFLOWS")
    assert _is_list_wrapping(kw_map["activities"], "PRODUCTION_ACTIVITIES")


def test_every_registered_production_activity_is_referenced() -> None:
    """Every registered production activity must belong to a registered workflow or service allowlist."""
    referenced_names: set[str] = set()
    workflow_files: set[Path] = set()
    for wf_cls in PRODUCTION_WORKFLOWS:
        src_file = inspect.getsourcefile(wf_cls)
        assert src_file is not None
        workflow_files.add(Path(src_file))

    for wf_path in workflow_files:
        tree = ast.parse(wf_path.read_text(encoding="utf-8"), filename=str(wf_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "execute_activity"
                    and node.args
                    and isinstance(node.args[0], ast.Name)
                ):
                    referenced_names.add(node.args[0].id)

    registered_activity_names = {act.__name__ for act in PRODUCTION_ACTIVITIES}
    assert ACTIVITIES_CALLED_FROM_SERVICES <= registered_activity_names

    unreferenced = sorted(
        registered_activity_names - referenced_names - set(ACTIVITIES_CALLED_FROM_SERVICES)
    )
    assert not unreferenced, (
        "Registered production activities are unreferenced by any registered workflow or "
        f"ACTIVITIES_CALLED_FROM_SERVICES: {unreferenced}"
    )


@pytest.mark.parametrize("env_name", ["test", "development", "staging", "production"])
def test_demo_workflows_route_absent_from_openapi_in_every_environment(
    env_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asserts /api/v1/workflows and /workflows are completely absent in every environment."""
    monkeypatch.setattr(settings, "ENVIRONMENT", env_name)
    app_instance = create_app()

    openapi_paths = set(app_instance.openapi().get("paths", {}).keys())
    route_paths = {getattr(route, "path", "") for route in app_instance.routes}

    for path in openapi_paths | route_paths:
        assert not path.startswith("/api/v1/workflows"), (
            f"Demo workflow route '{path}' leaked into environment '{env_name}'"
        )
        assert not path.startswith("/workflows"), (
            f"Demo workflow route '{path}' leaked into environment '{env_name}'"
        )
