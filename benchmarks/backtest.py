"""Replays documented date failures from the day each version was released.

    python benchmarks/backtest.py [name ...]        needs uv and network access

For every case the clock is set to the release date, so the answer cannot
come from hindsight. "Known" is what Debian and openSUSE developers reported
after rebuilding with the system clock moved. For tuf it is the expiry date
written in the project's own test data.
"""
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES = {
    "python-pskc": dict(version="1.2", since="2022-09-12", years=6, tz="Europe/Amsterdam", known="2026-05-31", tests=1,
                        deps=["cryptography<39", "lxml", "signxml"], args=["tests", "--doctest-glob=*.doctest"],
                        source="https://bugs.debian.org/1078639"),
    "python-dateutil": dict(version="2.9.0", since="2024-03-01", years=6, known="2027", tests=1,
                            deps=["pytest<9", "pytest-cov", "freezegun", "hypothesis"], args=["tests"], source="https://bugs.debian.org/1078638"),
    "aioquic": dict(version="1.2.0", since="2024-07-06", years=6, known="2028-07-07", tests=80, deps=["pytest<9"], args=["tests"],
                    source="https://github.com/aiortc/aioquic/issues/557"),
    "aiohttp": dict(version="3.13.2", since="2025-10-28", years=4, known="2027-05-31", tests=1,
                    deps=["pytest<9", "pytest-mock", "pytest-cov", "pytest-xdist", "pytest-codspeed", "freezegun", "trustme", "re-assert", "proxy.py",
                          "isal", "zlib-ng", "blockbuster", "python-on-whales", "brotli", "aiodns"],
                    args=["tests/test_cookiejar.py", "tests/test_cookie_helpers.py", "tests/test_client_functional.py"],
                    source="https://github.com/aio-libs/aiohttp/pull/12088"),
    "tuf": dict(version="7.0.1", since="2026-09-02", years=5, known="2030-01-01", tests=28, deps=["requests", "cryptography"], args=["tests"],
                source="https://github.com/theupdateframework/python-tuf/pull/3058"),
}


def main(names):
    ok = True
    print("| Project | Scanned as of | Known to break | Predicted | Tests | |\n|---|---|---|---|---|---|")
    for name in names or CASES:
        c = CASES[name]
        with tempfile.TemporaryDirectory() as tmp:
            with urllib.request.urlopen("https://pypi.org/pypi/%s/%s/json" % (name, c["version"])) as r:
                url = next(u["url"] for u in json.load(r)["urls"] if u["packagetype"] == "sdist")
            archive, src, venv = (os.path.join(tmp, x) for x in ("a.tgz", "src", "venv"))
            urllib.request.urlretrieve(url, archive)
            with tarfile.open(archive) as t:
                t.extractall(src, filter="data")
            src = os.path.join(src, os.listdir(src)[0])
            py = os.path.join(venv, "bin", "python")
            subprocess.run(["uv", "venv", "-q", "--python", "3.12", venv], check=True)
            subprocess.run(["uv", "pip", "install", "-q", "--python", py, "pytest", ROOT, src, *c["deps"]], check=True)
            out = os.path.join(tmp, "r.json")
            subprocess.run([py, "-m", "whenbreaks", "--quiet", "--from", c["since"], "--years", str(c["years"]), "--json", out, *c["args"]],
                           cwd=src, env=dict(os.environ, TZ=c.get("tz", "UTC")), stdout=subprocess.DEVNULL)
            with open(out) as fh:
                report = json.load(fh)
        found = sorted({f["starts"] for f in report["failures"]})
        hit = len(found) == 1 and found[0].startswith(c["known"]) and len(report["failures"]) == c["tests"] and all(f["confirmed"] for f in report["failures"])
        ok &= hit
        print("| %s %s | %s | [%s](%s) | %s | %d of %d | %s |" % (name, c["version"], c["since"], c["known"], c["source"], ", ".join(found) or "nothing",
              len(report["failures"]), report["tests"], "match" if hit else "DIFFERS"), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
