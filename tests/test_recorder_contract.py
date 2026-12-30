"""Thin REAL-Home-Assistant Recorder contract test for the Estimated Hourly
Energy publisher seam (spec em20-estimated-hourly-energy, ticket 02).

This module is the ONLY place where the repository stubs are NOT treated as
proof of Recorder behavior: it runs against a real ``homeassistant`` package
and a real Recorder (SQLite file DB) and verifies the actual supported
writer/read-back APIs, metadata, UTC timestamp types, valid statistic IDs
and commit/read-back behavior used by
``estimated_hourly_publisher.make_default_writer`` / ``make_default_reader``.

It is skipped automatically in the default offline test env, where
``homeassistant`` is stubbed (see tests/conftest.py — the stub has no
``core`` attribute). Run it in the dedicated venv:

    <venv>/python -m pytest tests/test_recorder_contract.py

Verified HA version at authoring time: 2026.2.3 (venv). The live instance
runs core-2026.12.3, where the same seam is additionally exercised during
the approved live validation (ticket 06).
"""

import asyncio
import os
import tempfile

import pytest

ha = pytest.importorskip("homeassistant")
if not getattr(ha, "__file__", None):
    # the offline env's conftest stubs homeassistant with a bare ModuleType
    # (no __file__); only a real installation proves Recorder behavior
    pytest.skip(
        "stubbed homeassistant (offline env); run in the real-HA venv",
        allow_module_level=True,
    )

from datetime import datetime, timedelta, timezone  # noqa: E402

from custom_components.elco_remocon import hourly_energy as he  # noqa: E402
from custom_components.elco_remocon.estimated_hourly_publisher import (  # noqa: E402
    make_default_reader,
    make_default_writer,
)

GW = "AABBCCDDEEFF"  # synthetic uppercase gateway-style ID: must be slugified
SID = he.statistic_id(GW, he.KIND_CH)
NAME = he.statistic_name(GW, he.KIND_CH)


async def _make_hass():
    """Minimal real-HA bootstrap (Windows-safe: no fcntl-dependent runner)."""
    from homeassistant import auth, config_entries, loader
    from homeassistant.auth import auth_store
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from homeassistant.core import CoreState, HomeAssistant
    from homeassistant.helpers import condition, entity, trigger
    from homeassistant.helpers import frame
    from homeassistant.helpers.recorder import async_initialize_recorder
    from homeassistant.setup import async_setup_component

    config_dir = tempfile.mkdtemp(prefix="ha_contract_")
    hass = HomeAssistant(config_dir)
    store = auth_store.AuthStore(hass)
    hass.auth = auth.AuthManager(hass, store, {}, {})
    store._set_defaults()
    hass.data[loader.DATA_CUSTOM_COMPONENTS] = {}
    hass.config_entries = config_entries.ConfigEntries(hass, {"_": ("x",)})
    hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_STOP, hass.config_entries._async_shutdown
    )
    entity.async_setup(hass)
    loader.async_setup(hass)
    await condition.async_setup(hass)
    await trigger.async_setup(hass)
    hass.config.skip_pip = True
    frame.async_setup(hass)
    await async_setup_component(hass, "homeassistant", {})
    hass.set_state(CoreState.running)
    async_initialize_recorder(hass)
    db = os.path.join(config_dir, "contract.db")
    ok = await async_setup_component(
        hass, "recorder", {"recorder": {"db_url": f"sqlite:///{db}"}}
    )
    assert ok, "real recorder must set up"
    for _ in range(10):
        await hass.async_block_till_done()
    from homeassistant.components.recorder import get_instance

    inst = get_instance(hass)
    await inst.async_block_till_done()
    return hass, inst


def _rows(v: float, end: datetime, sum_start: float = 0.0):
    """The two hourly rows of one accepted bucket of value v ending at `end`,
    with the cumulative sum continuing from `sum_start`."""
    half = v / 2
    return [
        {"start": end - timedelta(hours=2), "state": half, "sum": sum_start + half},
        {"start": end - timedelta(hours=1), "state": half, "sum": sum_start + v},
    ]


