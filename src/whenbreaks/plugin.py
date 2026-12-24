"""Runs inside pytest: records what each test decided and how it ended."""
from __future__ import annotations

import datetime as _dt
import json
import linecache
import os

import pytest

from . import clock
from .expr import US, Clock, Expr, Raised, to_us
from .solve import EXACT, FLIP, SAMPLED, flips, region


class Plugin:
    def __init__(self, job):
        self.job = job
        self.wanted = set(job["tests"]) if job.get("tests") is not None else None
        self.session = clock.Bucket("session")
        self.modules, self.items, self.results = {}, {}, {}
        self.shared = {}
        self.solved, self.table = {}, []
        self.errors = []
        clock.recorder.push(self.session)

    # ------------------------------------------------------- collection
    @pytest.hookimpl(hookwrapper=True)
    def pytest_make_collect_report(self, collector):
        if not isinstance(collector, pytest.Module):
            yield
            return
        b = clock.Bucket(collector.nodeid)
        self.modules[collector.nodeid] = b
        clock.recorder.push(b)
        out = yield
        clock.recorder.pop(b)
        rep = out.get_result()
        if rep.failed:
            self.errors.append([collector.nodeid, str(rep.longrepr)[-3000:]])

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        if self.wanted is None:
            return
        keep = [i for i in items if i.nodeid in self.wanted]
        config.hook.pytest_deselected(items=[i for i in items if i.nodeid not in self.wanted])
        items[:] = keep

    # --------------------------------------------------------- running
    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        b = clock.Bucket(item.nodeid)
        self.items[item.nodeid] = b
        self.shared[item.nodeid] = []
        self.results[item.nodeid] = {"outcome": "passed", "why": "", "at": clock.state["base"] + clock.elapsed()}
        clock.recorder.push(b)
        yield
        clock.recorder.pop(b)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if fixturedef.scope == "function":
            yield
            return
        b = clock.Bucket("fixture " + fixturedef.argname)
        clock.recorder.push(b)
        yield
        clock.recorder.pop(b)
        fixturedef._wb_bucket = b

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_setup(self, item):
        yield
        request = getattr(item, "_request", None)
        for fd in list(getattr(request, "_fixture_defs", {}).values()):
            b = getattr(fd, "_wb_bucket", None)
            if b is not None:
                self.shared[item.nodeid].append(b)

    def pytest_runtest_logreport(self, report):
        r = self.results.get(report.nodeid)
        if r is None:
            return
        if report.failed:
            r["outcome"] = "failed"
            r["why"] = r["why"] or _reason(report)
        elif report.skipped and r["outcome"] == "passed":
            r["outcome"] = "xfailed" if hasattr(report, "wasxfail") else "skipped"

    # --------------------------------------------------------- results
    def pytest_sessionfinish(self, session):
        clock.recorder.buckets.clear()
        out = {"tests": {}, "table": self.table, "errors": self.errors, "at": self.job["at"],
               "real": [clock.state["real_base"], int(clock._real["time"]() * US)], "took": clock.elapsed()}
        for nodeid, r in self.results.items():
            module = nodeid.split("::")[0]
            buckets = [self.session, self.modules.get(module), *self.shared[nodeid], self.items[nodeid]]
            buckets = [b for b in buckets if b is not None]
            # Reads made while conftest files and plugins load are shared by
            # every test; they only matter to tests that use the result.
            r["ambient"] = self.session.reads
            r["reads"] = sum(b.reads for b in buckets) - self.session.reads
            r["leaks"] = {}
            for b in buckets:
                for kind, (path, line) in b.leaks.items():
                    r["leaks"].setdefault(kind, "%s:%d" % (self._rel(path), line))
            r["checks"] = [self._check(p, r) for b in buckets for p in b.preds] if self.job["mode"] == "trace" else []
            out["tests"][nodeid] = r
        with open(self.job["out"], "w") as fh:
            json.dump(out, fh)

    def _rel(self, path):
        root = self.job["root"].rstrip(os.sep) + os.sep
        return path[len(root):] if path.startswith(root) else path

    def _check(self, p, r):
        key = p.key()
        if key not in self.solved:
            self.solved[key] = self._solve(p)
        idx, quality = self.solved[key]
        path, line = p.site
        consts = [c for side in (p.a, p.b) for c in fixed_parts(side)]
        return {"site": "%s:%d" % (self._rel(path), line), "n": p.ordinal, "code": linecache.getline(path, line).strip()[:160],
                "kind": p.kind, "op": FLIP.get(p.op, ""), "truth": p.truth, "text": describe(p), "same": idx, "quality": quality,
                "consts": [[repr(c)[:200], instant(c)] for c in consts[:40]]}

    def _solve(self, p):
        """Index of the set of instants on which this decision comes out the same."""
        lo, hi, at = self.job["lo"], self.job["hi"], self.job["at"]
        delay = p.delay()
        here = p.value(at)
        if here is None or here != p.truth:
            return None, "inconsistent"
        cuts, quality = flips(p, min(lo, at) - delay, hi)
        if cuts is None:
            return None, SAMPLED
        same = region(cuts, at, min(lo, at) - delay, hi + 1, lambda a, b: p.value(a) == p.truth)
        shifted = [[max(a + delay, lo), min(b + delay, hi)] for a, b in same]
        self.table.append([x for x in shifted if x[0] < x[1]])
        return len(self.table) - 1, quality


