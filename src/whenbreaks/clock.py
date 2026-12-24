"""Replaces Python's clock, in place, for the current process.

The method table of the real ``datetime`` and ``date`` types is patched rather
than swapping the types themselves. ``datetime.datetime`` stays the same object,
so ``from datetime import datetime``, isinstance checks, C extensions and
identity comparisons keep working.

Modes
    plain  the real clock, moved to a chosen date
    trace  the same, and every value read from it carries an expression
"""
from __future__ import annotations

import collections
import ctypes
import datetime as _dt
import gc
import operator
import os
import sys
import time as _time

from . import values as V
from .expr import DAY, OPAQUE, US, Expr, from_us, to_us
from .solve import Predicate

_real = {
    "time": _time.time, "time_ns": _time.time_ns, "gmtime": _time.gmtime, "localtime": _time.localtime,
    "strftime": _time.strftime, "ctime": _time.ctime, "asctime": _time.asctime, "clock_gettime": getattr(_time, "clock_gettime", None),
    "mktime": _time.mktime,
}
_monotonic_ns = _time.monotonic_ns
_datetime, _date = _dt.datetime, _dt.date

HERE = os.path.dirname((lambda: 0).__code__.co_filename)  # spelled as it appears in stack frames
STDLIB = os.path.dirname(os.path.abspath(os.__file__))
INSTRUMENTED = set()

# Reading the clock here is bookkeeping, never program logic.
NOISE = {"_pytest", "pytest", "pluggy", "hypothesis", "coverage", "freezegun", "time_machine", "xdist", "pytest_asyncio", "anyio",
         "pytest_timeout", "pytest_cov", "structlog", "loguru", "tqdm", "rich", "whenbreaks", "execnet", "logging", "asyncio"}


def _site_from(depth):
    """Closest frame that is not ours and not the standard library's."""
    f = sys._getframe(depth)
    first = None
    while f is not None:
        name = f.f_code.co_filename
        if not name.startswith(HERE) and not name.startswith("<frozen"):
            if first is None:
                first = f
            if name in INSTRUMENTED or not _is_stdlib(name):
                return name, f.f_lineno
        f = f.f_back
    return (first.f_code.co_filename, first.f_lineno) if first else ("?", 0)


def _is_stdlib(name):
    return name.startswith(STDLIB) and "site-packages" not in name and "dist-packages" not in name


class Recorder:
    """Collects the time-dependent decisions of whatever is running."""

    LIMIT = 20_000

    def __init__(self):
        self.buckets = []
        self.base = 0
        self.t0 = 0

    # -- buckets: one per test, module import or shared fixture
    def push(self, bucket):
        self.buckets.append(bucket)

    def pop(self, bucket):
        if bucket in self.buckets:
            self.buckets.remove(bucket)

    @property
    def top(self):
        return self.buckets[-1] if self.buckets else None

    def _add(self, pred):
        b = self.top
        if b is None:
            return
        n = b.counts[pred.site] = b.counts.get(pred.site, 0) + 1
        pred.ordinal = n
        if len(b.preds) >= self.LIMIT:
            b.leaks["more than %d time checks" % self.LIMIT] = pred.site
            return
        k = pred.key()
        if (k, pred.site) not in b.seen:
            b.seen.add((k, pred.site))
            b.preds.append(pred)

    def compare(self, op, a, b, truth, grain):
        if self.top is None:
            return
        if grain is None:
            grain = (a if isinstance(a, Expr) else b).grain
        self._add(Predicate(op, a, b, truth, grain, _site_from(2)))

    def truth(self, expr, value):
        if self.top is not None:
            self._add(Predicate(operator.truth, expr, None, value, max(expr.grain, 1), _site_from(2), "truth"))

    def raised(self, expr, exc_type):
        if self.top is not None:
            self._add(Predicate(None, expr, None, exc_type is not None, max(min(expr.grain, 2), 1), _site_from(2), "raises"))

    def leak(self, kind):
        b = self.top
        if b is not None and kind not in b.leaks:
            b.leaks[kind] = _site_from(2)

    def read(self):
        b = self.top
        if b is not None:
            b.reads += 1


class Bucket:
    def __init__(self, name=""):
        self.name = name
        self.preds, self.leaks, self.seen, self.counts, self.reads = [], {}, set(), {}, 0


recorder = V.recorder = Recorder()
state = {"mode": None, "base": 0, "started": 0, "installed": False}


def elapsed():
    return (_monotonic_ns() - state["started"]) // 1000


def _tracing(depth=2):
    """Should this clock read be symbolic? Depends on who is asking."""
    if state["mode"] is None or recorder.top is None:
        return False
    f = sys._getframe(depth)
    while f is not None and f.f_code.co_filename.startswith(HERE):
        f = f.f_back
    if f is None:
        return False
    name = f.f_code.co_filename
    if name in INSTRUMENTED:
        recorder.read()
        return state["mode"] == "trace"
    top = (f.f_globals.get("__name__") or "").partition(".")[0]
    if top in NOISE or _is_stdlib(name) or name.startswith("<frozen"):
        return False
    recorder.read()
    recorder.leak("clock read in code that is not traced (%s)" % (top or name))
    return False