def test_statistic_id_is_valid_for_real_recorder():
    """The statistic ID derived from a raw (uppercase) gateway ID must pass
    HA's ``valid_entity_id`` check the real Recorder applies."""
    from homeassistant.components.recorder.statistics import valid_statistic_id
    from homeassistant.util import slugify

    # the real Recorder validates statistic IDs with valid_statistic_id
    # (colon separator, lowercase slug object part)
    assert valid_statistic_id(SID), SID
    assert SID == f"elco_remocon:energy_ch_hourly_{slugify(GW)}"
    assert SID.islower()


def test_real_recorder_writer_reader_contract():
    """Write two conserved hourly rows through the real writer, read them back
    through the real reader: statistic ID, UTC starts, interval states and
    cumulative sums must match exactly what was requested."""

    async def run():
        hass, inst = await _make_hass()
        try:
            writer = make_default_writer(hass)
            reader = make_default_reader(hass)

            end = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
            rows = _rows(5.73, end)
            writer(SID, NAME, rows)
            await inst.async_block_till_done()

            stored = await reader(SID, 8)
            assert len(stored) == 2
            # UTC-aware datetime starts, ascending
            assert isinstance(stored[0]["start"], datetime)
            assert stored[0]["start"].utcoffset() == timedelta(0)
            assert stored[0]["start"] == end - timedelta(hours=2)
            assert stored[1]["start"] == end - timedelta(hours=1)
            # interval state = v/2, cumulative sum includes each row in order
            assert stored[0]["state"] == 5.73 / 2 == stored[1]["state"]
            assert stored[0]["state"] + stored[1]["state"] == 5.73  # exact
            assert stored[0]["sum"] == 5.73 / 2
            assert stored[1]["sum"] == 5.73

            # metadata via the real API: source, has_sum, unit, estimate name
            from homeassistant.components.recorder.statistics import get_metadata

            import functools

            meta = await hass.async_add_executor_job(
                functools.partial(get_metadata, hass, statistic_ids={SID})
            )
            _, meta_obj = meta[SID]
            assert meta_obj["source"] == "elco_remocon"
            assert meta_obj["has_sum"] is True
            assert meta_obj["mean_type"] is not None  # explicit enum, not NULL
            assert meta_obj["unit_of_measurement"] == "kWh"
            assert "estimated" in (meta_obj["name"] or "").lower()
            assert meta_obj["statistic_id"] == SID
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_real_recorder_second_bucket_continues_sum_and_rewrite_no_duplicate():
    """A second accepted bucket appends rows with the continuing cumulative
    sum (never reset); rewriting the same rows (conservative recovery retry)
    must not produce duplicate rows in the real Recorder."""

    async def run():
        hass, inst = await _make_hass()
        try:
            writer = make_default_writer(hass)
            reader = make_default_reader(hass)

            end1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
            end2 = end1 + timedelta(hours=2)
            writer(SID, NAME, _rows(5.73, end1))
            await inst.async_block_till_done()
            writer(SID, NAME, _rows(2.5, end2, sum_start=5.73))
            await inst.async_block_till_done()

            stored = await reader(SID, 8)
            assert len(stored) == 4
            starts = [r["start"] for r in stored]
            assert starts == sorted(starts) and len(set(starts)) == 4
            assert stored[-2]["sum"] == 5.73 + 2.5 / 2
            assert stored[-1]["sum"] == 5.73 + 2.5

            # conservative retry of the same rows: no duplicates
            writer(SID, NAME, _rows(2.5, end2, sum_start=5.73))
            await inst.async_block_till_done()
            stored2 = await reader(SID, 8)
            starts2 = [r["start"] for r in stored2]
            assert len(starts2) == len(set(starts2))
            assert len(stored2) == 4
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())
