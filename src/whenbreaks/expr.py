"""Expressions over the start time of a run.

Every value derived from the clock carries an ``Expr``: a small graph that can
recompute that value for any other start time. ``t`` is always an integer
number of microseconds since the Unix epoch (UTC).
"""
from __future__ import annotations

import datetime as _dt

US = 1_000_000
DAY = 86_400 * US

# How finely an expression has to be sampled to see every change it can make.
MONOTONE = 0  # only ever moves forward with time: two bisections are enough
DAILY = 1  # depends on calendar fields (weekday, day, month)
HOURLY = 2  # depends on the hour
OPAQUE = 3  # depends on minutes, seconds or something we cannot reason about


class Raised:
    """Marks "this operation raises" as a value, so it can flip like any other."""

    __slots__ = ("type",)

    def __init__(self, exc_type):
        self.type = exc_type

    def __eq__(self, other):
        return isinstance(other, Raised) and other.type is self.type

    def __hash__(self):
        return hash(self.type)

    def __repr__(self):
        return "raises %s" % self.type.__name__


class Expr:
    __slots__ = ("fn", "args", "kwargs", "grain", "affine", "label", "_key", "_ct", "_cv")

    def __init__(self, fn, args=(), kwargs=None, grain=OPAQUE, affine=None, label=None):
        self.fn = fn
        self.args = args
        self.kwargs = kwargs or {}
        self.grain = grain
        # affine = (domain, coefficient of t, constant in microseconds)
        self.affine = affine
        self.label = label or getattr(fn, "__name__", "op")
        self._key = None
        self._ct = None
        self._cv = None

    def at(self, t):
        if self._ct == t:
            value = self._cv
        else:
            try:
                args = [a.at(t) if isinstance(a, Expr) else a for a in self.args]
                kwargs = {k: (v.at(t) if isinstance(v, Expr) else v) for k, v in self.kwargs.items()}
                bad = next((a for a in args if isinstance(a, Raised)), None)
                value = bad if bad is not None else self.fn(*args, **kwargs)
            except Exception as exc:  # the operation itself fails at this date
                value = Raised(type(exc))
            self._ct, self._cv = t, value
        return value

    def key(self, base=None):
        """Structural identity. With ``base``, clock reads count as equal when
        they happened the same number of seconds after it."""
        if self._key is None or self._key[0] != base:
            parts = [self.label, id(self.fn) if self.label == "<lambda>" else 0]
            for a in list(self.args) + [x for kv in sorted(self.kwargs.items()) for x in kv]:
                parts.append(a.key(base) if isinstance(a, Expr) else _const_key(a))
            self._key = (base, hash(tuple(parts)))
        return self._key[1]

    def leaves(self):
        if not self.args:
            yield self
        for a in list(self.args) + list(self.kwargs.values()):
            if isinstance(a, Expr):
                yield from a.leaves()


def _const_key(value):
    if isinstance(value, tuple):
        return tuple(_const_key(v) for v in value)
    try:
        return (type(value).__name__, repr(value))
    except Exception:
        return id(value)



class Clock(Expr):
    """Leaf node: t + elapsed, in microseconds."""

    __slots__ = ("elapsed",)

    def __init__(self, elapsed_us):
        super().__init__(None, (), None, MONOTONE, ("us", 1, elapsed_us), "clock")
        self.elapsed = elapsed_us

    def at(self, t):
        return t + self.elapsed

    def key(self, base=None):
        return hash(("clock", self.elapsed if base is None else (self.elapsed - base + US // 2) // US))


EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
EPOCH_NAIVE = _dt.datetime(1970, 1, 1)


def to_us(moment):
    """Aware datetime to integer microseconds, exactly."""
    delta = moment - EPOCH
    return (delta.days * 86_400 + delta.seconds) * US + delta.microseconds


def from_us(t):
    return EPOCH + _dt.timedelta(microseconds=t)
