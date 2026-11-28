"""Rewrite a local-calendar-time predicate into a coarse UTC scan range.

The rewrite is a *pushdown* for storage-layer pruning: SQL
``WHERE created_at >= ? AND created_at < ?``, a Parquet row-group filter, an
LSM key-range, etc.  It must never drop a row the original local-time
filter would keep, so any boundary that is not uniquely well defined is
widened conservatively instead of guessed, and the exact predicate is kept
as a residual.

Regimes covered:

* ordinary day             -> 24h UTC window
* spring-forward day       -> 23h (23.5h / 22h in other zones)
* fall-back day            -> 25h (24.5h in other zones)
* skipped calendar day     -> empty window (Pacific/Apia, 2011-12-30)
* nonexistent wall time    -> gap: clamp the edge to the transition instant
* repeated wall time       -> fold: widen to the union of both occurrences

Storage timestamps are absolute instants in UTC.  A "local" datetime is not
a stored value; it is the user's wall clock, and mapping it to UTC is
exactly the operation performed here.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, time, timedelta, timezone, tzinfo

UTC = timezone.utc


@dataclasses.dataclass(frozen=True)
class LocalRange:
    """Half-open local-calendar interval ``[start, end)``.

    ``start`` / ``end`` are naive datetimes read in ``zone``.  Naive is the
    point: a wall time such as 2026-03-08 02:30 in America/New_York does
    not name an instant, and pretending otherwise is the bug this module
    exists to avoid.
    """

    start: datetime
    end: datetime
    zone: tzinfo
    label: str = ""

    def __post_init__(self) -> None:
        if self.start.tzinfo is not None or self.end.tzinfo is not None:
            raise ValueError("LocalRange bounds must be naive wall times")
        if self.start >= self.end:
            raise ValueError("LocalRange must be non-empty and increasing")

    @classmethod
    def of_day(cls, day: date, zone: tzinfo) -> "LocalRange":
        return cls(datetime.combine(day, time()), datetime.combine(day, time()) + timedelta(days=1), zone)

    def wall_of(self, instant: datetime) -> datetime:
        """Wall clock shown by a stored UTC ``instant``."""
        return instant.astimezone(self.zone).replace(tzinfo=None)

    def matches(self, instant: datetime) -> bool:
        """Ground truth: the original local-calendar predicate."""
        return self.start <= self.wall_of(instant) < self.end


@dataclasses.dataclass(frozen=True)
class UtcRange:
    """The single half-open UTC interval handed to the storage layer."""

    lo: datetime
    hi: datetime
    #: True when [lo, hi) is a strict superset of the exact set, i.e. the
    #: residuals have real work to do.  False means the scan is exact.
    coarse: bool

    def contains(self, instant: datetime) -> bool:
        return self.lo <= instant < self.hi

    @property
    def duration(self) -> timedelta:
        return self.hi - self.lo

    @property
    def is_empty(self) -> bool:
        return self.lo >= self.hi


@dataclasses.dataclass(frozen=True)
class ResidualFilter:
    """A predicate the scan cannot express, kept for post-scan filtering.

    ``kind``:
      * ``"exact"`` -- the original wall-clock comparison.  Always emitted.
        It alone restores exactness on any scan that is a superset.
      * ``"fold"``  -- records which occurrence of a repeated wall time was
        chosen for an edge (informational; the scan already covers both
        occurrences and ``"exact"`` removes the wrong one).
      * ``"gap"``   -- records that an edge fell in a nonexistent stretch
        and was clamped to the transition (informational).
    """

    kind: str
    description: str
    lower: datetime | None = None
    upper: datetime | None = None


# --------------------------------------------------------------------------
# offset transitions
# --------------------------------------------------------------------------


def offset_at(instant: datetime, zone: tzinfo) -> timedelta:
    return instant.astimezone(zone).utcoffset()


def find_transitions(zone: tzinfo, lo: datetime, hi: datetime) -> list[datetime]:
    """UTC instants in ``[lo, hi)`` where ``zone``'s offset changes.

    Hour-granularity scan plus bisection: IANA transitions sit on whole
    seconds and offsets are at worst minute-granular.  No tz database
    library beyond stdlib ``zoneinfo`` is required.
    """
    out: list[datetime] = []
    probe = lo
    current = offset_at(probe, zone)
    step = timedelta(hours=1)
    while probe < hi:
        nxt = min(probe + step, hi)
        nxt_offset = offset_at(nxt, zone)
        if nxt_offset != current:
            a, b = probe, nxt
            while b - a > timedelta(microseconds=1):
                mid = a + (b - a) / 2
                if offset_at(mid, zone) == current:
                    a = mid
                else:
                    b = mid
            out.append(b)
            current = nxt_offset
            probe = b
        else:
            probe = nxt
    return out


# --------------------------------------------------------------------------
# wall time -> instant(s)
# --------------------------------------------------------------------------


def _instant_of(wall: datetime, zone: tzinfo) -> datetime:
    return wall.replace(tzinfo=zone).astimezone(UTC)


@dataclasses.dataclass(frozen=True)
class WallTime:
    """How a naive wall time resolves to instants in a zone."""

    wall: datetime
    instants: tuple[datetime, ...]  # 1 normally, 2 in a fold, 0 in a gap
    kind: str  # "normal" | "ambiguous" | "nonexistent"
    #: Gap: the offset transition instant.  Ambiguous: the transition that
    #: ends the first occurrence of ``wall``.  Normal: None.
    transition: datetime | None = None


def resolve_wall(wall: datetime, zone: tzinfo, search_days: int = 4) -> WallTime:
    """Resolve a naive wall time to zero, one, or two UTC instants.

    Uses the round-trip check: localize, convert to UTC, convert back,
    compare wall clocks.  In a gap *both* folds fail the check, which is how
    ``zoneinfo`` signals "this time does not exist"; the transition is then
    located to supply the only sane representative.
    """
    candidates: list[datetime] = []
    for fold in (0, 1):
        utc = _instant_of(wall.replace(fold=fold), zone)
        if utc.astimezone(zone).replace(tzinfo=None) == wall and utc not in candidates:
            candidates.append(utc)
    candidates.sort()
    if len(candidates) == 2:
        return WallTime(wall, tuple(candidates), "ambiguous", candidates[1])
    if len(candidates) == 1:
        return WallTime(wall, tuple(candidates), "normal", None)

    ref = wall.replace(tzinfo=UTC)
    for transition in find_transitions(zone, ref - timedelta(days=search_days), ref + timedelta(days=search_days)):
        before = transition - timedelta(microseconds=1)
        w_before = before.astimezone(zone).replace(tzinfo=None)
        w_after = transition.astimezone(zone).replace(tzinfo=None)
        if w_before < wall < w_after:
            return WallTime(wall, (), "nonexistent", transition)
    raise RuntimeError(f"could not classify wall time {wall!r} in {zone!r}")


# --------------------------------------------------------------------------
# the rewrite
# --------------------------------------------------------------------------


def first_instant_at_or_after(wall: datetime, zone: tzinfo) -> datetime:
    """Earliest UTC instant whose wall clock is >= ``wall``.

    normal      -> the unique instant
    ambiguous   -> the first occurrence (everything before it is < wall)
    nonexistent -> the transition (wall jumps over ``wall`` there)
    """
    w = resolve_wall(wall, zone)
    if w.kind == "normal":
        return w.instants[0]
    if w.kind == "ambiguous":
        return w.instants[0]
    return w.transition


def supremum_before(wall: datetime, zone: tzinfo) -> datetime:
    """Least UTC instant >= every instant whose wall clock is < ``wall``.

    Used as a half-open upper bound: scanning up to this instant includes
    every keeper and excludes at least ``wall`` itself.

    normal      -> the unique instant
    ambiguous   -> the second occurrence (the last stretch below ``wall``)
    nonexistent -> the transition
    """
    w = resolve_wall(wall, zone)
    if w.kind == "normal":
        return w.instants[0]
    if w.kind == "ambiguous":
        return w.instants[-1]
    return w.transition


def scan_is_exact(lo: datetime, hi: datetime, rng: LocalRange) -> bool:
    """Whether ``[lo, hi)`` contains exactly the instants ``rng`` accepts.

    Between offset transitions the wall clock advances at 1s/s, so it is
    monotonic on each piece and its image is the closed interval spanned by
    the piece's first and last instants.  Testing those two endpoints per
    piece therefore decides set equality -- no sampling, no guessing.
    """
    if hi <= lo:
        return True
    zone = rng.zone
    # Only transitions strictly inside the half-open scan split it; a
    # transition at `hi` is not in the scan and must not become an edge.
    inner = [t for t in find_transitions(zone, lo, hi) if lo < t < hi]
    edges = [lo, *inner, hi]
    for a, b in zip(edges, edges[1:]):
        if b <= a:
            continue
        first = rng.wall_of(a)
        last = rng.wall_of(b - timedelta(microseconds=1))
        if not (rng.start <= first < rng.end):
            return False
        if not (rng.start <= last < rng.end):
            return False
    return True


def local_range_to_utc(rng: LocalRange) -> tuple[UtcRange, list[ResidualFilter]]:
    """Push ``rng`` down to a conservative UTC scan range plus residuals.

    Guarantee, for every zone and every boundary shape::

        {t : rng.matches(t)}  ⊆  {t : utc_range.contains(t)}

    with equality when ``utc_range.coarse`` is False.  Rows in the
    difference are removed by the residuals, whose first entry is always the
    original wall-clock comparison.
    """
    start, end, zone = rng.start, rng.end, rng.zone
    lo = first_instant_at_or_after(start, zone)
    hi = supremum_before(end, zone)
    start_wall, end_wall = resolve_wall(start, zone), resolve_wall(end, zone)
    _assert_upper_bound_is_final(end, end_wall, hi, rng)

    residuals: list[ResidualFilter] = [
        ResidualFilter(
            "exact",
            f"wall clock in [{start.isoformat()}, {end.isoformat()}) in {zone}",
            start,
            end,
        )
    ]

    # A skipped calendar day (e.g. Pacific/Apia 2011-12-30) collapses both
    # edges onto the same transition: no wall time in the interval ever
    # existed, so the scan is provably empty rather than merely coarse.
    if hi <= lo:
        if hi < lo:
            raise RuntimeError(f"non-monotonic bounds for {rng!r}: lo={lo} hi={hi}")
        return UtcRange(lo, lo, coarse=False), residuals + [
            ResidualFilter("gap", f"local interval [{start}, {end}) was skipped entirely in {zone}")
        ]

    exact = scan_is_exact(lo, hi, rng)

    if start_wall.kind == "nonexistent":
        residuals.append(
            ResidualFilter("gap", f"start {start.isoformat()} does not exist in {zone}; clamped to transition", lo, None)
        )
    elif start_wall.kind == "ambiguous":
        residuals.append(
            ResidualFilter(
                "fold",
                f"start {start.isoformat()} is repeated; scan starts at first occurrence, "
                f"wall-clock residual drops the second",
                start_wall.instants[0],
                start_wall.transition,
            )
        )

    if end_wall.kind == "nonexistent":
        residuals.append(
            ResidualFilter("gap", f"end {end.isoformat()} does not exist in {zone}; clamped to transition", None, hi)
        )
    elif end_wall.kind == "ambiguous":
        residuals.append(
            ResidualFilter(
                "fold",
                f"end {end.isoformat()} is repeated; scan runs to second occurrence, "
                f"wall-clock residual drops the stretch at/after it",
                end_wall.transition,
                end_wall.instants[-1],
            )
        )

    return UtcRange(lo, hi, coarse=not exact), residuals


def _assert_upper_bound_is_final(end: datetime, end_wall: WallTime, hi: datetime, rng: LocalRange) -> None:
    """Guard the one assumption the upper bound makes.

    ``supremum_before`` picks the wall time's last occurrence near ``end``.
    That is the true supremum unless some *later* backward offset transition
    drops the wall clock below ``end`` again.  A backward jump only spans
    the repeated stretch (<= a couple of hours) while transitions in real
    IANA data are months apart, so checking a short horizon is enough; a
    violation means the zone is pathological and the rewrite must not be
    trusted silently.
    """
    horizon = hi + max(rng.end - rng.start, timedelta(days=1)) + timedelta(days=3)
    for t in find_transitions(rng.zone, hi, horizon):
        before = (t - timedelta(microseconds=1)).astimezone(rng.zone).replace(tzinfo=None)
        after = t.astimezone(rng.zone).replace(tzinfo=None)
        if after < end < before:
            raise RuntimeError(
                f"upper bound for {end!r} is not final in {rng.zone!r}: wall clock re-enters "
                f"below end at transition {t.isoformat()}; split the local range"
            )


def apply_residuals(instant: datetime, rng: LocalRange, residuals: list[ResidualFilter]) -> bool:
    """Reference residual evaluator: only ``"exact"`` is a predicate."""
    return all(rng.matches(instant) for r in residuals if r.kind == "exact")
