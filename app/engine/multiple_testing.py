"""Shared multiple-testing adjustments.

Benjamini-Hochberg q-values are the same procedure correlation already used.
Insight search reuses it so each family is corrected before a claim is narrated.
"""
from typing import List, Sequence


def benjamini_hochberg(p_values: Sequence[float]) -> List[float]:
    """Benjamini-Hochberg q-values, capped at 1, in the input order.

    q_(k) = min_{j>=k} (m / j) * p_(j) on the ascending p-value order.
    """
    m = len(p_values)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: p_values[i])
    q = [1.0] * m
    running = 1.0
    for rank_from_end, idx in enumerate(reversed(order)):
        k = m - rank_from_end
        raw = float(p_values[idx]) * m / k
        running = min(running, raw)
        q[idx] = min(1.0, running)
    return q
