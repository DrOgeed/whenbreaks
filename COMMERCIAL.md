# Commercial use

The licence in this repository covers noncommercial use only. A company that wants to run whenbreaks, on its own machines or in its CI, needs a commercial licence.

Commercial use is billed by usage. The unit is one test that reads the clock, counted once per scan. Tests that never look at the date are free, and so is repeating a scan for the same CI run.

To get a key, a price or an evaluation period, write to ogetoedwin3@gmail.com and say roughly how many tests you have and how often you would scan.

With a key, set two variables in CI and every scan is metered, kept, and added to a private calendar feed of upcoming failures:

```yaml
- uses: DrOgeed/whenbreaks@main
  with:
    key: ${{ secrets.WHENBREAKS_KEY }}
    url: ${{ vars.WHENBREAKS_URL }}
```

What is sent: test names, dates, file and line, and the time comparison (for example `now < 2027-03-01`). Source lines and assertion messages are not sent.