class Builtin:
    """Behaves like a C function: stored on a class, it does not become a method.

    ``class Cache: timer = time.time`` is common, and so is pathlib keeping
    ``os.stat`` that way on older Pythons.
    """

    def __init__(self, fn, original):
        self._fn = fn
        self.__name__ = self.__qualname__ = getattr(original, "__name__", fn.__name__)
        self.__doc__ = getattr(original, "__doc__", None)
        self.__module__ = "time" if original in _real.values() else "os"

    def __call__(self, *a, **k):
        return self._fn(*a, **k)

    def __repr__(self):
        return "<built-in function %s>" % self.__name__

    def __reduce__(self):
        return self.__name__  # pickled by name, like the original


# ---------------------------------------------------------- replacements

def _now_like(cls, tz, kind):
    if tz is not None and not isinstance(tz, _dt.tzinfo):
        raise TypeError("tzinfo argument must be None or of a tzinfo subclass, not type '%s'" % type(tz).__name__)
    e, t = elapsed(), state["base"]
    trace = _tracing(3)
    us = t + e
    if trace and (cls is _datetime or cls in V.SYMBOLIC):
        return V.now_datetime(e, t, tz, kind)
    if kind == "utcnow":
        v = V._naive_utc(us)
    elif tz is None:
        v = V._fromtimestamp(us / US)
    else:
        v = from_us(us).astimezone(tz)
    if cls is _datetime or cls in V.SYMBOLIC:
        return v
    if trace:
        recorder.leak("datetime subclass %s" % cls.__name__)
    return cls(v.year, v.month, v.day, v.hour, v.minute, v.second, v.microsecond, v.tzinfo, fold=v.fold)


def now(cls, tz=None):
    return _now_like(cls, tz, "now")


def utcnow(cls):
    return _now_like(cls, None, "utcnow")


def dt_today(cls):
    return _now_like(cls, None, "now")


def date_today(cls):
    v = _now_like(_datetime, None, "now").date()
    return v if cls is _date or cls in V.SYMBOLIC else cls(v.year, v.month, v.day)


def time():
    e, t = elapsed(), state["base"]
    return V.now_seconds(e, t) if _tracing() else (t + e) / US


def time_ns():
    e, t = elapsed(), state["base"]
    return V.now_ns(e, t) if _tracing() else (t + e) * 1000


def clock_gettime(which):
    if which == getattr(_time, "CLOCK_REALTIME", None):
        e, t = elapsed(), state["base"]
        return V.now_seconds(e, t) if _tracing() else (t + e) / US
    return _real["clock_gettime"](which)


def _struct(name):
    real = _real[name]

    def fn(secs=None):
        if secs is None:
            e, t = elapsed(), state["base"]
            secs = V.now_seconds(e, t) if _tracing() else (t + e) / US
        return V.lift(real, (secs,), label=name) if V.tainted(secs) else real(secs)
    fn.__name__ = name
    return fn


gmtime, localtime = _struct("gmtime"), _struct("localtime")


def _now_struct():
    e, t = elapsed(), state["base"]
    if _tracing(3):
        return V.lift(_real["localtime"], (V.now_seconds(e, t),), label="localtime")
    return _real["localtime"]((t + e) / US)


def strftime(fmt, t=None):
    t = _now_struct() if t is None else t
    if V.tainted(t):
        return V.lift(lambda x: _real["strftime"](fmt, x), (t,), grain=V.format_grain(fmt), label="strftime:" + fmt)
    return _real["strftime"](V.plain(fmt), t)


def asctime(t=None):
    t = _now_struct() if t is None else t
    return V.lift(_real["asctime"], (t,), grain=OPAQUE) if V.tainted(t) else _real["asctime"](t)


def ctime(secs=None):
    return asctime(localtime(secs))


def mktime(t):
    return V.lift(_real["mktime"], (t,), grain=0) if V.tainted(t) else _real["mktime"](t)


# -------------------------------------------------- file timestamps

_os_stat, _os_lstat = os.stat, os.lstat


def _shift_stat(r):
    """Files written during this run must look as old as the moved clock says."""
    offset = state["base"] - state["real_base"]
    if not offset:
        return r
    lo = state["real_base"] / US - 0.05
    hi = _real["time"]() + 0.05
    if not any(lo <= x <= hi for x in (r.st_mtime, r.st_ctime, r.st_atime)):
        return r
    seq, named = list(r), {}
    for i, n in ((7, "st_atime"), (8, "st_mtime"), (9, "st_ctime")):
        v = getattr(r, n)
        if lo <= v <= hi:
            ns = getattr(r, n + "_ns") + offset * 1000
            named[n], named[n + "_ns"], seq[i] = ns / 1e9, ns, ns // 10**9
        else:
            named[n], named[n + "_ns"] = v, getattr(r, n + "_ns")
    for n in ("st_blksize", "st_blocks", "st_rdev", "st_flags"):
        if hasattr(r, n):
            named[n] = getattr(r, n)
    return os.stat_result(seq[:10], named)


