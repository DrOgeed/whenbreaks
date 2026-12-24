"""Compares predictions with brute force, on generated date-handling programs.

Each program is traced once. The predicted region (all instants at which it
should behave the same) is then checked by simply running the program at many
instants, with the clock moved and no tracing.

    python tests/truth.py [programs] [seed]
"""
import ast
import datetime as dt
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from whenbreaks import clock, instrument  # noqa: E402
from whenbreaks.expr import DAY, US, from_us, to_us  # noqa: E402
from whenbreaks import solve  # noqa: E402
from whenbreaks.solve import flips, intersect, region  # noqa: E402

import builtins  # noqa: E402

builtins.__wb_f__, builtins.__wb_fmt__ = instrument.swap, instrument._fmt
builtins.__wb_join__, builtins.__wb_mod__ = instrument._join, instrument._text_mod

LO = to_us(dt.datetime(2026, 12, 24, 5, 0, tzinfo=dt.timezone.utc))
HI = LO + int(5 * 365.25 * DAY)
HEAD = "import time, calendar\nfrom datetime import datetime, date, timedelta, timezone\ndef program():\n"


def make(rng):
    """Source of a random function that returns something time-dependent."""
    y, m, d = rng.randint(2026, 2031), rng.randint(1, 12), rng.randint(1, 28)
    h, mi, s = rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59)
    n, big = rng.randint(1, 400), rng.randint(1_800_000_000, 1_950_000_000)
    op, eq = rng.choice(["<", "<=", ">", ">="]), rng.choice(["==", "!="])
    moments = ["datetime.now(timezone.utc)", "datetime.now()", "datetime.now(timezone.utc).replace(tzinfo=None)", "datetime.now(timezone(timedelta(hours=%d)))" % rng.randint(-11, 12)]
    aware = rng.choice([moments[0], moments[3]])
    naive = rng.choice(moments[1:3])
    day = rng.choice(["date.today()", naive + ".date()", aware + ".date()", "date.fromtimestamp(time.time())"])
    stamp = rng.choice(["time.time()", "int(time.time())", "time.time_ns() // 10**9", aware + ".timestamp()", "calendar.timegm(time.gmtime())"])
    checks = [
        f"{aware} {op} datetime({y},{m},{d},{h},{mi},{s},tzinfo=timezone.utc)",
        f"{naive} + timedelta(days={n}, hours={h}) {op} datetime({y},{m},{d},{h})",
        f"({naive} - datetime({y},{m},{d})).days {op} {n}",
        f"abs(({aware} - datetime({y},{m},{d},{h},tzinfo=timezone.utc)).total_seconds()) {op} {n * 3600}",
        f"{stamp} + {n} {op} {big}",
        f"{stamp} // 86400 {op} {big // 86400}",
        f"{day} {op} date({y},{m},{d})",
        f"{day} {eq} date({y},{m},{d})",
        f"{day}.weekday() {op} {rng.randint(0, 6)}",
        f"{day}.month {eq} {m} and {day}.day {op} {d}",
        f"({day}.month, {day}.day) {op} ({m}, {d})",
        f"{day}.isocalendar()[1] {op} {rng.randint(1, 53)}",
        f"{day}.isoformat() {op} '{y}-{m:02d}-{d:02d}'",
        f"{naive}.strftime('%Y%m%d') {op} '{y}{m:02d}{d:02d}'",
        f"f'{{{day}:%Y-%m}}' {eq} '{y}-{m:02d}'",
        f"str({day})[:7] {op} '{y}-{m:02d}'",
        f"{naive}.hour {op} {h}",
        f"{day}.replace(day=1) + timedelta(days={n % 40}) {op} date({y},{m},{d})",
        f"{day}.replace(year={day}.year + 1) {op} date({y + 1},{m},{d})",
        f"date({day}.year + {n % 4}, {m}, {d}) {op} date({y},{d % 12 + 1},{d})",
        f"date({day}.year, {day}.month % 12 + 1, {day}.day).toordinal() % 2 {eq} 0",
        f"calendar.monthrange({day}.year, {day}.month)[1] {eq} {rng.choice([28, 29, 30, 31])}",
        f"{day}.year % 4 {eq} 0",
        f"({day}.year * 12 + {day}.month) {op} {y * 12 + m}",
        f"datetime.fromtimestamp({stamp} + {n * 86400}, timezone.utc).year {op} {y}",
        f"time.gmtime().tm_yday {op} {rng.randint(1, 366)}",
        f"time.strftime('%Y-%m-%d') {op} '{y}-{m:02d}-{d:02d}'",
        f"round(({aware} - datetime({y},{m},{d},tzinfo=timezone.utc)) / timedelta(days=1)) {op} {n}",
        f"max({day}, date({y},{m},{d})).month {eq} {m}",
        f"sorted([{aware}, datetime({y},{m},{d},tzinfo=timezone.utc)])[0].year {op} {y}",
        f"datetime.strptime('{y}-{m}-{d}', '%Y-%m-%d') - {naive} {op} timedelta(days={n})",
        f"datetime.combine({day}, datetime.min.time()) + timedelta(hours={h}) {op} {naive}",
    ]
    lines = []
    for i in range(rng.randint(1, 4)):
        c = rng.choice(checks)
        lines.append(rng.choice(["    if {0}: return {1}\n", "    v{1} = {0}\n    if v{1}: return 'a{1}'\n", "    if not ({0}):\n        return {1}\n"]).format(c, i))
    return HEAD + "".join(lines) + "    return 'end'\n"