def _reason(report):
    crash = getattr(report.longrepr, "reprcrash", None)
    text = crash.message if crash is not None else str(report.longrepr)
    where = "%s:%s" % (os.path.basename(crash.path), crash.lineno) if crash is not None else ""
    return (text.strip().splitlines() or [""])[0][:300] + (("  (%s)" % where) if where else "")


def fixed_parts(x):
    """Every constant that takes part in a decision."""
    if isinstance(x, Expr):
        for a in list(x.args) + list(x.kwargs.values()):
            yield from fixed_parts(a)
    elif isinstance(x, (_dt.date, str, int, float)) and not isinstance(x, bool):
        yield x


def instant(v):
    """A constant as microseconds since the epoch, when it looks like a moment."""
    if isinstance(v, _dt.datetime):
        return to_us(v if v.tzinfo else v.replace(tzinfo=_dt.timezone.utc))
    if isinstance(v, _dt.date):
        return to_us(_dt.datetime(v.year, v.month, v.day, tzinfo=_dt.timezone.utc))
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        for scale, unit in ((1e9, US), (1e12, 1000), (1e18, 0.001)):
            if scale <= v <= scale * 10:
                return int(v * unit)
        return None
    if isinstance(v, str) and len(v) >= 10:
        try:
            return instant(_dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


NAMES = {"sub": "-", "add": "+", "mul": "*", "mod": "%", "floordiv": "//", "truediv": "/"}


def show(x):
    if isinstance(x, Clock):
        return "now"
    if not isinstance(x, Expr):
        if isinstance(x, _dt.datetime):
            return x.isoformat(" ")
        if isinstance(x, _dt.timedelta):
            return str(x)
        return x.isoformat() if isinstance(x, (_dt.date, _dt.time)) else repr(x)[:60]
    label = x.label
    if label.startswith(("now:", "seconds", "ns", "localtime", "gmtime", "utcfromtimestamp", "fromtimestamp")):
        return "now"
    if label.startswith("tm") and label[2:].isdigit():
        return show(x.args[0]) + "." + ("year month day hour minute second weekday yearday dst".split()[int(label[2:])])
    if label in NAMES:
        return "%s %s %s" % (show(x.args[0]), NAMES[label], show(x.args[1]))
    head = label.split("(")[0].split(":")[0].split("{")[0]
    if not x.args:
        return head
    if head in ("year", "month", "day", "hour", "minute", "second", "days", "seconds"):
        return "%s.%s" % (show(x.args[0]), head)
    if label.startswith("item") or label.startswith("["):
        return show(x.args[0]) + label.replace("item", "[") + ("]" if label.startswith("item") else "")
    if head == "replace":
        inner = ", ".join("%s=%s" % (k, show(v)) for k, v in x.kwargs.items())
        return "%s.replace(%s)" % (show(x.args[0]), inner)
    if head in ("datetime", "date", "timedelta", "int", "float", "str", "round") and x.label != "date" or len(x.args) > 1:
        inner = [show(a) for a in x.args] + ["%s=%s" % (k, show(v)) for k, v in x.kwargs.items()]
        return "%s(%s)" % (head, ", ".join(inner))
    return "%s.%s()" % (show(x.args[0]), head)


def describe(p):
    if p.kind == "raises":
        return "%s %s" % (show(p.a), "raises an error" if p.truth else "is valid")
    if p.kind == "truth":
        return show(p.a)
    return "%s %s %s" % (show(p.a), FLIP[p.op], show(p.b))


def freezegun_guard():
    """freezegun swaps datetime in every loaded module; ours must keep the real one."""
    try:
        import freezegun
    except ImportError:
        return
    freezegun.configure(extend_ignore_list=["whenbreaks"])


def time_machine_guard():
    """time-machine patches the same C methods, so step aside while it runs."""
    clock.suspend()  # it captures the C functions while being imported
    try:
        import time_machine
    except ImportError:
        return
    finally:
        clock.resume()
    travel, depth = time_machine.travel, [0]
    start, stop = travel.start, travel.stop

    def guarded_start(self):
        if depth[0] == 0:
            clock.suspend()
        depth[0] += 1
        try:
            return start(self)
        except BaseException:
            depth[0] -= 1
            if depth[0] == 0:
                clock.resume()
            raise

    def guarded_stop(self):
        try:
            return stop(self)
        finally:
            depth[0] -= 1
            if depth[0] == 0:
                clock.resume()
    travel.start, travel.stop = guarded_start, guarded_stop


__all__ = ["Plugin", "EXACT", "Raised"]
