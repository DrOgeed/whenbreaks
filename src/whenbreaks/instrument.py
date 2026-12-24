"""Import hook that keeps clock values symbolic through built-in calls.

``int(time.time())`` or ``datetime(now.year + 1, 1, 1)`` go through C code that
would silently drop the expression. In the source files worth watching, the
callee ``f`` of every call is rewritten to ``__wb_f__(f)``. For all but a few
built-ins that returns ``f`` itself, so no extra stack frame appears and
warnings, ``super()`` and ``inspect`` behave as before.
"""
from __future__ import annotations

import ast
import builtins
import calendar
import datetime as _dt
import importlib.machinery as machinery
import math
import operator
import os
import re
import sys
import time as _time

from . import clock
from . import values as V

WORTH_IT = re.compile(rb"datetime|\btime\b|\bdate\b|timestamp|calendar")
STDLIB_OK = {"calendar", "email.utils", "http.cookiejar", "http.cookies", "_strptime"}
SKIP = {"numpy", "pandas", "scipy", "matplotlib", "pytest", "_pytest", "pluggy", "hypothesis", "coverage", "whenbreaks", "pip",
        "setuptools", "pkg_resources", "freezegun", "time_machine", "pygments", "packaging", "iniconfig", "attr", "attrs", "typing_extensions",
        "sympy", "mypy", "cffi", "Cython", "execnet", "xdist", "coverage_enable_subprocess", "tomllib", "colorama", "exceptiongroup"}
LEAVE_ALONE = {"super", "locals", "globals", "vars", "dir", "eval", "exec", "__import__", "isinstance", "len", "range", "print", "type",
               "getattr", "setattr", "hasattr", "issubclass", "property", "staticmethod", "classmethod", "open", "id", "iter", "next",
               "zip", "enumerate", "callable", "dict", "set", "frozenset", "bytes", "bytearray", "object", "reveal_type"}

_T = V.tainted


def _lifted(fn, grain=0, raises=False, label=None):
    label = label or fn.__name__

    def call(*a, **k):
        if any(map(_T, a)) or k and any(map(_T, k.values())):
            return V.lift(fn, a, k, grain=max([V.as_arg(x).grain for x in list(a) + list(k.values()) if _T(x)] + [grain]), raises=raises, label=label)
        return fn(*a, **k)
    call.__name__ = getattr(fn, "__name__", "call")
    return call


def _ordered(fn):
    """For functions that turn a full timestamp into another ordered one."""
    def call(x):
        return V.lift(fn, (x,), grain=0) if _T(x) else fn(x)
    call.__name__ = fn.__name__
    return call


def _int(*a, **k):
    if len(a) == 1 and not k and type(a[0]) in V.SYMBOLIC:
        v = a[0]
        if type(v) is V.SymInt:
            return v
        aff = v._wb.affine if type(v) is V.SymFloat else None
        aff = (aff[0], aff[1], aff[2], aff[3] + V.US) if aff else None
        return V.lift(int, a, affine=aff, raises=type(v) is V.SymStr, label="int")
    return int(*a, **k)


def _float(*a):
    if len(a) == 1 and type(a[0]) in V.SYMBOLIC:
        return a[0] if type(a[0]) is V.SymFloat else V.lift(float, a, affine=getattr(a[0]._wb, "affine", None), raises=type(a[0]) is V.SymStr)
    return float(*a)


def _round(v, n=None):
    if type(v) in V.SYMBOLIC:
        aff = v._wb.affine if type(v) is V.SymFloat else None
        aff = (aff[0], aff[1], aff[2], aff[3] + V.US) if aff else None
        return V.lift(round, (v,) if n is None else (v, n), affine=aff)
    return round(v) if n is None else round(v, n)


def _str(*a, **k):
    if len(a) == 1 and not k and type(a[0]) in V.SYMBOLIC:
        return a[0] if type(a[0]) is V.SymStr else V.lift(str, a, label="str")
    return str(*a, **k)


