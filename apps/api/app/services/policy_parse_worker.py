"""
Isolated Subprocess Policy Parser Worker CLI (P2-13).

Executed via `python -m app.services.policy_parse_worker` from `apps/api`.
Intentionally avoids importing database, Redis, or Temporal pools so untrusted
PDF/DOCX parsing runs in a disposable, resource-bounded child process.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.services.policy_parser import (
    LayeredPolicyParser,
    ParseLimitsConfig,
    PolicyParseError,
)


def _write_json_stdout(payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def run_worker_cli(argv: list[str] | None = None) -> int:
    """Parses `--input-path` using explicit `ParseLimitsConfig` and writes UTF-8 JSON to stdout."""
    parser = argparse.ArgumentParser(description="Isolated policy document parser worker.")
    parser.add_argument("--input-path", required=True, help="Path to temporary input file.")
    parser.add_argument("--file-name", required=True, help="Original document filename.")
    parser.add_argument("--mime-type", default="", help="Optional MIME type.")
    parser.add_argument("--limits-json", required=True, help="Serialized ParseLimitsConfig JSON.")
    args = parser.parse_args(argv)

    try:
        raw_limits = json.loads(args.limits_json)
        if not isinstance(raw_limits, dict):
            raise TypeError("limits-json must decode to a JSON object")
        limits = ParseLimitsConfig.from_json_dict(raw_limits)
        content = Path(args.input_path).read_bytes()
        mime = args.mime_type or None
        parsed = LayeredPolicyParser(limits=limits).parse(
            content,
            file_name=args.file_name,
            mime_type=mime,
            limits=limits,
        )
        _write_json_stdout({"ok": True, "document": parsed.to_json_dict()})
        return 0
    except PolicyParseError as exc:
        _write_json_stdout(
            {
                "ok": False,
                "error_type": "PolicyParseError",
                "message": str(exc)[:300],
            }
        )
        return 2
    except Exception as exc:
        sys.stderr.write(f"PARSE_WORKER_UNHANDLED: {type(exc).__name__}\n")
        sys.stderr.flush()
        return 1


def main() -> None:
    raise SystemExit(run_worker_cli())


if __name__ == "__main__":
    main()
