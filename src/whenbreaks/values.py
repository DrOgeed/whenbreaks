"""Clock-derived values.

Subclasses of the ordinary built-in types that behave exactly like them and
also carry an ``Expr``. Each comparison made with one is reported to the
recorder: those comparisons are the only places where time can change what a
program does.
"""
from __future__ import annotations

import collections
import datetime as _dt
import decimal
import fractions
import math
import operator
import re
import time as _time

from .expr import DAILY, DAY, HOURLY, MONOTONE, OPAQUE, US, Clock, Expr, Raised, from_us

datetime, date, timedelta, dtime = _dt.datetime, _dt.date, _dt.timedelta, _dt.time
struct_time = _time.struct_time

recorder = None  # set by clock.install()

_fromtimestamp = datetime.fromtimestamp
_strftime = _time.strftime


# ---------------------------------------------------------------- plumbing

def expr_of(v):
    return getattr(v, "_wb", None) if type(v) in SYMBOLIC else None


def plain(v):
    """The ordinary built-in value, with no expression attached."""
    t = type(v)
    if t in SYMBOLIC:
        return SYMBOLIC[t](v)
    if t is tuple:
        return tuple(plain(x) for x in v)
    if t is list:
        return [plain(x) for x in v]
    if t is struct_time:
        return struct_time([plain(x) for x in v])
    if t is dict:
        return {k: plain(x) for k, x in v.items()}
    return v


def tainted(v):
    t = type(v)
    if t in SYMBOLIC:
        return True
    if t in (tuple, list, struct_time):
        return any(tainted(x) for x in v)
    if t is dict:
        return any(tainted(x) for x in v.values())
    return False


def as_arg(v):
    """Expression node for an argument, looking inside containers."""
    e = expr_of(v)
    if e is not None:
        return e
    t = type(v)
    if t in (tuple, list, struct_time) and tainted(v):
        build = {tuple: lambda *a: tuple(a), list: lambda *a: list(a), struct_time: lambda *a: struct_time(a)}[t]
        parts = [as_arg(x) for x in v]
        return Expr(build, parts, None, _grain(parts), label="seq")
    if t is dict and tainted(v):
        keys = list(v)
        parts = [as_arg(x) for x in v.values()]
        return Expr(lambda *a: dict(zip(keys, a)), parts, None, _grain(parts), label="dict" + repr(keys))
    return v


def _grain(args):
    return max([a.grain for a in args if isinstance(a, Expr)], default=MONOTONE)


def _plain_datetime(v):
    return datetime.__new__(datetime, *_DT_FIELDS(v), tzinfo=_TZ(v), fold=_FOLD(v))


def _slot(cls, name):
    return cls.__dict__[name].__get__


_dt_get = [_slot(date, "year"), _slot(date, "month"), _slot(date, "day")] + [
    _slot(datetime, n) for n in ("hour", "minute", "second", "microsecond")]


def _DT_FIELDS(v):
    return tuple(g(v) for g in _dt_get)


def _TZ(v):
    return _slot(datetime, "tzinfo")(v)


def _FOLD(v):
    return _slot(datetime, "fold")(v)


def _plain_date(v):
    return date.__new__(date, *(g(v) for g in _dt_get[:3]))


_delta_get = [_slot(timedelta, n) for n in ("days", "seconds", "microseconds")]


def _plain_delta(v):
    return timedelta.__new__(timedelta, *(g(v) for g in _delta_get))


def _plain_time(v):
    g = [_slot(dtime, n)(v) for n in ("hour", "minute", "second", "microsecond", "tzinfo")]
    return dtime.__new__(dtime, *g, fold=_slot(dtime, "fold")(v))


