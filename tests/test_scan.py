"""End to end: real pytest projects, scanned from a fixed date in UTC."""
import json
import os
import subprocess
import sys
import textwrap
import time

import pytest

from whenbreaks import render
from whenbreaks.cli import moment
from whenbreaks.engine import Engine

FROM = "2026-12-24T09:00:00+00:00"


@pytest.fixture
def scan(tmp_path, monkeypatch):
    def run(years=5, tz="UTC", args=(), **files):
        for name, body in files.items():
            (tmp_path / (name + ".py")).write_text(textwrap.dedent(body))
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        r = Engine(args, tmp_path, years=years, now=moment(FROM), env={"PYTHONPATH": src}).scan().report()
        r["by"] = {f["test"].split("::")[-1]: f for f in r["failures"]}
        return r
    yield run
    monkeypatch.undo()
    time.tzset()


def test_every_kind_of_date_bomb(scan):
    r = scan(shop="""
        import time
        from datetime import datetime, date, timezone
        def coupon_valid(expiry): return datetime.now(timezone.utc) < expiry
        def renewal():
            d = date.today()
            return d.replace(year=d.year + 1)
        def is_open(): return date.today().weekday() < 5
    """, test_shop="""
        import time, shop
        from datetime import datetime, date, timedelta, timezone
        NOW = datetime.now()
        def test_coupon(): assert shop.coupon_valid(datetime(2027, 3, 1, 10, 30, tzinfo=timezone.utc))
        def test_leap(): assert shop.renewal()
        def test_weekend(): assert shop.is_open()
        def test_text(): assert f"{datetime.now():%Y-%m}" < "2028-07"
        def test_seconds(): assert int(time.time()) <= 1_900_000_000
        def test_one_day_only(): assert date.today() != date(2027, 12, 25)
        def test_import_time(): assert NOW.year < 2030
        def test_near(): assert abs((datetime.now() - datetime(2028, 1, 1)).total_seconds()) > 5
        def test_relative(): assert datetime.now() + timedelta(days=30) > datetime.now()
        def test_no_clock(): assert True
    """)
    by = r["by"]
    assert {k: v["starts"] for k, v in by.items()} == {
        "test_coupon": "2027-03-01T10:30:00Z", "test_leap": "2028-02-29T00:00:00Z", "test_weekend": "2026-12-26T00:00:00Z",
        "test_text": "2028-07-01T00:00:00Z", "test_seconds": "2030-03-17T17:46:41Z", "test_one_day_only": "2027-12-25T00:00:00Z",
        "test_import_time": "2030-01-01T00:00:00Z", "test_near": "2027-12-31T23:59:55Z"}
    assert all(f["precision"] == "exact" for f in by.values())
    assert all(f["confirmed"] for k, f in by.items() if k != "test_near")
    assert by["test_coupon"]["cause"]["site"] == "shop.py:4"
    assert by["test_leap"]["span_count"] == 1 and by["test_weekend"]["pattern"] == "every Saturday, Sunday"
    assert r["proven"] == 2 and r["sampled"] == 0  # NOW is read for the whole module


def test_a_suite_that_never_reads_the_clock(scan):
    r = scan(test_a="def test_a(): pass\n")
    assert r["failures"] == [] and r["read_clock"] == 0 and "No test will" in render.text(r)


def test_local_dates_follow_the_time_zone(scan):
    r = scan(tz="Africa/Nairobi", test_a="""
        from datetime import date
        def test_a(): assert date.today() < date(2027, 5, 1)
    """)
    assert r["by"]["test_a"]["starts"] == "2027-04-30T21:00:00Z"


