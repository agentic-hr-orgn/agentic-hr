"""
Curated Stage 8 Coding Task Bank (Prompt 8.5, ADR 019).

Provides 6 production-grade coding tasks across string, array, and algorithm
categories (easy, medium, hard), each with Python and JavaScript starter code,
>= 2 distinct variants (v1, v2), >= 2 visible sample tests, and >= 4 server-only
hidden edge-case tests.

Security Invariant:
- Public serialization (`serialize_public_task_spec`) strictly strips all
  `hidden_tests` so hidden test inputs and expected outputs never leave the server.
"""

from __future__ import annotations

import hashlib
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

TaskCategoryLiteral = Literal["string", "array", "algorithm"]
TaskDifficultyLiteral = Literal["easy", "medium", "hard"]
SupportedLanguageLiteral = Literal["python", "javascript"]


class CodeTestCase(BaseModel):
    """Single deterministic test case (visible or server-only hidden)."""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(..., min_length=1, max_length=64)
    input_args: list[Any]
    expected_output: Any
    description: str = Field(..., min_length=1, max_length=240)
    is_hidden: bool = False


class CodeTaskVariant(BaseModel):
    """Distinct task variant rotating inputs and edge cases per application."""

    model_config = ConfigDict(extra="forbid")

    variant_key: str = Field(..., min_length=1, max_length=32)
    prompt_note: str = Field(..., min_length=1, max_length=500)
    visible_tests: list[CodeTestCase] = Field(..., min_length=2)
    hidden_tests: list[CodeTestCase] = Field(..., min_length=4)


class CodeTaskSpec(BaseModel):
    """Full server-side coding task specification including hidden tests."""

    model_config = ConfigDict(extra="forbid")

    task_key: str = Field(..., min_length=1, max_length=64)
    category: TaskCategoryLiteral
    title: str = Field(..., min_length=1, max_length=160)
    difficulty: TaskDifficultyLiteral
    statement: str = Field(..., min_length=1, max_length=4000)
    languages: list[SupportedLanguageLiteral] = Field(
        default_factory=lambda: ["python", "javascript"]
    )
    function_name: str = Field(..., min_length=1, max_length=64)
    starter_code: dict[str, str]
    time_limit_ms: StrictInt = Field(default=5000, ge=1000, le=15000)
    memory_limit_mb: StrictInt = Field(default=256, ge=64, le=512)
    target_fast_ms: StrictInt = Field(default=200, ge=10, le=4000)
    variants: dict[str, CodeTaskVariant]


