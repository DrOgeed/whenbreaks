"""Sends a finished scan to a whenbreaks server.

Only test names, dates, file:line and the time comparison leave the machine.
Source lines and assertion messages stay behind.
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
import uuid


MOST = 1000  # failures sent, soonest first


def scan_id(project):
    """The same CI attempt always gets the same id, so a retry is free."""
    run = os.environ.get("GITHUB_RUN_ID") or os.environ.get("CI_PIPELINE_ID") or os.environ.get("BUILD_ID")
    if not run:
        return uuid.uuid4().hex
    parts = [project, run, os.environ.get("GITHUB_JOB", ""), os.environ.get("WHENBREAKS_SCAN", "")]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def payload(report, project):
    keep = ("starts", "pattern", "precision", "confirmed", "test")
    failures = [dict({k: f[k] for k in keep}, cause=f["cause"] and {"site": f["cause"]["site"], "text": f["cause"]["text"][:200]})
                for f in report["failures"][:MOST]]
    return {"scan_id": scan_id(project), "project": project, "scanned_at": report["scanned_at"], "window": report["window"],
            "read_clock": report["read_clock"], "proven": report["proven"], "sampled": report["sampled"], "failures": failures}


def send(report, project):
    url = os.environ.get("WHENBREAKS_URL", "").rstrip("/")
    if not url:
        return "WHENBREAKS_KEY is set but WHENBREAKS_URL is not, so nothing was uploaded"
    if not url.startswith("https://") and not url.startswith(("http://127.0.0.1", "http://localhost")):
        return "not uploaded: WHENBREAKS_URL must use https"
    req = urllib.request.Request(url + "/v1/scans", json.dumps(payload(report, project)).encode(), method="POST", headers={
        "Authorization": "Bearer " + os.environ["WHENBREAKS_KEY"], "Content-Type": "application/json", "User-Agent": "whenbreaks"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            out = json.load(r)
        return "uploaded; %d tests metered, %d this month" % (out["metered"], out["month_total"])
    except urllib.error.HTTPError as e:
        return "upload refused (%d): %s" % (e.code, e.read(300).decode("utf-8", "replace"))
    except (OSError, ValueError) as e:  # a billing hiccup must never fail a build
        return "upload failed: %s" % e
