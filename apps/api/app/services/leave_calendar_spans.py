"""
Pure Working-Date Span Grouping for Leave Calendar Synchronization (P3-10).

Zero database, network, or wall-clock side effects. Computed strictly from the exact
working-date sequence produced by `leave_policy_engine.compute_working_dates`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal


@dataclass(frozen=True, slots=True)
class Span:
    """Contiguous working-date span for Google Calendar leave blocking."""

    start_date: date
    end_date: date
    half_day: bool = False
    half_day_period: Literal["morning", "afternoon"] | None = None


def group_working_dates_into_spans(
    working_dates: Sequence[date],
    *,
    half_day: bool = False,
    half_day_period: Literal["morning", "afternoon"] | None = None,
) -> list[Span]:
    """
    Groups ordered working dates into contiguous `(start_date, end_date)` spans.
    Any gap (weekend or holiday) starts a new `Span`.
    """
    if not working_dates:
        return []

    ordered = sorted(set(working_dates))
    if half_day:
        if len(ordered) > 1:
            raise ValueError("Half-day leave must map to a single working date.")
        single_day = ordered[0]
        return [
            Span(
                start_date=single_day,
                end_date=single_day,
                half_day=True,
                half_day_period=half_day_period,
            )
        ]

    spans: list[Span] = []
    span_start = ordered[0]
    span_end = ordered[0]
    one_day = timedelta(days=1)

    for current in ordered[1:]:
        if current == span_end + one_day:
            span_end = current
        else:
            spans.append(Span(start_date=span_start, end_date=span_end))
            span_start = current
            span_end = current

    spans.append(Span(start_date=span_start, end_date=span_end))
    return spans
