"""Synthetic Stage 5 Policy Corpus Generator & Gold Set Fixtures."""

from tests.fixtures.stage5_policies.builder import (
    CORPUS_SPECS,
    IT_USAGE_PAGE_2_REPAIRED_TEXT,
    PolicyFixtureSpec,
    build_all_stage5_policy_files,
    ensure_all_fixtures,
)

__all__ = [
    "CORPUS_SPECS",
    "IT_USAGE_PAGE_2_REPAIRED_TEXT",
    "PolicyFixtureSpec",
    "build_all_stage5_policy_files",
    "ensure_all_fixtures",
]