def wrap(value, expr):
    """Attach an expression to a concrete result."""
    t = type(value)
    if t is datetime:
        s = datetime.__new__(SymDatetime, *_DT_FIELDS(value), tzinfo=value.tzinfo, fold=value.fold)
    elif t is date:
        s = date.__new__(SymDate, value.year, value.month, value.day)
    elif t is timedelta:
        s = timedelta.__new__(SymDelta, value.days, value.seconds, value.microseconds)
    elif t is dtime:
        s = dtime.__new__(SymTime, value.hour, value.minute, value.second, value.microsecond, value.tzinfo, fold=value.fold)
    elif t is bool:
        recorder.truth(expr, value)
        return value
    elif t is int:
        s = int.__new__(SymInt, value)
    elif t is float:
        s = float.__new__(SymFloat, value)
    elif t is str:
        s = str.__new__(SymStr, value)
    elif t is struct_time:
        return struct_time([wrap(x, Expr(operator.itemgetter(i), (expr,), None, max(expr.grain, _TM_GRAIN[i]), label="tm%d" % i))
                            for i, x in enumerate(value)])
    elif t in (tuple, list):
        g = max(expr.grain, DAILY)
        return t(wrap(x, Expr(operator.itemgetter(i), (expr,), None, g, label="item%d" % i)) for i, x in enumerate(value))
    elif value is None or value is NotImplemented:
        return value
    else:
        recorder.leak("value of type %s" % t.__name__)
        return value
    s._wb = expr
    return s


_TM_GRAIN = [MONOTONE, DAILY, DAILY, HOURLY, OPAQUE, OPAQUE, DAILY, DAILY, DAILY]


def lift(fn, args, kwargs=None, grain=None, affine=None, raises=False, label=None):
    """Run ``fn`` on ordinary values and attach the matching expression."""
    kwargs = kwargs or {}
    eargs = [as_arg(a) for a in args]
    ekw = {k: as_arg(v) for k, v in kwargs.items()}
    if affine is not None and affine[1] == 0:
        return fn(*map(plain, args), **{k: plain(v) for k, v in kwargs.items()})
    if grain is None:
        grain = _grain(eargs + list(ekw.values()))
    expr = Expr(fn, eargs, ekw, grain, affine, label)
    try:
        value = fn(*map(plain, args), **{k: plain(v) for k, v in kwargs.items()})
    except (ValueError, OverflowError) as exc:
        if raises:
            recorder.raised(expr, type(exc))
        raise
    if value is NotImplemented:
        return value
    if raises:
        recorder.raised(expr, None)
    return wrap(value, expr)


def _both_symbolic_grain(a, b, ea, eb):
    """Two clock-derived operands that do not cancel out."""
    subday = any(type(v) in (SymDatetime, SymDelta, SymFloat, SymTime) for v in (a, b))
    return max(ea.grain, eb.grain, HOURLY if subday else DAILY)


# affine = (domain, coefficient, constant, slack)
def _same_domain(a, b):
    if a == b:
        return True
    return isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] and abs(a[1] - b[1]) < 60 * US


def _const_affine(v, domain):
    """A constant expressed in the units of ``domain``."""
    if isinstance(v, timedelta):
        us = (v.days * 86_400 + v.seconds) * US + v.microseconds
        if domain == "us":
            return us
        return v.days if isinstance(domain, tuple) and domain[0] == "day" else None
    if isinstance(v, datetime):
        if domain != "us":
            return None
        base = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc if v.tzinfo is not None else None)
        return _const_affine(v - base, "us")
    if isinstance(v, date):
        return v.toordinal() if isinstance(domain, tuple) and domain[0] == "day" else None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if domain == "s":
            return v * US
        if domain == "ns":
            return v / 1000
    return None


def _affine_sum(a, b, sign):
    ea, eb = expr_of(a), expr_of(b)
    fa = ea.affine if ea is not None else None
    fb = eb.affine if eb is not None else None
    if ea is not None and fa is None or eb is not None and fb is None:
        return None
    if fa and fb:
        if not _same_domain(fa[0], fb[0]):
            return None
        return (fa[0], fa[1] + sign * fb[1], fa[2] + sign * fb[2], fa[3] + fb[3])
    if fa:
        c = _const_affine(b, fa[0])
        return None if c is None else (fa[0], fa[1], fa[2] + sign * c, fa[3])
    c = _const_affine(a, fb[0])
    return None if c is None else (fb[0], sign * fb[1], c + sign * fb[2], fb[3])


KNOWN = {int, float, bool, str, datetime, date, timedelta, dtime, decimal.Decimal, fractions.Fraction}


