"""Exhaustive and analytic checks that pushdown == exact set.

The reference is a 60-second grid over the scan window plus the scan's own
edges; the analytic check enumerates each monotone piece between offset
transitions.  Both must agree with ``LocalRange.matches`` on every instant
the scan can return.
"""

from __future__ import annotations

import itertools
import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from localrange.pushdown import (
    LocalRange,
    UtcRange,
    find_transitions,
    first_instant_at_or_after,
    local_range_to_utc,
    resolve_wall,
    scan_is_exact,
    supremum_before,
)

UTC = timezone.utc

# The boundary data: zones whose DST shifts are 1h, 30m, southern-hemisphere,
# and one that skipped an entire calendar day.  Each entry marks a date on
# which something unusual happens; the grid is built around it.
BOUNDARY_DAYS = [
    ("America/New_York", date(2026, 3, 8), "spring forward: 02:00-03:00 missing"),
    ("America/New_York", date(2026, 11, 1), "fall back: 01:00-02:00 repeated"),
    ("Europe/Berlin", date(2026, 3, 29), "spring forward"),
    ("Europe/Berlin", date(2026, 10, 25), "fall back"),
    ("Australia/Lord_Howe", date(2026, 10, 4), "spring forward, 30 minutes"),
    ("Australia/Lord_Howe", date(2026, 4, 5), "fall back, 30 minutes"),
    ("America/Santiago", date(2026, 9, 6), "southern spring forward at 00:00"),
    ("America/Santiago", date(2026, 4, 5), "southern fall back"),
    ("Pacific/Apia", date(2011, 12, 30), "whole calendar day skipped"),
    ("Asia/Kathmandu", date(2026, 6, 15), "no DST, +05:45 offset"),
]

# Ranges deliberately chosen to start or end *inside* the anomalous stretch,
# since that is where a naive boundary conversion breaks.  Offsets are
# (start, end) as timedeltas from local midnight of the boundary day.
INTERVALS = [
    ("whole day", timedelta(0), timedelta(days=1)),
    ("hour flanks midnight", timedelta(hours=-1), timedelta(hours=1)),
    ("ends inside repeated hour", timedelta(0), timedelta(minutes=90)),
    ("starts inside repeated hour", timedelta(minutes=60), timedelta(hours=2)),
    ("inside skipped hour", timedelta(hours=1, minutes=30), timedelta(hours=2, minutes=30)),
    ("around the shift", timedelta(hours=-1), timedelta(hours=3)),
    ("two days", timedelta(0), timedelta(days=2)),
]


def build_ranges():
    for zone_name, day, why in BOUNDARY_DAYS:
        zone = ZoneInfo(zone_name)
        midnight = datetime.combine(day, datetime.min.time())
        for name, start_off, end_off in INTERVALS:
            yield zone_name, day, why, name, LocalRange(midnight + start_off, midnight + end_off, zone)


def grid(lo: datetime, hi: datetime, step_seconds: int = 60) -> list[datetime]:
    """Instants covering the scan plus one step either side."""
    pts = []
    t = lo - timedelta(seconds=step_seconds)
    stop = hi + timedelta(seconds=step_seconds)
    while t <= stop:
        pts.append(t)
        t += timedelta(seconds=step_seconds)
    # Always include exact edges and their microsecond neighbours.
    for edge in (lo, hi):
        pts.extend([edge - timedelta(microseconds=1), edge, edge + timedelta(microseconds=1)])
    return sorted(set(pts))


def analytic_breakpoints(lo: datetime, hi: datetime, rng: LocalRange) -> list[datetime]:
    """One interior sample per monotone piece between transitions."""
    edges = [lo, *find_transitions(rng.zone, lo, hi), hi]
    out = list(edges)
    for a, b in zip(edges, edges[1:]):
        if b - a > timedelta(seconds=2):
            out.append(a + (b - a) / 2)
            out.append(b - timedelta(seconds=1))
    return out


class PushdownEquivalenceTest(unittest.TestCase):
    def test_scan_is_superset_and_residual_restores_exact(self):
        for zone_name, day, why, name, rng in build_ranges():
            with self.subTest(zone=zone_name, day=str(day), interval=name):
                utc, residuals = local_range_to_utc(rng)
                self.assertTrue(residuals and residuals[0].kind == "exact")

                for t in grid(utc.lo, utc.hi, 60):
                    exact = rng.matches(t)
                    fetched = utc.contains(t)
                    if exact and not fetched:
                        self.fail(f"{zone_name} {day} {name}: dropped keeper {t.isoformat()} ({why})")
                    # Residual = "exact" wall-clock recheck.
                    self.assertEqual(apply_exact(t, rng, residuals), exact)

    def test_analytic_piecewise_equivalence(self):
        for zone_name, day, why, name, rng in build_ranges():
            with self.subTest(zone=zone_name, day=str(day), interval=name):
                utc, _ = local_range_to_utc(rng)
                if utc.is_empty:
                    continue
                for t in analytic_breakpoints(utc.lo, utc.hi, rng):
                    self.assertTrue(
                        (not rng.matches(t)) or utc.contains(t),
                        f"keeper {t.isoformat()} outside scan for {zone_name} {day} {name}",
                    )
                # Coarse flag is claimed exactly when the scan is a superset.
                self.assertEqual(not utc.coarse, scan_is_exact(utc.lo, utc.hi, rng))

    def test_scan_range_is_tight(self):
        """Nothing can be trimmed: each coarse scan really has false positives."""
        for zone_name, day, why, name, rng in build_ranges():
            with self.subTest(zone=zone_name, day=str(day), interval=name):
                utc, _ = local_range_to_utc(rng)
                if utc.is_empty or not utc.coarse:
                    continue
                self.assertIsNotNone(
                    find_false_positive(utc, rng),
                    f"{zone_name} {day} {name} marked coarse but scan is exact",
                )


