"""Finds every instant at which a time-dependent decision changes."""
from __future__ import annotations

import operator
import time

from .expr import DAILY, DAY, HOURLY, MONOTONE, US, Clock, Expr, Raised

FLIP = {operator.lt: "<", operator.le: "<=", operator.gt: ">", operator.ge: ">=", operator.eq: "==", operator.ne: "!="}
HALF_HOUR = 1800 * US

EXACT, SAMPLED = "exact", "sampled"
BUDGET = 0.75  # seconds of evaluation per decision
TOTAL = 15.0  # and per session; later decisions get smaller shares
_spent = [0.0]


class Predicate:
    """One decision made during a run: ``a <op> b`` came out as ``truth``."""

    __slots__ = ("op", "a", "b", "truth", "grain", "site", "ordinal", "kind", "tag")

    def __init__(self, op, a, b, truth, grain, site, kind="compare"):
        self.op, self.a, self.b, self.truth = op, a, b, truth
        self.grain, self.site, self.kind = grain, site, kind
        self.ordinal = 0
        self.tag = None

    def value(self, t):
        a = self.a.at(t) if isinstance(self.a, Expr) else self.a
        if self.kind == "raises":
            return isinstance(a, Raised)
        b = self.b.at(t) if isinstance(self.b, Expr) else self.b
        if isinstance(a, Raised) or isinstance(b, Raised):
            return None
        if self.kind == "truth":
            return a
        try:
            return self.op(a, b)
        except TypeError:
            return None

    def key(self):
        parts, base = [self.kind, FLIP.get(self.op)], self.delay()
        for x in (self.a, self.b):
            parts.append(x.key(base) if isinstance(x, Expr) else repr(x))
        return tuple(parts)

    def delay(self):
        """How long after the start the clock was (last) read for this decision."""
        return max((x.elapsed for side in (self.a, self.b) if isinstance(side, Expr) for x in side.leaves() if isinstance(x, Clock)), default=0)

    @property
    def constant(self):
        """The fixed side of the comparison, if there is exactly one."""
        if self.kind != "compare" or isinstance(self.a, Expr) and isinstance(self.b, Expr):
            return None
        return self.b if isinstance(self.a, Expr) else self.a


def _bisect(f, lo, hi):
    """First t in (lo, hi] where f(t) != f(lo), given f(lo) != f(hi)."""
    start = f(lo)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if f(mid) == start:
            lo = mid
        else:
            hi = mid
    return hi


def _single_switch(f, lo, hi):
    return [] if f(lo) == f(hi) else [_bisect(f, lo, hi)]


def _grid(f, lo, hi, step):
    flips, t, v = [], lo, f(lo)
    while t < hi:
        nt = min(t + step, hi)
        nv = f(nt)
        while nv != v:  # more than one change can hide between two samples
            cut = _bisect(f, t, nt)
            flips.append(cut)
            t, v = cut, f(cut)
        t = nt
    return flips


def flips(pred, lo, hi):
    """(sorted instants where the predicate changes in [lo, hi], quality)"""
    f = pred.value
    one_sided = pred.kind == "compare" and pred.constant is not None
    if pred.grain == MONOTONE and one_sided:
        if pred.op in (operator.eq, operator.ne):
            a, b = pred.a, pred.b
            expr, const = (a, b) if isinstance(a, Expr) else (b, a)
            below = _single_switch(lambda t: _safe(operator.lt, expr.at(t), const), lo, hi)
            upto = _single_switch(lambda t: _safe(operator.le, expr.at(t), const), lo, hi)
            return sorted(set(below) ^ set(upto)), EXACT
        return _single_switch(f, lo, hi), EXACT
    if pred.grain == MONOTONE and pred.kind == "compare" and pred.a.affine and pred.b.affine:
        if pred.op not in (operator.eq, operator.ne):
            return _single_switch(f, lo, hi), EXACT
    if pred.grain <= HOURLY:
        step = DAY // 2 if pred.grain <= DAILY else HALF_HOUR
        began = time.perf_counter()
        for i in range(40):
            f(lo + i * 7_777_777_777)
        each = max((time.perf_counter() - began) / 40, 1e-7)
        allowed = max(int(min(BUDGET, (TOTAL - _spent[0]) / 4) / each), 400)
        _spent[0] += each * min(allowed, (hi - lo) // step)
        if (hi - lo) // step <= allowed:
            return _grid(f, lo, hi, step), EXACT
        # Too slow to look everywhere: use an odd step so that successive
        # samples walk through the hours of the day.
        return _grid(f, lo, hi, (hi - lo) // allowed + 1_234_567_891), SAMPLED
    # Depends on minutes, seconds or text we cannot order: look, do not promise.
    step = max((hi - lo) // 4001, 1)
    seen = {f(lo + i * step) for i in range(4000)}
    seen |= {f(lo + i * 977_777_777) for i in range(200) if lo + i * 977_777_777 < hi}
    return ([] if len(seen) == 1 else None), SAMPLED


def _safe(op, a, b):
    try:
        return op(a, b)
    except TypeError:
        return None


# ------------------------------------------------------------ interval sets

def region(cuts, t, lo, hi, same):
    """Intervals of [lo, hi) on which the predicate keeps the value it had at t."""
    edges = [lo] + [c for c in cuts if lo < c < hi] + [hi]
    return [(a, b) for a, b in zip(edges, edges[1:]) if same(a, b)]


def intersect(x, y):
    out, i, j = [], 0, 0
    while i < len(x) and j < len(y):
        a, b = max(x[i][0], y[j][0]), min(x[i][1], y[j][1])
        if a < b:
            out.append((a, b))
        if x[i][1] < y[j][1]:
            i += 1
        else:
            j += 1
    return out


def union(x, y):
    out = []
    for a, b in sorted(x + y):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def gaps(cover, lo, hi):
    out, at = [], lo
    for a, b in cover:
        if a > at:
            out.append((at, a))
        at = max(at, b)
    if at < hi:
        out.append((at, hi))
    return out