def _ctor(cls, names):
    build = _lifted(cls, raises=cls in (_dt.datetime, _dt.date), label=cls.__name__)

    def make(*a, **k):
        if not (any(map(_T, a)) or k and any(map(_T, k.values()))):
            return cls(*a, **k)
        given = dict(zip(names, a), **k)
        if cls is _dt.datetime:
            same = V.rebuild(given)
            if same is not None:
                return same
        order = [n for n in names if n not in ("tzinfo", "fold")]
        # datetime(now.year, now.month, now.day) is a floor of "now": ordered.
        varying = [n for n in order if n in given and _T(given[n])]
        lead = varying == order[: len(varying)] and len({V.as_arg(given[n]).args[0].key() for n in varying
                                                         if V.as_arg(given[n]).label == n and V.as_arg(given[n]).args
                                                         and isinstance(V.as_arg(given[n]).args[0], V.Expr)}) == 1 \
            and all(V.as_arg(given[n]).label == n for n in varying)
        if lead or varying == ["year"]:
            return V.lift(cls, a, k, grain=0, raises=not lead, label=cls.__name__)
        return build(*a, **k)
    make.__name__ = cls.__name__
    return make


def _delta(*a, **k):
    if not (any(map(_T, a)) or k and any(map(_T, k.values()))):
        return _dt.timedelta(*a, **k)
    return V.lift(_dt.timedelta, a, k, label="timedelta")


def _join(*parts):
    """An f-string, piece by piece."""
    if any(type(p) in V.SYMBOLIC for p in parts):
        fine = max([V.OPAQUE if V._has_time_of_day(p._wb) else V.DAILY for p in parts if type(p) in V.SYMBOLIC])
        if len(parts) == 1:
            fine = 0
        return V.lift(lambda *a: "".join(a), parts, grain=fine, label="fstring")
    return "".join(parts)


def _fmt(v, conv, spec):
    if type(v) in V.SYMBOLIC:
        spec = V.plain(spec)
        if conv == 114:
            return V.lift(repr, (v,), label="repr")
        if isinstance(v, (_dt.date, _dt.time)) and spec and conv == -1:
            return v.strftime(spec)
        if not spec:
            return _str(v)
        return V.lift(lambda x: format(x, spec), (v,), grain=v._wb.grain, label="format:" + spec)
    if conv == 114:
        v = repr(v)
    elif conv == 115:
        v = str(v)
    elif conv == 97:
        v = ascii(v)
    return format(v, spec)


def _text_mod(a, b):
    if type(a) is str and _T(b):
        return V.lift(operator.mod, (a, b), grain=_text_grain(b))
    return a % b


def _text_grain(*args):
    es = [V.as_arg(a) for a in args if _T(a)]
    return max(V.OPAQUE if V._has_time_of_day(e) else V.DAILY for e in es)


SWAP = {
    int: _int, float: _float, str: _str, round: _round, repr: _lifted(repr), sum: sum, divmod: divmod,
    math.floor: _lifted(math.floor), math.ceil: _lifted(math.ceil), math.trunc: _lifted(math.trunc),
    _dt.datetime: _ctor(_dt.datetime, ("year", "month", "day", "hour", "minute", "second", "microsecond", "tzinfo", "fold")),
    _dt.date: _ctor(_dt.date, ("year", "month", "day")),
    _dt.timedelta: _delta,
    _dt.time: _lifted(_dt.time, V.HOURLY),
    calendar.timegm: _ordered(calendar.timegm),
    calendar.monthrange: _lifted(calendar.monthrange, V.DAILY),
    calendar.isleap: _lifted(calendar.isleap, V.DAILY),
    calendar.weekday: _lifted(calendar.weekday, V.DAILY),
}
_BUILTIN = type(len)
_CARRY = {"replace", "join", "format", "startswith", "endswith", "strip", "combine", "fromisoformat", "strptime", "fromordinal", "fromisocalendar", "fromutc",
          "count", "find", "index", "split"}
_SKIP_SELF = (list, tuple, dict, set)


def swap(f):
    """Called with every callee in instrumented code."""
    if type(f) is _BUILTIN:
        name = f.__name__
        if name in _CARRY and not isinstance(f.__self__, _SKIP_SELF):
            return _bound(f, name)
    try:
        return SWAP.get(f, f)
    except TypeError:
        return f


def _bound(f, name):
    def call(*a, **k):
        if not (any(map(_T, a)) or k and any(map(_T, k.values()))):
            return f(*a, **k)
        texty = isinstance(f.__self__, str)
        grain = _text_grain(*a, *k.values()) if texty else 0
        if name == "combine":
            # date.combine(today, fixed time): ordered whenever the date is
            grain = 0
        return V.lift(f, a, k, grain=max(grain, V._grain([V.as_arg(x) for x in list(a) + list(k.values())])),
                      raises=name in ("strptime", "fromisoformat", "replace") and not texty, label="call:%s:%r" % (name, f.__self__ if texty else ""))
    return call


