"""Turns a report into something a person, a pull request or a calendar can use."""
from __future__ import annotations

import datetime as dt
import hashlib


def when(text):
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def days_left(failure, now):
    return (when(failure["starts"]) - now).total_seconds() / 86400


def groups(report):
    """Failures that share a moment and a cause are one problem."""
    out = {}
    for f in report["failures"]:
        cause = f["cause"] or {}
        out.setdefault((f["starts"], cause.get("site") or f["why"], f["pattern"]), []).append(f)
    return [v for _, v in sorted(out.items(), key=lambda kv: kv[0][0])]


def _in(days):
    if days < 1:
        return "today"
    if days < 60:
        return "in %d days" % round(days)
    return "in %d months" % round(days / 30.44) if days < 730 else "in %.1f years" % (days / 365.25)


def _date(f):
    t = when(f["starts"])
    zone = t.astimezone()
    if f["precision"] != "exact":
        return zone.strftime("%Y-%m-%d")
    return zone.strftime("%Y-%m-%d") if zone.strftime("%H%M%S") == "000000" else zone.strftime("%Y-%m-%d %H:%M:%S %Z")


def _site(site):
    head, _, tail = site.rpartition("site-packages/")
    return tail if head else site


def summary(r):
    n = len(r["failures"])
    ends = r["window"][1][:10]
    line = "%d of %d tests will start failing before %s" % (n, r["tests"], ends) if n else "No test will start failing before %s" % ends
    return line


def text(r, color=False, limit=6):
    def c(code, s):
        return "\033[%sm%s\033[0m" % (code, s) if color else s
    now = when(r["scanned_at"])
    out = [""]
    for g in groups(r):
        f = g[0]
        days = days_left(f, now)
        out.append("  %s  %s" % (c("1;31" if days < 90 else "1;33", _date(f)), c("2", "%s, %s" % (_in(days), f["pattern"]))))
        for x in g[:limit]:
            out.append("    " + x["test"])
        if len(g) > limit:
            out.append("    ... and %d more with the same cause" % (len(g) - limit))
        if f["cause"]:
            out.append(c("2", "    decided by  ") + f["cause"]["text"][:140])
            out.append(c("2", "    at          ") + _site(f["cause"]["site"]) + c("2", "  " + f["cause"]["code"][:100]))
        out.append(c("2", "    fails with  ") + f["why"][:160])
        if f["precision"] != "exact":
            out.append(c("2", "    precision   ") + f["precision"] + " (found by trying dates, not by tracing)")
        if f["confirmed"] is None:
            out.append(c("2", "    note        ") + "not reproduced yet: the run limit was reached")
        out.append("")
    out.append("  " + c("1", summary(r)))
    out.append("  %d tests read the clock. %d are settled for the whole window, %d were only checked on %d dates."
               % (r["read_clock"], r["proven"], r["sampled"], len(r["probe_dates"])))
    if r["cannot_move"]:
        out.append("  %d depend on something with its own clock (a server, another process), so nothing can be said about them." % len(r["cannot_move"]))
    if r["failing_today"]:
        out.append("  %d already fail today and were left out." % len(r["failing_today"]))
    for n in r["notes"][:5]:
        out.append("  note: " + n)
    out.append(c("2", "  %d pytest runs, %d seconds" % (r["sessions"], r["seconds"])))
    return "\n".join(out) + "\n"


def markdown(r):
    now = when(r["scanned_at"])
    out = ["### whenbreaks: " + summary(r), ""]
    if r["failures"]:
        out += ["| Starts failing | Tests | Decided by |", "|---|---|---|"]
        for g in groups(r):
            f = g[0]
            tests = "<br>".join("`%s`" % _md(x["test"]) for x in g[:4]) + ("<br>and %d more" % (len(g) - 4) if len(g) > 4 else "")
            cause = "`%s`<br>%s" % (_md(f["cause"]["text"][:120]), _md(_site(f["cause"]["site"]))) if f["cause"] else _md(f["why"][:120])
            out.append("| **%s**<br>%s, %s | %s | %s |" % (_date(f), _in(days_left(f, now)), f["pattern"], tests, cause))
        out.append("")
    out.append("%d tests read the clock: %d settled for the whole window, %d checked on %d dates only."
               % (r["read_clock"], r["proven"], r["sampled"], len(r["probe_dates"])))
    return "\n".join(out) + "\n"


def _md(s):
    return s.replace("|", "\\|").replace("`", "'").replace("\n", " ")


def annotations(r, within):
    """GitHub Actions workflow commands, shown next to the line in the diff."""
    now, out = when(r["scanned_at"]), []
    for g in groups(r):
        f = g[0]
        level = "error" if days_left(f, now) <= within else "warning"
        site = (f["cause"] or {}).get("site", "")
        where = ""
        if site and not site.startswith("/"):
            path, _, line = site.rpartition(":")
            where = " file=%s,line=%s" % (_prop(path), line)
        msg = "%s will fail from %s (%s)%s" % (g[0]["test"], _date(f), f["pattern"], " and %d more" % (len(g) - 1) if len(g) > 1 else "")
        out.append("::%s%s::%s" % (level, where, msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")))
    return "\n".join(out)


def _prop(s):
    return s.replace("%", "%25").replace(",", "%2C").replace(":", "%3A")


def ics(r, project="tests"):
    """One calendar entry per problem, with a reminder 30 days ahead."""
    def esc(s):
        return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    def fold(line):
        raw, out = line.encode(), []
        while len(raw) > 73:
            cut = 73
            while raw[cut] & 0xC0 == 0x80:
                cut -= 1
            out.append(raw[:cut].decode())
            raw = b" " + raw[cut:]
        return "\r\n".join(out + [raw.decode()])
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//whenbreaks//EN", "X-WR-CALNAME:" + esc(project + ": tests that will break")]
    for g in groups(r):
        f = g[0]
        uid = hashlib.sha256((project + f["starts"] + f["test"]).encode()).hexdigest()[:24]
        body = "\n".join(x["test"] for x in g[:20]) + ("\n\nDecided by: " + f["cause"]["text"] + "\n" + _site(f["cause"]["site"]) if f["cause"] else "")
        lines += ["BEGIN:VEVENT", "UID:%s@whenbreaks" % uid, "DTSTAMP:" + when(r["scanned_at"]).strftime("%Y%m%dT%H%M%SZ"),
                  "DTSTART:" + when(f["starts"]).strftime("%Y%m%dT%H%M%SZ"), "SUMMARY:" + esc("%s: %d test%s will start failing" % (project, len(g), "s" * (len(g) > 1))),
                  "DESCRIPTION:" + esc(body), "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-P30D", "DESCRIPTION:" + esc(project + " tests break in 30 days"),
                  "END:VALARM", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(map(fold, lines)) + "\r\n"