def stat(path, *a, **k):
    return _shift_stat(_os_stat(path, *a, **k))


def lstat(path, *a, **k):
    return _shift_stat(_os_lstat(path, *a, **k))


# ------------------------------------------------------------- installing

def _table(cls):
    return gc.get_referents(cls.__dict__)[0]


_saved = {}
_public = {}


def _patch(cls, name, value):
    table = _table(cls)
    _saved.setdefault((cls, name), table[name] if name in table else None)
    table[name] = value
    ctypes.pythonapi.PyType_Modified(ctypes.py_object(cls))


def _lifted_classmethod(cls, name, grain=0):
    real = cls.__dict__[name].__get__(None, cls)

    def method(klass, stamp, *a):
        if type(stamp) in V.SYMBOLIC:
            if klass is not cls and klass not in V.SYMBOLIC:
                recorder.leak("datetime subclass %s" % klass.__name__)
                return klass.__dict__.get(name, real)(V.plain(stamp), *a) if name in klass.__dict__ else _rebuild(klass, real(V.plain(stamp), *a))
            e = stamp._wb.affine
            tz = a[0] if a else None
            affine = None
            if cls is _datetime and e and e[0] == "s":
                if name == "utcfromtimestamp" or tz is not None and V.fixed_offset(tz) is not None:
                    affine = ("us",) + e[1:]
                elif tz is None and V.fixed_offset(None) is not None:
                    affine = ("us", e[1], e[2] + V.fixed_offset(None), e[3])
            g = 0 if affine or cls is _date else 1
            return V.lift(real, (stamp,) + a, grain=max(stamp._wb.grain, g), affine=affine, label=name)
        if klass is cls or klass in V.SYMBOLIC:
            return real(stamp, *a)
        return _rebuild(klass, real(stamp, *a))
    if name == "fromtimestamp" and cls is _datetime:
        def fromtimestamp(klass, timestamp, tz=None):
            return method(klass, timestamp, tz) if tz is not None else method(klass, timestamp)
        return classmethod(fromtimestamp)
    return classmethod(method)


def _rebuild(klass, v):
    if isinstance(v, _datetime):
        return klass(v.year, v.month, v.day, v.hour, v.minute, v.second, v.microsecond, v.tzinfo, fold=v.fold)
    return klass(v.year, v.month, v.day)


def _apply():
    _patch(_datetime, "now", classmethod(now))
    _patch(_datetime, "utcnow", classmethod(utcnow))
    _patch(_datetime, "today", classmethod(dt_today))
    _patch(_date, "today", classmethod(date_today))
    if state["mode"] == "trace":
        _patch(_datetime, "fromtimestamp", _from["dt"])
        _patch(_datetime, "utcfromtimestamp", _from["utc"])
        _patch(_date, "fromtimestamp", _from["d"])
    if not _public:
        for n, real in _real.items():
            if real is not None:
                _public[n] = Builtin(globals()[n], real)
        _public["stat"], _public["lstat"] = Builtin(stat, _os_stat), Builtin(lstat, _os_lstat)
    for n in _real:
        if n in _public:
            setattr(_time, n, _public[n])
    os.stat, os.lstat = _public["stat"], _public["lstat"]
    state["installed"] = True


def suspend():
    """Put the real clock back (used while another tool freezes time)."""
    for (cls, name), old in _saved.items():
        table = _table(cls)
        if old is None:
            table.pop(name, None)
        else:
            table[name] = old
        ctypes.pythonapi.PyType_Modified(ctypes.py_object(cls))
    for n, fn in _real.items():
        if fn is not None:
            setattr(_time, n, fn)
    os.stat, os.lstat = _os_stat, _os_lstat
    state["installed"] = False


def resume():
    if state["mode"]:
        _apply()


_from = {}


def install(mode, at, horizon):
    """Start the clock at ``at`` (microseconds, UTC). ``horizon`` is (lo, hi)."""
    state.update(mode=mode, base=at, started=_monotonic_ns(), real_base=int(_real["time"]() * US))
    recorder.t0 = at
    V._horizon[:] = [min(horizon[0], at) - DAY, horizon[1] + DAY]
    if not _from:
        _from.update(dt=_lifted_classmethod(_datetime, "fromtimestamp"), utc=_lifted_classmethod(_datetime, "utcfromtimestamp"),
                     d=_lifted_classmethod(_date, "fromtimestamp"))
    _apply()
    import sqlite3
    for sym, conv in V.SYMBOLIC.items():
        sqlite3.register_adapter(sym, lambda v, c=conv: _sqlite(c(v)))


def _sqlite(v):
    recorder.leak("stored in SQLite")
    if isinstance(v, _datetime):
        return v.isoformat(" ")
    return v.isoformat() if isinstance(v, (_date, _dt.time)) else v