def outcome(fn):
    try:
        return repr(fn())
    except (ValueError, OverflowError) as e:
        return type(e).__name__


def move(mode, at):
    clock.install(mode, at, (LO, HI))


def check(source, name, rng, samples):
    clock.INSTRUMENTED.add(name)
    solve._spent[0] = 0.0
    traced, normal = {}, {}
    exec(compile(instrument.rewrite(ast.parse(source)), name, "exec"), traced)
    exec(compile(source, name + "-plain", "exec"), normal)
    at = rng.randrange(LO, HI)
    bucket = clock.Bucket(name)
    clock.recorder.buckets[:] = [bucket]
    move("trace", at)
    got = outcome(traced["program"])
    clock.recorder.buckets.clear()
    move("plain", at)
    if outcome(normal["program"]) != got:
        return {"kind": "tracing changed the result", "at": at}
    spans = [(LO, HI)]
    for p in bucket.preds:
        if p.value(at) != p.truth:
            return {"kind": "model disagrees with the run", "at": at}
        cuts, quality = flips(p, LO, HI)
        if quality != "exact":
            return {"skipped": True}
        spans = intersect(spans, region(cuts, at, LO, HI, lambda a, b, p=p: p.value(a) == p.truth))
    if bucket.leaks:
        return {"skipped": True}
    # inside the region, far and near its edges: must match
    edges = [e for s in spans for e in s if LO < e < HI]
    points = [rng.randrange(LO, HI) for _ in range(samples)]
    for e in rng.sample(edges, min(len(edges), 40)):
        points += [e - 2 * US, e + 2 * US]
    wrong = tested = 0
    for t in points:
        inside = any(a <= t < b for a, b in spans)
        move("plain", t)
        same = outcome(normal["program"]) == got
        if inside:
            tested += 1
            wrong += not same
            if not same:
                return {"kind": "wrong inside region", "at": at, "t": t, "got": got}
    return {"tested": tested, "edges": len(edges), "decisions": len(bucket.preds)}


def main(programs=400, seed=1, samples=200):
    rng = random.Random(seed)
    total = {"programs": 0, "skipped": 0, "moments": 0, "edges": 0, "errors": []}
    began = time.perf_counter()
    try:
        for i in range(programs):
            source = make(rng)
            r = check(source, "program-%d" % i, rng, samples)
            total["programs"] += 1
            if r.get("skipped"):
                total["skipped"] += 1
            elif "kind" in r:
                for k in ("at", "t"):
                    if k in r:
                        r[k] = from_us(r[k]).isoformat()
                total["errors"].append(dict(r, source=source[len(HEAD):]))
            else:
                total["moments"] += r["tested"]
                total["edges"] += r["edges"]
    finally:
        clock.suspend()
    total["seconds"] = round(time.perf_counter() - began, 1)
    return total


if __name__ == "__main__":
    result = main(*(int(a) for a in sys.argv[1:3]))
    errors = result.pop("errors")
    for e in errors[:12]:
        print(json.dumps(e, indent=1).replace("\\n", "\n"))
    print(dict(result, errors=len(errors)))
    sys.exit(bool(errors))