def _arith(op, a, b, sign=None, raises=False):
    """a <op> b where at least one side is symbolic."""
    pa, pb = plain(a), plain(b)
    if type(pa) not in KNOWN or type(pb) not in KNOWN:
        return NotImplemented  # let relativedelta and friends do it their way
    try:
        value = op(pa, pb)
    except TypeError:
        return NotImplemented
    ea, eb = expr_of(a), expr_of(b)
    # x + 0 and x * 1 are x: libraries like dateutil do this all the time.
    if ea is not None and eb is None and type(value) is type(pa) and type(pb) in (int, float, timedelta):
        if sign and not pb or op is operator.mul and pb == 1:
            return a
    if eb is not None and ea is None and type(value) is type(pb) and type(pa) in (int, float, timedelta):
        if sign == 1 and not pa or op is operator.mul and pa == 1:
            return b
    affine = _affine_sum(a, b, sign) if sign else None
    if affine is not None and affine[1] == 0:
        return value
    if ea is not None and eb is not None:
        grain = MONOTONE if affine else _both_symbolic_grain(a, b, ea, eb)
    else:
        grain = (ea if ea is not None else eb).grain
        if op is operator.mod:
            daily = isinstance(value, int) and grain == DAILY or _day_valued(ea if ea is not None else eb)
            grain = DAILY if daily else OPAQUE
        elif op is operator.pow or (ea is None and op in (operator.truediv, operator.floordiv)):
            grain = max(grain, DAILY)
    expr = Expr(op, (ea if ea is not None else pa, eb if eb is not None else pb), None, grain, affine, op.__name__)
    return wrap(value, expr)


def _day_valued(e):
    """True when the value can only change at midnight."""
    if e.affine and isinstance(e.affine[0], tuple):
        return True
    if e.label in ("year", "month", "day", "weekday", "isoweekday", "toordinal", "date", "tm0", "tm1", "tm2", "tm6", "tm7"):
        return True
    kids = [a for a in e.args if isinstance(a, Expr)]
    return bool(kids) and e.label in ("add", "sub", "mul", "mod", "floordiv", "days", "int") and all(_day_valued(k) for k in kids)


def _compare(op, a, b):
    pa, pb = plain(a), plain(b)
    if type(pa) not in KNOWN or type(pb) not in KNOWN:
        return NotImplemented
    try:
        value = op(pa, pb)
    except TypeError:
        return NotImplemented
    if type(value) is not bool:
        return value
    if type(pa) is not type(pb) and not (isinstance(pa, (int, float)) and isinstance(pb, (int, float))):
        return NotImplemented if op not in (operator.eq, operator.ne) else value
    affine = _affine_sum(a, b, -1)
    ea, eb = expr_of(a), expr_of(b)
    if affine is not None and affine[1] == 0:
        # Both sides move together, so the date cannot change the answer. (Two
        # rounded reads can still race within one second, on any date.)
        return value
    if ea is not None and eb is not None and ea.key() == eb.key():
        return value
    recorder.compare(op, ea if ea is not None else pa, eb if eb is not None else pb, value,
                     _both_symbolic_grain(a, b, ea, eb) if ea is not None and eb is not None else None)
    return value


_LEAKS = {}


def _leak(kind):
    recorder.leak(kind)


class _Sym:
    """Behaviour shared by all symbolic values."""

    __slots__ = ()

    def __lt__(self, o): return _compare(operator.lt, self, o)
    def __le__(self, o): return _compare(operator.le, self, o)
    def __gt__(self, o): return _compare(operator.gt, self, o)
    def __ge__(self, o): return _compare(operator.ge, self, o)
    def __eq__(self, o): return _compare(operator.eq, self, o)
    def __ne__(self, o): return _compare(operator.ne, self, o)

    def __hash__(self):
        _leak("used as a dictionary key or set member")
        return hash(plain(self))

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce_ex__(self, protocol):
        _leak("pickled")
        return plain(self).__reduce_ex__(protocol)

    def __str__(self):
        _leak("turned into text")
        return str(plain(self))

    def __repr__(self):
        _leak("turned into text")
        return repr(plain(self))

    def __format__(self, spec):
        _leak("turned into text")
        return format(plain(self), spec)


