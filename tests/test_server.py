import datetime as dt
import http.server
import importlib.util
import json
import pathlib
import threading
import urllib.error
import urllib.request

import pytest

SPEC = importlib.util.spec_from_file_location("whenbreaks_server", pathlib.Path(__file__).parent.parent / "server" / "whenbreaks_server.py")
srv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(srv)

SCAN = {"scan_id": "s1", "project": "acme/shop", "scanned_at": "2026-12-24T05:00:00Z", "read_clock": 40, "failures": [
    {"starts": "2027-03-01T00:00:00Z", "test": "t.py::test_coupon", "pattern": "from then on", "precision": "exact", "confirmed": True,
     "cause": {"site": "shop.py:5", "text": "now < 2027-03-01"}}]}


@pytest.fixture
def live(tmp_path):
    store = srv.Store(str(tmp_path / "db"))
    s = srv.serve(store, "127.0.0.1", 0, "https://wb.example")
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield store, "http://127.0.0.1:%d" % s.server_port
    s.shutdown()
    s.server_close()


def call(url, key=None, body=None):
    data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(url, data, headers={"Authorization": "Bearer " + key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw.decode()
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_a_scan_is_metered_once(live):
    store, url = live
    cid, key = store.add_customer("Acme")
    assert call(url + "/v1/scans", key, SCAN)[1]["metered"] == 40
    again = call(url + "/v1/scans", key, SCAN)[1]
    assert again["metered"] == 0 and again["month_total"] == 40
    assert call(url + "/v1/scans", key, dict(SCAN, scan_id="s2", read_clock=2))[1]["month_total"] == 42
    assert store.db.execute("select count(*) from outbox").fetchone()[0] == 2


def test_simultaneous_retries_are_metered_once(live):
    store, url = live
    _, key = store.add_customer("Acme")
    got = []
    threads = [threading.Thread(target=lambda: got.append(call(url + "/v1/scans", key, SCAN)[1]["metered"])) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(got) == [0] * 11 + [40]


def test_customers_cannot_see_each_other(live):
    store, url = live
    _, a = store.add_customer("A")
    _, b = store.add_customer("B")
    call(url + "/v1/scans", a, SCAN)
    assert len(call(url + "/v1/upcoming", a)[1]["failures"]) == 1
    assert call(url + "/v1/upcoming", b)[1]["failures"] == []
    assert call(url + "/v1/usage", b)[1]["units"] == 0


def test_keys_are_required_and_not_stored(live):
    store, url = live
    cid, key = store.add_customer("Acme")
    assert call(url + "/v1/usage")[0] == 401
    assert call(url + "/v1/usage", "wb_wrong")[0] == 401
    assert key not in "".join(store.db.iterdump())
    store.set_active(cid, False)
    assert call(url + "/v1/scans", key, SCAN)[0] == 402


@pytest.mark.parametrize("body", [b"{", b"[]", b"\xff", {}, dict(SCAN, read_clock=-1), dict(SCAN, read_clock=True), dict(SCAN, read_clock="9"),
                                  dict(SCAN, scan_id=""), dict(SCAN, failures=[{}]), dict(SCAN, scanned_at="yesterday"),
                                  dict(SCAN, failures=[dict(SCAN["failures"][0], starts="soon")])])
def test_bad_input_is_refused_and_not_charged(live, body):
    store, url = live
    _, key = store.add_customer("Acme")
    assert call(url + "/v1/scans", key, body)[0] == 400
    assert store.db.execute("select count(*) from scans").fetchone()[0] == 0


def test_calendar_shows_the_latest_scan_of_each_project(live):
    store, url = live
    _, key = store.add_customer("Acme")
    call(url + "/v1/scans", key, SCAN)
    out = call(url + "/v1/scans", key, dict(SCAN, scan_id="s2", project="acme/other"))[1]
    path = out["calendar"].replace("https://wb.example", url)
    status, body = call(path)
    assert status == 200 and body.count("BEGIN:VEVENT") == 2 == body.count("END:VEVENT") and body.count("END:VCALENDAR") == 1
    call(url + "/v1/scans", key, dict(SCAN, scan_id="s3", failures=[]))
    assert call(path)[1].count("BEGIN:VEVENT") == 1
    assert call(url + "/calendar/guess.ics")[0] == 404


class FakePolar(http.server.BaseHTTPRequestHandler):
    """Deduplicates on external_id, as Polar documents."""
    seen, down, auth = {}, False, None

    def do_POST(self):
        cls = type(self)
        cls.auth = self.headers["Authorization"]
        events = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["events"]
        new = [e for e in events if e["external_id"] not in cls.seen]
        cls.seen.update({e["external_id"]: e for e in new})
        code = 503 if cls.down else 200  # "down" loses the answer, not the events
        body = json.dumps({"inserted": len(new), "duplicates": len(events) - len(new)}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_usage_reaches_polar_exactly_once(live):
    store, url = live
    polar = http.server.HTTPServer(("127.0.0.1", 0), FakePolar)
    threading.Thread(target=polar.serve_forever, daemon=True).start()
    api = "http://127.0.0.1:%d" % polar.server_port
    cid, key = store.add_customer("Acme")
    for i in range(250):
        store.add_scan({"id": cid}, dict(SCAN, scan_id="n%d" % i, read_clock=3))
    FakePolar.down = True
    assert srv.bill(store, "tok", api) == (0, 250)
    FakePolar.down = False
    assert srv.bill(store, "tok", api) == (250, 0)
    assert srv.bill(store, "tok", api) == (0, 0)
    assert sum(e["metadata"]["tests"] for e in FakePolar.seen.values()) == 750 == store.month(cid)["units"]
    e = next(iter(FakePolar.seen.values()))
    assert e["external_customer_id"] == cid and e["name"] == "clock_tests_scanned" and FakePolar.auth == "Bearer tok"
    dt.datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00"))
    polar.shutdown()
    polar.server_close()
