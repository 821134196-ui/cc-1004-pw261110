# Local calendar time -> UTC scan range

A pushdown rule for storage-layer pruning. Input: a half-open **local wall
clock** interval `[start, end)` in an IANA zone. Output: a half-open **UTC
instant** range `[lo, hi)` for the scan, plus the filters that must still run.

```
{ t : start <= wall(t) < end }   ⊆   { t : lo <= t < hi }
```

The inclusion is the contract. It is guaranteed for every zone, including
DST gaps, DST folds, 30-minute shifts, and skipped calendar days. Equality is
guaranteed only when `UtcRange.coarse is False`; otherwise the residual
wall-clock filter on the returned rows restores it.

## Why each boundary needs a rule

`start` and `end` are not instants. They are wall clocks, and a wall clock
can map to zero, one, or two instants:

| wall time | instants | rule for the lower edge | rule for the upper edge |
|---|---|---|---|
| ordinary | 1 | that instant | that instant |
| repeated (fall back) | 2 | **first** occurrence | **last** occurrence |
| nonexistent (spring forward) | 0 | **transition instant** | **transition instant** |

The asymmetry on repeated times is not arbitrary. Lower edge: every instant
before the first occurrence is below `start`, so the first occurrence is the
true minimum. Upper edge: within the repeated hour the *second* occurrence is
the last instant still below `end`, so taking the first would drop keepers.

A naive `start.replace(tzinfo=zone).astimezone(UTC)` uses `fold=0` for both
edges. On a fall-back day that silently drops up to one repeated-hour's worth
of rows (`NaiveConversionWouldDropRowsTest`). On a gap it silently lands on
the wrong side rather than raising.

## Bucket duration is data, not arithmetic

`LocalRange.of_day(...)` therefore produces scan windows of:

| zone / day | scan window |
|---|---|
| America/New_York 2026-03-08 | 23h |
| America/New_York 2026-11-01 | 25h |
| Australia/Lord_Howe 2026-10-04 | 23.5h |
| Australia/Lord_Howe 2026-04-05 | 24.5h |
| America/Santiago 2026-09-06 | 23h |
| Pacific/Apia 2011-12-30 | 0h (day skipped) |
| Asia/Kathmandu any day | 24h (+05:45) |

Never derive `hi` as `start + 24h`: on a fall-back day that truncates the
last hour of local calendar data.

## Range-only (coarse) example

America/New_York, local `[2026-11-01 01:00, 01:30)` — both edges inside the
repeated hour:

```
scan  = [2026-11-01T05:00Z, 2026-11-01T06:30Z)   # 90 minutes, not 30
coarse= True
```

Both edges are ambiguous: the lower edge takes the first 01:00 (EDT) and the
upper edge the second 01:30 (EST). Any single UTC interval matching 01:00–01:30
on *both* sides of the fold must also contain the first fold's 01:30–02:00.
Those 30 minutes are returned by the scan and rejected by the residual:

```
2026-11-01T05:30Z..06:00Z  ->  wall 01:30..02:00 EDT   # false positives
2026-11-01T06:00Z..06:30Z  ->  wall 01:00..01:30 EST   # real keepers
```

The same happens for any interval that only crosses the beginning or end of
a gap/fold. Wide, ordinary ranges are `coarse=False` and exact.

## Residuals kept after the scan

`local_range_to_utc` always returns at least one `ResidualFilter`:

1. **`exact`** — the original `start <= wall(t) < end` recheck. Always
   present; it is what turns a coarse superset back into an exact set. Keep it
   as the normal post-scan predicate — do not try to translate it into a
   second UTC range, which is the same problem again.
2. **`fold`** — informational record of which occurrence an ambiguous edge
   used, for logging/tests. No extra predicate is needed: the scan covers both
   occurrences and `exact` removes the wrong one.
3. **`gap`** — informational record that an edge was nonexistent and clamped
   to the transition. A local interval entirely inside a gap is returned as an
   **empty** scan (`lo == hi`), which is exact, not coarse.

Nothing is silently dropped: if a zone were pathological enough that the
upper bound could be exceeded later (wall clock re-entering the interval at a
distant backward transition), the rewrite raises instead of pruning live
rows.

## Tests

```
python3 -m unittest discover -s tests -t .
```

The grid is the same boundary data for every check: 2026 DST transitions in
New York / Berlin / Lord Howe / Santiago, the Apia day skip, and a
no-DST +05:45 zone. For each of ~70 (zone, day, interval) combinations:

- `test_scan_is_superset_and_residual_restores_exact` — 60s grid plus
  microsecond neighbours of both edges: no keeper outside the scan, and
  residual output equals `LocalRange.matches` exactly.
- `test_analytic_piecewise_equivalence` — enumerates each monotone piece
  between offset transitions and confirms keepers and the `coarse` claim.
- `test_scan_range_is_tight` — every `coarse=True` range really has a false
  positive, so the flag is not lying.

## Files

- `localrange/pushdown.py` — the rewrite, `LocalRange`, `UtcRange`,
  `ResidualFilter`.
- `tests/test_pushdown.py` — equivalence, tightness, the coarse-only example,
  and the naive-conversion regressions.

## Known limits

- One local interval may still need splitting by the caller if it spans
  more than one offset transition in a pathological zone; the rewrite raises
  rather than guessing there.
- Historical sub-minute offsets from very old tz data are not exercised; the
  transition finder bisects to microseconds, so they should be fine.
- `zoneinfo` needs a system tz database; on stripped containers add the
  `tzdata` package.
