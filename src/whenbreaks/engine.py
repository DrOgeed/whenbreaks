"""Decides which dates to run, and turns the runs into a timeline per test.

One traced run answers for every instant at which all of its time-dependent
decisions would have come out the same. The engine keeps running tests at
instants no run answers for yet, until the window is covered. Every failure is
then reproduced with tracing switched off before it is reported.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time

from .expr import DAY, US, from_us, to_us
from .solve import EXACT, gaps, intersect, union

HOUR, MINUTE = 3600 * US, 60 * US
BAD = ("failed",)


class Cannot(Exception):
    """The scan could not run; the message says why."""


class Test:
    def __init__(self, nodeid):
        self.id = nodeid
        self.runs = []  # traced runs
        self.seen = []  # plain runs: (instant, outcome, why)
        self.traceable = True
        self.baseline = None
        self.moving, self.external = set(), False
        self.leaks = {}

    def cover(self):
        """[(intervals, run)] for each traced run."""
        return [(self.region(r), r) for r in self.runs]

    def usable(self, check):
        return check["same"] is not None and (check["site"], check["n"], check["op"]) not in self.moving

    def region(self, run):
        out = [(run["lo"], run["hi"])]
        for c in run["checks"]:
            if self.usable(c):
                out = intersect(out, run["table"][c["same"]])
        return out

    def covered(self):
        out = []
        for spans, _ in self.cover():
            out = union(out, spans)
        return out

    def exact(self):
        return self.traceable and not self.moving and not self.external and not self.leaks and all(
            c["quality"] == EXACT for r in self.runs for c in r["checks"])


class Engine:
    def __init__(self, args, root=".", years=5.0, now=None, python=None, max_sessions=40, max_seconds=600, log=None, env=None):
        self.args, self.root = list(args), os.path.abspath(root)
        self.now = now if now is not None else int(time.time() * US)
        self.lo, self.hi = self.now, self.now + int(years * 365.25 * DAY)
        self.python, self.max_sessions, self.max_seconds = python or sys.executable, max_sessions, max_seconds
        self.log = log or (lambda *_: None)
        self.env = env or {}
        self.sessions, self.seconds = 0, 0.0
        self.tests, self.notes = {}, []
        self.failures, self.unmovable, self.unconfirmed = [], [], []
        self.margin = 90 * US

    # ------------------------------------------------------- one session
    def run(self, mode, at, tests=None):
        self.sessions += 1
        with tempfile.TemporaryDirectory(prefix="whenbreaks-") as tmp:
            job = {"mode": mode, "at": at, "lo": self.lo, "hi": self.hi, "root": self.root, "out": os.path.join(tmp, "out.json"),
                   "tests": tests, "args": self._pytest_args(tmp)}
            path = os.path.join(tmp, "job.json")
            with open(path, "w") as fh:
                json.dump(job, fh)
            env = dict(os.environ, PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1", **self.env)
            began = time.time()
            p = subprocess.run([self.python, "-m", "whenbreaks._boot", path], cwd=self.root, env=env, capture_output=True, text=True)
            self.seconds += time.time() - began
            if not os.path.exists(job["out"]):
                raise Cannot("pytest did not finish at %s:\n%s" % (stamp(at), (p.stdout + p.stderr)[-3000:]))
            with open(job["out"]) as fh:
                return json.load(fh)

    def _pytest_args(self, tmp):
        return self.args + ["-q", "-p", "no:randomly", "-p", "no:xdist", "-p", "no:cacheprovider", "--basetemp", os.path.join(tmp, "t"),
                            "-o", "addopts=" + self._addopts(), "--continue-on-collection-errors"]

    def _addopts(self):
        """The project's own addopts, minus options that fight with a rescan."""
        if hasattr(self, "_opts"):
            return self._opts
        code = ("import sys,json,shlex\nfrom _pytest.config import findpaths as f\nimport pathlib\n"
                "r=f.locate_config(*([pathlib.Path('.')],[pathlib.Path('.')])[-f.locate_config.__code__.co_argcount:])\n"
                "v=(r[2] or {}).get('addopts','')\nv=getattr(v,'value',v)\nprint(json.dumps(v if isinstance(v,list) else shlex.split(v)))")
        out = subprocess.run([self.python, "-c", code], cwd=self.root, capture_output=True, text=True)
        try:
            opts = json.loads(out.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            opts = []
        keep, skip = [], False
        for o in opts:
            if skip:
                skip = False
                continue
            if o in ("-n", "--numprocesses", "--dist", "--cov-report", "--cov-config", "--junitxml", "--maxfail", "--durations", "--html"):
                skip = True
                continue
            if o.startswith(("-n", "--cov", "--no-cov", "--dist", "--numprocesses", "--junit", "--maxfail", "-x", "--exitfirst", "--durations",
                             "--html", "--lf", "--ff", "--random", "--benchmark")):
                continue
            keep.append(o)
        import shlex
        self._opts = shlex.join(keep)
        return self._opts

    # ---------------------------------------------------------- the scan
    def scan(self):
        base = self.run("plain", self.now)
        for nodeid, why in base["errors"]:
            self.notes.append("could not import %s: %s" % (nodeid, (why.strip().splitlines() or [""])[-1][:200]))
        if not base["tests"]:
            raise Cannot("no tests ran" + ("; " + self.notes[0] if self.notes else ""))
        self.margin = max(self.margin, 2 * int(base["took"]))
        self.baseline = base["tests"]
        for nodeid, r in base["tests"].items():
            if r["reads"] or r["ambient"]:
                t = self.tests[nodeid] = Test(nodeid)
                t.baseline = r["outcome"]
        if self.tests:
            self.trace(self.now, list(self.tests))
            for t in list(self.tests.values()):
                if t.runs and not t.runs[0]["reads"] and not t.runs[0]["checks"] and not t.leaks:
                    del self.tests[t.id]
        self.log("%d tests, %d of them read the clock" % (len(base["tests"]), len(self.tests)))
        if not self.tests:
            return self
        self.explore()
        self.probe()
        self.confirm()
        return self

    def trace(self, at, ids):
        out = self.run("trace", at, ids)
        real = out["real"]
        for nodeid in ids:
            t, r = self.tests[nodeid], out["tests"].get(nodeid)
            if r is None or (at == self.now and r["outcome"] != t.baseline):
                t.traceable = False
                t.leaks.setdefault("behaves differently while traced", "")
                continue
            r["delay"] = max(0, r["at"] - at)
            r.update(at=at, lo=self.lo, hi=self.hi, table=out["table"], real=real)
            t.runs.append(r)
            t.leaks.update(r["leaks"])
            for c in r["checks"]:
                if c["quality"] == "inconsistent":
                    t.leaks.setdefault("a check that could not be modelled", c["site"])
                elif c["same"] is None:
                    t.leaks.setdefault("depends on minutes or seconds", c["site"])
            self._find_moving(t)

    def _find_moving(self, t):
        """Spot clock values that lost their expression on the way.

        A token's expiry that went through JSON looks like a fixed date. Seen
        from two different start dates it moves along with the clock, so it is
        no deadline at all.
        """
        new = t.runs[-1]
        shift_new = new["at"]
        for c in new["checks"]:
            for _, us in c["consts"]:
                if us is not None and abs(shift_new - self.now) > 2 * DAY and new["real"][0] - 5 * US <= us <= new["real"][1] + 5 * US:
                    t.moving.add((c["site"], c["n"], c["op"]))
                    t.external = True
        for old in t.runs[:-1]:
            step = new["at"] - old["at"]
            if abs(step) < 10 * DAY:
                continue
            before = {(c["site"], c["n"], c["op"]): c for c in old["checks"]}
            for c in new["checks"]:
                k = (c["site"], c["n"], c["op"])
                o = before.get(k)
                if o is None or len(o["consts"]) != len(c["consts"]):
                    continue
                for (was, was_us), (is_, is_us) in zip(o["consts"], c["consts"]):
                    if was == is_:
                        continue
                    if is_us is not None and was_us is not None:
                        if abs((is_us - was_us) - step) <= 3 * DAY:
                            t.moving.add(k)
                    elif is_us is None and was_us is None:
                        if is_ not in {r for x in old["checks"] if x["site"] == c["site"] for r, _ in x["consts"]}:
                            t.moving.add(k)

    def explore(self):
        """Run at instants no traced run answers for, until none are left."""
        for _ in range(12):
            want = []
            for t in self.tests.values():
                if t.traceable:
                    holes = [(a, b) for a, b in gaps(t.covered(), self.lo, self.hi) if b - a > US]
                    if holes:
                        want.append((holes[0], t))
            if not want or self.sessions >= self.max_sessions or self.seconds > self.max_seconds / 2:
                break
            self.log("%d tests still have unexplained dates" % len(want))
            for at, group in stab(want):
                if holes_are_short(want, group):  # aim for the moment the test itself runs
                    at -= min(t.runs[-1]["delay"] for t in group)
                if self.sessions >= self.max_sessions or self.seconds > self.max_seconds / 2:
                    break
                self.trace(at, [t.id for t in group])
        for t in self.tests.values():
            left = sum(b - a for a, b in gaps(t.covered(), self.lo, self.hi) if b - a > US)
            if t.traceable and left:
                t.leaks.setdefault("too many different behaviours to explore them all", "")

    def probe(self):
        """Plain runs on awkward dates, as an independent check of the tracing."""
        self.probes = awkward_dates(self.now, self.hi)
        inexact = [t.id for t in self.tests.values() if not t.exact()]
        everyone = list(self.tests)
        self.log("checking %d tests on %d awkward dates without tracing" % (len(everyone), len(self.probes)))
        for i, at in enumerate(self.probes):
            ids = everyone if i in (0, len(self.probes) - 1) else inexact
            if ids:
                self.plain(at, ids)

    def plain(self, at, ids):
        out = self.run("plain", at, ids)
        for nodeid in ids:
            r = out["tests"].get(nodeid)
            if r is not None:
                self.tests[nodeid].seen.append((r["at"], r["outcome"], r["why"]))
        return out

    # ---------------------------------------------------------- failures
    def confirm(self):
        """Reproduce each predicted failure, and look for its first moment."""
        exact, vague = [], []
        for t in self.tests.values():
            if t.baseline in BAD:
                continue
            bad, last_ok = [], None
            for spans, r in t.cover():
                if r["outcome"] in BAD:
                    bad = union(bad, spans)
            if bad:
                exact.append([t, bad])
            elif any(o in BAD for _, o, _ in t.seen):
                vague.append(t)
        # Tests that cannot live under a moved clock at all would look like
        # bombs. An hour from now is enough to tell them apart.
        suspects = [t.id for t in vague] + [t.id for t, bad in exact if bad[0][0] > self.now + 2 * HOUR]
        stuck = set()
        if suspects:
            out = self.run("plain", self.now + HOUR, suspects)
            stuck = {i for i in suspects if out["tests"].get(i, {}).get("outcome") in BAD}
        for i in stuck:
            t = self.tests[i]
            if any(t is v for v in vague):
                self.unmovable.append(t)
        vague = [t for t in vague if t.id not in stuck]

        # One pair of runs per distinct moment: just before and just after.
        moments = {}
        for t, bad in exact:
            moments.setdefault(bad[0][0] // MINUTE, []).append((t, bad))
        for _, group in sorted(moments.items()):
            start = min(b[0][0] for _, b in group)
            ids = [t.id for t, _ in group]
            if self.sessions + 2 <= self.max_sessions * 2:
                room = min(b[0][1] - b[0][0] for _, b in group)
                early = min(t.runs[-1]["delay"] for t, _ in group) if room < HOUR else 0
                after = self.run("plain", start + min(US, room // 2) - early, ids)["tests"]
                before = self.run("plain", start - self.margin, ids)["tests"] if start - self.margin > self.now else self.baseline
            else:
                after = before = None
            for t, bad in group:
                f = self._failure(t, bad)
                if after is not None:
                    a, b = after.get(t.id, {}), before.get(t.id, {})
                    f["confirmed"] = a.get("outcome") in BAD and b.get("outcome") not in BAD
                    f["why"] = a.get("why") or f["why"]
                # Not reproducible without tracing means not a finding: most
                # often the test talks to something that has its own clock.
                (self.unconfirmed if f["confirmed"] is False else self.failures).append(f)
        self.bisect(vague)
        self.failures.sort(key=lambda f: f["starts"])

    def _failure(self, t, bad):
        run = next(r for spans, r in t.cover() if r["outcome"] in BAD and any(a <= bad[0][0] < b for a, b in spans))
        start = bad[0][0]
        cause = None
        for spans, r in t.cover():
            for c in r["checks"]:
                if t.usable(c) and any(abs(e - start) < 5 * US for s in r["table"][c["same"]] for e in s):
                    better = cause is None or any(u for _, u in c["consts"]) and not any(u for _, u in cause["consts"])
                    cause = c if better else cause
        return {"test": t.id, "starts": start, "spans": bad, "pattern": pattern(bad, self.lo, self.hi), "why": run["why"], "confirmed": None,
                "precision": "exact", "cause": cause and {k: cause[k] for k in ("site", "code", "text")}}

    def bisect(self, tests):
        """Failures seen on a probe date but not explained: narrow to a day."""
        state = {}
        for t in tests:
            good = [a for a, o, _ in t.seen if o not in BAD] + [self.now]
            first_bad = min(a for a, o, _ in t.seen if o in BAD)
            state[t.id] = [max(a for a in good if a < first_bad), first_bad]
        while self.sessions < self.max_sessions * 2:
            todo = {}
            for i, (a, b) in state.items():
                if b - a > DAY:
                    todo.setdefault((a + b) // 2 // HOUR, []).append(i)
            if not todo:
                break
            hour, ids = max(todo.items(), key=lambda kv: len(kv[1]))
            out = self.plain(hour * HOUR, ids)
            for i in ids:
                bad = out["tests"].get(i, {}).get("outcome") in BAD
                state[i][1 if bad else 0] = hour * HOUR
        for t in tests:
            a, b = state[t.id]
            later = [x for x, o, _ in t.seen if o not in BAD and x > b]
            why = next(w for x, o, w in sorted(t.seen) if o in BAD and x >= b - 2 * HOUR)
            self.failures.append({"test": t.id, "starts": b, "spans": [[b, min(later) if later else self.hi]], "why": why, "confirmed": True,
                                  "pattern": "on some dates" if later else "from then on", "cause": None,
                                  "precision": "within %d hours" % max(1, round((b - a) / HOUR))})

    # ----------------------------------------------------------- summary
    def report(self):
        clocked = list(self.tests.values())
        failing = {f["test"] for f in self.failures}
        unmovable = {t.id for t in self.unmovable} | {f["test"] for f in self.unconfirmed}
        fine = [t for t in clocked if t.id not in failing and t.id not in unmovable and t.baseline not in BAD]
        return {
            "version": 1, "scanned_at": iso(self.now), "window": [iso(self.lo), iso(self.hi)],
            "tests": len(self.baseline), "read_clock": len(clocked),
            "failing_today": sorted(i for i, r in self.baseline.items() if r["outcome"] in BAD),
            "failures": [dict(f, starts=iso(f["starts"]), spans=[[iso(a), iso(b)] for a, b in f["spans"][:200]], span_count=len(f["spans"]))
                         for f in self.failures],
            "proven": sum(t.exact() for t in fine), "sampled": sum(not t.exact() for t in fine),
            "sampled_tests": {t.id: sorted("%s (%s)" % (k, v) if v else k for k, v in t.leaks.items())
                              or ["compares with a clock outside Python" if t.external else "clock values pass through storage or text"]
                              for t in fine if not t.exact()},
            "cannot_move": sorted(unmovable), "notes": self.notes,
            "probe_dates": [iso(p) for p in getattr(self, "probes", [])], "sessions": self.sessions, "seconds": round(self.seconds, 1),
        }


def holes_are_short(want, group):
    ids = {id(t) for t in group}
    return any(b - a < 10 * MINUTE for (a, b), t in want if id(t) in ids)


def stab(want):
    """Fewest dates that fall inside every (interval, test) pair."""
    out, left = [], sorted(want, key=lambda w: w[0][1])
    while left:
        (a, b), _ = left[0]
        at = b - min(HOUR, (b - a) // 2)
        group = [t for (x, y), t in left if x + min(120 * US, (y - x) // 2) <= at < y]
        if not any(t is left[0][1] for t in group):
            group.append(left[0][1])
        out.append((at, group))
        chosen = {id(t) for t in group}
        left = [w for w in left if id(w[1]) not in chosen]
    return out


def awkward_dates(now, hi):
    """New Year, 29 February, a 31st, a weekend, and the end of the window."""
    n = from_us(now)
    noon = dict(hour=12, minute=0, second=0, microsecond=0)
    out = [n.replace(month=1, day=1, year=n.year + 1, **noon)]
    year = n.year
    while not (calendar.isleap(year) and dt.datetime(year, 2, 29, tzinfo=dt.timezone.utc) > n):
        year += 1
    out.append(dt.datetime(year, 2, 29, 12, tzinfo=dt.timezone.utc))
    d = (n + dt.timedelta(days=20)).replace(**noon)
    while not (d.day == 31 and d.weekday() < 5):
        d += dt.timedelta(days=1)
    out.append(d)
    while d.weekday() != 5:
        d += dt.timedelta(days=1)
    out.append(d)
    points = sorted(to_us(x) for x in out)
    return [p for p in points if p < hi - DAY] + [hi - HOUR]


def pattern(spans, lo, hi):
    """Plain words for a set of failing intervals."""
    if len(spans) == 1:
        a, b = spans[0]
        if b >= hi - 5 * US:
            return "from then on"
        return "until %s" % stamp(b)
    days = [local(a + (b - a) // 2) for a, b in spans]
    if all(d.month == 2 and d.day == 29 for d in days):
        return "every 29 February"
    if len({(d.month, d.day) for d in days}) == 1:
        return "every year on %d %s" % (days[0].day, days[0].strftime("%B"))
    covered = {}
    for a, b in spans[:400]:
        t = a + HOUR
        while t < b and t < a + 40 * DAY:
            covered.setdefault("d", set()).add(local(t).weekday())
            covered.setdefault("m", set()).add(local(t).day)
            covered.setdefault("h", set()).add(local(t).hour)
            t += HOUR
    names = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
    wd, md, hours = covered.get("d", set()), covered.get("m", set()), covered.get("h", set())
    if len(wd) <= 3:
        return "every " + ", ".join(names[i] for i in sorted(wd))
    if len(hours) < 20:
        return "daily, for %d hours from %s" % (round((spans[1][1] - spans[1][0]) / HOUR), local(spans[1][0]).strftime("%H:%M"))
    if len(md) <= 7:
        return "on day %s of the month" % ", ".join(map(str, sorted(md)))
    return "%d separate periods, next until %s" % (len(spans), stamp(spans[0][1]))


def local(us):
    """In the time zone the tests ran in, which is what they mean by "today"."""
    return from_us((us + US // 100) // US * US).astimezone()


def stamp(us):
    return local(us).strftime("%Y-%m-%d %H:%M %Z")


def iso(us):
    # Boundaries are found to the microsecond; reads differ by a few.
    return from_us((us + US // 100) // US * US).strftime("%Y-%m-%dT%H:%M:%SZ")