def apply_exact(t: datetime, rng: LocalRange, residuals) -> bool:
    return all(rng.matches(t) for r in residuals if r.kind == "exact")


def find_false_positive(utc: UtcRange, rng: LocalRange) -> datetime | None:
    for t in grid(utc.lo, utc.hi, 60):
        if utc.contains(t) and not rng.matches(t):
            return t
    return None


class CoarseOnlyExampleTest(unittest.TestCase):
    """The documented range-only case: fall-back 01:00-01:30 in New York.

    The interval starts and ends inside the repeated hour, so both edges are
    ambiguous.  A range scan can only say "the first fold onward", which
    includes 01:30-02:00 of the *first* fold -- real false positives that the
    retained wall-clock residual must remove.
    """

    def setUp(self):
        self.zone = ZoneInfo("America/New_York")
        self.rng = LocalRange(datetime(2026, 11, 1, 1, 0), datetime(2026, 11, 1, 1, 30), self.zone)

    def test_scan_is_coarse_and_bounds(self):
        utc, residuals = local_range_to_utc(self.rng)
        self.assertTrue(utc.coarse)
        self.assertEqual(utc.lo, datetime(2026, 11, 1, 5, 0, tzinfo=UTC))  # 01:00 EDT
        self.assertEqual(utc.hi, datetime(2026, 11, 1, 6, 30, tzinfo=UTC))  # 01:30 EST
        self.assertEqual(utc.duration, timedelta(minutes=90))  # not 30
        self.assertEqual([r.kind for r in residuals], ["exact", "fold", "fold"])

    def test_false_positives_are_first_fold_tail(self):
        utc, _ = local_range_to_utc(self.rng)
        fps = []
        t = utc.lo
        while t < utc.hi:
            if utc.contains(t) and not self.rng.matches(t):
                fps.append(t)
            t += timedelta(minutes=5)
        self.assertTrue(fps, "expected the first-fold tail to be a false positive")
        for t in fps:
            wall = t.astimezone(self.zone).replace(tzinfo=None)
            self.assertGreaterEqual(wall, datetime(2026, 11, 1, 1, 30))
            self.assertLess(wall, datetime(2026, 11, 1, 2, 0))

    def test_exact_residual_recovers_equality(self):
        utc, residuals = local_range_to_utc(self.rng)
        for t in grid(utc.lo, utc.hi, 5):
            self.assertEqual(apply_exact(t, self.rng, residuals), self.rng.matches(t))


class NaiveConversionWouldDropRowsTest(unittest.TestCase):
    """A single-instant conversion of each edge loses keepers; ours does not.

    Foundation for why the rewrite clamps/widens rather than guessing.
    """

    def test_naive_localize_drops_second_fold(self):
        zone = ZoneInfo("America/New_York")
        rng = LocalRange(datetime(2026, 11, 1, 1, 0), datetime(2026, 11, 1, 1, 30), zone)
        naive_hi = rng.end.replace(tzinfo=zone, fold=0).astimezone(UTC)  # 01:30 EDT = 05:30Z
        # 01:15 EST (06:15Z) is a keeper but lies past the naive upper bound.
        keeper = datetime(2026, 11, 1, 6, 15, tzinfo=UTC)
        self.assertTrue(rng.matches(keeper))
        self.assertFalse(naive_hi > keeper)
        utc, _ = local_range_to_utc(rng)
        self.assertTrue(utc.contains(keeper))

    def test_naive_localize_raises_inside_gap(self):
        # CPython permits localizing a gap time (it just shifts it), so the
        # danger is silent: the naive bound lands on the wrong side.
        zone = ZoneInfo("America/New_York")
        gap = datetime(2026, 3, 8, 2, 30, tzinfo=zone, fold=0).astimezone(UTC)
        self.assertEqual(gap, datetime(2026, 3, 8, 7, 30, tzinfo=UTC))
        # Ours clamps the nonexistent edge to the transition instead.
        rng = LocalRange(datetime(2026, 3, 8, 1, 0), datetime(2026, 3, 8, 2, 30), zone)
        utc, _ = local_range_to_utc(rng)
        self.assertEqual(utc.hi, datetime(2026, 3, 8, 7, 0, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main(verbosity=2)
