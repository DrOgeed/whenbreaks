# whenbreaks

**Tells you the exact dates your pytest suite will start failing.**

Some tests pass today and will fail on a date nobody has noticed: a fixture that expires, a certificate, a leap day, a `2027` typed into a test in 2024. Then one morning CI is red, nobody changed anything, and every pull request is blocked.

```console
$ whenbreaks

  2027-03-01 00:00:00 UTC  in 2 months, from then on
    test_shop.py::test_coupon
    decided by  now < 2027-03-01 00:00:00+00:00
    at          shop.py:5  return datetime.now(timezone.utc) < expiry
    fails with  assert False  (test_shop.py:4)

  2028-02-29  in 14 months, until 2028-03-01 00:00 UTC
    test_shop.py::test_renewal
    decided by  now.date().replace(year=now.date().year + 1) is valid
    at          shop.py:8  return d.replace(year=d.year + 1)
    fails with  ValueError: day is out of range for month  (shop.py:8)
```

## How it differs from moving the clock

The usual way to look for these is to run the tests again with the clock set to some future date. That only answers for the dates you try, and it does not say when the trouble starts or why.

whenbreaks runs each test with a clock whose values remember where they came from. `datetime.now()` returns a normal datetime that also carries the formula that produced it, and the formula follows the value through arithmetic, `.year`, `strftime`, f-strings, dateutil and so on. Every comparison made with such a value is a place where the date could change the outcome, and whenbreaks solves for the moment it does. One run then covers every date on which all those comparisons come out the same. It runs the test again only for dates not covered yet.

Before a failure is reported it is reproduced with tracing switched off: the test has to pass before the predicted moment and fail just after it. If that does not happen, it is not reported.

## Does it work?

Each version below was scanned with the clock set to its release date, so hindsight cannot help. The known dates were reported by Debian and openSUSE developers, who found them by rebuilding packages with the system clock moved years ahead.

| Project | Scanned as of | Known to break | whenbreaks says | Tests affected |
|---|---|---|---|---|
| python-pskc 1.2 | 2022-09-12 | [2026-05-31](https://bugs.debian.org/1078639) | 2026-05-31 00:00:00 UTC | 1 of 21 |
| python-dateutil 2.9.0 | 2024-03-01 | [2027](https://bugs.debian.org/1078638) | 2027-01-01 00:00:00 UTC | 1 of 2095 |
| aiohttp 3.13.2 | 2025-10-28 | [2027-05-31](https://github.com/aio-libs/aiohttp/pull/12088) | 2027-05-31 10:00:00 UTC | 1 of 509 (three test files) |
| aioquic 1.2.0 | 2024-07-06 | [2028-07-07](https://github.com/aiortc/aioquic/issues/557) | 2028-07-07 14:23:16 UTC | 80 of 466 |

One more, found in a current release: 28 of the 167 tests in tuf 7.0.1 stop working on 2030-01-01 00:00:00 UTC, when the signed metadata in its test data expires. (A [pull request](https://github.com/theupdateframework/python-tuf/pull/3058) proposes signing it again until 2050.)

`python benchmarks/backtest.py` repeats this.

The solver is also checked against brute force. `tests/truth.py` writes random date-handling programs, predicts on which dates each behaves the same, then runs them at random moments and right at the predicted edges. 3,000 programs in three time zones gave 400,545 comparisons and no wrong prediction. (137 programs were skipped because the solver itself said it was not certain.)

## Use

Python 3.9 or newer, pytest, no other dependencies. Install it next to your project:

```console
pip install git+https://github.com/DrOgeed/whenbreaks
whenbreaks                          # whole suite, five years ahead
whenbreaks tests/test_billing.py    # anything pytest accepts
whenbreaks --years 10 --calendar breaks.ics
whenbreaks --from 2024-01-01        # what would it have said back then?
```

The exit status is 1 when something breaks within 90 days (`--fail-within`), 0 when not, 2 when the scan could not run. `whenbreaks --help` lists the rest.

In GitHub Actions, once a week is plenty:

```yaml
on:
  schedule: [{ cron: "17 5 * * 1" }]
jobs:
  whenbreaks:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.13" }
      - run: pip install -e . -r requirements-dev.txt
      - uses: DrOgeed/whenbreaks@main
        with: { args: "tests", fail-within: "90" }
```

## Reading the last lines

```
  88 tests read the clock. 72 are settled for the whole window, 16 were only checked on 5 dates.
```

*Settled* means every time-dependent decision was solved exactly over the whole window. *Only checked on 5 dates* means the tracer lost sight of a clock value somewhere, so those tests were run on New Year's Day, 29 February, a 31st, a weekend and the last day instead. The JSON report gives the reason for each.

## What it cannot see

- Clocks outside Python: another process, a database's `now()`, a server, certificate checks made inside OpenSSL. Tests that depend on them are listed as such when they are recognised.
- numpy and pandas reading the clock themselves (`pd.Timestamp.now()`). `datetime.now()` passed to pandas falls back to checking dates.
- Behaviour that depends on minutes or seconds, and races within one second. These are not about dates.
- Values that pass through a file, JSON or a database lose their formula. whenbreaks recognises most of them because they move along with the clock, and then checks dates instead.
- The hour that repeats when daylight saving time ends.
- pytest-xdist and random ordering are switched off during a scan. Only pytest is supported.

## Licence

Free for personal, research, educational and other noncommercial use under the [PolyForm Noncommercial License](LICENSE.md). Using it in or for a business needs a paid licence: see [COMMERCIAL.md](COMMERCIAL.md).
