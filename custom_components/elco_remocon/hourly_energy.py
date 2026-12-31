"""Estimated Hourly Energy from EM20 2-hour consumption buckets (p=1).

Pure presentation/statistics logic: this module never changes the raw
lifetime sensors, the lifetime reconstruction, the rolling-window rollover
logic or the persisted lifetime state. It has NO Home Assistant imports so
it can be unit-tested standalone; the HA-facing Recorder glue lives in
``estimated_hourly_publisher.py``.

TIMING MODEL (reconciled with live evidence, see spec "em20-estimated-hourly-energy"):
the gateway's consSequencesApi8 p=1 sequence carries 24 consecutive 2-hour
buckets, OLDEST FIRST, with no API timestamps. Live evidence on the Aerotop
MONO (Europe/Berlin) supports COMPLETED LOCAL-EVEN-HOUR buckets:

- verified p1 publication rule 2026-12-22: a completed 2 h bucket is
  published shortly after an odd UTC hour H and describes the real interval
  H-2h..H (5.73 kWh observed at 07:03:49 UTC -> hours 05:00 and 06:00 UTC =
  06:00-08:00 local CET). The newest p1 element is observed at the current
  wall-clock hour; older elements are 2 h apart.
- live probe 2026-12-30 13:11 UTC (14:11 local): p1 trailing structure
  consistent with the newest element ending at 14:00 local = 13:00 UTC.
- the existing ``_today_bucket_count`` (live-verified 2026-12-20: 7 buckets
  at 12:47 UTC = 13:47 local) counts trailing ceil(hours/2) buckets, which is
  only consistent with the newest element ending at the LATEST LOCAL EVEN
  HOUR <= now.

So the newest p1 element is a COMPLETED bucket (the earlier draft's
"newest = still-filling partial bucket" assumption is wrong and was
removed). Bucket ends therefore fall on LOCAL EVEN hours; the exact
publication latency is NOT universally verified, so an anchor derived from
the wall clock is only accepted once ANCHOR_MARGIN has passed since the
boundary (observed latency ~4 min; margin 15 min). Do not treat even-UTC
behavior as universal: placement is computed in the local zone and stored
in UTC.

Because buckets carry no timestamps, each accepted 2 h value is split
EVENLY over its two hours: the hourly values are ESTIMATES, while daily and
longer totals stay exact. Row `state` is interval consumption (v/2, exact in
both IEEE-754 and Decimal), `sum` is the new series' cumulative total (exact
Decimal accounting, emitted as float for the Recorder); the two row states
sum back to the bucket value exactly.

Fail-closed rules: unchanged reports are never re-dated (the anchor only
moves with validated window transitions, never with wall-clock time alone);
ambiguous/incompatible alignment, future-dating, malformed/non-finite/
negative input and retention gaps leave the last committed state untouched
and produce a redacted diagnostic warning (kind + reason only, never values,
credentials or gateway identifiers).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import fsum, isfinite
from typing import Any, Optional
from zoneinfo import ZoneInfo

from .api import CONSUMPTION_KIND_CH, CONSUMPTION_KIND_DHW
from .const import DOMAIN

# p=1 window: 24 consecutive 2 h buckets (last 48 h), no API timestamps.
BUCKET_HOURS = 2
BUCKET_WIDTH = timedelta(hours=BUCKET_HOURS)
P1_BUCKET_COUNT = 24
# A wall-clock-derived anchor is only accepted this long after the local
# even-hour boundary passed (observed publication latency ~4 min).
ANCHOR_MARGIN = timedelta(minutes=15)

# The two published kinds; NO total series is published (total stays a
# derived diagnostic equal to CH + DHW).
KIND_CH = "ch"
KIND_DHW = "dhw"
KINDS = (KIND_CH, KIND_DHW)
# consSequencesApi8 "k" values for the kinds we publish (same constants as
# the consumption report parser in api.py).
API_KIND = {KIND_CH: CONSUMPTION_KIND_CH, KIND_DHW: CONSUMPTION_KIND_DHW}
# Tolerance for the independent day-total cross-check: catches whole-bucket
# misplacement (>= one bucket of energy) while ignoring float summation-order
# rounding (live probe 2026-12-30 matched exactly for CH and DHW).
CROSS_CHECK_TOLERANCE = 1e-9


def _slug(text: str) -> str:
    """Lowercase slug valid as a HA entity/statistic object_id part.

    Real Recorder contract (verified by tests/test_recorder_contract.py):
    statistic IDs must pass ``valid_entity_id``, i.e. lowercase
    ``[a-z0-9_]`` only — raw gateway IDs (uppercase hex) are rejected.
    """
    return re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_") or "gw"


def statistic_id(gateway_id: str, kind: str) -> str:
    """Integration-owned external statistic ID, one per kind per gateway."""
    return f"{DOMAIN}:energy_{kind}_hourly_{_slug(gateway_id)}"


def statistic_name(gateway_id: str, kind: str) -> str:
    """Human-readable name; explicitly marks the values as estimates."""
    return f"EM20 {kind.upper()} energy hourly (estimated) [{gateway_id}]"


def local_even_hour_at_or_before(poll: datetime, tz: ZoneInfo) -> datetime:
    """Latest instant <= `poll` whose LOCAL wall-clock hour is even.

    `poll` is an aware datetime (any timezone); the result is aware UTC.
    Stepped in absolute hours so DST folds/gaps stay well defined and the
    result is monotonic in UTC.
    """
    if poll.tzinfo is None:
        raise ValueError("poll must be timezone-aware")
    cand = poll.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for _ in range(4):  # at most a couple of steps, even across a DST jump
        if cand.astimezone(tz).hour % 2 == 0:
            return cand
        cand -= timedelta(hours=1)
    return cand


def bucket_ends(count: int, newest_end: datetime) -> list[datetime]:
    """UTC end instants of `count` consecutive 2 h buckets; index 0 = oldest."""
    newest_end = newest_end.astimezone(timezone.utc)
    return [newest_end - BUCKET_WIDTH * (count - 1 - i) for i in range(count)]


def validate_p1(values: Any) -> Optional[str]:
    """Return a redacted warning if the p1 array is unusable, else None.

    Accepts only a list of exactly P1_BUCKET_COUNT finite, numeric,
    non-negative values (the expected report shape).
    """
    if not isinstance(values, (list, tuple)):
        return "p1 sequence missing or not a list"
    if len(values) != P1_BUCKET_COUNT:
        return f"unexpected p1 length {len(values)} (expected {P1_BUCKET_COUNT})"
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return "non-numeric p1 bucket value"
        f = float(v)
        if not isfinite(f):
            return "non-finite p1 bucket value"
        if f < 0:
            return "negative p1 bucket value"
    return None


@dataclass
class AlignmentResult:
    """Outcome of aligning a previous p1 snapshot against the current one."""

    ok: bool
    shift: int = 0
    unchanged: bool = False
    reason: str = ""


def align_snapshots(prev: list[float], curr: list[float]) -> AlignmentResult:
    """Infer how many oldest entries the rolling p1 window dropped.

    The shift is inferred from EXACT sequence overlap only: curr[:overlap]
    must equal prev[shift:shift+overlap]. A unique plausible shift (1..n-1
    dropped oldest entries, overlap >= 1) is accepted; an unchanged array is
    reported as unchanged; ambiguous arrays (all-zero / repeated values match
    several shifts) and incompatible arrays (no shift matches, e.g. after a
    gap longer than the retention window) are refused — the caller keeps the
    last committed state instead of guessing.
    """
    prev = [float(v) for v in prev]
    curr = [float(v) for v in curr]
    if prev == curr:
        return AlignmentResult(ok=True, shift=0, unchanged=True)
    candidates = []
    for shift in range(1, min(len(prev), len(curr) - 1) + 1):
        overlap = len(curr) - shift
        if overlap < 1 or shift + overlap > len(prev):
            continue
        if curr[:overlap] == prev[shift:shift + overlap]:
            candidates.append(shift)
    if len(candidates) == 1:
        shift = candidates[0]
        return AlignmentResult(ok=True, shift=shift)
    if not candidates:
        return AlignmentResult(ok=False, reason="incompatible")
    return AlignmentResult(ok=False, reason="ambiguous")


@dataclass
class KindState:
    """Durable per-kind publisher state (serializable; separate from the
    Legacy Lifetime Counter store).

    - snapshot: last raw p1 array seen (for overlap alignment)
    - anchor: UTC end assigned to the newest snapshot element; only assigned
      from wall clock once ANCHOR_MARGIN past the boundary, then advanced by
      validated transitions (never re-dated by wall-clock time alone)
    - anchor_confirmed: wall-clock anchor passed the margin check
    - cursor: last COMMITTED emitted bucket end (advances only after a
      verified Recorder write/read-back)
    - sum: committed cumulative sum of the new series (exact Decimal)
    - emitted: number of committed rows (0 = series still empty; lets the
      reconciler tell "Recorder empty because nothing was committed" apart
      from "Recorder lost committed rows")
    - prepared: prepared-but-uncommitted transition {rows, cursor_after,
      sum_after}; reconciled conservatively after reload/restart
    - blocked: fail-closed reason once publication stopped
    """

    snapshot: Optional[list[float]] = None
    anchor: Optional[datetime] = None
    anchor_confirmed: bool = False
    cursor: Optional[datetime] = None
    sum: Decimal = Decimal("0")
    emitted: int = 0
    prepared: Optional[dict[str, Any]] = None
    blocked: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot": list(self.snapshot) if self.snapshot is not None else None,
            "anchor": self.anchor.isoformat() if self.anchor else None,
            "anchor_confirmed": self.anchor_confirmed,
            "cursor": self.cursor.isoformat() if self.cursor else None,
            "sum": str(self.sum),
            "emitted": self.emitted,
            "prepared": self.prepared,
            "blocked": self.blocked,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "KindState":
        st = cls()
        snap = data.get("snapshot")
        st.snapshot = [float(v) for v in snap] if snap is not None else None
        anchor = data.get("anchor")
        st.anchor = datetime.fromisoformat(anchor).astimezone(timezone.utc) if anchor else None
        st.anchor_confirmed = bool(data.get("anchor_confirmed"))
        cursor = data.get("cursor")
        st.cursor = datetime.fromisoformat(cursor).astimezone(timezone.utc) if cursor else None
        st.sum = Decimal(str(data.get("sum") or "0"))
        st.emitted = int(data.get("emitted") or 0)
        st.prepared = data.get("prepared")
        st.blocked = data.get("blocked")
        return st


def states_to_dict(states: dict[str, KindState]) -> dict[str, Any]:
    return {"version": 1, "kinds": {k: s.to_dict() for k, s in states.items()}}


def states_from_dict(data: dict[str, Any]) -> dict[str, KindState]:
    kinds = data.get("kinds") or {}
    out = {k: KindState() for k in KINDS}
    for k in KINDS:
        if k in kinds:
            out[k] = KindState.from_dict(kinds[k])
    return out


@dataclass
class UpdateResult:
    """Outcome of processing one p1 snapshot for one kind."""

    rows: list[dict[str, Any]] = field(default_factory=list)  # start/state/sum
    warning: Optional[str] = None
    blocked: Optional[str] = None
    changed: bool = False  # durable state changed (caller should persist)


def _rows_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    sa = a["start"]
    sb = b["start"]
    if isinstance(sa, str):
        sa = datetime.fromisoformat(sa)
    if isinstance(sb, str):
        sb = datetime.fromisoformat(sb)
    return (
        sa.astimezone(timezone.utc) == sb.astimezone(timezone.utc)
        and float(a["sum"]) == float(b["sum"])
        and float(a["state"]) == float(b["state"])
    )


def _norm_start(v: Any) -> datetime:
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    return v.astimezone(timezone.utc)


def _placement_cross_check(
    values: list[float], newest_end: datetime, poll: datetime, tz: ZoneInfo, p3_last: float
) -> bool:
    """Independent report-total check of the bucket placement.

    Live-verified on the Aerotop MONO (probe 2026-12-30 14:03 UTC): with the
    completed local-even-hour placement, the sum of the 12 p1 buckets whose
    ends fall into YESTERDAY's local day equals the report's p3 last entry
    (the last completed local day) exactly, for both CH and DHW. A placement
    shifted by one bucket does not match. Returns False when the placement
    cannot be confirmed by this independent total.
    """
    local = poll.astimezone(tz)
    yday = local.date() - timedelta(days=1)
    ystart = datetime(yday.year, yday.month, yday.day, tzinfo=tz).astimezone(timezone.utc)
    yend = ystart + timedelta(days=1)
    ends = bucket_ends(len(values), newest_end)
    yesterday_sum = fsum(v for v, e in zip(values, ends) if ystart < e <= yend)
    return abs(yesterday_sum - float(p3_last)) <= CROSS_CHECK_TOLERANCE


def compute_update(
    state: KindState,
    values: list[float],
    poll: datetime,
    tz: ZoneInfo,
    p3_last: Optional[float] = None,
) -> UpdateResult:
    """Process one validated p1 snapshot for one kind.

    Emits two hourly rows per newly completed, not-yet-emitted bucket.
    Conservative: malformed input, pending prepared transitions, ambiguous or
    incompatible alignment and future-dating leave the committed state
    unchanged (or block publication) and only produce a redacted warning.
    The snapshot/anchor advance when rows are PREPARED; the cursor/sum only
    advance when the caller commits the prepared transition after a verified
    Recorder write/read-back (see estimated_hourly_publisher).
    """
    poll = poll.astimezone(timezone.utc)
    if state.blocked:
        return UpdateResult(blocked=state.blocked)
    warning = validate_p1(values)
    if warning:
        return UpdateResult(warning=warning)
    clean = [float(v) for v in values]
    e0 = local_even_hour_at_or_before(poll, tz)

    if state.prepared is not None:
        return UpdateResult(warning="prepared transition pending reconciliation")

    if state.snapshot is None or state.anchor is None or not state.anchor_confirmed:
        # Baseline: store the raw snapshot; establish a zero-based anchor only
        # once the boundary is margin-confirmed AND the placement is confirmed
        # against the independent day total (p3 last completed local day). If
        # the report carries no p3 day list, placement cannot be established
        # unambiguously -> no anchor, diagnostic warning. Zero rows are
        # emitted: the new series starts at sum=0 with the first bucket
        # accepted AFTER the baseline (no backfill).
        state.snapshot = clean
        if poll >= e0 + ANCHOR_MARGIN:
            if p3_last is None:
                return UpdateResult(
                    warning="no p3 day list; independent placement cross-check "
                            "unavailable; anchor not confirmed",
                    changed=True,
                )
            if not _placement_cross_check(clean, e0, poll, tz, p3_last):
                return UpdateResult(
                    warning="placement cross-check failed against independent day total; "
                            "anchor not confirmed",
                    changed=True,
                )
            state.anchor = e0
            state.anchor_confirmed = True
            state.cursor = e0
            state.sum = Decimal("0")
            return UpdateResult(changed=True)
        return UpdateResult(warning="baseline pending anchor confirmation", changed=True)

    align = align_snapshots(state.snapshot, clean)
    if align.unchanged:
        # An unchanged report is still the same observation: never re-date it
        # because wall-clock time advanced.
        if state.anchor > e0:
            state.blocked = "anchor later than wall clock allows (clock change)"
            return UpdateResult(blocked=state.blocked, changed=True)
        return UpdateResult()
    if not align.ok:
        return UpdateResult(
            warning=f"p1 alignment {align.reason}; keeping last committed state"
        )
    new_anchor = state.anchor + BUCKET_WIDTH * align.shift
    if new_anchor > e0:
        # The window claims a bucket end in the future: placement cannot be
        # established unambiguously -> fail closed.
        state.blocked = "window advanced beyond wall clock (placement uncertain)"
        return UpdateResult(blocked=state.blocked, changed=True)
    ends = bucket_ends(len(clean), new_anchor)
    rows: list[dict[str, Any]] = []
    s = state.sum
    cursor = state.cursor
    for v, end in zip(clean, ends):
        if cursor is not None and end <= cursor:
            continue
        d = Decimal(v)  # exact decimal expansion of the binary float
        half = d / 2  # exact: the two row states sum back to v exactly
        rows.append({
            "start": end - BUCKET_WIDTH,
            "state": float(half),
            "sum": float(s + half),
        })
        rows.append({
            "start": end - timedelta(hours=1),
            "state": float(half),
            "sum": float(s + d),
        })
        s += d
        cursor = end
    state.snapshot = clean
    state.anchor = new_anchor
    if rows:
        # Snapshot/anchor advance now (prepare); cursor/sum are committed by
        # the caller only after the Recorder write/read-back succeeded.
        state.prepared = {
            "rows": [
                {"start": r["start"].isoformat(), "state": r["state"], "sum": r["sum"]}
                for r in rows
            ],
            "cursor_after": cursor.isoformat(),
            "sum_after": str(s),
        }
        return UpdateResult(rows=rows, changed=True)
    return UpdateResult(changed=True)


def commit_prepared(state: KindState) -> None:
    """Advance the durable cursor/sum to the prepared transition."""
    prep = state.prepared
    if prep is None:
        return
    state.cursor = datetime.fromisoformat(prep["cursor_after"]).astimezone(timezone.utc)
    state.sum = Decimal(str(prep["sum_after"]))
    state.emitted += len(prep.get("rows") or [])
    state.prepared = None


def _recorder_at_cursor(
    state: KindState, stored_rows: list[dict[str, Any]]
) -> bool:
    """True when the Recorder tail is exactly at the committed cursor (i.e.
    nothing beyond it was stored)."""
    if state.cursor is None:
        return len(stored_rows) == 0
    if not stored_rows:
        # Empty Recorder is "at cursor" only when no rows were ever committed;
        # otherwise the Recorder lost committed rows -> ambiguous.
        return state.emitted == 0
    last = stored_rows[-1]
    return (
        _norm_start(last["start"]) == state.cursor - timedelta(hours=1)
        and float(last["sum"]) == float(state.sum)
    )


def reconcile_prepared(
    state: KindState, stored_rows: Optional[list[dict[str, Any]]]
) -> str:
    """Reconcile a prepared-but-uncommitted transition against Recorder rows.

    `stored_rows` is None when the read-back itself failed (transient) —
    that is "unknown", never a disagreement. Returns "committed" (Recorder
    already holds the prepared rows -> commit), "retry" (Recorder is at the
    committed cursor -> caller may rewrite the prepared rows once), "blocked"
    (disagreement -> fail closed), "unknown" (read-back failed) or "noop".
    """
    if state.prepared is None:
        return "noop"
    if stored_rows is None:
        return "unknown"
    if verify_readback(state.prepared["rows"], stored_rows):
        commit_prepared(state)
        return "committed"
    if _recorder_at_cursor(state, stored_rows):
        return "retry"
    state.blocked = "prepared transition disagrees with Recorder state"
    return "blocked"


def reconcile_startup(
    state: KindState,
    stored_rows: Optional[list[dict[str, Any]]],
    metadata: Optional[dict[str, Any]] = None,
) -> str:
    """Reconcile durable state with the Recorder series after reload/restart.

    Reads both the new-series metadata and rows. A continuing series keeps
    its cumulative sum (never reset to zero); it is never anchored to legacy
    lifetime values. Returns "ok", "retry", "blocked" or "unknown" (read-back
    failed; the caller must not persist a block on a transient failure).
    """
    if stored_rows is None:
        return "unknown"  # read-back failed; never a disagreement
    if state.prepared is not None:
        action = reconcile_prepared(state, stored_rows)
        if action == "retry":
            return "retry"  # caller rewrites the prepared rows once
        return "ok" if action == "committed" else ("unknown" if action == "unknown" else "blocked")
    if state.cursor is not None:
        # Durable state has committed rows: the Recorder must agree.
        if metadata is not None and metadata.get("source") != DOMAIN:
            state.blocked = "Recorder metadata source mismatch for new series"
            return "blocked"
        if _recorder_at_cursor(state, stored_rows):
            return "ok"
        if not stored_rows:
            state.blocked = "Recorder series missing but durable state has committed rows"
            return "blocked"
        state.blocked = "Recorder state disagrees with durable committed cursor"
        return "blocked"
    # Fresh durable state: the Recorder must not already have the series,
    # otherwise the two disagree and placement/accounting is ambiguous.
    if metadata is not None or stored_rows:
        state.blocked = "Recorder has a series but durable state is fresh"
        return "blocked"
    return "ok"


def verify_readback(
    prepared_rows: list[dict[str, Any]], stored_rows: list[dict[str, Any]]
) -> bool:
    """True when the prepared rows are present as the Recorder tail."""
    if not prepared_rows:
        return True
    if len(stored_rows) < len(prepared_rows):
        return False
    return all(
        _rows_equal(p, s)
        for p, s in zip(prepared_rows, stored_rows[-len(prepared_rows):])
    )
