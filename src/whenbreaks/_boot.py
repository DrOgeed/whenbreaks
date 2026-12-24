"""Child process: move the clock, then hand over to pytest."""
import json
import os
import sys


def main():
    with open(sys.argv[1]) as fh:
        job = json.load(fh)
    from whenbreaks import clock
    clock.install(job["mode"], job["at"], (job["lo"], job["hi"]))
    from whenbreaks import instrument
    if job["mode"] == "trace":
        instrument.install(job["root"])
    else:
        instrument.watch(job["root"])
    import pytest

    from whenbreaks.plugin import Plugin, freezegun_guard, time_machine_guard
    plugin = Plugin(job)  # first: from here on, clock reads are recorded
    freezegun_guard()
    time_machine_guard()
    sys.path.insert(0, os.getcwd())  # what "python -m pytest" does
    sys.exit(pytest.main(job["args"], plugins=[plugin]))


if __name__ == "__main__":
    main()
