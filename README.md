Full Name: Madhura Kulkarni
Email: 1272250689@mitwpu.edu.in
Video: https://drive.google.com/file/d/1XbBF25iwUFDXZn88EXfMSSKWU8EFn0vQ/view?usp=sharing
Run: python checker.py <path-to-data-pack-folder>

# Ridgeline weather network: data quality checker

Aeron Systems AI Research Engineer Intern assignment. A volunteer network of 8 weather stations sent six weeks of
10-minute data, GPS sentences and maintenance notes. `checker.py` reads the pack, finds the data problems, and writes
`flags.csv`. `report.pdf` answers the coordinator's two questions (which data to trust, where to send the technician).

Example (Windows CMD, from this folder): `python checker.py C:\path\to\ridgeline_data_pack`
It writes `flags.csv` into the folder you run it from. Warnings (for example bad GPS checksums) go to the screen only.

## Files

| File | What it is |
|---|---|
| `checker.py` | the checker (one file, pandas + numpy) |
| `flags.csv` | output for the supplied pack (17 flags) |
| `report.pdf` | one-page network health report for the coordinator |
| `DECISIONS.md` | answers to the five questions (my own words) |
| `tests/` | synthetic-pack generator and test script |
| `tools/make_report.py` | rebuilds `report.pdf` from `flags.csv` |
| `ai_logs/` | exports of my AI chats |

The data pack is **not** in this repository (assignment rule); `.gitignore` blocks it.

## Install

Python 3.10+ (tested on 3.12).
```
pip install -r requirements.txt
```
`reportlab` is only needed to rebuild the report, not to run the checker.

## Output format

`flags.csv` columns: `station_id, channel, start_utc, end_utc, issue, action, note`.
Times are `YYYY-MM-DD HH:MM` in UTC. `action` is `exclude`, `correct` or `keep`.
For clock errors, start/end are the *corrected* UTC times (the note gives the logged times).

## What each check does

The order matters: time-axis repairs run first, otherwise a station with a wrong clock looks "different" from its neighbours.

1. **Time axis.** Splits each file wherever time goes backwards or jumps more than an hour. A block that repeats earlier rows with identical values is a duplicate (`correct`: drop the copy). Otherwise the clock offset of each piece is taken from the GPS fixes (logger time minus GPS time, median over the piece). If there is no GPS, it falls back to data continuity after a backward jump, then to sunlight timing (centre of the day's sunlight vs astronomical solar noon). Offsets are `correct` (add/subtract the offset).
2. **Gaps and missing values.** Missing 10-minute rows or empty values, reported when they last 1 hour or more (`exclude`; never interpolated).
3. **Impossible values and spikes.** Outside physical limits, or far from the median of the neighbouring readings; known sensor error codes (-40, 85, -999, ...) are named in the issue (`exclude`).
4. **Humidity above 100 %.** Several hours above 100 % is impossible; the window is extended through readings pinned at exactly 100 (`exclude`).
5. **Stuck sensors.** The same value for 3 hours or more (temperature, pressure, wind, direction, humidity), ignoring calm wind and saturated humidity (`exclude`).
6. **Pressure step vs neighbours.** Station pressure minus the other stations' median, after removing each station's own median. A sudden step explaining more than half the variance and larger than 2 hPa is a swap or calibration jump. The side next to a maintenance note is treated as the changed side, otherwise the side further from standard-atmosphere pressure at the station's elevation. Stable noise -> `correct` with the offset, else `exclude`.
7. **Wind scale step.** Same idea on the log of wind speed relative to the neighbours; a sudden factor of 1.5 or more that still tracks the neighbours' weather is a different anemometer (`correct` with the factor).
8. **Temperature bias that grows with sunshine.** Daytime temperature difference to the neighbours, per 1000 W/m2 of sunshine, per day. A clear trend (R2 >= 0.4, change >= 2.5 C) is a shield or exposure problem; no safe correction (`exclude` from when the fit leaves the early baseline by 1.5 C).
9. **Rain vs neighbours.** No rain on days when the neighbours' median is 5 mm or more, and large single-interval "dumps" while neighbours are dry. A dump after a dry spell is linked into one blocked-then-released event (`exclude`; the note compares the total with the neighbours).
10. **Wind stuck at zero / sunlight zero by day** while neighbours are windy / sunny (`exclude`).
11. **"Keep" cases.** Humidity pinned at 100 % for 2 hours or more is `keep` only if other stations were also humid and rain fell; rain recorded mostly below freezing is `keep` only if its daily totals follow the neighbours' storms.
12. **Metadata vs GPS.** Median GPS position more than 1 km from `stations.csv`, or GPS altitude more than 100 m from the listed elevation (`correct`, use the GPS value).
13. **Maintenance notes.** Notes for the same station near a flagged window are quoted in the note. They are also used to decide which side of a step is the changed one. If no note matches, the flag says so.

Thresholds are constants at the top of `checker.py`. Nothing in the code refers to a particular station, date or value.

## Tests

```
python tests/test_checker.py
```
Builds a synthetic pack (different station ids, dates and coordinates, with known injected faults) in a temporary folder and
checks: the command line works, flags.csv lands in the working folder, exact columns, date format, allowed actions, each
injected fault is found, a healthy station is not flagged, and malformed or missing inputs (no GPS, no stations.csv, empty or garbage files,
bad timestamps, non-numeric values, missing folder) fail cleanly. To also run it on the real pack:
`set RIDGELINE_PACK=C:\path\to\ridgeline_data_pack` before running (Windows CMD).

## Assumptions

- The log's dates are local calendar dates. Times in the notes ("around 11 am") look like local time (about UTC-6): the S02 swap at "around 11 am" matches a step at 17:20 UTC, the S04 cleaning "around 10" matches 16:10-16:30 UTC. The checker only matches by date.
- "Neighbours" means all other stations. Stations differ in elevation and exposure, so comparisons use each station's own median as the baseline and look for changes, not absolute differences.
- A correction restores consistency with the station's own earlier behaviour. It does not prove the earlier readings were absolutely right.

## Known limitations

- Needs at least 4 stations for the neighbour comparisons (they are skipped with a warning otherwise).
- Only one pressure step and one wind step are looked for per station. A second step would be missed.
- Gradual drift is only detected for temperature (sunshine-dependent). Slow drift in other channels is not.
- Wind direction, GHI level and humidity level are not checked against neighbours (only for impossible values and stuck values).
- A step is placed to the hour (wind) or to the 10-minute jump (pressure). The real swap moment may be a few minutes earlier.
- The "keep" detector covers only two patterns (saturated humidity, sub-zero precipitation). Genuine extremes of other kinds are not reported.
- Only the first mismatch between GPS and `stations.csv` is reported; a station that moves mid-period is not detected.
- Bad GPS checksums and void fixes are counted and ignored for the clock and position checks, but not flagged (about 1-3 % per station here, scattered, no clusters).

## Not implemented

- Applying the corrections to produce a cleaned data set (the checker only reports; the notes say how to correct).
- Time zone detection for the maintenance log.
- Plots, a dashboard, or any machine-learning model: not needed for this task.