def test_values_that_travel_through_storage_are_not_deadlines(scan):
    r = scan(test_a="""
        import json, pickle, sqlite3, time, os
        from datetime import datetime, timedelta, timezone
        def test_json():
            blob = json.dumps({"exp": int(time.time()) + 60})
            assert json.loads(blob)["exp"] > time.time()
        def test_pickle():
            assert pickle.loads(pickle.dumps(datetime.now() + timedelta(hours=1))) > datetime.now()
        def test_sqlite():
            db = sqlite3.connect(":memory:")
            db.execute("create table t (x real)")
            db.execute("insert into t values (?)", (time.time() + 60,))
            assert db.execute("select x from t").fetchone()[0] > time.time()
        def test_file(tmp_path):
            (tmp_path / "f").write_text("x")
            assert abs(time.time() - os.path.getmtime(tmp_path / "f")) < 60
            assert abs(time.time() - (tmp_path / "f").stat().st_mtime) < 60
    """)
    assert r["failures"] == [] and r["cannot_move"] == []


def test_fixtures_of_every_scope(scan):
    r = scan(conftest="""
        import pytest
        from datetime import datetime
        @pytest.fixture(scope="session")
        def licence(): return datetime.now() < datetime(2028, 6, 1)
    """, test_a="""
        def test_a(licence): assert licence
        def test_b(licence): assert licence
        def test_c(): pass
    """)
    assert {k: v["starts"] for k, v in r["by"].items()} == {"test_a": "2028-06-01T00:00:00Z", "test_b": "2028-06-01T00:00:00Z"}


def test_other_clock_tools(scan):
    pytest.importorskip("freezegun")
    pytest.importorskip("time_machine")
    r = scan(test_a="""
        import time, datetime as dt, freezegun, time_machine
        @freezegun.freeze_time("2020-01-01")
        def test_frozen(): assert dt.datetime.now().year == 2020 and dt.date.today().year == 2020
        def test_travel():
            with time_machine.travel(dt.datetime(1999, 5, 5, tzinfo=dt.timezone.utc), tick=False):
                assert dt.datetime.now(dt.timezone.utc).year == 1999 and time.time() < 1e9
            assert dt.datetime.now().year < 2029
        def test_plain(): assert dt.datetime.now().year < 2030
    """)
    assert {k: v["starts"] for k, v in r["by"].items()} == {"test_travel": "2029-01-01T00:00:00Z", "test_plain": "2030-01-01T00:00:00Z"}


def test_dateutil_arithmetic(scan):
    pytest.importorskip("dateutil")
    r = scan(test_a="""
        from datetime import datetime
        from dateutil.relativedelta import relativedelta
        def test_a(): assert datetime.now() + relativedelta(months=+6) < datetime(2028, 3, 15)
    """)
    assert r["by"]["test_a"]["starts"] == "2027-09-15T00:00:00Z"


def test_tracing_does_not_change_ordinary_code(scan):
    r = scan(test_a="""
        import copy, datetime as dt, enum, inspect, json, os, pickle, sys, time, warnings
        from dataclasses import dataclass, field
        from datetime import datetime
        class A:
            def hi(self): return "a"
        class B(A):
            def hi(self): return super().hi() + "b"
        @dataclass
        class D:
            at: datetime = field(default_factory=datetime.now)
            name: "str" = f"{1 + 1!r:>3}{{}}"
        class MyDate(dt.datetime): pass
        class Cache:
            timer = time.time
            stamp = time.strftime
            now = datetime.now
        def warn(): warnings.warn("x", DeprecationWarning, stacklevel=2)
        def test_all(recwarn):
            now = datetime.now()
            assert B().hi() == "ab"
            assert isinstance(now, datetime) and isinstance(now, dt.date) and datetime is dt.datetime
            assert D().name == "  2{}" and isinstance(D().at, datetime)
            assert type(MyDate.now()) is MyDate and MyDate.today().year >= 2026
            assert copy.deepcopy(now) == now and {now: 1}[now] == 1
            assert json.loads(json.dumps({"t": time.time(), "s": now.isoformat()}))["s"][:2] == "20"
            assert "%s|%5.1f" % ("a", 2.25) == "a|  2.2" and "{:>4}".format(7) == "   7"
            assert inspect.currentframe().f_code.co_name == "test_all"
            assert "now" in locals() and int("7") == 7 and str(b"a", "ascii") == "a" and int("ff", 16) == 255
            assert datetime.strptime("2020-02-03", "%Y-%m-%d") == datetime(2020, 2, 3)
            assert datetime.fromtimestamp(0, dt.timezone.utc).year == 1970
            assert (now - dt.timedelta(days=1)).date() < now.date() <= dt.date.today()
            assert Cache().timer() > 1.7e9 and len(Cache().stamp("%Y")) == 4 and Cache().now() >= now
            assert all(pickle.loads(pickle.dumps(f)) is f for f in (time.time, time.strftime, os.stat))
            warn()
            assert recwarn[0].filename == __file__
            assert time.localtime().tm_year == now.year and time.strftime("%Y") == str(now.year)
            assert min(now, datetime.max) == now and sorted([datetime.max, now])[0] == now
            assert f"{now:%d}" == now.strftime("%d") and f"{now!s}" == str(now) and repr(now).startswith("datetime.datetime(")
    """)
    assert r["failing_today"] == [] and r["failures"] == [] and r["cannot_move"] == []
    assert not any("while traced" in w for v in r["sampled_tests"].values() for w in v), r["sampled_tests"]