# --------------------------------------------------------------- rewriting

class Rewrite(ast.NodeTransformer):
    def _name(self, name, node):
        return ast.copy_location(ast.Name(name, ast.Load()), node)

    def visit_Call(self, node):
        self.generic_visit(node)
        f = node.func
        if isinstance(f, ast.Name) and (f.id in LEAVE_ALONE or f.id.startswith("__wb_")):
            return node
        if not isinstance(f, (ast.Name, ast.Attribute)):
            return node
        node.func = ast.copy_location(ast.Call(self._name("__wb_f__", f), [f], []), f)
        return node

    def visit_JoinedStr(self, node):
        parts = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                value = self.visit(v.value)
                spec = self.visit(v.format_spec) if v.format_spec is not None else ast.copy_location(ast.Constant(""), v)
                parts.append(ast.copy_location(ast.Call(self._name("__wb_fmt__", v), [value, ast.copy_location(ast.Constant(v.conversion), v), spec], []), v))
            else:
                parts.append(v)
        return ast.copy_location(ast.Call(self._name("__wb_join__", node), parts, []), node)

    def visit_BinOp(self, node):
        self.generic_visit(node)
        if isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            return ast.copy_location(ast.Call(self._name("__wb_mod__", node), [node.left, node.right], []), node)
        return node

    # Annotations and match patterns must stay exactly as written.
    def visit_AnnAssign(self, node):
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def visit_arg(self, node):
        return node

    def visit_MatchClass(self, node):
        return node

    def visit_MatchValue(self, node):
        return node


def rewrite(tree):
    tree = Rewrite().visit(tree)
    ast.fix_missing_locations(tree)
    return tree


class Policy:
    def __init__(self, root):
        self.root = os.path.abspath(root) + os.sep
        self.cache = {}

    def wants(self, path, name=None):
        if path in self.cache:
            return self.cache[path]
        ok = self._wants(path, name if name not in (None, "__main__") else _module_name(path))
        self.cache[path] = ok
        if ok:
            clock.INSTRUMENTED.add(path)
        return ok

    def _wants(self, path, name):
        if not path.endswith(".py") or path.startswith(clock.HERE):
            return False
        packaged = "site-packages" in path or "dist-packages" in path
        if clock._is_stdlib(path):
            return name in STDLIB_OK
        if packaged:
            if (name or "").partition(".")[0] in SKIP or (name or "").startswith("pytest_"):
                return False
            try:
                with open(path, "rb") as fh:
                    return bool(WORTH_IT.search(fh.read()))
            except OSError:
                return False
        return True


def install(root):
    policy = Policy(root)
    builtins.__wb_f__ = swap
    builtins.__wb_fmt__ = _fmt
    builtins.__wb_join__ = _join
    builtins.__wb_mod__ = _text_mod
    Loader = machinery.SourceFileLoader
    original = Loader.get_code

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        if not policy.wants(path, fullname):
            return original(self, fullname)
        try:
            tree = ast.parse(self.get_data(path), path)
            return compile(rewrite(tree), path, "exec", dont_inherit=True)
        except (SyntaxError, RecursionError, ValueError):
            clock.INSTRUMENTED.discard(path)
            policy.cache[path] = False
            return original(self, fullname)
    Loader.get_code = get_code
    for name in STDLIB_OK - {"calendar", "_strptime"}:
        sys.modules.pop(name, None)

    from _pytest.assertion import rewrite as pr
    asserts = pr.rewrite_asserts

    def rewrite_asserts(mod, source, module_path=None, config=None):
        if module_path and policy.wants(os.path.abspath(module_path)):
            rewrite(mod)
        return asserts(mod, source, module_path, config)
    pr.rewrite_asserts = rewrite_asserts
    pr._read_pyc = lambda *a, **k: None
    sys.dont_write_bytecode = True


def watch(root):
    """Plain mode: note which files would be traced, change nothing."""
    policy = Policy(root)

    class Watched(set):
        def __contains__(self, path):
            return policy.wants(path, _module_name(path))
    clock.INSTRUMENTED = Watched()


def _module_name(path):
    for name in STDLIB_OK:
        if path.endswith(os.sep + name.replace(".", os.sep) + ".py"):
            return name
    parts = re.split(r"(?:site|dist)-packages" + re.escape(os.sep), path)
    return parts[-1][:-3].replace(os.sep, ".") if len(parts) > 1 else None
