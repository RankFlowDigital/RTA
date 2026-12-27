"""Pure break arithmetic. Over-break is a subset of unpaid break; never double count."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class BreakSplit:
    total: int
    paid: int
    unpaid: int
    over: int
    remaining: int
    allowance: int
    paid_allowance: int


def split_break(total_minutes: int, allowance: int = 90, paid_allowance: int = 30) -> BreakSplit:
    total = max(0, int(total_minutes))
    paid = min(total, paid_allowance)
    unpaid = max(0, total - paid_allowance)
    over = max(0, total - allowance)  # included inside `unpaid`
    remaining = max(0, allowance - total)
    return BreakSplit(total=total, paid=paid, unpaid=unpaid, over=over, remaining=remaining,
                      allowance=allowance, paid_allowance=paid_allowance)