def test_command_line(tmp_path):
    (tmp_path / "test_a.py").write_text("from datetime import *\ndef test_a(): assert date.today() < date(2027, 2, 1)\ndef test_b(): assert 0\n")
    cmd = [sys.executable, "-m", "whenbreaks", "--from", "2026-12-24", "--project", "acme, inc", "--json", "r.json", "--calendar", "r.ics",
           "--markdown", "r.md", "--github", "--quiet"]
    env = dict(os.environ, TZ="UTC")
    p = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, env=env)
    assert p.returncode == 1, p.stderr
    assert "test_a.py::test_a" in p.stdout and "2027-02-01" in p.stdout and "1 already fail today" in p.stdout
    assert "::error file=test_a.py,line=2::" in p.stdout
    assert json.loads((tmp_path / "r.json").read_text())["failures"][0]["starts"] == "2027-02-01T00:00:00Z"
    assert "| **2027-02-01**" in (tmp_path / "r.md").read_text()
    ics = (tmp_path / "r.ics").read_bytes()
    assert b"DTSTART:20270201T000000Z\r\n" in ics and b"acme\\, inc" in ics and max(map(len, ics.split(b"\r\n"))) <= 75
    assert subprocess.run(cmd + ["--fail-within", "10"], cwd=tmp_path, capture_output=True, env=env).returncode == 0
    empty = tmp_path / "empty"
    empty.mkdir()
    p = subprocess.run([sys.executable, "-m", "whenbreaks", "--quiet"], cwd=empty, capture_output=True, text=True, env=env)
    assert p.returncode == 2 and "no tests ran" in p.stderr


def test_uploads_leave_source_and_messages_behind(monkeypatch):
    from whenbreaks import upload
    report = {"scanned_at": "2026-12-24T05:00:00Z", "window": ["a", "b"], "read_clock": 1, "proven": 0, "sampled": 0, "failures": [
        {"test": "t", "starts": "2027-01-01T00:00:00Z", "pattern": "p", "precision": "exact", "confirmed": True, "why": "assert SECRET",
         "cause": {"site": "a.py:1", "text": "now < x", "code": "SECRET = 1"}, "spans": []}]}
    assert "SECRET" not in json.dumps(upload.payload(report, "p"))
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    assert upload.scan_id("p") == upload.scan_id("p") != upload.scan_id("q")
    monkeypatch.setenv("WHENBREAKS_KEY", "k")
    monkeypatch.setenv("WHENBREAKS_URL", "http://example.com")
    assert "https" in upload.send(report, "p")


def test_predictions_match_brute_force():
    p = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "truth.py"), "60", "11"], capture_output=True, text=True,
                       env=dict(os.environ, TZ="UTC"))
    assert p.returncode == 0, p.stdout


def test_annotations_cannot_be_broken_by_names():
    f = {"test": "t\n::error::x", "starts": "2027-01-01T00:00:00Z", "pattern": "p", "precision": "exact", "confirmed": True, "why": "", "cause": None}
    out = render.annotations({"scanned_at": "2026-12-24T05:00:00Z", "failures": [f]}, 90)
    assert out.count("\n") == 0
