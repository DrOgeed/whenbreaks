"""whenbreaks [options] [pytest arguments]"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

from . import __version__, render
from .engine import Cannot, Engine
from .expr import to_us

EXAMPLES = """examples:
  whenbreaks                          scan the whole suite, five years ahead
  whenbreaks tests/test_billing.py    anything pytest accepts works here
  whenbreaks --years 10 --fail-within 180
  whenbreaks --from 2024-01-01        what would it have said back then?

exit status: 0 nothing breaks soon, 1 something breaks within --fail-within days, 2 could not scan
"""


def moment(text):
    t = dt.datetime.fromisoformat(text)
    return to_us(t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc))


def parser():
    p = argparse.ArgumentParser(prog="whenbreaks", description="Tells you the exact dates your pytest suite will start failing.",
                                epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--years", type=float, default=5, help="how far ahead to look (default 5)")
    p.add_argument("--fail-within", type=float, default=90, metavar="DAYS", help="exit 1 if a test breaks this soon (default 90)")
    p.add_argument("--from", dest="start", type=moment, metavar="DATE", help="pretend today is DATE")
    p.add_argument("--max-minutes", type=float, default=10, help="stop exploring after about this long (default 10)")
    p.add_argument("--max-runs", type=int, default=40, help="most pytest runs to spend exploring (default 40)")
    p.add_argument("--json", metavar="FILE", help="write the full report")
    p.add_argument("--markdown", metavar="FILE", help="write a summary for a pull request")
    p.add_argument("--calendar", metavar="FILE", help="write the dates as an .ics calendar")
    p.add_argument("--project", default=os.path.basename(os.getcwd()), help="name used in the calendar and when uploading")
    p.add_argument("--github", action="store_true", help="also print GitHub annotations")
    p.add_argument("--quiet", action="store_true", help="no progress messages")
    p.add_argument("--version", action="version", version="whenbreaks " + __version__)
    return p


def main(argv=None):
    opts, rest = parser().parse_known_args(argv)
    if rest and rest[0] == "--":
        rest = rest[1:]
    tty = sys.stderr.isatty()

    def log(msg):
        if not opts.quiet:
            print("  " + msg, file=sys.stderr, flush=True)
    log("looking %g years ahead" % opts.years)
    try:
        report = Engine(rest, ".", years=opts.years, now=opts.start, max_sessions=opts.max_runs, max_seconds=opts.max_minutes * 60, log=log).scan().report()
    except Cannot as exc:
        print("whenbreaks: " + str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    print(render.text(report, color=sys.stdout.isatty() and tty and "NO_COLOR" not in os.environ))
    for path, body in ((opts.json, lambda: json.dumps(report, indent=1)), (opts.markdown, lambda: render.markdown(report)),
                       (opts.calendar, lambda: render.ics(report, opts.project))):
        if path:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(body())
    if opts.github:
        print(render.annotations(report, opts.fail_within))
    if os.environ.get("WHENBREAKS_KEY"):
        from . import upload
        log(upload.send(report, opts.project))
    now = render.when(report["scanned_at"])
    return int(any(render.days_left(f, now) <= opts.fail_within for f in report["failures"]))


if __name__ == "__main__":
    sys.exit(main())
