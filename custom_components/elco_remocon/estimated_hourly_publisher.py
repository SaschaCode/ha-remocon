"""Opt-in publisher for Estimated Hourly Energy external statistics.

HA-facing glue around the pure logic in ``hourly_energy.py``: per config
entry, when the ``estimated_hourly`` option is enabled, successive raw EM20
p=1 consumption reports (reusing the existing authenticated report cadence —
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
bounded, not claimed.

All Recorder access goes through a thin injectable writer/reader seam; the
defaults use the real ``homeassistant.components.recorder`` APIs (pinned by
tests/test_recorder_contract.py against a real Recorder).
"""

from __future__ import annotations

import inspect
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
from .const import CONF_GATEWAY_ID, DOMAIN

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


def make_default_reader(hass: HomeAssistant) -> Callable[[str, int], Awaitable[list[dict[str, Any]]]]:
    """Thin adapter over the real Recorder read-back (``get_last_statistics``).

    Waits for the recorder queue to drain first, so a just-issued write is
    visible in the read-back. Pinned by tests/test_recorder_contract.py.
    """
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import get_last_statistics

    async def read(statistic_id: str, n: int) -> list[dict[str, Any]]:
        # drain the recorder queue first so a just-issued write is visible
        await get_instance(hass).async_block_till_done()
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
    return bool(options.get("estimated_hourly", False))


class EstimatedHourlyPublisher:
    """Per-config-entry publisher for the CH/DHW estimated hourly series."""

    def __init__(
        self,
        hass: Optional[HomeAssistant],
        entry: ConfigEntry,
        *,
        writer: Optional[Callable[..., Any]] = None,
        reader: Optional[Callable[[str, int], Awaitable[list[dict[str, Any]]]]] = None,
        store: Any = None,
        tz: Optional[ZoneInfo] = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.gateway_id = entry.data[CONF_GATEWAY_ID]
        self._store = store if store is not None else make_hourly_store(hass, entry.entry_id)
        self._tz = tz if tz is not None else _default_tz(hass)
        self._writer = writer if writer is not None else (
            make_default_writer(hass) if hass is not None else None
        )
        self._reader = reader if reader is not None else (
            make_default_reader(hass) if hass is not None else None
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
            action = he.reconcile_startup(state, stored)
            if action == "retry" and state.prepared is not None:
                if await self._write_and_verify(kind, state.prepared["rows"]):
                    he.commit_prepared(state)
            if state.blocked:
                self._warn(kind, f"startup reconciliation blocked: {state.blocked}")
        await self._save()

    async def async_unload(self) -> None:
        """Stop processing; durable state stays on disk for the next load."""
        self._unloaded = True

    # -- processing --------------------------------------------------------

    async def async_process_report(
        self, p1: dict[int, list[float]], poll: datetime
    ) -> None:
        """Process one fresh raw p1 report ({k: [24 kWh buckets]}).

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
            values = p1.get(he.API_KIND[kind])
            if values is None:
                self._warn(kind, "missing p1 sequence; skipped")
                continue
            # Reconcile a pending prepared transition before anything else.
            if state.prepared is not None:
                stored = await self._read(sid, READBACK_TAIL)
                action = he.reconcile_prepared(state, stored)
                if action == "retry":
                    if await self._write_and_verify(kind, state.prepared["rows"]):
                        he.commit_prepared(state)
                    else:
                        self._warn(
                            kind,
                            "retry of prepared transition failed; kept for recovery",
                        )
                    dirty = True
                elif action == "blocked":
                    self._warn(kind, f"recovery blocked: {state.blocked}")
                    dirty = True
                    continue
                elif action == "committed":
                    dirty = True
            result = he.compute_update(state, values, poll, self._tz)
            if result.blocked:
                self._warn(kind, f"publication stopped: {result.blocked}")
            elif result.warning:
                self._warn(kind, result.warning)
            if result.changed:
                dirty = True
            if result.rows and state.prepared is not None:
                # Prepare durably BEFORE the Recorder write; the cursor only
                # advances after write + read-back succeed.
                await self._save()
                ok = await self._write_and_verify(kind, result.rows)
                if ok:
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

    def _warn(self, kind: str, reason: str) -> None:
        msg = f"EM20 estimated hourly {kind}: {reason}"
        self.last_warnings.append(msg)
        _LOGGER.warning("%s", msg)

    async def _save(self) -> None:
        try:
            # async_delay_save expects a callable evaluated at write time.
            self._store.async_delay_save(lambda: he.states_to_dict(self._state))
        except Exception as err:  # noqa: BLE001 - storage must never fail the poll
            _LOGGER.warning("Could not persist EM20 estimated-hourly state: %s", err)

    async def _read(self, sid: str, n: int) -> list[dict[str, Any]]:
        if self._reader is None:
            return []
        try:
            return await self._reader(sid, n)
        except Exception as err:  # noqa: BLE001 - read-back failure is conservative
            _LOGGER.warning("EM20 estimated hourly read-back failed: %s", err)
            return []

    async def _write_and_verify(self, kind: str, rows: list[dict[str, Any]]) -> bool:
        """Write rows through the Recorder seam, read back, verify; commit
        prepared state on success. Returns True when verified (or when no
        writer/reader seam is configured, e.g. dry-run)."""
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
                outcome = self._writer(sid, name, norm_rows)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception as err:  # noqa: BLE001 - conservative recovery
                _LOGGER.warning("EM20 estimated hourly %s write failed: %s", kind, err)
                return False
        if self._reader is None:
            return True
        stored = await self._read(sid, max(READBACK_TAIL, len(rows) + 2))
        if not he.verify_readback(rows, stored):
            return False
        return True
