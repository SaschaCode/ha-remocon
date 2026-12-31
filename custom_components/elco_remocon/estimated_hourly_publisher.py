"""Opt-in publisher for Estimated Hourly Energy external statistics.

HA-facing glue around the pure logic in ``hourly_energy.py``: per config
entry, when the ``estimated_hourly`` option is enabled, successive raw EM20
consumption reports (reusing the existing authenticated report cadence —
no extra login or polling loop) are turned into two external statistic
series (CH and DHW only; no total series). Each accepted completed 2 h
bucket becomes two hourly rows with interval ``state = v/2`` and cumulative
``sum`` starting at 0 for a new series.

Durable state (raw snapshots, anchor/cursor, cumulative anchor, prepared
transitions) lives in a config-entry-owned Store, separate from the Legacy
Lifetime Counter store. The emission cursor advances only after the Recorder
write AND read-back succeeded (prepared/committed transition). There is NO
transaction spanning integration storage and Recorder: on reload/restart a
prepared-but-uncommitted transition is reconciled conservatively against the
Recorder read-back (commit when the rows are found, rewrite once when the
Recorder is still at the committed cursor, block with a redacted diagnostic
when the two disagree). Arbitrary-power-loss exactly-once is therefore
bounded, not claimed. A failed read-back is "unknown", never a disagreement:
it never persists a block on a transient failure.

All Recorder access goes through a thin injectable writer/reader seam; the
defaults use the real ``homeassistant.components.recorder`` APIs (pinned by
tests/test_recorder_contract.py against a real Recorder).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

try:
    from homeassistant.helpers.storage import Store
except ImportError:  # standalone unit tests stub homeassistant
    Store = None  # type: ignore[assignment]

from . import hourly_energy as he
from .api import CONSUMPTION_PERIOD_BUCKETS, CONSUMPTION_PERIOD_MONTH_DAYS
from .const import CONF_ESTIMATED_HOURLY, CONF_GATEWAY_ID, DOMAIN

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# How many trailing Recorder rows to read back for reconciliation/verification.
READBACK_TAIL = 64


def make_hourly_store(hass: HomeAssistant, entry_id: str) -> Any:
    """Versioned Store holding the durable estimated-hourly state.

    Separate from the Legacy Lifetime Counter store
    (``{DOMAIN}.{entry_id}.lifetime``).
    """
    return Store(hass, STORE_VERSION, f"{DOMAIN}.{entry_id}.hourly")


def make_default_writer(hass: HomeAssistant) -> Callable[..., None]:
    """Thin adapter over the real Recorder external-statistics writer.

    Pinned against a real Recorder by tests/test_recorder_contract.py:
    ``statistics.async_add_external_statistics(hass, metadata, statistics)``
    with UTC-aware ``start`` datetimes (HA 2026.2).
    """
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from homeassistant.const import UnitOfEnergy

    def write(statistic_id: str, name: str, rows: list[dict[str, Any]]) -> None:
        metadata = StatisticMetaData(
            has_mean=False,
            # real-Recorder contract: mean_type must be an explicit enum, not
            # None — a None mean_type violates the NOT NULL statistics_meta
            # constraint on the second write (pinned by the contract test)
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=None,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
        stats = [
            StatisticData(
                start=r["start"].astimezone(timezone.utc),
                state=r["state"],
                sum=r["sum"],
            )
            for r in rows
        ]
        async_add_external_statistics(hass, metadata, stats)

    return write


async def _drain_recorder(hass: HomeAssistant, timeout: float = 15) -> None:
    """Bounded Recorder queue drain so a just-issued write is visible in the
    read-back. During bootstrap the Recorder may not be running yet and its
    queue wait would otherwise block entry setup forever (live setup_error
    2026-12-31), so the wait is bounded and cancellation is treated as
    "unknown" by the callers."""
    from homeassistant.components.recorder import get_instance

    await asyncio.wait_for(get_instance(hass).async_block_till_done(), timeout=timeout)


def make_default_reader(hass: HomeAssistant) -> Callable[[str, int], Awaitable[list[dict[str, Any]]]]:
    """Thin adapter over the real Recorder read-back (``get_last_statistics``).

    Waits for the recorder queue to drain first, so a just-issued write is
    visible in the read-back. Pinned by tests/test_recorder_contract.py.
    """
    from homeassistant.components.recorder.statistics import get_last_statistics

    async def read(statistic_id: str, n: int) -> list[dict[str, Any]]:
        await _drain_recorder(hass)
        result = await hass.async_add_executor_job(
            get_last_statistics, hass, n, statistic_id, True, {"state", "sum"}
        )
        rows = result.get(statistic_id, []) if isinstance(result, dict) else []
        out: list[dict[str, Any]] = []
        for r in rows:
            start = r["start"]
            # real Recorder read-back returns epoch seconds, newest first
            # (pinned by tests/test_recorder_contract.py); normalize to
            # UTC-aware datetimes in ascending order.
            if isinstance(start, (int, float)):
                start = datetime.fromtimestamp(start, timezone.utc)
            elif isinstance(start, str):
                start = datetime.fromisoformat(start).astimezone(timezone.utc)
            out.append({"start": start, "state": r.get("state"), "sum": r.get("sum")})
        out.sort(key=lambda r: r["start"])
        return out

    return read


def make_default_metadata_reader(hass: HomeAssistant) -> Callable[[str], Awaitable[Optional[dict[str, Any]]]]:
    """Thin adapter reading the new-series Recorder metadata (source check).

    Returns the metadata dict when the series exists, None when it does not
    (or the read failed). Pinned by tests/test_recorder_contract.py.
    """
    import functools

    from homeassistant.components.recorder.statistics import get_metadata

    async def read_metadata(statistic_id: str) -> Optional[dict[str, Any]]:
        await _drain_recorder(hass)
        try:
            meta = await hass.async_add_executor_job(
                functools.partial(get_metadata, hass, statistic_ids={statistic_id})
            )
        except Exception:  # noqa: BLE001 - transient read failure
            return None
        entry = meta.get(statistic_id)
        return dict(entry[1]) if entry else None

    return read_metadata


def _default_tz(hass: HomeAssistant) -> ZoneInfo:
    """Home Assistant configured timezone (local bucket boundaries)."""
    name = getattr(getattr(hass, "config", None), "time_zone", None) or "UTC"
    try:
        return ZoneInfo(str(name))
    except Exception:  # noqa: BLE001 - fall back to UTC, never fail setup
        return ZoneInfo("UTC")


def estimated_hourly_enabled(entry: ConfigEntry) -> bool:
    """Per-config-entry opt-in; default OFF (existing entries keep their
    identity, options, entities and behavior when the option is absent)."""
    options = getattr(entry, "options", None) or {}
    return bool(options.get(CONF_ESTIMATED_HOURLY, False))


class EstimatedHourlyPublisher:
    """Per-config-entry publisher for the CH/DHW estimated hourly series."""

    def __init__(
        self,
        hass: Optional[HomeAssistant],
        entry: ConfigEntry,
        *,
        writer: Optional[Callable[..., None]] = None,
        reader: Optional[Callable[[str, int], Awaitable[list[dict[str, Any]]]]] = None,
        meta_reader: Optional[Callable[[str], Awaitable[Optional[dict[str, Any]]]]] = None,
        store: Any = None,
        tz: Optional[ZoneInfo] = None,
        on_block: Optional[Callable[[str, str], None]] = None,
        on_clear: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.gateway_id = entry.data[CONF_GATEWAY_ID]
        # Repairs-issue callbacks (wired in __init__.py): on_block(kind, reason)
        # surfaces a fail-closed stop in the HA UI; on_clear(kind) removes it.
        self._on_block = on_block
        self._on_clear = on_clear
        self._blocked_reported: set[str] = set()
        self._store = store if store is not None else make_hourly_store(hass, entry.entry_id)
        self._tz = tz if tz is not None else _default_tz(hass)
        self._writer = writer if writer is not None else (
            make_default_writer(hass) if hass is not None else None
        )
        self._reader = reader if reader is not None else (
            make_default_reader(hass) if hass is not None else None
        )
        self._meta_reader = meta_reader if meta_reader is not None else (
            make_default_metadata_reader(hass) if hass is not None else None
        )
        self._state: dict[str, he.KindState] = {k: he.KindState() for k in he.KINDS}
        self._unloaded = False
        # Redacted diagnostics only: kind + reason, never values or IDs.
        self.last_warnings: list[str] = []

    # -- lifecycle ---------------------------------------------------------

    async def async_setup(self) -> None:
        """Load durable state and reconcile with the Recorder after (re)load."""
        data = await self._store.async_load()
        if data:
            self._state = he.states_from_dict(data)
        for kind in he.KINDS:
            state = self._state[kind]
            sid = he.statistic_id(self.gateway_id, kind)
            stored = await self._read(sid, READBACK_TAIL)
            metadata = await self._read_meta(sid)
            action = he.reconcile_startup(state, stored, metadata)
            if action == "retry" and state.prepared is not None:
                if await self._write_and_verify(kind, state.prepared["rows"]):
                    he.commit_prepared(state)
            elif action == "unknown":
                self._warn(kind, "startup read-back failed; reconciliation deferred")
            if state.blocked:
                self._warn(kind, f"startup reconciliation blocked: {state.blocked}")
                self._report_block(kind, state.blocked)
        await self._save()

    async def async_unload(self) -> None:
        """Stop processing; durable state stays on disk for the next load."""
        self._unloaded = True
        self._clear_blocks()

    def diagnostics_redacted(self) -> dict[str, Any]:
        """Publisher state for config-entry diagnostics: cursor/bookkeeping
        only — never bucket values, the raw p1 snapshot, or statistic ids."""
        out = he.states_to_dict(self._state)
        for kind_state in out["kinds"].values():
            kind_state.pop("snapshot", None)
            if kind_state.get("prepared") is not None:
                kind_state["prepared"] = {"pending": True}
        out["last_warnings"] = list(self.last_warnings)
        return out

    # -- processing --------------------------------------------------------

    async def async_process_report(
        self, report: dict[tuple[int, int], list[float]], poll: datetime
    ) -> None:
        """Process one fresh raw consumption report ({(k, p): [kWh]}).

        Called from the coordinator on the existing metering cadence only;
        failures never fail the poll and never change committed state.
        """
        if self._unloaded:
            return
        poll = poll.astimezone(timezone.utc)
        dirty = False
        for kind in he.KINDS:
            state = self._state[kind]
            if state.blocked:
                continue
            sid = he.statistic_id(self.gateway_id, kind)
            api_kind = he.API_KIND[kind]
            values = report.get((api_kind, CONSUMPTION_PERIOD_BUCKETS))
            if values is None:
                self._warn(kind, "missing p1 sequence; skipped")
                continue
            p3 = report.get((api_kind, CONSUMPTION_PERIOD_MONTH_DAYS))
            p3_last = float(p3[-1]) if p3 else None
            # Reconcile a pending prepared transition before anything else.
            if state.prepared is not None:
                if await self._reconcile_prepared_now(kind, state, sid):
                    dirty = True
                if state.blocked:
                    continue
            result = he.compute_update(state, values, poll, self._tz, p3_last=p3_last)
            if result.blocked:
                self._warn(kind, f"publication stopped: {result.blocked}")
                self._report_block(kind, result.blocked)
            elif result.warning:
                self._warn(kind, result.warning)
            if result.changed:
                dirty = True
            if result.rows and state.prepared is not None:
                # Prepare durably BEFORE the Recorder write; the cursor only
                # advances after write + read-back succeed.
                await self._save()
                if await self._write_and_verify(kind, result.rows):
                    he.commit_prepared(state)
                    dirty = True
                else:
                    self._warn(
                        kind,
                        "Recorder write/read-back failed; prepared transition kept "
                        "for conservative recovery",
                    )
        if dirty:
            await self._save()

    # -- internals ---------------------------------------------------------

    async def _reconcile_prepared_now(
        self, kind: str, state: he.KindState, sid: str
    ) -> bool:
        """Reconcile a pending prepared transition against the Recorder.

        Returns True when durable state changed. "unknown" (read-back
        failed) changes nothing and is never treated as a disagreement.
        """
        stored = await self._read(sid, READBACK_TAIL)
        action = he.reconcile_prepared(state, stored)
        if action == "retry":
            if await self._write_and_verify(kind, state.prepared["rows"]):
                he.commit_prepared(state)
                return True
            self._warn(kind, "retry of prepared transition failed; kept for recovery")
            return True
        if action == "blocked":
            self._warn(kind, f"recovery blocked: {state.blocked}")
            self._report_block(kind, state.blocked)
            return True
        if action == "committed":
            return True
        if action == "unknown":
            self._warn(kind, "read-back failed; prepared transition kept as-is")
        return False

    def _warn(self, kind: str, reason: str) -> None:
        msg = f"EM20 estimated hourly {kind}: {reason}"
        self.last_warnings.append(msg)
        del self.last_warnings[:-50]  # bounded: also exported via diagnostics
        _LOGGER.warning("%s", msg)

    def _safe_notify(self, callback: Callable[..., None], *args: Any) -> None:
        """Reporting must never fail the poll."""
        try:
            callback(*args)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("EM20 estimated hourly: issue reporting failed: %s", err)

    def _report_block(self, kind: str, reason: str) -> None:
        """Surface a fail-closed stop once per kind via the repairs callback."""
        if kind in self._blocked_reported:
            return
        self._blocked_reported.add(kind)
        if self._on_block is not None:
            self._safe_notify(self._on_block, kind, reason)

    def _clear_blocks(self) -> None:
        if self._on_clear is not None:
            for kind in self._blocked_reported:
                self._safe_notify(self._on_clear, kind)
        self._blocked_reported.clear()

    async def _save(self) -> None:
        try:
            # async_delay_save expects a callable evaluated at write time.
            self._store.async_delay_save(lambda: he.states_to_dict(self._state))
        except Exception as err:  # noqa: BLE001 - storage must never fail the poll
            _LOGGER.warning("Could not persist EM20 estimated-hourly state: %s", err)

    async def _read(self, sid: str, n: int) -> Optional[list[dict[str, Any]]]:
        """Recorder read-back; None when the read itself failed (transient)."""
        if self._reader is None:
            return []
        try:
            return await self._reader(sid, n)
        except asyncio.CancelledError:
            # e.g. bootstrap-stage timeout cancelling the setup task while the
            # Recorder is not running yet: defer reconciliation, never block
            return None
        except Exception as err:  # noqa: BLE001 - failure is "unknown", not empty
            _LOGGER.warning("EM20 estimated hourly read-back failed: %s", err)
            return None

    async def _read_meta(self, sid: str) -> Optional[dict[str, Any]]:
        if self._meta_reader is None:
            return None
        try:
            return await self._meta_reader(sid)
        except asyncio.CancelledError:
            return None
        except Exception as err:  # noqa: BLE001 - failure is "unknown", not absent
            _LOGGER.warning("EM20 estimated hourly metadata read failed: %s", err)
            return None

    async def _write_and_verify(self, kind: str, rows: list[dict[str, Any]]) -> bool:
        """Write rows through the Recorder seam, read back, verify. Returns
        True when verified (or when no writer/reader seam is configured)."""
        sid = he.statistic_id(self.gateway_id, kind)
        name = he.statistic_name(self.gateway_id, kind)
        if self._writer is not None and rows:
            norm_rows = [
                {
                    "start": (
                        r["start"].astimezone(timezone.utc)
                        if isinstance(r["start"], datetime)
                        else datetime.fromisoformat(r["start"]).astimezone(timezone.utc)
                    ),
                    "state": r["state"],
                    "sum": r["sum"],
                }
                for r in rows
            ]
            try:
                self._writer(sid, name, norm_rows)
            except Exception as err:  # noqa: BLE001 - conservative recovery
                _LOGGER.warning("EM20 estimated hourly %s write failed: %s", kind, err)
                return False
        if self._reader is None:
            return True
        stored = await self._read(sid, max(READBACK_TAIL, len(rows) + 2))
        if stored is None:
            return False
        return he.verify_readback(rows, stored)