class PublicCodeTestCaseView(BaseModel):
    """Candidate-safe visible test case DTO (never used for hidden tests)."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    input_args: list[Any]
    expected_output: Any
    description: str


class PublicCodeTaskView(BaseModel):
    """Candidate-safe task payload strictly excluding all `hidden_tests`."""

    model_config = ConfigDict(extra="forbid")

    task_key: str
    variant_key: str
    category: TaskCategoryLiteral
    title: str
    difficulty: TaskDifficultyLiteral
    statement: str
    prompt_note: str
    languages: list[SupportedLanguageLiteral]
    function_name: str
    starter_code: dict[str, str]
    time_limit_ms: StrictInt
    memory_limit_mb: StrictInt
    visible_tests: list[PublicCodeTestCaseView]


_TASKS: tuple[CodeTaskSpec, ...] = (
    CodeTaskSpec(
        task_key="str_normalize_slug",
        category="string",
        title="Normalize Text to URL Slug",
        difficulty="easy",
        statement=(
            "Implement `normalize_slug(text, sep)` that converts arbitrary Unicode text "
            "into a lowercase ASCII alphanumeric slug. Strip diacritical marks (NFKD), "
            "replace consecutive non-alphanumeric characters with a single `sep`, and "
            "trim leading or trailing `sep` characters. Return an empty string when no "
            "alphanumeric characters remain."
        ),
        function_name="normalize_slug",
        starter_code={
            "python": (
                "def normalize_slug(text: str, sep: str = '-') -> str:\n"
                "    # TODO: Normalize unicode accents, lowercase, collapse separators.\n"
                "    pass\n"
            ),
            "javascript": (
                "function normalize_slug(text, sep = '-') {\n"
                "  // TODO: Normalize unicode accents, lowercase, collapse separators.\n"
                "  return '';\n"
                "}\n"
            ),
        },
        time_limit_ms=5000,
        memory_limit_mb=256,
        target_fast_ms=200,
        variants={
            "v1": CodeTaskVariant(
                variant_key="v1",
                prompt_note="Variant v1 focuses on hyphen-separated slugs with Unicode accents.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=["Hello, World!", "-"],
                        expected_output="hello-world",
                        description="Basic punctuation and uppercase folding",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=["  Agentic   HR  2026! ", "-"],
                        expected_output="agentic-hr-2026",
                        description="Collapses whitespace and trims punctuation",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=["Café & Résumé", "-"],
                        expected_output="cafe-resume",
                        description="Unicode diacritics stripped cleanly",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=["---already---slug---", "-"],
                        expected_output="already-slug",
                        description="Collapses and trims repeated separators",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=["API v2.0 / Beta_1", "-"],
                        expected_output="api-v2-0-beta-1",
                        description="Mixed symbols and digits",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=["!!!", "-"],
                        expected_output="",
                        description="Symbol-only string produces empty slug",
                        is_hidden=True,
                    ),
                ],
            ),
            "v2": CodeTaskVariant(
                variant_key="v2",
                prompt_note="Variant v2 emphasizes underscore identifiers and trimming edge cases.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=["Senior Backend Engineer", "_"],
                        expected_output="senior_backend_engineer",
                        description="Basic underscore slug",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=["Node.js / Python 3.13", "_"],
                        expected_output="node_js_python_3_13",
                        description="Handles dots, slashes, and version digits",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=["Naïve Approach — 100%", "_"],
                        expected_output="naive_approach_100",
                        description="Unicode accents and em-dash",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=["___trim___me___", "_"],
                        expected_output="trim_me",
                        description="Leading, trailing, and repeated underscores",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=["Foo@Bar#Baz", "_"],
                        expected_output="foo_bar_baz",
                        description="Replaces email/symbol delimiters",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=["   ", "_"],
                        expected_output="",
                        description="Whitespace-only input returns empty string",
                        is_hidden=True,
                    ),
                ],
            ),
        },
    ),
    CodeTaskSpec(
        task_key="str_balanced_brackets",
        category="string",
        title="Validate Balanced Brackets",
        difficulty="medium",
        statement=(
            "Implement `is_balanced_brackets(expr)` that returns `True` (`true` in JS) "
            "if all round `()`, square `[]`, and curly `{}` brackets in `expr` are "
            "properly opened, nested, and closed. Ignore all non-bracket characters."
        ),
        function_name="is_balanced_brackets",
        starter_code={
            "python": (
                "def is_balanced_brackets(expr: str) -> bool:\n"
                "    # TODO: Use a stack to verify balanced (), [], {} ignoring other chars.\n"
                "    pass\n"
            ),
            "javascript": (
                "function is_balanced_brackets(expr) {\n"
                "  // TODO: Use a stack to verify balanced (), [], {} ignoring other chars.\n"
                "  return false;\n"
                "}\n"
            ),
        },
        time_limit_ms=5000,
        memory_limit_mb=256,
        target_fast_ms=200,
        variants={
            "v1": CodeTaskVariant(
                variant_key="v1",
                prompt_note="Variant v1 checks nested delimiters and mixed source expressions.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=["({[]})"],
                        expected_output=True,
                        description="Properly nested brackets",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=["([)]"],
                        expected_output=False,
                        description="Interleaved mismatch returns false",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=["fn(a[0], {k: v})"],
                        expected_output=True,
                        description="Ignores identifiers and operators",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=["((("],
                        expected_output=False,
                        description="Unclosed opening brackets",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[""],
                        expected_output=True,
                        description="Empty string is balanced",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=["{[(])}"],
                        expected_output=False,
                        description="Deep interleaved mismatch",
                        is_hidden=True,
                    ),
                ],
            ),
            "v2": CodeTaskVariant(
                variant_key="v2",
                prompt_note="Variant v2 tests leading closers and code-like expression strings.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=["if (arr[i] > 0) { return (x); }"],
                        expected_output=True,
                        description="Balanced conditional block",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=["]"],
                        expected_output=False,
                        description="Single stray closing bracket",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=["[a + (b * {c - d})]"],
                        expected_output=True,
                        description="Nested arithmetic grouping",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=["({[}])"],
                        expected_output=False,
                        description="Wrong closer order",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=["((a + b)"],
                        expected_output=False,
                        description="Missing trailing closing paren",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=["plain text"],
                        expected_output=True,
                        description="Text without brackets is balanced",
                        is_hidden=True,
                    ),
                ],
            ),
        },
    ),
    CodeTaskSpec(
        task_key="arr_two_sum_indices",
        category="array",
        title="Two Sum Index Pair",
        difficulty="easy",
        statement=(
            "Implement `two_sum_indices(nums, target)` that returns the lexicographically "
            "earliest index pair `[i, j]` with `i < j` such that `nums[i] + nums[j] == target`. "
            "Return `[]` when no valid pair exists."
        ),
        function_name="two_sum_indices",
        starter_code={
            "python": (
                "def two_sum_indices(nums: list[int], target: int) -> list[int]:\n"
                "    # TODO: Return earliest [i, j] (i < j) summing to target, else [].\n"
                "    pass\n"
            ),
            "javascript": (
                "function two_sum_indices(nums, target) {\n"
                "  // TODO: Return earliest [i, j] (i < j) summing to target, else [].\n"
                "  return [];\n"
                "}\n"
            ),
        },
        time_limit_ms=5000,
        memory_limit_mb=256,
        target_fast_ms=200,
        variants={
            "v1": CodeTaskVariant(
                variant_key="v1",
                prompt_note="Variant v1 covers positive integers, zeros, and duplicate values.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[[2, 7, 11, 15], 9],
                        expected_output=[0, 1],
                        description="Classic sorted pair",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[[3, 2, 4], 6],
                        expected_output=[1, 2],
                        description="Does not reuse same index twice",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[[1, 2, 3], 10],
                        expected_output=[],
                        description="No solution returns empty list",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[[0, 4, 3, 0], 0],
                        expected_output=[0, 3],
                        description="Duplicate zeros summing to zero",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[[5, 5, 1, 9], 10],
                        expected_output=[0, 1],
                        description="Earliest duplicate pair wins",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[[1, 4, 2, 3], 5],
                        expected_output=[0, 1],
                        description="Earliest lexicographic pair among multiple",
                        is_hidden=True,
                    ),
                ],
            ),
            "v2": CodeTaskVariant(
                variant_key="v2",
                prompt_note="Variant v2 covers negative numbers, single-element, and empty arrays.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[[-3, 4, 3, 90], 0],
                        expected_output=[0, 2],
                        description="Negative and positive cancellation",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[[-1, -2, -3, -4, -5], -8],
                        expected_output=[2, 4],
                        description="All negative input array",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[[10], 10],
                        expected_output=[],
                        description="Single-element array cannot form pair",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[[-10, 5, 5, 20], 10],
                        expected_output=[0, 3],
                        description="Earliest lexicographic pair with negatives",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[[4, 4, 4], 8],
                        expected_output=[0, 1],
                        description="All identical elements",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[[], 0],
                        expected_output=[],
                        description="Empty array returns empty list",
                        is_hidden=True,
                    ),
                ],
            ),
        },
    ),
    CodeTaskSpec(
        task_key="arr_merge_intervals",
        category="array",
        title="Merge Overlapping Intervals",
        difficulty="medium",
        statement=(
            "Implement `merge_intervals(intervals)` that accepts a list of closed integer "
            "intervals `[start, end]` and returns a new list sorted by start coordinate "
            "with all overlapping or touching intervals merged."
        ),
        function_name="merge_intervals",
        starter_code={
            "python": (
                "def merge_intervals(intervals: list[list[int]]) -> list[list[int]]:\n"
                "    # TODO: Sort intervals and merge all overlapping or touching ranges.\n"
                "    pass\n"
            ),
            "javascript": (
                "function merge_intervals(intervals) {\n"
                "  // TODO: Sort intervals and merge all overlapping or touching ranges.\n"
                "  return [];\n"
                "}\n"
            ),
        },
        time_limit_ms=5000,
        memory_limit_mb=256,
        target_fast_ms=200,
        variants={
            "v1": CodeTaskVariant(
                variant_key="v1",
                prompt_note="Variant v1 emphasizes touching endpoints and unsorted inputs.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[[[1, 3], [2, 6], [8, 10], [15, 18]]],
                        expected_output=[[1, 6], [8, 10], [15, 18]],
                        description="Standard overlapping intervals",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[[[1, 4], [4, 5]]],
                        expected_output=[[1, 5]],
                        description="Touching intervals merge cleanly",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[[]],
                        expected_output=[],
                        description="Empty input returns empty output",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[[[5, 7]]],
                        expected_output=[[5, 7]],
                        description="Single interval stays unchanged",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[[[6, 8], [1, 9], [2, 4], [4, 7]]],
                        expected_output=[[1, 9]],
                        description="Unsorted intervals collapsing into one",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[[[1, 2], [4, 5], [7, 8]]],
                        expected_output=[[1, 2], [4, 5], [7, 8]],
                        description="Strictly disjoint intervals",
                        is_hidden=True,
                    ),
                ],
            ),
            "v2": CodeTaskVariant(
                variant_key="v2",
                prompt_note="Variant v2 emphasizes nested ranges and negative coordinates.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[[[10, 12], [2, 5], [4, 8]]],
                        expected_output=[[2, 8], [10, 12]],
                        description="Unsorted input with partial overlap",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[[[-5, -1], [-3, 2], [5, 7]]],
                        expected_output=[[-5, 2], [5, 7]],
                        description="Negative ranges crossing zero",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[[[1, 10], [2, 3], [4, 5], [6, 7]]],
                        expected_output=[[1, 10]],
                        description="Multiple fully nested intervals",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[[[0, 0], [0, 1], [3, 3]]],
                        expected_output=[[0, 1], [3, 3]],
                        description="Zero-length point intervals",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[[[-10, -5], [-5, 0], [1, 2]]],
                        expected_output=[[-10, 0], [1, 2]],
                        description="Chained negative touching ranges",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[[[8, 9], [1, 2], [3, 4], [2, 3]]],
                        expected_output=[[1, 4], [8, 9]],
                        description="Bridge interval joining two intervals",
                        is_hidden=True,
                    ),
                ],
            ),
        },
    ),
    CodeTaskSpec(
        task_key="algo_lru_cache_ops",
        category="algorithm",
        title="Simulate LRU Cache Operations",
        difficulty="hard",
        statement=(
            "Implement `run_lru_cache(capacity, operations)` that executes a sequence of "
            "`['put', key, value]` and `['get', key]` commands against a Least Recently "
            "Used (LRU) cache of fixed `capacity`. Return a list containing the integer "
            "result of each `get` command (`-1` on cache miss)."
        ),
        function_name="run_lru_cache",
        starter_code={
            "python": (
                "def run_lru_cache(capacity: int, operations: list[list]) -> list[int]:\n"
                "    # TODO: Implement O(1) LRU cache with OrderedDict or doubly-linked list.\n"
                "    pass\n"
            ),
            "javascript": (
                "function run_lru_cache(capacity, operations) {\n"
                "  // TODO: Implement O(1) LRU cache using Map insertion ordering.\n"
                "  return [];\n"
                "}\n"
            ),
        },
        time_limit_ms=5000,
        memory_limit_mb=256,
        target_fast_ms=200,
        variants={
            "v1": CodeTaskVariant(
                variant_key="v1",
                prompt_note="Variant v1 verifies eviction order after reads and overwrites.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[
                            2,
                            [
                                ["put", 1, 1],
                                ["put", 2, 2],
                                ["get", 1],
                                ["put", 3, 3],
                                ["get", 2],
                                ["put", 4, 4],
                                ["get", 1],
                                ["get", 3],
                                ["get", 4],
                            ],
                        ],
                        expected_output=[1, -1, -1, 3, 4],
                        description="Classic capacity-2 eviction sequence",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[
                            1,
                            [["put", 1, 10], ["get", 1], ["put", 2, 20], ["get", 1], ["get", 2]],
                        ],
                        expected_output=[10, -1, 20],
                        description="Capacity-1 evicts previous entry on insert",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[2, [["get", 9]]],
                        expected_output=[-1],
                        description="Miss on empty cache",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[
                            2,
                            [
                                ["put", 1, 1],
                                ["put", 2, 2],
                                ["put", 1, 10],
                                ["put", 3, 3],
                                ["get", 1],
                                ["get", 2],
                                ["get", 3],
                            ],
                        ],
                        expected_output=[10, -1, 3],
                        description="Overwrite refreshes recency",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[
                            3,
                            [
                                ["put", 1, 5],
                                ["put", 2, 6],
                                ["put", 3, 7],
                                ["get", 1],
                                ["get", 2],
                                ["put", 4, 8],
                                ["get", 3],
                                ["get", 4],
                            ],
                        ],
                        expected_output=[5, 6, -1, 8],
                        description="Capacity-3 evicts least-recently-used key 3",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[0, [["put", 1, 1], ["get", 1]]],
                        expected_output=[-1],
                        description="Zero capacity stores nothing",
                        is_hidden=True,
                    ),
                ],
            ),
            "v2": CodeTaskVariant(
                variant_key="v2",
                prompt_note="Variant v2 emphasizes interleaved overwrites and miss behavior.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[
                            2,
                            [
                                ["put", 2, 1],
                                ["put", 1, 1],
                                ["put", 2, 3],
                                ["put", 4, 1],
                                ["get", 1],
                                ["get", 2],
                            ],
                        ],
                        expected_output=[-1, 3],
                        description="Put overwrite promotes key 2 ahead of key 1",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[
                            2,
                            [
                                ["put", 1, 100],
                                ["get", 1],
                                ["put", 2, 200],
                                ["get", 2],
                                ["get", 1],
                                ["put", 3, 300],
                                ["get", 2],
                                ["get", 1],
                            ],
                        ],
                        expected_output=[100, 200, 100, -1, 100],
                        description="Repeated get keeps key 1 resident",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[
                            1,
                            [
                                ["put", 1, 1],
                                ["put", 1, 2],
                                ["get", 1],
                                ["put", 2, 5],
                                ["get", 1],
                                ["get", 2],
                            ],
                        ],
                        expected_output=[2, -1, 5],
                        description="Capacity-1 overwrite then evict",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[2, [["get", 1], ["get", 2]]],
                        expected_output=[-1, -1],
                        description="Multiple misses on empty cache",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[
                            3,
                            [
                                ["put", 1, 1],
                                ["put", 2, 2],
                                ["put", 3, 3],
                                ["put", 1, 9],
                                ["put", 4, 4],
                                ["get", 2],
                                ["get", 1],
                                ["get", 3],
                                ["get", 4],
                            ],
                        ],
                        expected_output=[-1, 9, 3, 4],
                        description="Capacity-3 update evicts key 2",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[
                            2,
                            [
                                ["put", 5, 50],
                                ["put", 6, 60],
                                ["get", 5],
                                ["put", 7, 70],
                                ["get", 6],
                                ["get", 5],
                                ["get", 7],
                            ],
                        ],
                        expected_output=[50, -1, 50, 70],
                        description="Evicts untouched older key",
                        is_hidden=True,
                    ),
                ],
            ),
        },
    ),
    CodeTaskSpec(
        task_key="algo_shortest_grid_path",
        category="algorithm",
        title="Shortest Path in Obstacle Grid",
        difficulty="hard",
        statement=(
            "Implement `shortest_grid_path(grid)` that finds the minimum number of "
            "4-directional steps (up, down, left, right) from top-left `(0, 0)` to "
            "bottom-right `(rows - 1, cols - 1)` in a binary matrix where `0` is open "
            "and `1` is blocked. Return `-1` if the grid is empty or no path exists."
        ),
        function_name="shortest_grid_path",
        starter_code={
            "python": (
                "def shortest_grid_path(grid: list[list[int]]) -> int:\n"
                "    # TODO: Run 4-directional BFS from (0, 0) to (rows - 1, cols - 1).\n"
                "    pass\n"
            ),
            "javascript": (
                "function shortest_grid_path(grid) {\n"
                "  // TODO: Run 4-directional BFS from (0, 0) to (rows - 1, cols - 1).\n"
                "  return -1;\n"
                "}\n"
            ),
        },
        time_limit_ms=5000,
        memory_limit_mb=256,
        target_fast_ms=200,
        variants={
            "v1": CodeTaskVariant(
                variant_key="v1",
                prompt_note="Variant v1 tests detours, blocked starts/ends, and 1x1 grids.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[[[0, 0, 0], [1, 1, 0], [0, 0, 0]]],
                        expected_output=4,
                        description="Direct right-down path around wall",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[[[0, 1], [1, 0]]],
                        expected_output=-1,
                        description="Diagonal-only gap is unreachable in 4-direction BFS",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[[[0]]],
                        expected_output=0,
                        description="Single open cell requires zero steps",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[[[1, 0], [0, 0]]],
                        expected_output=-1,
                        description="Blocked origin returns -1",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[[[0, 0], [0, 1]]],
                        expected_output=-1,
                        description="Blocked destination returns -1",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[[[0, 0, 0, 0], [0, 1, 1, 0], [0, 0, 0, 0]]],
                        expected_output=5,
                        description="Symmetric rectangular grid",
                        is_hidden=True,
                    ),
                ],
            ),
            "v2": CodeTaskVariant(
                variant_key="v2",
                prompt_note="Variant v2 tests serpentine corridors and empty/blocked matrices.",
                visible_tests=[
                    CodeTestCase(
                        case_id="vis_1",
                        input_args=[[[0, 0], [0, 0]]],
                        expected_output=2,
                        description="Open 2x2 grid",
                        is_hidden=False,
                    ),
                    CodeTestCase(
                        case_id="vis_2",
                        input_args=[[[0, 1, 0], [0, 1, 0], [0, 0, 0]]],
                        expected_output=4,
                        description="U-shaped detour around center wall",
                        is_hidden=False,
                    ),
                ],
                hidden_tests=[
                    CodeTestCase(
                        case_id="hid_1",
                        input_args=[[]],
                        expected_output=-1,
                        description="Empty grid returns -1",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_2",
                        input_args=[[[0, 0, 0]]],
                        expected_output=2,
                        description="Single-row corridor",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_3",
                        input_args=[[[0, 1, 0], [0, 1, 0], [0, 1, 0]]],
                        expected_output=-1,
                        description="Solid vertical wall blocks target",
                        is_hidden=True,
                    ),
                    CodeTestCase(
                        case_id="hid_4",
                        input_args=[
                            [
                                [0, 0, 1, 0],
                                [1, 0, 0, 0],
                                [1, 1, 1, 0],
                                [0, 0, 0, 0],
                            ]
                        ],
                        expected_output=6,
                        description="Winding path through 4x4 obstacle grid",
                        is_hidden=True,
                    ),
                ],
            ),
        },
    ),
)

CODE_TASK_BANK: dict[str, CodeTaskSpec] = {spec.task_key: spec for spec in _TASKS}
_VALID_DIFFICULTIES: frozenset[str] = frozenset({"easy", "medium", "hard"})


def list_task_specs() -> list[CodeTaskSpec]:
    """Returns all 6 curated coding tasks in deterministic bank order."""
    return list(_TASKS)


def get_task_spec(task_key: str) -> CodeTaskSpec:
    """Looks up a coding task by exact key; raises `ValueError` if unknown."""
    spec = CODE_TASK_BANK.get(task_key)
    if spec is None:
        raise ValueError(f"UNKNOWN_CODE_TASK: Unknown task_key '{task_key}'.")
    return spec


def select_task_for_application(
    difficulty: str | None,
    application_id: UUID | str,
    *,
    explicit_task_key: str | None = None,
    explicit_variant: str | None = None,
) -> tuple[CodeTaskSpec, CodeTaskVariant]:
    """
    Deterministically assigns a task and variant for an application using SHA-256
    rotation so distinct applications receive varied tasks/variants.
    """
    norm_diff = (difficulty or "medium").strip().lower()
    if norm_diff not in _VALID_DIFFICULTIES:
        norm_diff = "medium"

    if explicit_task_key is not None and explicit_task_key.strip():
        spec = get_task_spec(explicit_task_key.strip())
    else:
        candidates = [task for task in _TASKS if task.difficulty == norm_diff]
        if not candidates:
            candidates = list(_TASKS)
        digest = hashlib.sha256(f"{application_id}:{norm_diff}".encode()).digest()
        task_idx = int.from_bytes(digest[:4], "big") % len(candidates)
        spec = candidates[task_idx]

    variant_keys = sorted(spec.variants.keys())
    if explicit_variant is not None and explicit_variant.strip():
        vk = explicit_variant.strip()
        if vk not in spec.variants:
            raise ValueError(f"UNKNOWN_TASK_VARIANT: Task '{spec.task_key}' has no variant '{vk}'.")
        return spec, spec.variants[vk]

    v_digest = hashlib.sha256(f"{application_id}:{spec.task_key}:variant".encode()).digest()
    variant_idx = int.from_bytes(v_digest[:4], "big") % len(variant_keys)
    return spec, spec.variants[variant_keys[variant_idx]]


def serialize_public_task_spec(spec: CodeTaskSpec, variant_key: str) -> PublicCodeTaskView:
    """
    Serializes a coding task + variant for the zero-trust candidate portal.
    Strictly excludes all `hidden_tests` and `is_hidden` metadata.
    """
    variant = spec.variants.get(variant_key)
    if variant is None:
        raise ValueError(
            f"UNKNOWN_TASK_VARIANT: Task '{spec.task_key}' has no variant '{variant_key}'."
        )
    return PublicCodeTaskView(
        task_key=spec.task_key,
        variant_key=variant.variant_key,
        category=spec.category,
        title=spec.title,
        difficulty=spec.difficulty,
        statement=spec.statement,
        prompt_note=variant.prompt_note,
        languages=list(spec.languages),
        function_name=spec.function_name,
        starter_code=dict(spec.starter_code),
        time_limit_ms=spec.time_limit_ms,
        memory_limit_mb=spec.memory_limit_mb,
        visible_tests=[
            PublicCodeTestCaseView(
                case_id=tc.case_id,
                input_args=list(tc.input_args),
                expected_output=tc.expected_output,
                description=tc.description,
            )
            for tc in variant.visible_tests
        ],
    )