class _Num(_Sym):
    __slots__ = ()

    def __add__(self, o): return _arith(operator.add, self, o, 1)
    def __radd__(self, o): return _arith(operator.add, o, self, 1)
    def __sub__(self, o): return _arith(operator.sub, self, o, -1)
    def __rsub__(self, o): return _arith(operator.sub, o, self, -1)
    def __mul__(self, o): return _arith(operator.mul, self, o)
    def __rmul__(self, o): return _arith(operator.mul, o, self)
    def __truediv__(self, o): return _arith(operator.truediv, self, o)
    def __rtruediv__(self, o): return _arith(operator.truediv, o, self)
    def __floordiv__(self, o): return _arith(operator.floordiv, self, o)
    def __rfloordiv__(self, o): return _arith(operator.floordiv, o, self)
    def __mod__(self, o): return _arith(operator.mod, self, o)
    def __rmod__(self, o): return _arith(operator.mod, o, self)
    def __pow__(self, o, m=None): return _arith(operator.pow, self, o)
    def __rpow__(self, o, m=None): return _arith(operator.pow, o, self)

    def __divmod__(self, o): return (self // o, self % o)
    def __rdivmod__(self, o): return (o // self, o % self)

    def __neg__(self):
        a = self._wb.affine
        return lift(operator.neg, (self,), affine=a and (a[0], -a[1], -a[2], a[3]))

    def __pos__(self): return self

    def __abs__(self):
        # Splitting on the sign keeps both halves monotone, so |now - x| < d
        # is solved exactly even when d is a few seconds.
        zero = timedelta(0) if isinstance(self, timedelta) else 0
        return self if self >= zero else -self

    def __bool__(self):
        zero = timedelta(0) if isinstance(self, timedelta) else 0
        return self != zero

    def __round__(self, n=None): return lift(round, (self,) if n is None else (self, n))
    def __floor__(self): return lift(math.floor, (self,))
    def __ceil__(self): return lift(math.ceil, (self,))
    def __trunc__(self): return lift(math.trunc, (self,))


class SymInt(_Num, int):
    __hash__ = _Sym.__hash__

    def __int__(self):
        _leak("converted by int()")
        return int(plain(self))

    def __float__(self):
        _leak("converted by float()")
        return float(plain(self))

    def __index__(self):
        _leak("used as an index")
        return plain(self)


class SymFloat(_Num, float):
    __hash__ = _Sym.__hash__

    def __int__(self):
        _leak("converted by int()")
        return int(plain(self))

    def __float__(self):
        _leak("converted by float()")
        return plain(self)

    def is_integer(self): return lift(float.is_integer, (self,), grain=OPAQUE)


def _field(name, base, grain):
    get = operator.attrgetter(name)
    return property(lambda self: lift(get, (self,), grain=max(self._wb.grain, grain), label=name))


def _method(name, grain, raises=False):
    def call(self, *a, **k):
        fn = operator.methodcaller(name, *a, **k)
        return lift(fn, (self,), grain=max(self._wb.grain, grain), raises=raises,
                    label="%s%r%r" % (name, a, k) if a or k else name)
    call.__name__ = name
    return call


IsoCalendar = collections.namedtuple("IsoCalendarDate", "year week weekday")


class SymDelta(_Num, timedelta):
    __hash__ = _Sym.__hash__
    days = _field("days", timedelta, MONOTONE)
    seconds = _field("seconds", timedelta, OPAQUE)
    microseconds = _field("microseconds", timedelta, OPAQUE)

    def total_seconds(self):
        a = self._wb.affine
        if a and a[0] == "us":
            a = ("s",) + a[1:]
        else:
            a = None
        return lift(timedelta.total_seconds, (self,), affine=a)


_FMT = re.compile(r"%[-_^#0]?([a-zA-Z%])")
_FMT_GRAIN = {**dict.fromkeys("YmdFGC%", MONOTONE), **dict.fromkeys("yaAbBdjuUVwWxDeh", DAILY), **dict.fromkeys("HIpk", HOURLY),
              **dict.fromkeys("zZ", DAILY)}


def format_grain(fmt):
    """How finely a strftime format has to be sampled."""
    codes = _FMT.findall(fmt)
    order = "GCYFmdHMSf"
    ranks = [order.index(c) for c in codes if c in order]
    fixed = all(c in order for c in codes) and ranks == sorted(ranks)
    if fixed and codes and codes[0] in "YF":
        gap_free = [c for c in "YmdHMSf" if c in codes] == list("YmdHMSf")[: len(codes)] or codes[0] == "F"
        if gap_free:
            return MONOTONE  # 2026-12-24T07:47 style text sorts like time does
    return max([_FMT_GRAIN.get(c, OPAQUE) if c not in "md" else DAILY for c in codes], default=MONOTONE)


class _DateLike(_Sym):
    __slots__ = ()
    year = _field("year", date, MONOTONE)
    month = _field("month", date, DAILY)
    day = _field("day", date, DAILY)
    weekday = _method("weekday", DAILY)
    isoweekday = _method("isoweekday", DAILY)
    toordinal = _method("toordinal", MONOTONE)
    ctime = _method("ctime", OPAQUE)

    def isocalendar(self):
        base = lift(lambda v: tuple(v.isocalendar()), (self,), grain=max(self._wb.grain, DAILY), label="isocalendar")
        return IsoCalendar(*base)

    def strftime(self, fmt):
        return lift(operator.methodcaller("strftime", plain(fmt)), (self,), grain=max(self._wb.grain, format_grain(fmt)),
                    label="strftime:" + fmt)

    def timetuple(self):
        return lift(operator.methodcaller("timetuple"), (self,), label="timetuple")

    def __format__(self, spec):
        if spec:
            return self.strftime(spec)
        return _Sym.__format__(self, spec)

    def __add__(self, o): return _arith(operator.add, self, o, 1)
    def __radd__(self, o): return _arith(operator.add, o, self, 1)
    def __sub__(self, o): return _arith(operator.sub, self, o, -1)
    def __rsub__(self, o): return _arith(operator.sub, o, self, -1)

    def _replace(self, args, kw, names):
        given = dict(zip(names, args), **kw)
        me = self._wb.key()
        given = {k: v for k, v in given.items() if not is_field(v, k, me)}
        if not given:
            return self
        parts = [n for n in given if n not in ("tzinfo", "fold")]
        order = [n for n in names if n not in ("tzinfo", "fold")]
        # Fixing every field below some level is a floor, which keeps order.
        suffix = parts and set(parts) == set(order[order.index(min(parts, key=order.index)):])
        const = not any(tainted(v) for v in given.values())
        affine = None
        pinned = set(parts) if const else set()
        e = self._wb
        while const and e.label == "replace" and not any(isinstance(v, Expr) for v in e.kwargs.values()):
            pinned |= set(e.kwargs)
            e = e.args[0]
        if pinned >= set(order):  # nothing of the clock is left in it
            return _do_replace(plain(self), **given)
        if not parts:
            grain = MONOTONE
            a = self._wb.affine
            before, after = (0 if z is None else fixed_offset(z) for z in (self.tzinfo, given.get("tzinfo", self.tzinfo)))
            if a and a[0] == "us" and before is not None and after is not None:
                affine = (a[0], a[1], a[2] + before - after, a[3])
        elif suffix and const:
            grain = MONOTONE
        else:
            grain = HOURLY if isinstance(self, datetime) and "hour" not in given else DAILY
        kwx = {k: as_arg(v) for k, v in given.items()}
        g = max([self._wb.grain, grain] + [e.grain for e in kwx.values() if isinstance(e, Expr)])
        return lift(_do_replace, (self,), given, grain=g, affine=affine,
                    raises=bool({"year", "month", "day"} & set(parts)) and not suffix or not const, label="replace")


def is_field(v, name, key):
    """Whether v is just attribute ``name`` of the value identified by key."""
    e = expr_of(v)
    return e is not None and e.label == name and len(e.args) == 1 and isinstance(e.args[0], Expr) and e.args[0].key() == key


def rebuild(given):
    """datetime(x.year, x.month, ..., x.microsecond, tz) is x in another zone."""
    first = expr_of(given.get("year"))
    if first is None or first.label != "year" or not isinstance(first.args[0], Expr):
        return None
    src = first.args[0]
    key = src.key()
    if not all(is_field(given.get(n), n, key) for n in ("year", "month", "day", "hour", "minute", "second", "microsecond")):
        return None
    value = src.at(recorder.t0)
    if type(value) is not datetime:
        return None
    fold = plain(given.get("fold", 0))
    out = wrap(value, src)
    if given.get("tzinfo") is not value.tzinfo:
        out = out.replace(tzinfo=given.get("tzinfo"))
    return out if fold == value.fold else out.replace(fold=fold)


def _do_replace(v, **kw):
    return v.replace(**kw)


class SymDate(_DateLike, date):
    __hash__ = _Sym.__hash__

    def __new__(cls, *a, **k):  # reached only when C code copies one of ours
        _leak("rebuilt by C code")
        return date(*a, **k)

    def isoformat(self):
        return lift(date.isoformat, (self,), label="isoformat")

    def replace(self, *args, **kw):
        return self._replace(args, kw, ("year", "month", "day"))


class SymDatetime(_DateLike, datetime):
    __hash__ = _Sym.__hash__

    def __new__(cls, *a, **k):
        _leak("rebuilt by C code")
        return datetime(*a, **k)
    hour = _field("hour", datetime, HOURLY)
    minute = _field("minute", datetime, OPAQUE)
    second = _field("second", datetime, OPAQUE)
    microsecond = _field("microsecond", datetime, OPAQUE)

    def date(self):
        a = self._wb.affine
        day = None
        if a and a[0] == "us" and a[1] == 1:
            off = fixed_offset(self.tzinfo) if self.tzinfo is not None else 0
            if off is not None:
                day = (("day", a[2] + off), 1, 0, 0)
        return lift(datetime.date, (self,), affine=day, label="date")

    def time(self): return lift(datetime.time, (self,), grain=max(self._wb.grain, HOURLY), label="time")
    def timetz(self): return lift(datetime.timetz, (self,), grain=max(self._wb.grain, HOURLY), label="timetz")

    def timestamp(self):
        a = self._wb.affine
        off = 0 if self.tzinfo is not None else fixed_offset(None)
        affine = ("s", a[1], a[2] - off, a[3]) if a and a[0] == "us" and off is not None else None
        return lift(datetime.timestamp, (self,), affine=affine)

    def isoformat(self, sep="T", timespec="auto"):
        return lift(operator.methodcaller("isoformat", sep, timespec), (self,), label="isoformat:%s:%s" % (sep, timespec))

    def utctimetuple(self): return lift(datetime.utctimetuple, (self,), label="utctimetuple")

    def astimezone(self, tz=None):
        a = self._wb.affine
        if self.tzinfo is None:
            off = fixed_offset(None)
            a = (a[0], a[1], a[2] - off, a[3]) if a and off is not None else None
        # Aware values compare by instant, so the affine form survives unless
        # the target zone changes its offset (same-zone maths is wall-clock).
        if a and fixed_offset(tz) is None:
            a = None
        grain = self._wb.grain if fixed_offset(tz) is not None else max(self._wb.grain, DAILY)
        return lift(operator.methodcaller("astimezone", tz), (self,), grain=grain, affine=a, label="astimezone:%r" % (tz,))

    def utcoffset(self): return datetime.utcoffset(plain(self))
    def dst(self): return datetime.dst(plain(self))
    def tzname(self): return datetime.tzname(plain(self))

    def replace(self, *args, **kw):
        return self._replace(args, kw, ("year", "month", "day", "hour", "minute", "second", "microsecond", "tzinfo", "fold"))


class SymTime(_Sym, dtime):
    __hash__ = _Sym.__hash__
    hour = _field("hour", dtime, HOURLY)
    minute = _field("minute", dtime, OPAQUE)
    second = _field("second", dtime, OPAQUE)
    microsecond = _field("microsecond", dtime, OPAQUE)
    isoformat = _method("isoformat", HOURLY)
    strftime = _method("strftime", HOURLY)
    replace = _method("replace", HOURLY)


def _has_time_of_day(e):
    """Whether text made from this expression can change within a day."""
    if _day_valued(e):
        return False
    if isinstance(e, Clock):
        return True
    if e.label.startswith("strftime:"):
        return bool(set(_FMT.findall(e.label)) & set("HMSfIpcXsTrRkl"))
    kids = [a for a in list(e.args) + list(e.kwargs.values()) if isinstance(a, Expr)]
    return any(_has_time_of_day(k) for k in kids)


def _str_method(name):
    real = getattr(str, name)

    def call(self, *a, **k):
        finest = max([OPAQUE if _has_time_of_day(e) else DAILY for e in map(as_arg, (self,) + a) if isinstance(e, Expr)])
        return lift(real, (self,) + a, k, grain=finest, label="str." + name)
    call.__name__ = name
    return call


class SymStr(_Sym, str):
    def __hash__(self):
        _leak("used as a dictionary key or set member")
        return str.__hash__(self)

    def __str__(self): return self
    def __repr__(self): return str.__repr__(self)
    def __format__(self, spec): return str.__format__(plain(self), spec) if spec else self

    def __getitem__(self, i):
        e = self._wb
        lead = isinstance(i, slice) and i.start in (None, 0) and i.step in (None, 1)
        sortable = e.grain == MONOTONE and lead and isinstance(i.stop, int) and 0 < i.stop
        if sortable:
            grain = MONOTONE
        elif _has_time_of_day(e):
            grain = OPAQUE
        else:
            grain = DAILY
        return lift(operator.itemgetter(i), (self,), grain=grain, label="[%r]" % (i,))

    def __contains__(self, o): return lift(operator.contains, (self, o), grain=self._txt())
    def __add__(self, o): return self._cat(self, o)
    def __radd__(self, o): return self._cat(o, self)

    def _cat(self, a, b):
        if not isinstance(a, str) or not isinstance(b, str):
            return NotImplemented
        return lift(operator.add, (a, b))

    def __mod__(self, o): return lift(operator.mod, (self, o), grain=self._txt())
    def __mul__(self, n): return lift(operator.mul, (self, n))
    __rmul__ = __mul__
    def __iter__(self): return iter([self[i] for i in range(len(self))])
    def _txt(self): return OPAQUE if _has_time_of_day(self._wb) else DAILY


for _n in dir(str):
    if not _n.startswith("_") and callable(getattr(str, _n)) and _n not in ("maketrans", "encode"):
        setattr(SymStr, _n, _str_method(_n))


def _encode(self, *a, **k):
    _leak("encoded to bytes")
    return str.encode(plain(self), *a, **k)


SymStr.encode = _encode

SYMBOLIC = {
    SymDatetime: _plain_datetime,
    SymDate: _plain_date,
    SymDelta: _plain_delta,
    SymTime: _plain_time,
    SymInt: lambda v: int.__add__(v, 0),
    SymFloat: lambda v: float.__add__(v, 0.0) if v is not None else v,
    SymStr: lambda v: str.__str__(v) if type(str.__str__(v)) is str else "".join(str.__getitem__(v, slice(None))),
}


# ------------------------------------------------------------------- zones

_zone_cache = {}
_horizon = [None, None]


def fixed_offset(tz):
    """UTC offset in microseconds if it never changes in the window, else None.

    ``None`` as a zone means the machine's local time.
    """
    key = id(tz) if tz is not None else None
    if key in _zone_cache:
        return _zone_cache[key][0]
    lo, hi = _horizon
    offsets = set()
    for i in range(80):
        moment = from_us(lo + (hi - lo) * i // 79)
        if tz is None:
            offsets.add(timedelta(seconds=_time.localtime(moment.timestamp()).tm_gmtoff))
        else:
            offsets.add(moment.astimezone(tz).utcoffset())
    off = offsets.pop() if len(offsets) == 1 else None
    if off is not None:
        off = (off.days * 86_400 + off.seconds) * US + off.microseconds
    _zone_cache[key] = (off, tz)  # keeps tz alive so the id stays valid
    return off


# ----------------------------------------------------------- clock sources

def _naive_utc(us):
    return from_us(us).replace(tzinfo=None)


def _seconds(us):
    return us / US


def _local(us):
    return _fromtimestamp(us / US)


def now_datetime(elapsed, t, tz, kind):
    clock = Clock(elapsed)
    if kind == "utcnow":
        fn, affine, grain = _naive_utc, ("us", 1, elapsed, 0), MONOTONE
    elif tz is None:
        off = fixed_offset(None)
        fn = _local
        affine = ("us", 1, elapsed + off, 0) if off is not None else None
        grain = MONOTONE if off is not None else DAILY
    else:
        off = fixed_offset(tz)

        def fn(us, tz=tz):
            return from_us(us).astimezone(tz)
        affine = ("us", 1, elapsed, 0) if off is not None else None
        grain = MONOTONE if off is not None else DAILY
    expr = Expr(fn, (clock,), None, grain, affine, "now:%s:%r" % (kind, tz))
    return wrap(fn(t + elapsed), expr)


def now_seconds(elapsed, t):
    return wrap(_seconds(t + elapsed), Expr(_seconds, (Clock(elapsed),), None, MONOTONE, ("s", 1, elapsed, 0), "seconds"))


def now_ns(elapsed, t):
    return wrap((t + elapsed) * 1000, Expr(_to_ns, (Clock(elapsed),), None, MONOTONE, ("ns", 1, elapsed, 0), "ns"))


def _to_ns(us):
    return us * 1000
