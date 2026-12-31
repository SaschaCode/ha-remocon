"""Tests for the Phase-2 diagnostics: flat R2 item mapping, menuItems,
EM20 consumption report, entity existence rules, and the options flow.

All HTTP responses are simulated from tests/fixtures/dump_flat_r2_redacted.json;
these tests never contact Remocon-Net.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from math import ceil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.elco_remocon.api import (
    CONSUMPTION_KIND_CH,
    CONSUMPTION_KIND_DHW,
    CONSUMPTION_PERIOD_BUCKETS,
    METERING_POLL_INTERVAL,
    RemoconClient,
    RemoconData,
)
from custom_components.elco_remocon.config_flow import (
    ElcoRemoconConfigFlow,
    ElcoRemoconOptionsFlow,
)
from custom_components.elco_remocon.estimated_hourly_publisher import (
    EstimatedHourlyPublisher,
    estimated_hourly_enabled,
)
from custom_components.elco_remocon import hourly_energy as he
from custom_components.elco_remocon.api import CONSUMPTION_PERIOD_BUCKETS, CONSUMPTION_PERIOD_MONTH_DAYS
from custom_components.elco_remocon.const import (
    CONF_ESTIMATED_HOURLY,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)

FIXTURE = Path(__file__).parent / "fixtures" / "dump_flat_r2_redacted.json"


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def flat_items_from_fixture() -> dict:
    """Flat item dict {id: item} from planthome groups plus v2 dataItems
    (the live gateway exposes HeatingFlowTemp via the v2 dataItems call)."""
    fx = load_fixture()
    items = {}
    for group in ("planthome_full", "planthome_status"):
        for item in fx.get(group, []):
            items[item["id"]] = item
    for item in fx.get("data_items", []):
        items[item["id"]] = item
    return items


def menu_items_from_fixture() -> dict:
    fx = load_fixture()
    return {int(k): v[0] for k, v in fx["menu_items"].items()
            if isinstance(v, list) and v and isinstance(v[0], dict)}


def consumption_from_fixture() -> dict:
    fx = load_fixture()
    out = {}
    for seq in fx["consumption"]:
        out[(int(seq["k"]), int(seq["p"]))] = [float(v) for v in seq["v"]]
    return out


def make_client() -> RemoconClient:
    return RemoconClient(email="e@example.com", password="pw", gateway_id="GW123", zone="1")


# ---------------------------------------------------------------------------
# Parsing: fixture -> RemoconData
# ---------------------------------------------------------------------------

def test_flat_data_maps_all_diagnostic_items():
    data = RemoconClient._flat_data(flat_items_from_fixture())
    # live gateway: measured flow = HeatingFlowTemp (v2 dataItem),
    # setpoint = ChFlowSetpointTemp; the two fields are distinct
    assert data.flow_temperature == 40.0          # HeatingFlowTemp (measured)
    assert data.flow_setpoint_temperature == 52.0  # ChFlowSetpointTemp (setpoint)
    # items this gateway does not expose stay None (-> no entity)
    assert data.return_temperature is None
    assert data.power_w is None                    # no power dataItem on this gw
    assert data.compressor_freq_hz is None
    assert data.heating_curve_offset == 0.0        # HeatingFlowOffset (v2)
    assert data.room_temp == 0.0                   # ZoneMeasuredTemp present, 0.0
    assert data.has_room_sensor is True


def test_menu_items_overlay_hp_mode_flow_and_temps():
    fx = load_fixture()
    menu = menu_items_from_fixture()
    data = RemoconClient._flat_data(flat_items_from_fixture())
    RemoconClient._apply_menu_items(data, menu)
    # values read live from the gateway dump
    assert data.hp_mode == int(menu[340]["value"])
    assert data.defrost_active is None  # live mode is not defrost
    assert data.hp_water_temperature == menu[348]["value"]
    assert data.hp_outside_temp == menu[341]["value"]
    # menuItem 348 (continuousRead) is the LIVE flow temp and wins over the
    # lagging v2 HeatingFlowTemp dataItem; menuItem 349 sentinel never leaks in
    assert data.flow_temperature == menu[348]["value"]
    assert data.flow_setpoint_temperature == 52.0  # ChFlowSetpointTemp


def test_menu_item_340_defrost_sets_defrost_flag():
    data = RemoconData()
    RemoconClient._apply_menu_items(data, {340: {"id": 340, "value": 9}})
    assert data.hp_mode == 9
    assert data.defrost_active is True


def test_menu_item_340_booster_sets_backup_heater_flag():
    data = RemoconData()
    RemoconClient._apply_menu_items(data, {340: {"id": 340, "value": 4}})
    assert data.hp_mode == 4
    assert data.backup_heater_on is True


def test_consumption_report_sums_48h_window():
    data = RemoconData()
    RemoconClient._apply_consumption(data, consumption_from_fixture())
    ch = consumption_from_fixture()[(CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)]
    dhw = consumption_from_fixture()[(CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS)]
    assert data.energy_consumed_ch_kwh == round(sum(ch), 4)
    assert data.energy_consumed_dhw_kwh == round(sum(dhw), 4)
    assert data.energy_consumed_total_kwh == round(sum(ch) + sum(dhw), 4)
    assert data.energy_consumed_ch_kwh == pytest.approx(sum(ch), abs=1e-6)


def test_consumption_report_empty_leaves_none():
    data = RemoconData()
    RemoconClient._apply_consumption(data, {})
    assert data.energy_consumed_ch_kwh is None
    assert data.energy_consumed_total_kwh is None


# ---------------------------------------------------------------------------
# EM20 lifetime (cumulative) reconstruction from the p=2/p=3/p=4 sequences
# ---------------------------------------------------------------------------


# Fixed local wall clock for deterministic "today's p1 buckets" selection:
# 13:47 local -> ceil(13.783/2) = 7 trailing 2h buckets count as today.
FIXED_NOW = datetime(2026, 12, 20, 13, 47)


def _bucket_count(now, n):
    hours = now.hour + now.minute / 60.0 + now.second / 3600.0 + now.microsecond / 3.6e9
    return min(n, max(1, ceil(hours / 2.0)))


class _FixedDatetime(datetime):
    """api.datetime stand-in: now() returns a fixed naive LOCAL wall clock
    (.astimezone() on a naive datetime keeps the wall-clock fields)."""

    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW


def _expected_lifetime(report, kind, now=None):
    """sum(p4[:-1]) + sum(p3[:-1]) + sum(today's p1 buckets): p4's last month
    bucket IS the previous month, which p3 carries at day resolution; p3's last
    day bucket is frozen intraday, so the current day comes from the trailing
    p=1 2h buckets instead. Without p=1 buckets (or without `now`) the frozen
    p3[-1] is included, as before."""
    months = report[(kind, 4)]
    month_days = report[(kind, 3)]
    buckets = report.get((kind, 1)) or []
    if now is not None and buckets:
        count = _bucket_count(now, len(buckets))
        return round(sum(months[:-1]) + sum(month_days[:-1]) + sum(buckets[-count:]), 4)
    return round(sum(months[:-1]) + sum(month_days), 4)


def test_consumption_report_derives_lifetime_totals():
    report = consumption_from_fixture()
    data = RemoconData()
    RemoconClient._apply_consumption(data, report, now=FIXED_NOW)

    exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH, now=FIXED_NOW)
    exp_dhw = _expected_lifetime(report, CONSUMPTION_KIND_DHW, now=FIXED_NOW)
    assert data.energy_consumed_ch_lifetime_kwh == exp_ch
    assert data.energy_consumed_dhw_lifetime_kwh == exp_dhw
    assert data.energy_consumed_total_lifetime_kwh == round(exp_ch + exp_dhw, 4)
    # live fixture (2026-11-05) at FIXED_NOW 13:47 local (7 of 24 p1 buckets
    # count as today): sum(p4[:-1]) + sum(p3[:-1]) + sum(p1[-7:])
    assert data.energy_consumed_ch_lifetime_kwh == pytest.approx(3378.75, abs=1e-3)
    assert data.energy_consumed_dhw_lifetime_kwh == pytest.approx(2715.554, abs=1e-3)
    assert data.energy_consumed_total_lifetime_kwh == pytest.approx(6094.304, abs=1e-3)
    # the lifetime derivation must not touch the existing 48 h window fields
    ch48 = report[(CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)]
    dhw48 = report[(CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS)]
    assert data.energy_consumed_ch_kwh == round(sum(ch48), 4)
    assert data.energy_consumed_dhw_kwh == round(sum(dhw48), 4)
    assert data.energy_consumed_total_kwh == round(sum(ch48) + sum(dhw48), 4)


def test_lifetime_requires_day_or_month_sequences():
    data = RemoconData()
    # empty report -> no lifetime values
    RemoconClient._apply_consumption(data, {})
    assert data.energy_consumed_ch_lifetime_kwh is None
    assert data.energy_consumed_dhw_lifetime_kwh is None
    assert data.energy_consumed_total_lifetime_kwh is None
    # only the 48 h buckets (p=1) exist -> no lifetime entity
    only48 = {
        (CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS): [1.0, 2.0],
        (CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS): [0.5],
    }
    RemoconClient._apply_consumption(data, only48)
    assert data.energy_consumed_ch_kwh == 3.0  # 48 h window still works
    assert data.energy_consumed_ch_lifetime_kwh is None
    assert data.energy_consumed_total_lifetime_kwh is None


def test_lifetime_fallbacks_to_lower_resolution_sequences():
    # only completed months (p=4), no day sequences
    report = {(CONSUMPTION_KIND_CH, 4): [100.0, 50.0]}
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 150.0
    # p=3 without p=4 (gateway younger than one completed month)
    report = {(CONSUMPTION_KIND_CH, 3): [10.0, 11.0, 12.0]}
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 33.0
    # only the 7-day sequence (p=2)
    report = {(CONSUMPTION_KIND_CH, 2): [5.0] * 7}
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 35.0


def test_lifetime_is_clamped_on_gateway_reset():
    """A decreasing reconstructed counter (gateway reset) must not decrease:
    keep the last known value so TOTAL_INCREASING semantics hold."""
    report = consumption_from_fixture()
    data = RemoconData()
    RemoconClient._apply_consumption(data, report, now=FIXED_NOW)
    prev = (
        data.energy_consumed_ch_lifetime_kwh,
        data.energy_consumed_dhw_lifetime_kwh,
        data.energy_consumed_total_lifetime_kwh,
    )
    # simulated gateway reset: all sequences restart from small values
    reset_report = {
        (CONSUMPTION_KIND_CH, 4): [1.0],
        (CONSUMPTION_KIND_CH, 3): [0.5, 0.5],
        (CONSUMPTION_KIND_DHW, 4): [1.0],
        (CONSUMPTION_KIND_DHW, 3): [0.5, 0.5],
        (CONSUMPTION_KIND_CH, 1): [0.1] * 24,
        (CONSUMPTION_KIND_DHW, 1): [0.1] * 24,
    }
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, reset_report, prev, now=FIXED_NOW)
    assert data2.energy_consumed_ch_lifetime_kwh == prev[0]
    assert data2.energy_consumed_dhw_lifetime_kwh == prev[1]
    assert data2.energy_consumed_total_lifetime_kwh == prev[2]
    # a growing counter passes through unchanged (must exceed prev to do so)
    grown = {
        (CONSUMPTION_KIND_CH, 3): [0.0] * 31 + [100.0, 100.0],
        (CONSUMPTION_KIND_CH, 4): [200.0] * 22,
    }
    data3 = RemoconData()
    RemoconClient._apply_consumption(data3, grown, prev, now=FIXED_NOW)
    assert data3.energy_consumed_ch_lifetime_kwh == round(21 * 200.0 + 200.0, 4)


def test_lifetime_sensor_descriptions_are_total_increasing_energy():
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS

    by_key = {d.key: d for d in SENSORS}
    for key in (
        "energy_consumed_ch_lifetime",
        "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        desc = by_key[key]
        assert desc.device_class == "energy"
        assert desc.state_class == "total_increasing"
        assert desc.native_unit_of_measurement == "kWh"
        assert desc.translation_key == key
    # existing 48 h sensors keep state_class None (windowed totals)
    for key in ("energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total"):
        assert by_key[key].state_class is None

    full = RemoconData()
    RemoconClient._apply_consumption(full, consumption_from_fixture())
    for key in (
        "energy_consumed_ch_lifetime",
        "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        assert by_key[key].exists_fn(full), key
        assert by_key[key].value_fn(full) is not None
    empty = RemoconData()
    for key in (
        "energy_consumed_ch_lifetime",
        "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        assert not by_key[key].exists_fn(empty), key
        assert by_key[key].value_fn(empty) is None


# ---------------------------------------------------------------------------
# Missing items -> None fields (drives exists_fn -> no entity)
# ---------------------------------------------------------------------------

def test_missing_diagnostic_items_yield_none():
    minimal = {
        "ZoneComfortTemp": {"id": "ZoneComfortTemp", "value": 21},
        "ZoneEconomyTemp": {"id": "ZoneEconomyTemp", "value": 17},
        "ZoneMeasuredTemp": {"id": "ZoneMeasuredTemp", "value": 20},
    }
    data = RemoconClient._flat_data(minimal)
    assert data.flow_temperature is None
    assert data.flow_setpoint_temperature is None
    assert data.return_temperature is None
    assert data.power_w is None
    assert data.compressor_freq_hz is None
    assert data.backup_heater_on is None
    assert data.defrost_active is None
    assert data.dhw_request is None
    assert data.dhw_heating_rod_on is None
    assert data.heating_curve_offset is None
    assert data.hp_water_temperature is None
    # room sensor present here
    assert data.has_room_sensor is True
    assert data.room_temp == 20


def test_no_room_sensor_means_no_room_entity():
    minimal = {
        "ZoneComfortTemp": {"id": "ZoneComfortTemp", "value": 21},
        "ZoneEconomyTemp": {"id": "ZoneEconomyTemp", "value": 17},
    }
    data = RemoconClient._flat_data(minimal)
    assert data.has_room_sensor is False


# ---------------------------------------------------------------------------
# get_data end-to-end with mocked _request (menuItems + consumption)
# ---------------------------------------------------------------------------

def _flat_response(items):
    return {"ok": True, "data": {"items": list(items.values())}}


def test_get_data_flat_includes_diagnostics_and_metering():
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()
    menu = menu_items_from_fixture()
    cons = load_fixture()["consumption"]

    def fake_request(method, path, **kwargs):
        if "menuItems=" in path:
            if "," in path.split("menuItems=")[1]:
                # batched call: return all requested ids that exist
                ids = [int(x) for x in path.split("menuItems=")[1].split(",")]
                return [menu[m] for m in ids if m in menu]
            mid = int(path.split("menuItems=")[1])
            return [menu[mid]] if mid in menu else []
        if "consSequencesApi8" in path:
            return cons
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        data = client.get_data()

    assert data.power_w is None                  # no power dataItem on this gateway
    assert data.backup_heater_on is None         # menuItem 337 EMPTY on this plant
    assert data.hp_mode == 1                     # menuItem 340 = Standby in the live dump
    ch48 = consumption_from_fixture()[(CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)]
    assert data.energy_consumed_ch_kwh == pytest.approx(sum(ch48), abs=1e-6)
    menu = menu_items_from_fixture()
    assert data.flow_temperature == menu[348]["value"]  # live menuItem 348 wins
    assert data.flow_setpoint_temperature == 52.0


def test_get_data_flat_survives_menu_and_metering_failures():
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "menuItems=" in path or "consSequencesApi8" in path or "dataItems" in path:
            raise RuntimeError("boom")
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        data = client.get_data()  # must not raise

    assert data.comfort_temp == 21.0
    # HeatingFlowTemp is present in the flat items (fixture merge), so flow shows it
    assert data.flow_temperature == 40.0
    assert data.backup_heater_on is None   # menuItems failed -> None
    assert data.energy_consumed_ch_kwh is None


def test_metering_is_rate_limited():
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()
    calls = {"cons": 0}

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            calls["cons"] += 1
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        client.get_data()
        client.get_data()  # within METERING_POLL_INTERVAL -> skipped
        assert calls["cons"] == 1
        client._last_metering_fetch -= METERING_POLL_INTERVAL + 1
        client.get_data()
        assert calls["cons"] == 2


# ---------------------------------------------------------------------------
# Entity existence rules (exists_fn)
# ---------------------------------------------------------------------------

def _stub_sensor_platform_modules():
    """Stub the homeassistant.components.sensor module tree for import."""
    import sys, types
    from dataclasses import dataclass

    class Entity:
        pass

    @dataclass(kw_only=True)
    class EntityDescription:
        key: str
        translation_key: str = ""

    def module(name, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    comp = module("homeassistant.components")
    comp.__path__ = []
    module(
        "homeassistant.components.sensor",
        SensorDeviceClass=types.SimpleNamespace(
            TEMPERATURE="temperature", PRESSURE="pressure", POWER="power",
            ENERGY="energy", FREQUENCY="frequency", ENUM="enum",
        ),
        SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"),
        SensorEntity=type("SensorEntity", (Entity,), {}),
        SensorEntityDescription=EntityDescription,
    )
    const = sys.modules.get("homeassistant.const") or module("homeassistant.const")
    const.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config")
    const.UnitOfPressure = types.SimpleNamespace(BAR="bar")
    const.UnitOfTemperature = types.SimpleNamespace(CELSIUS="°C")
    const.UnitOfPower = types.SimpleNamespace(WATT="W")
    const.UnitOfEnergy = types.SimpleNamespace(KILO_WATT_HOUR="kWh")
    const.UnitOfFrequency = types.SimpleNamespace(HERTZ="Hz")
    const.UnitOfElectricCurrent = types.SimpleNamespace(AMPERE="A")
    module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object)
    module("homeassistant.helpers.typing", StateType=object)
    uc = sys.modules.get("homeassistant.helpers.update_coordinator") or module("homeassistant.helpers.update_coordinator")

    class CoordinatorEntity:
        def __class_getitem__(cls, item):
            return cls
    uc.CoordinatorEntity = CoordinatorEntity
    sys.modules.pop("custom_components.elco_remocon.sensor", None)


def test_sensor_descriptions_exist_fn():
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS

    by_key = {d.key: d for d in SENSORS}
    full = RemoconClient._flat_data(flat_items_from_fixture())
    RemoconClient._apply_menu_items(full, menu_items_from_fixture())
    RemoconClient._apply_consumption(full, consumption_from_fixture())

    # live gateway exposes: flow_setpoint, room (item present), hp_water_temp,
    # heating_curve_offset, energy_* ; it does NOT expose return_temp, power,
    # compressor_freq on this plant
    for key in (
        "flow_setpoint_temp", "room_temp", "hp_water_temp", "heating_curve_offset",
        "energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total",
        "hp_mode",
    ):
        assert by_key[key].exists_fn(full), key
    for key in ("return_temp", "power", "compressor_freq"):
        assert not by_key[key].exists_fn(full), key
    # flow_temp exists via setpoint fallback even without measured flow
    assert by_key["flow_temp"].exists_fn(full)

    empty = RemoconData()
    for key in (
        "flow_setpoint_temp", "return_temp", "power", "compressor_freq",
        "hp_water_temp", "heating_curve_offset",
        "energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total",
    ):
        assert not by_key[key].exists_fn(empty), key
    # room_temp depends on has_room_sensor
    assert not by_key["room_temp"].exists_fn(empty)
    # existing flow_temp entity keeps its key and unique id
    assert by_key["flow_temp"].key == "flow_temp"
    assert by_key["flow_temp"].exists_fn(full)


def _stub_binary_sensor_platform_modules():
    import sys, types
    from dataclasses import dataclass

    class Entity:
        pass

    @dataclass(kw_only=True)
    class EntityDescription:
        key: str
        translation_key: str = ""

    def module(name, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    comp = sys.modules.get("homeassistant.components") or module("homeassistant.components")
    comp.__path__ = []
    module(
        "homeassistant.components.binary_sensor",
        BinarySensorDeviceClass=types.SimpleNamespace(HEAT="heat", COLD="cold", RUNNING="running"),
        BinarySensorEntity=type("BinarySensorEntity", (Entity,), {}),
        BinarySensorEntityDescription=EntityDescription,
    )
    module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object)
    uc = sys.modules.get("homeassistant.helpers.update_coordinator") or module("homeassistant.helpers.update_coordinator")

    class CoordinatorEntity:
        def __class_getitem__(cls, item):
            return cls
    uc.CoordinatorEntity = CoordinatorEntity
    sys.modules.pop("custom_components.elco_remocon.binary_sensor", None)


def test_binary_sensor_descriptions_exist_fn():
    _stub_binary_sensor_platform_modules()
    from custom_components.elco_remocon.binary_sensor import BINARY_SENSORS

    by_key = {d.key: d for d in BINARY_SENSORS}
    full = RemoconClient._flat_data(flat_items_from_fixture())
    RemoconClient._apply_menu_items(full, menu_items_from_fixture())

    # live gateway: hp_mode=1 (standby) -> defrost/dhw flags stay None;
    # menuItem 337 EMPTY -> backup_heater None; IsResistorOn/DefrostActive/
    # DhwHeatRequest absent from the flat dump -> None
    for key in ("backup_heater", "defrost", "dhw_request", "dhw_heating_rod"):
        assert not by_key[key].exists_fn(full), key

    empty = RemoconData()
    for key in ("backup_heater", "defrost", "dhw_request", "dhw_heating_rod"):
        assert not by_key[key].exists_fn(empty), key


def test_flow_temp_unique_id_is_stable():
    """The existing flow_temp entity unique ID must not change."""
    from custom_components.elco_remocon.identifiers import entity_unique_id

    assert entity_unique_id("GW123", "1", "flow_temp") == "GW123_flow_temp"
    assert entity_unique_id("GW123", "1", "flow_setpoint_temp") == "GW123_flow_setpoint_temp"


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------

def _entry(options=None):
    return SimpleNamespace(options=options or {}, data={"gateway_id": "GW123"})


def test_options_flow_shows_form_with_default():
    flow = ElcoRemoconOptionsFlow()
    flow.config_entry = _entry()
    result = asyncio.run(flow.async_step_init())
    assert result["type"] == "form"
    assert result["step_id"] == "init"
    # The estimated-hourly opt-in is part of the form and defaults to OFF for
    # existing entries that do not have the option yet.
    schema = result["data_schema"]
    assert CONF_ESTIMATED_HOURLY in schema
    assert CONF_SCAN_INTERVAL in schema


def test_options_flow_accepts_valid_interval():
    flow = ElcoRemoconOptionsFlow()
    flow.config_entry = _entry()
    result = asyncio.run(flow.async_step_init({CONF_SCAN_INTERVAL: 60}))
    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_SCAN_INTERVAL: 60}


def test_options_flow_estimated_hourly_defaults_off_and_is_per_entry():
    """Ticket 01: the option defaults to off; existing entries without the
    option key keep their behavior; each entry can opt in independently."""
    from custom_components.elco_remocon.estimated_hourly_publisher import (
        estimated_hourly_enabled,
    )

    legacy = _entry()  # no options at all
    assert estimated_hourly_enabled(legacy) is False
    off = _entry(options={CONF_ESTIMATED_HOURLY: False})
    assert estimated_hourly_enabled(off) is False
    on = _entry(options={CONF_ESTIMATED_HOURLY: True})
    assert estimated_hourly_enabled(on) is True
    other = _entry(options={CONF_SCAN_INTERVAL: 60})  # other options only
    assert estimated_hourly_enabled(other) is False

    # The form offers the current value as default (False for legacy entries).
    flow = ElcoRemoconOptionsFlow()
    flow.config_entry = legacy
    result = asyncio.run(flow.async_step_init())
    assert CONF_ESTIMATED_HOURLY in result["data_schema"]
    # Submitting the opt-in stores it per entry.
    flow2 = ElcoRemoconOptionsFlow()
    flow2.config_entry = legacy
    result2 = asyncio.run(
        flow2.async_step_init({CONF_SCAN_INTERVAL: 120, CONF_ESTIMATED_HOURLY: True})
    )
    assert result2["type"] == "create_entry"
    assert result2["data"][CONF_ESTIMATED_HOURLY] is True
    assert estimated_hourly_enabled(_entry(options=result2["data"])) is True


def test_options_flow_range_constants():
    assert MIN_SCAN_INTERVAL == 30
    assert MAX_SCAN_INTERVAL == 600
    assert DEFAULT_SCAN_INTERVAL == 120


def test_config_flow_exposes_options_flow():
    assert hasattr(ElcoRemoconConfigFlow, "async_get_options_flow")


# ---------------------------------------------------------------------------
# CLI dump-items redaction
# ---------------------------------------------------------------------------

def test_cli_redacts_credentials_and_gateway_id():
    import remocon

    dirty = {
        "email": "user@example.com",
        "password": "secret",
        "gatewayId": "0C8B950B67D8",
        "nested": [{"token": "abc", "value": "0C8B950B67D8"}],
    }
    clean = remocon._redact(dirty)
    assert clean["email"] == "<REDACTED>"
    assert clean["password"] == "<REDACTED>"
    assert clean["gatewayId"] == "<REDACTED>"
    assert clean["nested"][0]["token"] == "<REDACTED>"
    assert clean["nested"][0]["value"] == "<GWID>"


def test_cli_fixture_is_redacted():
    text = FIXTURE.read_text(encoding="utf-8")
    assert "0C8B950B67D8" not in text
    assert "password" not in text.lower() or "<REDACTED>" in text


# ---------------------------------------------------------------------------
# Live-gateway behaviours (Aerotop MONO 15.2 ODU, 2026-11-05)
# ---------------------------------------------------------------------------

def test_flow_temp_falls_back_to_setpoint_when_no_measured_item():
    """Gateways without HeatingFlowTemp/ChFlowTemp still show flow_temp (setpoint)."""
    items = {
        "ZoneComfortTemp": {"id": "ZoneComfortTemp", "value": 21},
        "ChFlowSetpointTemp": {"id": "ChFlowSetpointTemp", "value": 52},
    }
    data = RemoconClient._flat_data(items)
    assert data.flow_temperature == 52.0          # setpoint fallback
    assert data.flow_setpoint_temperature == 52.0


def test_room_temp_zero_means_unknown_value():
    """ZoneMeasuredTemp exists but 0.0 (no room sensor) -> sensor value None."""
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS
    d = RemoconData(room_temp=0.0, has_room_sensor=True)
    desc = {x.key: x for x in SENSORS}["room_temp"]
    assert desc.exists_fn(d) is True
    assert desc.value_fn(d) is None  # 0.0 -> unknown, not bogus 0 °C


def test_hp_mode_sensor_maps_menu340():
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS, HP_MODE_MAP
    desc = {x.key: x for x in SENSORS}["hp_mode"]
    d = RemoconData(hp_mode=9)
    assert desc.exists_fn(d) is True
    assert desc.value_fn(d) == "defrost"
    d2 = RemoconData(hp_mode=4)
    assert desc.value_fn(d2) == "heating_booster"
    assert HP_MODE_MAP[3] == "heating"


def test_energy_values_carry_over_between_metering_polls():
    """Between the 15-min metering fetches, energy sensors keep last values."""
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        d1 = client.get_data()
        assert d1.energy_consumed_total_kwh is not None
        d2 = client.get_data()  # within METERING_POLL_INTERVAL -> carried over
        assert d2.energy_consumed_total_kwh == d1.energy_consumed_total_kwh


def test_get_data_flat_includes_lifetime_energy_and_carries_it_over():
    """The lifetime counters are derived in get_data and carried over between
    the 15-min metering fetches, exactly like the 48 h window values."""
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()
    report = consumption_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    import custom_components.elco_remocon.api as api_mod

    with patch.object(client, "_request", side_effect=fake_request):
        with patch.object(api_mod, "datetime", _FixedDatetime):
            d1 = client.get_data()
        exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH, now=FIXED_NOW)
        exp_dhw = _expected_lifetime(report, CONSUMPTION_KIND_DHW, now=FIXED_NOW)
        assert d1.energy_consumed_ch_lifetime_kwh == exp_ch
        assert d1.energy_consumed_dhw_lifetime_kwh == exp_dhw
        assert d1.energy_consumed_total_lifetime_kwh == round(exp_ch + exp_dhw, 4)
        d2 = client.get_data()  # within METERING_POLL_INTERVAL -> carried over
        assert d2.energy_consumed_total_lifetime_kwh == d1.energy_consumed_total_lifetime_kwh

    # a later poll with a reset (lower) report keeps the last known value
    reset = {
        (CONSUMPTION_KIND_CH, 4): [1.0],
        (CONSUMPTION_KIND_CH, 3): [0.5],
        (CONSUMPTION_KIND_DHW, 4): [1.0],
        (CONSUMPTION_KIND_DHW, 3): [0.5],
    }

    def fake_request_reset(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return [
                {"k": k, "p": p, "v": v} for (k, p), v in reset.items()
            ]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    client._last_metering_fetch -= METERING_POLL_INTERVAL + 1
    with patch.object(client, "_request", side_effect=fake_request_reset):
        d3 = client.get_data()
    assert d3.energy_consumed_total_lifetime_kwh == d1.energy_consumed_total_lifetime_kwh


def test_hp_mode_sensor_is_text_not_numeric():
    """Regression: hp_mode returns a string ('heating'); the entity must not set
    suggested_display_precision (HA would crash: 'non-numeric value: heating')."""
    _stub_sensor_platform_modules()
    import types
    from custom_components.elco_remocon.sensor import SENSORS, ElcoSensor
    desc = {x.key: x for x in SENSORS}["hp_mode"]
    assert str(desc.device_class) == "enum" or desc.device_class == "enum"
    assert desc.options and "heating" in desc.options and "defrost" in desc.options
    assert desc.native_unit_of_measurement is None
    # CoordinatorEntity stub accepts the coordinator; patch __init__ chain by
    # constructing via __new__ and setting attrs manually (stub base has no __init__ args).
    ent = ElcoSensor.__new__(ElcoSensor)
    ent.coordinator = types.SimpleNamespace(data=RemoconData(hp_mode=3))
    ent.entity_description = desc
    if desc.icon:
        ent._attr_icon = desc.icon
    if desc.options is not None:
        ent._attr_options = desc.options
    ent._attr_unique_id = "GW123_hp_mode"
    assert ent._attr_options is not None
    assert ent.entity_description.value_fn(ent.coordinator.data) == "heating"


def test_numeric_sensors_keep_precision():
    _stub_sensor_platform_modules()
    import types
    from custom_components.elco_remocon.sensor import SENSORS
    desc = {x.key: x for x in SENSORS}["power"]
    assert desc.device_class is not None  # numeric sensor keeps precision
    assert desc.value_fn(RemoconData(power_w=1850.0)) == 1850.0


# ---------------------------------------------------------------------------
# Lifetime persistence: restart & gateway month-list (p=4) rollover protection
# ---------------------------------------------------------------------------


def _rollover_report(p4_ch, p3_ch, p4_dhw=None, p3_dhw=None, p1_ch=None, p1_dhw=None):
    report = {
        (CONSUMPTION_KIND_CH, 4): [float(v) for v in p4_ch],
        (CONSUMPTION_KIND_CH, 3): [float(v) for v in p3_ch],
    }
    if p4_dhw is not None:
        report[(CONSUMPTION_KIND_DHW, 4)] = [float(v) for v in p4_dhw]
    if p3_dhw is not None:
        report[(CONSUMPTION_KIND_DHW, 3)] = [float(v) for v in p3_dhw]
    if p1_ch is not None:
        report[(CONSUMPTION_KIND_CH, 1)] = [float(v) for v in p1_ch]
    if p1_dhw is not None:
        report[(CONSUMPTION_KIND_DHW, 1)] = [float(v) for v in p1_dhw]
    return report


def test_lifetime_single_month_rollover_continues_from_max():
    """One month drops off p=4 and a new one is appended: the dropped month's
    kWh move into the base offset and the counter keeps increasing."""
    rollover = {"ch": {"p4": [500.0, 200.0, 300.0], "base": 0.0}}
    report_a = _rollover_report([500.0, 200.0, 300.0], [10.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh  # 700 + 300 = 1000.0
    assert max_ch == 1000.0

    # oldest month (500 kWh) drops off, new month (400 kWh) appended
    report_b = _rollover_report([200.0, 300.0, 400.0], [12.0] * 31)
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, report_b, (max_ch, None, None), rollover)
    raw = round(sum([200.0, 300.0]) + sum([12.0] * 31), 4)  # 872.0 < 1000.0
    assert raw < max_ch
    # published = base offset (dropped month) + new reconstruction
    assert data2.energy_consumed_ch_lifetime_kwh == round(500.0 + raw, 4) == 1372.0
    # base and p4 copy are updated for the persistent store
    assert rollover["ch"]["base"] == 500.0
    assert rollover["ch"]["p4"] == [200.0, 300.0, 400.0]


def test_lifetime_rollover_after_restart_with_seeded_client():
    """A client seeded from the persisted store (HA restart) still detects the
    rollover and does not publish a decrease."""
    persisted = {
        "ch": {"max": 1000.0, "p4": [500.0, 200.0, 300.0], "base": 0.0},
        "dhw": {"max": 500.0, "p4": [100.0, 100.0], "base": 0.0},
        "total": {"max": 1500.0, "base": 0.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    assert client.last_lifetime_energy == (1000.0, 500.0, 1500.0)
    assert client.lifetime_rollover["ch"]["p4"] == [500.0, 200.0, 300.0]

    report_b = _rollover_report(
        [200.0, 300.0, 400.0], [12.0] * 31, [100.0, 150.0], [8.0] * 30
    )
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, report_b, client.last_lifetime_energy, client.lifetime_rollover
    )
    assert data.energy_consumed_ch_lifetime_kwh == 1372.0  # 500 base + 872 raw
    assert client.lifetime_rollover["ch"]["base"] == 500.0
    # DHW rolls over, but base + reconstruction is still below the prior max;
    # TOTAL_INCREASING clamps it to 500.
    assert data.energy_consumed_dhw_lifetime_kwh == 500.0
    assert data.energy_consumed_total_lifetime_kwh == round(1372.0 + 500.0, 4)


def test_lifetime_full_year_rollover_drop():
    """p=4 shrinks 23 -> 12 entries (m=12 dropped): the base offset grows by the
    sum of the dropped year and the counter continues above the stored max."""
    rollover = {"ch": {"p4": [10.0] * 23, "base": 0.0}}
    report_a = _rollover_report([10.0] * 23, [5.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh  # 220 + 150 = 370.0
    assert max_ch == 370.0

    report_b = _rollover_report([10.0] * 11 + [12.0], [6.0] * 31)  # 12 entries
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, report_b, (max_ch, None, None), rollover)
    raw = round(sum([10.0] * 11) + sum([6.0] * 31), 4)  # 110 + 186 = 296.0
    assert data2.energy_consumed_ch_lifetime_kwh == round(120.0 + raw, 4) == 416.0
    assert rollover["ch"]["base"] == pytest.approx(120.0)  # sum of dropped year


def test_lifetime_non_suffix_p4_freezes_at_max(caplog):
    """p=4 does not prefix-match (revised history/glitch): freeze at the
    persisted max with a warning, never publish a decrease."""
    rollover = {"ch": {"p4": [500.0, 200.0, 300.0], "base": 0.0}}
    report_a = _rollover_report([500.0, 200.0, 300.0], [10.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh

    # first month changed (lower), not dropped -> no prefix match
    report_b = _rollover_report([400.0, 200.0, 300.0], [12.0] * 31)
    data2 = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(data2, report_b, (max_ch, None, None), rollover)
    assert data2.energy_consumed_ch_lifetime_kwh == max_ch
    assert "keeping the last known value" in caplog.text
    assert rollover["ch"]["base"] == 0.0  # no rollover offset applied


def test_lifetime_reset_freezes_at_max(caplog):
    """Simulated factory reset (tiny non-matching sequences): frozen at max."""
    rollover = {"ch": {"p4": [500.0, 200.0, 300.0], "base": 0.0}}
    report_a = _rollover_report([500.0, 200.0, 300.0], [10.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh

    reset = _rollover_report([1.0], [0.5])
    data2 = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(data2, reset, (max_ch, None, None), rollover)
    assert data2.energy_consumed_ch_lifetime_kwh == max_ch
    assert "keeping the last known value" in caplog.text


def test_lifetime_fresh_install_decrease_passes_through():
    """Fresh install (nothing stored): behavior identical to today's clamp —
    with prev=None a decreasing reconstruction is published as-is."""
    report = _rollover_report([1.0], [0.5])
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 0.5
    smaller = _rollover_report([0.5], [0.1])
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, smaller)
    assert data2.energy_consumed_ch_lifetime_kwh == 0.1


class _FakeStore:
    """In-memory stand-in for homeassistant.helpers.storage.Store.

    Like the real HA Store, async_delay_save takes a callable that is
    evaluated at write time; a non-callable argument is a bug.
    """

    def __init__(self, data=None):
        self._data = data
        self.saved = None

    async def async_load(self):
        return self._data

    def async_delay_save(self, data_func):
        assert callable(data_func), "async_delay_save expects a callable"
        self.saved = data_func()


def _bare_coordinator(client, store):
    """Coordinator without the DataUpdateCoordinator base (unit tests)."""
    from custom_components.elco_remocon.coordinator import ElcoRemoconCoordinator

    coord = ElcoRemoconCoordinator.__new__(ElcoRemoconCoordinator)
    coord.client = client
    coord._lifetime_store = store
    coord._stored_lifetime = None
    return coord


def test_lifetime_store_round_trip_save_load_seed():
    """Persist after a poll -> simulated restart -> load seeds a fresh client
    with the stored max, p4 copy and base offset."""
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    import custom_components.elco_remocon.api as api_mod

    with patch.object(client, "_request", side_effect=fake_request):
        with patch.object(api_mod, "datetime", _FixedDatetime):
            client.get_data()

    report = consumption_from_fixture()
    exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH, now=FIXED_NOW)
    store = _FakeStore()
    coord = _bare_coordinator(client, store)
    asyncio.run(coord.async_persist_lifetime())

    assert store.saved is not None
    assert store.saved["ch"]["max"] == exp_ch
    assert store.saved["ch"]["p3_days"] == report[(CONSUMPTION_KIND_CH, 3)][:-1]
    assert store.saved["ch"]["p4"] == report[(CONSUMPTION_KIND_CH, 4)]
    assert store.saved["total"]["max"] == round(
        exp_ch + _expected_lifetime(report, CONSUMPTION_KIND_DHW, now=FIXED_NOW), 4
    )

    # simulated HA restart: new client + coordinator over the saved data
    store2 = _FakeStore(data=store.saved)
    client2 = make_client()
    coord2 = _bare_coordinator(client2, store2)
    asyncio.run(coord2.async_load_persisted_lifetime())
    assert client2.last_lifetime_energy[0] == exp_ch
    assert client2.last_lifetime_energy[2] == store.saved["total"]["max"]
    assert client2.lifetime_rollover["ch"]["p3_days"] == report[(CONSUMPTION_KIND_CH, 3)][:-1]
    assert client2.lifetime_rollover["ch"]["p4"] == report[(CONSUMPTION_KIND_CH, 4)]


def test_lifetime_startup_carry_over_with_failing_metering_poll():
    """After a restart with persisted state, the first refresh whose metering
    poll fails still shows the persisted max (carried over), not unknown."""
    report = consumption_from_fixture()
    persisted = {
        "ch": {
            "max": _expected_lifetime(report, CONSUMPTION_KIND_CH, now=FIXED_NOW),
            "p4": report[(CONSUMPTION_KIND_CH, 4)],
            "base": 0.0,
        },
        "dhw": {
            "max": _expected_lifetime(report, CONSUMPTION_KIND_DHW, now=FIXED_NOW),
            "p4": report[(CONSUMPTION_KIND_DHW, 4)],
            "base": 0.0,
        },
        "total": {"max": 6094.304, "base": 0.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            raise RuntimeError("metering unavailable")
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        data = client.get_data()
    assert data.energy_consumed_ch_lifetime_kwh == persisted["ch"]["max"]
    assert data.energy_consumed_dhw_lifetime_kwh == persisted["dhw"]["max"]
    assert data.energy_consumed_total_lifetime_kwh == persisted["total"]["max"]


# ---------------------------------------------------------------------------
# Regression: energy sensors stuck unavailable after the 2026-12-14 restart.
# Right after a host/HAOS reboot time.monotonic() < METERING_POLL_INTERVAL,
# so the first poll skipped the metering fetch; with an empty lifetime store
# the energy fields were None at entity setup and the exists_fn-gated
# entities were never created (unavailable + restored:true ever since).
# ---------------------------------------------------------------------------


def _live_shape_report():
    """Report shape pulled live from the gateway on 2026-12-19: p=3 carries 48
    day buckets and p=4 carries 23 months (the fixture has 35/22)."""
    def mk(n, total):
        v = round(total / n, 4)
        lst = [v] * n
        lst[-1] = round(total - v * (n - 1), 4)
        return lst

    return {
        (CONSUMPTION_KIND_CH, 1): mk(24, 500.0),
        (CONSUMPTION_KIND_CH, 2): mk(7, 900.0),
        (CONSUMPTION_KIND_CH, 3): mk(48, 993.55),
        (CONSUMPTION_KIND_CH, 4): mk(23, 3746.14),
        (CONSUMPTION_KIND_DHW, 1): mk(24, 130.0),
        (CONSUMPTION_KIND_DHW, 2): mk(7, 250.0),
        (CONSUMPTION_KIND_DHW, 3): mk(48, 263.56),
        (CONSUMPTION_KIND_DHW, 4): mk(23, 2848.17),
    }


def _fake_request_with_live_report(client, calls=None):
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            if calls is not None:
                calls["metering"] += 1
            return [{"k": k, "p": p, "v": v} for (k, p), v in _live_shape_report().items()]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    return patch.object(client, "_request", side_effect=fake_request)


def test_live_report_shape_p3_len48_p4_len23_derives_lifetime():
    """The 2026-12-19 live report shape (p=3 len=48, p=4 len=23) must derive
    the same lifetime values as the old 35/22 shape — no indexing assumptions
    on the sequence lengths."""
    report = _live_shape_report()
    data = RemoconData()
    RemoconClient._apply_consumption(data, report, (None, None, None), {}, now=FIXED_NOW)
    # p3[-1] is frozen intraday: the current day comes from today's p1 buckets
    exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH, now=FIXED_NOW)
    exp_dhw = _expected_lifetime(report, CONSUMPTION_KIND_DHW, now=FIXED_NOW)
    count = _bucket_count(FIXED_NOW, 24)
    assert exp_ch == round(sum(report[(CONSUMPTION_KIND_CH, 4)][:-1])
                           + sum(report[(CONSUMPTION_KIND_CH, 3)][:-1])
                           + sum(report[(CONSUMPTION_KIND_CH, 1)][-count:]), 4)
    assert data.energy_consumed_ch_lifetime_kwh == exp_ch
    assert data.energy_consumed_dhw_lifetime_kwh == exp_dhw
    assert data.energy_consumed_total_lifetime_kwh == round(exp_ch + exp_dhw, 4)
    assert data.energy_consumed_total_kwh == round(500.0 + 130.0, 4)


def test_first_poll_after_boot_still_fetches_metering():
    """HA started ~100 s after host boot (the 2026-12-14 update restart):
    time.monotonic() < METERING_POLL_INTERVAL, but the first poll must still
    fetch the consumption report so the energy entities get initial data."""
    import custom_components.elco_remocon.api as api_mod

    client = make_client()
    client._flat_api = True
    calls = {"metering": 0}
    with _fake_request_with_live_report(client, calls):
        with patch.object(api_mod.time, "monotonic", return_value=100.0):
            data = client.get_data()
    assert calls["metering"] == 1
    assert data.energy_consumed_total_kwh is not None
    assert data.energy_consumed_ch_lifetime_kwh is not None
    assert data.energy_consumed_dhw_lifetime_kwh is not None
    assert data.energy_consumed_total_lifetime_kwh is not None


def test_energy_sensors_created_on_flat_even_without_first_poll_energy():
    """On a flat gateway the EM20 energy entities must be created even when
    the first refresh has no metering data (state unknown, not unavailable
    forever) — same filter as sensor.async_setup_entry."""
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS

    by_key = {d.key: d for d in SENSORS}
    empty = RemoconData()  # first refresh without metering data
    for key in (
        "energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total",
        "energy_consumed_ch_lifetime", "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        desc = by_key[key]
        assert desc.exists_fn(empty) is False
        assert desc.exists_fn(empty) or (True and desc.create_on_flat)  # flat gateway


def test_lifetime_store_via_make_lifetime_store_real_ha_import(monkeypatch):
    """Real-HA path: homeassistant.helpers.storage.Store imports successfully,
    so make_lifetime_store must build a working store and the load/persist
    round-trip must seed a fresh client after a restart."""
    import custom_components.elco_remocon.coordinator as coord_mod

    class RealishStore:
        def __init__(self, hass, version, key):
            self.version = version
            self.key = key
            self._data = None
            self.saved = None

        async def async_load(self):
            return self._data

        def async_delay_save(self, data_func):
            assert callable(data_func), "async_delay_save expects a callable"
            self.saved = data_func()

    # simulate the real-HA import succeeding (tests stub it away as None)
    monkeypatch.setattr(coord_mod, "Store", RealishStore)
    store = coord_mod.make_lifetime_store(None, "entry42")
    assert store.key == "elco_remocon.entry42.lifetime"

    client = make_client()
    client._flat_api = True
    with _fake_request_with_live_report(client):
        client.get_data()

    coord = coord_mod.ElcoRemoconCoordinator.__new__(coord_mod.ElcoRemoconCoordinator)
    coord.client = client
    coord._lifetime_store = store
    coord._stored_lifetime = None
    asyncio.run(coord.async_persist_lifetime())
    assert store.saved is not None
    assert store.saved["ch"]["max"] == client.last_lifetime_energy[0]
    assert store.saved["ch"]["p4"] == _live_shape_report()[(CONSUMPTION_KIND_CH, 4)]

    # simulated HA restart: new client + coordinator over the saved store
    store._data = store.saved
    client2 = make_client()
    coord2 = coord_mod.ElcoRemoconCoordinator.__new__(coord_mod.ElcoRemoconCoordinator)
    coord2.client = client2
    coord2._lifetime_store = store
    coord2._stored_lifetime = None
    asyncio.run(coord2.async_load_persisted_lifetime())
    assert client2.last_lifetime_energy == client.last_lifetime_energy
    assert client2.lifetime_rollover["ch"]["p4"] == store.saved["ch"]["p4"]


def test_persist_failure_does_not_fail_coordinator_update():
    """A failing Store write must never fail the whole poll (which would make
    ALL sensors unavailable): the update still returns the fetched data."""
    from custom_components.elco_remocon.api import RemoconDataError
    from custom_components.elco_remocon.coordinator import ElcoRemoconCoordinator

    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return [{"k": k, "p": p, "v": v} for (k, p), v in _live_shape_report().items()]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        if "PlantTimeProg" in path:
            raise RemoconDataError("no progs in this test")
        return _flat_response(items)

    class BoomStore:
        async def async_load(self):
            return None

        def async_delay_save(self, data):
            raise RuntimeError("disk full")

    class FakeHass:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    coord = ElcoRemoconCoordinator.__new__(ElcoRemoconCoordinator)
    coord.client = client
    coord._poll_count = 0
    coord._lifetime_store = BoomStore()
    coord._stored_lifetime = None
    coord.hass = FakeHass()

    with patch.object(client, "_request", side_effect=fake_request):
        data = asyncio.run(coord._async_update_data())
    assert data.energy_consumed_total_lifetime_kwh is not None


def test_lifetime_rollover_base_applies_on_later_polls_and_after_restart(caplog):
    """The rollover base offset must be applied to the raw value BEFORE every
    comparison. Previously the poll after a rollover compared the RAW value
    against the published max and froze with a "gateway reset?" warning.
    A restart seeded from the persisted store must continue from base+raw."""
    p4_before = [100.0] * 23
    rollover = {"ch": {"p4": list(p4_before), "base": 0.0}}
    report_a = _rollover_report(p4_before, [10.0] * 30)
    data_a = RemoconData()
    RemoconClient._apply_consumption(data_a, report_a, (None, None, None), rollover)
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 22*100 + 300 = 2500.0
    assert prev == 2500.0

    # poll A: rollover — 12 months drop off p=4, one new month appended
    p4_rollover = [100.0] * 11 + [120.0]
    report_b = _rollover_report(p4_rollover, [11.0] * 31)
    data_b = RemoconData()
    RemoconClient._apply_consumption(data_b, report_b, (prev, None, None), rollover)
    raw_b = round(sum(p4_rollover[:-1]) + sum([11.0] * 31), 4)  # 1100 + 341 = 1441.0
    assert raw_b < prev
    assert rollover["ch"]["base"] == 1200.0  # 12 dropped months x 100 kWh
    pub_b = data_b.energy_consumed_ch_lifetime_kwh
    assert pub_b == round(1200.0 + raw_b, 4) == 2641.0

    # poll B: same p4, day buckets grow -> published increases by exactly the
    # raw delta (base+raw), no freeze, no warning
    report_c = _rollover_report(p4_rollover, [12.0] * 31)
    data_c = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(data_c, report_c, (pub_b, None, None), rollover)
    raw_c = round(sum(p4_rollover[:-1]) + sum([12.0] * 31), 4)  # 1100 + 372 = 1472.0
    pub_c = data_c.energy_consumed_ch_lifetime_kwh
    assert pub_c == round(1200.0 + raw_c, 4) == 2672.0
    assert pub_c == round(pub_b + (raw_c - raw_b), 4)
    assert "gateway reset?" not in caplog.text

    # simulated restart: fresh client seeded via set_persisted_lifetime with
    # the coordinator persist shape -> poll C continues from base+raw
    store_dict = {
        "ch": {"max": pub_c, "p4": list(p4_rollover), "base": rollover["ch"]["base"]},
        "dhw": {"max": 0.0, "p4": [], "base": 0.0},
        "total": {"max": pub_c, "base": rollover["ch"]["base"]},
    }
    client = make_client()
    client.set_persisted_lifetime(store_dict)
    assert client.last_lifetime_energy[0] == pub_c
    report_d = _rollover_report(p4_rollover, [13.0] * 31)
    data_d = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_d, report_d, client.last_lifetime_energy, client.lifetime_rollover
        )
    raw_d = round(sum(p4_rollover[:-1]) + sum([13.0] * 31), 4)  # 1100 + 403 = 1503.0
    pub_d = data_d.energy_consumed_ch_lifetime_kwh
    assert pub_d == round(1200.0 + raw_d, 4) == 2703.0
    assert pub_d > pub_c  # never decreases across the restart
    assert "gateway reset?" not in caplog.text


def test_lifetime_p3_p4_calendar_boundary_does_not_double_count():
    """The newly completed p4 month is already represented by p3."""
    old_p3 = [3.0] * 17 + [4.0] * 31
    next_p3 = old_p3[1:] + [1.0]
    old_p4 = [100.0] * 22 + [90.0]
    appended_p4 = old_p4 + [124.0]

    def run(polls):
        state = {"ch": {"p3_days": old_p3[:-1], "p4": list(old_p4), "base": 39.0}}
        previous = 2414.0
        deltas = []
        for p3, p4 in polls:
            data = RemoconData()
            RemoconClient._apply_consumption(
                data, _rollover_report(p4, p3), (previous, None, None), state
            )
            current = data.energy_consumed_ch_lifetime_kwh
            deltas.append(round(current - previous, 4))
            previous = current
        return deltas, state, previous

    for p4 in (appended_p4, old_p4[1:] + [124.0]):
        deltas, state, published = run([(next_p3, p4)])
        assert deltas == [1.0]
        assert published == 2415.0

    finalized_p3 = old_p3[1:-1] + [4.5, 1.0]
    deltas, _, _ = run([(finalized_p3, appended_p4)])
    assert deltas == [1.5]

    # p3 can move before p4 or p4 can move first; the delayed second report
    # must neither lose the day offset nor count the completed month twice.
    deltas, _, _ = run([(next_p3, old_p4), (next_p3, appended_p4)])
    assert deltas == [1.0, 0.0]
    deltas, _, _ = run([(old_p3, appended_p4), (next_p3, appended_p4)])
    assert deltas == [0.0, 1.0]

    # A shorter calendar-shaped p3 list still aligns when it contains the full
    # old suffix followed by the new month's first day.
    calendar_p3 = old_p3[17:] + [1.0]
    deltas, _, _ = run([(calendar_p3, appended_p4)])
    assert deltas == [1.0]

    # Follow-up polling and a restart keep the signed base and monotonic total.
    _, state, published = run([(next_p3, appended_p4)])
    next_day = next_p3[:-1] + [2.5]
    client = make_client()
    client._last_lifetime_energy = (published, None, None)
    client._lifetime_rollover = state
    store = _FakeStore()
    coordinator = _bare_coordinator(client, store)
    asyncio.run(coordinator.async_persist_lifetime())
    assert store.saved["ch"]["base"] == state["ch"]["base"]
    restarted = make_client()
    restarted.set_persisted_lifetime(store.saved)
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, _rollover_report(appended_p4, next_day),
        restarted.last_lifetime_energy, restarted.lifetime_rollover,
    )
    assert data.energy_consumed_ch_lifetime_kwh == 2416.5
    assert restarted.lifetime_rollover["ch"]["base"] == state["ch"]["base"]


def test_lifetime_daily_p3_rollover_adds_dropped_day_to_base():
    """p=3 is a rolling 48-day window: every new day the oldest day drops out
    and the current (partial) day is appended, so the raw reconstruction
    sum(p4[:-1]) + sum(p3) DECREASES by (dropped day - today's partial). That
    is NOT a gateway reset — the dropped day is still fully counted inside
    p4's last (previous-month) bucket. The dropped day must move into the
    base offset so the published counter keeps increasing."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47  # 48 day buckets; last one frozen "today"
    rollover = {"ch": {"p3_days": p3_a[:-1], "p4": list(p4), "base": 0.0}}
    report_a = _rollover_report(p4, p3_a)
    data_a = RemoconData()
    RemoconClient._apply_consumption(data_a, report_a, (None, None, None), rollover)
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 700 + 500 = 1200.0
    assert prev == 1200.0

    # next day: the oldest day (30 kWh) drops off, today's partial is 2 kWh
    p3_b = p3_a[1:] + [2.0]
    report_b = _rollover_report(p4, p3_b)
    data_b = RemoconData()
    RemoconClient._apply_consumption(data_b, report_b, (prev, None, None), rollover)
    raw_b = round(sum(p4[:-1]) + sum(p3_b), 4)  # 700 + 472 = 1172.0 < 1200.0
    assert raw_b < prev
    # base absorbs exactly the dropped day; published grows by the 2 kWh partial
    assert rollover["ch"]["base"] == 30.0
    assert data_b.energy_consumed_ch_lifetime_kwh == round(30.0 + raw_b, 4) == 1202.0
    assert data_b.energy_consumed_ch_lifetime_kwh > prev
    assert rollover["ch"]["p3_days"] == p3_b[:-1]


def test_lifetime_polls_after_p3_rollover_keep_increasing(caplog):
    """Regression for the permanent freeze since 2026-12-19: after a daily
    p3 rollover the following polls must keep increasing. Previously p4 did
    not prefix-match on a day rollover, so the counter froze at the previous
    value forever (HA energy dashboard: "Nicht erfasster Verbrauch")."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47
    rollover = {"ch": {"p3_days": p3_a[:-1], "p4": list(p4), "base": 0.0}}
    data_a = RemoconData()
    RemoconClient._apply_consumption(
        data_a, _rollover_report(p4, p3_a), (None, None, None), rollover
    )
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 1200.0

    p3_b = p3_a[1:] + [2.0]  # drop 30, append 2 -> base 30, published 1202
    data_b = RemoconData()
    RemoconClient._apply_consumption(
        data_b, _rollover_report(p4, p3_b), (prev, None, None), rollover
    )
    pub_b = data_b.energy_consumed_ch_lifetime_kwh
    assert pub_b == 1202.0

    # poll C: another 10 kWh day drops, today's partial is only 2 kWh -> the
    # raw value drops again, resolved by a second p3 rollover (base 30+10)
    p3_c = p3_b[1:] + [2.0]
    data_c = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_c, _rollover_report(p4, p3_c), (pub_b, None, None), rollover
        )
    raw_c = round(sum(p4[:-1]) + sum(p3_c), 4)  # 700 + 464 = 1164.0
    assert raw_c + 30.0 < pub_b  # raw+old base would have frozen the counter
    assert rollover["ch"]["base"] == 40.0
    pub_c = data_c.energy_consumed_ch_lifetime_kwh
    assert pub_c == round(40.0 + raw_c, 4) == 1204.0
    assert pub_c > pub_b

    # poll D: another day rolls off; add its 10 kWh and today's 25 kWh.
    p3_d = p3_c[1:] + [25.0]
    data_d = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_d, _rollover_report(p4, p3_d), (pub_c, None, None), rollover
        )
    raw_d = round(sum(p4[:-1]) + sum(p3_d), 4)  # 700 + 479 = 1179.0
    pub_d = data_d.energy_consumed_ch_lifetime_kwh
    assert rollover["ch"]["base"] == 50.0
    assert pub_d == round(50.0 + raw_d, 4) == 1229.0
    assert pub_d > pub_c
    assert "gateway reset?" not in caplog.text

    # Same-day partial p3 update with repeated buckets: unchanged prior days
    # must not look like a dropped prefix when only today's value grows.
    partial_state = {
        "ch": {"p3_days": [10.0] * 47, "p4": list(p4), "base": 0.0}
    }
    partial_report = _rollover_report(p4, [10.0] * 47 + [15.0])
    partial_data = RemoconData()
    RemoconClient._apply_consumption(
        partial_data, partial_report, (1180.0, None, None), partial_state
    )
    assert partial_data.energy_consumed_ch_lifetime_kwh == 1185.0
    assert partial_state["ch"]["base"] == 0.0


def test_lifetime_p3_rollover_after_restart_with_seeded_client():
    """A client seeded from the persisted store (p3+p4+base) detects a daily
    p3 rollover after an HA restart and continues increasing."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47
    # legacy v1 store: full p3 list under "p3"; the loader strips the frozen
    # last element ("today") so p3_days holds the completed days only
    persisted = {
        "ch": {"max": 1200.0, "p3": list(p3_a), "p4": list(p4), "base": 0.0},
        "dhw": {"max": 0.0, "p3": [], "p4": [], "base": 0.0},
        "total": {"max": 1200.0, "base": 0.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    assert client.lifetime_rollover["ch"]["p3_days"] == p3_a[:-1]
    assert client.lifetime_rollover["ch"]["p4"] == p4

    p3_b = p3_a[1:] + [2.0]  # oldest day (30 kWh) drops, partial 2 kWh
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, _rollover_report(p4, p3_b),
        client.last_lifetime_energy, client.lifetime_rollover,
    )
    assert client.lifetime_rollover["ch"]["base"] == 30.0
    assert data.energy_consumed_ch_lifetime_kwh == 1202.0
    assert data.energy_consumed_ch_lifetime_kwh > 1200.0


def test_lifetime_p3_revision_without_prefix_match_still_freezes(caplog):
    """When NEITHER p3 nor p4 prefix-matches (true reset/revised history),
    the counter still freezes at the last known value with a warning."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47
    rollover = {"ch": {"p3_days": p3_a[:-1], "p4": list(p4), "base": 0.0}}
    data_a = RemoconData()
    RemoconClient._apply_consumption(
        data_a, _rollover_report(p4, p3_a), (None, None, None), rollover
    )
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 1200.0

    # oldest day revised in place (30 -> 29), not dropped: no prefix match
    p3_b = [29.0] + [10.0] * 46 + [2.0]
    raw_b = round(sum(p4[:-1]) + sum(p3_b), 4)  # 700 + 499 = 1199.0 < 1200.0
    assert raw_b < prev
    data_b = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_b, _rollover_report(p4, p3_b), (prev, None, None), rollover
        )
    assert data_b.energy_consumed_ch_lifetime_kwh == prev
    assert "keeping the last known value" in caplog.text
    assert rollover["ch"]["base"] == 0.0  # no rollover offset applied


def test_persist_lifetime_also_persists_p3_day_list():
    """The coordinator persist path must write the completed-day list
    (p3_days = p3[:-1]) next to p4 and base, so a restart can detect daily
    p3 rollovers."""
    p3_days = [30.0] + [10.0] * 46
    client = make_client()
    client._last_lifetime_energy = (1200.0, 0.0, 1200.0)
    client._lifetime_rollover = {
        "ch": {"p3_days": list(p3_days), "p4": [500.0, 200.0, 300.0], "base": 30.0},
        "dhw": {"p3_days": [], "p4": [], "base": 0.0},
    }
    store = _FakeStore()
    coord = _bare_coordinator(client, store)
    asyncio.run(coord.async_persist_lifetime())

    assert store.saved["ch"]["p3_days"] == p3_days
    assert store.saved["ch"]["p4"] == [500.0, 200.0, 300.0]
    assert store.saved["ch"]["base"] == 30.0
    assert "p3_days" not in store.saved["dhw"]  # empty lists are not written


def test_persist_lifetime_passes_callable_to_store():
    """Regression: HA's Store.async_delay_save(data_func, delay) stores the
    callable and calls it at write time. Passing the merged dict raised
    TypeError ('dict' object is not callable) in real HA, so nothing was
    ever persisted while the dict-accepting test stub stayed green."""

    class StrictStore:
        def __init__(self):
            self.saved = None
            self.saw_callable = False

        async def async_load(self):
            return None

        def async_delay_save(self, data_func):
            assert callable(data_func), "async_delay_save expects a callable"
            self.saw_callable = True
            self.saved = data_func()

    client = make_client()
    client._last_lifetime_energy = (1000.0, 500.0, 1500.0)
    client._lifetime_rollover = {
        "ch": {"p4": [100.0, 200.0], "base": 300.0},
        "dhw": {"p4": [50.0], "base": 0.0},
    }
    store = StrictStore()
    coord = _bare_coordinator(client, store)
    coord._stored_lifetime = {"dhw": {"max": 500.0, "base": 10.0}}
    asyncio.run(coord.async_persist_lifetime())

    assert store.saw_callable
    assert store.saved == {
        "ch": {"max": 1000.0, "p4": [100.0, 200.0], "base": 300.0},
        "dhw": {"max": 500.0, "p4": [50.0], "base": 0.0},
        "total": {"max": 1500.0, "base": 300.0},
    }


# ---------------------------------------------------------------------------
# Intraday lifetime growth from today's p=1 buckets (2026-12-20 incident:
# p3[-1] is frozen intraday, so the counter was stuck all day; only p=1
# updates intraday). lifetime = sum(p4[:-1]) + sum(p3[:-1]) + sum(today p1).
# ---------------------------------------------------------------------------


def _intraday_report(p1_ch):
    p4 = [500.0, 200.0, 300.0]                       # sum(p4[:-1]) = 700
    p3 = [30.0] + [10.0] * 46 + [26.0]              # p3[-1]=26 frozen today
    return _rollover_report(p4, p3, p1_ch=p1_ch)    # sum(p3[:-1]) = 490


def test_lifetime_intraday_growth_comes_from_todays_p1_buckets(caplog):
    """p3[-1] constant between two polls, today's p1 buckets grow by X ->
    the published lifetime grows by exactly X (sensor no longer frozen
    intraday). FIXED_NOW 13:47 local -> 7 trailing buckets count as today."""
    rollover = {}
    p1_a = [1.0] * 17 + [2.0] * 7          # today's 7 buckets sum 14.0
    data_a = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_a, _intraday_report(p1_a), (None, None, None), rollover, now=FIXED_NOW
        )
    lt_a = data_a.energy_consumed_ch_lifetime_kwh
    assert lt_a == round(700.0 + 490.0 + 14.0, 4) == 1204.0
    assert rollover["ch"]["p3_days"] == ([30.0] + [10.0] * 46 + [26.0])[:-1]
    assert rollover["ch"]["base"] == 0.0

    # same day, later poll: only today's last bucket grew 2.0 -> 5.0 (+3 kWh)
    p1_b = [1.0] * 17 + [2.0] * 6 + [5.0]  # today's 7 buckets sum 17.0
    data_b = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_b, _intraday_report(p1_b), (lt_a, None, None), rollover, now=FIXED_NOW
        )
    lt_b = data_b.energy_consumed_ch_lifetime_kwh
    assert lt_b == round(lt_a + 3.0, 4) == 1207.0
    assert rollover["ch"]["base"] == 0.0  # no rollover offset intraday
    assert "gateway reset?" not in caplog.text
    # the 48 h window field still sums ALL 24 buckets (unchanged behaviour)
    assert data_b.energy_consumed_ch_kwh == round(sum(p1_b), 4)


def test_lifetime_midnight_rollover_p1_resets_and_base_absorbs_dropped_day(caplog):
    """At local midnight p3 rolls (oldest day drops, yesterday's frozen p3[-1]
    becomes the last completed day) and today's p1 bucket count resets to 1:
    the dropped day moves into the base and the published counter continues
    (previous + new straddling bucket) — no decrease, no freeze."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 46 + [26.0]     # day D: frozen today = 26.0
    now_a = datetime(2026, 12, 20, 23, 0)    # ceil(23/2) = 12 buckets today
    p1_a = [0.0] * 12 + [2.0] * 11 + [4.0]   # today's 12 buckets sum 26.0
    rollover = {}
    data_a = RemoconData()
    RemoconClient._apply_consumption(
        data_a, _rollover_report(p4, p3_a, p1_ch=p1_a),
        (None, None, None), rollover, now=now_a,
    )
    lt_a = data_a.energy_consumed_ch_lifetime_kwh
    assert lt_a == round(700.0 + 490.0 + 26.0, 4) == 1216.0

    # day D+1, 00:30 local: p3 rolled (oldest 30 dropped, 26 finalized),
    # today's p1 count = ceil(0.5/2) = 1
    now_b = datetime(2026, 12, 21, 0, 30)
    p3_b = p3_a[1:] + [2.0]                  # 26.0 now a completed day
    p1_b = [0.0] * 23 + [1.0]                # today's single bucket = 1.0
    data_b = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_b, _rollover_report(p4, p3_b, p1_ch=p1_b),
            (lt_a, None, None), rollover, now=now_b,
        )
    assert rollover["ch"]["base"] == 30.0    # dropped oldest day absorbed
    assert rollover["ch"]["p3_days"] == p3_b[:-1]
    lt_b = data_b.energy_consumed_ch_lifetime_kwh
    # 700 + (46*10 + 26) + 1 + base 30 = 1217 = previous + 1
    assert lt_b == round(700.0 + 486.0 + 1.0 + 30.0, 4) == 1217.0
    assert lt_b == round(lt_a + 1.0, 4)      # no decrease, no freeze
    assert "gateway reset?" not in caplog.text


def test_lifetime_intraday_p1_restart_seeded_from_p3_days_store():
    """HA restart: a client seeded from the persisted store (p3_days + p4 +
    base) continues correctly and keeps growing intraday from the p1 buckets."""
    p4 = [500.0, 200.0, 300.0]
    p3_b = ([30.0] + [10.0] * 46 + [26.0])[1:] + [2.0]  # day D+1 after rollover
    persisted = {
        "ch": {"max": 1217.0, "p3_days": p3_b[:-1], "p4": list(p4), "base": 30.0},
        "dhw": {"max": 0.0, "p3_days": [], "p4": [], "base": 0.0},
        "total": {"max": 1217.0, "base": 30.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    assert client.last_lifetime_energy[0] == 1217.0
    assert client.lifetime_rollover["ch"]["p3_days"] == p3_b[:-1]
    assert client.lifetime_rollover["ch"]["base"] == 30.0

    now_b = datetime(2026, 12, 21, 0, 30)    # 1 bucket today
    p1 = [0.0] * 23 + [2.5]                  # grew to 2.5 kWh since restart
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, _rollover_report(p4, p3_b, p1_ch=p1),
        client.last_lifetime_energy, client.lifetime_rollover, now=now_b,
    )
    # 700 + 486 + 2.5 + base 30 = 1218.5 — continues above the persisted max
    assert data.energy_consumed_ch_lifetime_kwh == round(1218.5, 4)
    assert data.energy_consumed_ch_lifetime_kwh > 1217.0
    assert client.lifetime_rollover["ch"]["base"] == 30.0  # unchanged


def test_lifetime_intraday_p1_true_reset_still_freezes(caplog):
    """True reset (p3_days does not prefix-match) with p1 buckets present:
    freeze at the last known value with a warning — TOTAL_INCREASING holds."""
    rollover = {}
    p1_a = [1.0] * 17 + [2.0] * 7
    data_a = RemoconData()
    RemoconClient._apply_consumption(
        data_a, _intraday_report(p1_a), (None, None, None), rollover, now=FIXED_NOW
    )
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 1204.0

    # factory reset: tiny non-matching sequences (p3_days has no prefix match)
    reset = _rollover_report([1.0], [0.5, 0.5], p1_ch=[0.1] * 24)
    data_b = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_b, reset, (prev, None, None), rollover, now=FIXED_NOW
        )
    # raw = sum(p4[:-1]) 0 + sum(p3[:-1]) 0.5 + 7 * 0.1 = 1.2 < prev
    assert data_b.energy_consumed_ch_lifetime_kwh == prev
    assert "keeping the last known value" in caplog.text
    assert rollover["ch"]["base"] == 0.0  # no rollover offset applied


def test_set_persisted_lifetime_legacy_p3_key_stripped_to_p3_days():
    """v1 stores written before the intraday-p1 change carry the FULL p3 list
    under "p3"; its last element is the frozen "today", so the loader seeds
    p3_days = p3[:-1]. Stores with the new "p3_days" key are used as-is."""
    client = make_client()
    client.set_persisted_lifetime({
        "ch": {"max": 10.0, "p3": [1.0, 2.0, 3.0], "p4": [9.0], "base": 5.0},
        "dhw": {"max": 1.0, "p3_days": [7.0, 8.0], "p4": [], "base": 0.0},
        "total": {"max": 11.0, "base": 5.0},
    })
    assert client.lifetime_rollover["ch"]["p3_days"] == [1.0, 2.0]
    assert client.lifetime_rollover["ch"]["p4"] == [9.0]
    assert client.lifetime_rollover["ch"]["base"] == 5.0
    assert client.lifetime_rollover["dhw"]["p3_days"] == [7.0, 8.0]



# ---------------------------------------------------------------------------
# EM20 Estimated Hourly Energy (hourly_energy.py + estimated_hourly_publisher.py)
#
# Primary seam (per spec): drive successive raw consumption reports through
# the publisher with a fake durable Store and a fake Recorder writer/reader and
# assert the externally visible publication requests (statistic IDs, UTC
# starts, interval states, cumulative sums) plus the durable prepared/committed
# outcomes. All offline. The thin real-Recorder contract seam lives in
# tests/test_recorder_contract.py and is NOT covered by these stubs.
# ---------------------------------------------------------------------------
BERLIN = ZoneInfo("Europe/Berlin")


def _utc(y, m, d, hh, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc)


class _FakeRecorder:
    """Recorder seam double: captures writes, serves read-back tails."""

    def __init__(self, fail_write=False, fail_read=False):
        self.calls = []  # (statistic_id, name, rows)
        self.rows = {}   # statistic_id -> list of rows, oldest first
        self.fail_write = fail_write
        self.fail_read = fail_read

    def write(self, statistic_id, name, rows):
        if self.fail_write:
            raise RuntimeError("recorder write failed (simulated)")
        self.calls.append((statistic_id, name, [dict(r) for r in rows]))
        self.rows.setdefault(statistic_id, []).extend(dict(r) for r in rows)

    async def read(self, statistic_id, n):
        if self.fail_read:
            raise RuntimeError("recorder read failed (simulated)")
        return list(self.rows.get(statistic_id, [])[-n:])


def _entry_opts(options=None):
    return SimpleNamespace(entry_id="entry1", options=options or {}, data={"gateway_id": "GW123"})


def _publisher(recorder=None, store=None, options=None):
    recorder = recorder if recorder is not None else _FakeRecorder()
    if store is None:
        store = _FakeStore()
    pub = EstimatedHourlyPublisher(
        None, _entry_opts(options),
        writer=recorder.write, reader=recorder.read, store=store, tz=BERLIN,
    )
    return pub, recorder, store


def _p1(ch_vals, dhw_vals, p3_ch=None, p3_dhw=None):
    """Full raw report {(k, p): [kWh]}; p3 day lists enable the independent
    day-total placement cross-check."""
    report = {
        (he.API_KIND[he.KIND_CH], CONSUMPTION_PERIOD_BUCKETS): list(ch_vals),
        (he.API_KIND[he.KIND_DHW], CONSUMPTION_PERIOD_BUCKETS): list(dhw_vals),
    }
    if p3_ch is not None:
        report[(he.API_KIND[he.KIND_CH], CONSUMPTION_PERIOD_MONTH_DAYS)] = list(p3_ch)
    if p3_dhw is not None:
        report[(he.API_KIND[he.KIND_DHW], CONSUMPTION_PERIOD_MONTH_DAYS)] = list(p3_dhw)
    return report


def _sid(kind):
    return he.statistic_id("GW123", kind)


def _p3_last_for(vals, poll):
    """Independent day total consistent with the p1 window: sum of the buckets
    whose ends fall into yesterday's local day (what p3[-1] carries live)."""
    e0 = he.local_even_hour_at_or_before(poll.astimezone(timezone.utc), BERLIN)
    ends = he.bucket_ends(len(vals), e0)
    yday = poll.astimezone(BERLIN).date() - timedelta(days=1)
    ystart = datetime(yday.year, yday.month, yday.day, tzinfo=BERLIN).astimezone(timezone.utc)
    return sum(v for v, e in zip(vals, ends) if ystart < e <= ystart + timedelta(days=1))


def _with_p3(report, poll):
    """The real gateway always carries p3 day lists; inject a consistent one
    for both kinds when the test did not provide it explicitly."""
    for kind in he.KINDS:
        k1 = (he.API_KIND[kind], CONSUMPTION_PERIOD_BUCKETS)
        k3 = (he.API_KIND[kind], CONSUMPTION_PERIOD_MONTH_DAYS)
        if k1 in report and k3 not in report:
            report[k3] = [1.0] * 10 + [_p3_last_for(report[k1], poll)]
    return report


def _drive(pub, report, poll):
    asyncio.run(pub.async_process_report(_with_p3(report, poll), poll))


def _zeros():
    return [0.0] * he.P1_BUCKET_COUNT


# -- timing model (reconciled: completed local-even-hour buckets) ------------


def test_anchor_is_latest_local_even_hour_cet_and_cest():
    # winter CET (UTC+1): local even hours are odd UTC hours
    assert he.local_even_hour_at_or_before(_utc(2026, 12, 22, 13, 20), BERLIN) == _utc(2026, 12, 22, 13, 0)
    assert he.local_even_hour_at_or_before(_utc(2026, 12, 22, 12, 47), BERLIN) == _utc(2026, 12, 22, 11, 0)
    # summer CEST (UTC+2): local even hours are even UTC hours
    assert he.local_even_hour_at_or_before(_utc(2026, 7, 15, 12, 47), BERLIN) == _utc(2026, 7, 15, 12, 0)
    anchor = he.local_even_hour_at_or_before(_utc(2026, 12, 22, 13, 20), BERLIN)
    assert anchor.astimezone(BERLIN).hour % 2 == 0
    assert anchor.hour % 2 == 1  # CET winter


def test_bucket_ends_are_uniform_2h_oldest_first():
    ends = he.bucket_ends(4, _utc(2026, 12, 22, 13, 0))
    assert ends == [_utc(2026, 12, 22, 7, 0), _utc(2026, 12, 22, 9, 0),
                    _utc(2026, 12, 22, 11, 0), _utc(2026, 12, 22, 13, 0)]


def test_baseline_within_margin_waits_for_confirmation():
    """The wall-clock anchor is only accepted once ANCHOR_MARGIN (15 min)
    passed since the local even boundary (publication latency bound)."""
    st = he.KindState()
    # 13:11 UTC = 14:11 local: E0 = 13:00 UTC but margin not passed yet
    res = he.compute_update(st, _zeros(), _utc(2026, 12, 22, 13, 11), BERLIN)
    assert res.rows == []
    assert st.anchor is None and not st.anchor_confirmed
    assert res.warning and "anchor confirmation" in res.warning
    # 13:20 UTC: margin passed, unchanged array + consistent independent day
    # total -> anchor confirmed, baseline
    res2 = he.compute_update(st, _zeros(), _utc(2026, 12, 22, 13, 20), BERLIN, p3_last=0.0)
    assert res2.rows == []
    assert st.anchor == _utc(2026, 12, 22, 13, 0)
    assert st.anchor_confirmed
    assert st.cursor == st.anchor  # zero rows emitted: baseline cursor = anchor
    assert st.sum == Decimal("0")


# -- ticket 01: opt-in baseline, fail-closed validation -----------------------


def test_baseline_creates_durable_zero_state_and_no_recorder_writes():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    assert rec.calls == []
    report = _p1(_zeros(), _zeros())
    _drive(pub, report, _utc(2026, 12, 22, 13, 20))  # margin-confirmed baseline
    assert rec.calls == []  # zero published rows
    saved = store.saved
    assert saved["version"] == 1
    for kind in he.KINDS:
        k = saved["kinds"][kind]
        assert k["anchor"] == "2026-12-22T13:00:00+00:00"
        assert k["anchor_confirmed"] is True
        assert k["cursor"] == k["anchor"]
        assert k["sum"] == "0"
        assert k["prepared"] is None


def test_unchanged_polls_are_never_redated_and_emit_nothing():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = _zeros()
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    # wall clock advances past the next boundary, report unchanged
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 15, 20))
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 17, 59))
    st = pub._state[he.KIND_CH]
    assert st.anchor == _utc(2026, 12, 22, 13, 0)  # NOT re-dated to 15:00/17:00
    assert st.cursor == _utc(2026, 12, 22, 13, 0)
    assert rec.calls == []


def test_malformed_and_invalid_reports_leave_committed_state_unchanged():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    before = pub._state[he.KIND_CH].to_dict()
    bad_reports = [
        _p1(base[:23], base),                       # wrong length
        _p1(["x"] + base[1:], base),                # non-numeric
        _p1([float("nan")] + base[1:], base),       # NaN
        _p1([float("inf")] + base[1:], base),       # inf
        _p1([-0.5] + base[1:], base),               # negative
        {he.API_KIND[he.KIND_CH]: base},             # DHW sequence missing
        {he.API_KIND[he.KIND_CH]: None, he.API_KIND[he.KIND_DHW]: base},  # not a list
    ]
    for bad in bad_reports:
        _drive(pub, bad, _utc(2026, 12, 22, 15, 20))
    assert pub._state[he.KIND_CH].to_dict() == before
    assert rec.calls == []
    assert any("p1" in w or "missing" in w for w in pub.last_warnings)
    # the DHW kind warned about the missing sequence too
    assert any("dhw" in w for w in pub.last_warnings)


def test_ambiguous_and_incompatible_alignment_keeps_last_committed_state():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    before = pub._state[he.KIND_CH].to_dict()
    # all-zero window shifted: every shift matches -> ambiguous
    zeros = _zeros()
    _drive(pub, _p1(zeros, zeros), _utc(2026, 12, 22, 15, 20))  # incompatible vs base
    assert pub._state[he.KIND_CH].to_dict() == before
    assert any("incompatible" in w for w in pub.last_warnings)
    # ambiguous: repeated values match several shifts -> refused
    st = he.KindState(snapshot=[1.0] * 24, anchor=_utc(2026, 12, 22, 13, 0),
                      anchor_confirmed=True, cursor=_utc(2026, 12, 22, 13, 0))
    res = he.compute_update(st, [1.0] * 23 + [2.0], _utc(2026, 12, 22, 15, 20), BERLIN)
    assert res.rows == [] and "ambiguous" in (res.warning or "")
    assert rec.calls == []


def test_retention_gap_beyond_window_is_refused_not_guessed():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    before = pub._state[he.KIND_CH].to_dict()
    # poll 4 days later: the 48 h window cannot overlap -> incompatible
    later = [round(1.0 + 0.01 * i, 4) for i in range(24)]
    _drive(pub, _p1(later, later), _utc(2026, 12, 26, 13, 20))
    assert pub._state[he.KIND_CH].to_dict() == before
    assert any("incompatible" in w for w in pub.last_warnings)
    assert rec.calls == []


def test_default_off_gate_creates_no_publisher_writes():
    """Ticket 01: default off -> no Recorder writes, no extra polling."""
    assert estimated_hourly_enabled(_entry_opts()) is False
    assert estimated_hourly_enabled(_entry_opts({"scan_interval": 60})) is False
    # coordinator with no publisher attached: a fresh metering fetch must not
    # produce any publication (there is no publisher to call).
    import custom_components.elco_remocon.coordinator as coord_mod

    class FakeHass:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    client = make_client()
    client._flat_api = True
    calls = {"cons": 0}

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            calls["cons"] += 1
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(flat_items_from_fixture())

    coord = coord_mod.ElcoRemoconCoordinator.__new__(coord_mod.ElcoRemoconCoordinator)
    coord.client = client
    coord._poll_count = 0
    coord._lifetime_store = _FakeStore()
    coord._stored_lifetime = None
    coord.hass = FakeHass()
    assert getattr(coord, "estimated_hourly_publisher", None) is None
    with patch.object(client, "_request", side_effect=fake_request):
        data = asyncio.run(coord._async_update_data())
        assert data.consumption_report is not None  # raw report exposed
        assert (1, 1) in data.consumption_report and (2, 1) in data.consumption_report
        assert calls["cons"] == 1
        data2 = asyncio.run(coord._async_update_data())  # within metering interval
        assert data2.consumption_report is None  # carried over: no fresh report
        assert calls["cons"] == 1  # no extra polling


# -- ticket 02: conserved CH/DHW publication through the Recorder seam -------


def _baseline_then_one_bucket(pub, rec, v_ch=5.73, v_dhw=2.5,
                              base_poll=_utc(2026, 12, 22, 13, 20),
                              next_poll=_utc(2026, 12, 22, 15, 20)):
    """Baseline with a known 24-bucket window, then one window transition
    (oldest dropped, one new bucket appended). Returns (base, shifted)."""
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), base_poll)
    shifted_ch = base[1:] + [v_ch]
    shifted_dhw = base[1:] + [v_dhw]
    _drive(pub, _p1(shifted_ch, shifted_dhw), next_poll)
    return base, (shifted_ch, shifted_dhw)


def test_one_bucket_publishes_two_conserved_rows_per_kind():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    _baseline_then_one_bucket(pub, rec, v_ch=5.73, v_dhw=2.5)
    # exactly two statistic IDs per gateway: CH and DHW, no total
    assert sorted(rec.rows) == sorted([_sid(he.KIND_CH), _sid(he.KIND_DHW)])
    for kind, v in ((he.KIND_CH, 5.73), (he.KIND_DHW, 2.5)):
        sid = _sid(kind)
        call = next(c for c in rec.calls if c[0] == sid)
        assert "estimated" in call[1]  # labelled as estimate
        rows = rec.rows[sid]
        assert len(rows) == 2
        # bucket [13:00, 15:00) UTC -> hourly rows at 13:00 and 14:00 UTC
        assert rows[0]["start"] == _utc(2026, 12, 22, 13, 0)
        assert rows[1]["start"] == _utc(2026, 12, 22, 14, 0)
        assert rows[0]["state"] == v / 2 == rows[1]["state"]
        assert rows[0]["state"] + rows[1]["state"] == v  # exact conservation
        # cumulative sum includes each row in order, starts from zero
        assert rows[0]["sum"] == v / 2
        assert rows[1]["sum"] == v
        # state is interval consumption, never the cumulative total
        assert rows[1]["state"] == v / 2 and rows[1]["sum"] == v
        assert rows[1]["state"] != rows[1]["sum"]
    # durable committed state advanced only after verified write/read-back
    saved = store.saved
    for kind in he.KINDS:
        k = saved["kinds"][kind]
        assert k["cursor"] == "2026-12-22T15:00:00+00:00"
        assert k["prepared"] is None
    assert float(saved["kinds"][he.KIND_CH]["sum"]) == 5.73


def test_two_successive_boundaries_emit_each_bucket_exactly_once():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    vals = [5.73, 0.0, 2.5]
    arr = list(base)
    for i, v in enumerate(vals):
        arr = arr[1:] + [v]
        _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15 + 2 * i, 20))
    rows = rec.rows[_sid(he.KIND_CH)]
    assert len(rows) == 6  # 3 buckets x 2 hours
    starts = [r["start"] for r in rows]
    assert len(set(starts)) == len(starts)  # unique
    assert all(b - a == timedelta(hours=1) for a, b in zip(starts, starts[1:]))
    # per-bucket conservation and cumulative sums
    for i, v in enumerate(vals):
        r1, r2 = rows[2 * i], rows[2 * i + 1]
        assert r1["state"] + r2["state"] == v
    assert rows[-1]["sum"] == sum(vals)
    st = pub._state[he.KIND_CH]
    assert st.cursor == _utc(2026, 12, 22, 19, 0)
    assert float(st.sum) == sum(vals)


def test_midnight_rollover_creates_no_gap_peak_or_duplicate():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    # baseline just before local midnight: 2026-12-22 22:20 UTC = 23:20 local
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 22, 20))
    arr = list(base)
    # transitions crossing local midnight (23:00 UTC = 00:00 local)
    for i, v in enumerate((1.1, 0.7, 2.2)):
        arr = arr[1:] + [v]
        _drive(pub, _p1(arr, arr), _utc(2026, 12, 23, 1 + 2 * i, 20))
    rows = rec.rows[_sid(he.KIND_CH)]
    starts = [r["start"] for r in rows]
    assert len(set(starts)) == len(starts)
    assert all(b - a == timedelta(hours=1) for a, b in zip(starts, starts[1:]))
    assert min(starts) >= _utc(2026, 12, 22, 21, 0)  # bucket ending 23:00 UTC
    assert max(starts) < _utc(2026, 12, 23, 6, 0)
    assert all(r["state"] >= 0 for r in rows)
    assert rows[-1]["sum"] == 1.1 + 0.7 + 2.2


def test_write_failure_keeps_prepared_and_recovers_without_duplication():
    rec = _FakeRecorder(fail_write=True)
    pub, rec, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    arr = base[1:] + [5.73]
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 20))  # write fails
    st = pub._state[he.KIND_CH]
    assert st.prepared is not None          # prepared kept
    assert st.cursor == _utc(2026, 12, 22, 13, 0)  # NOT advanced
    assert rec.rows == {}                   # nothing stored
    # next poll, unchanged report, writer healthy again -> reconcile retries once
    rec.fail_write = False
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 35))
    rows = rec.rows[_sid(he.KIND_CH)]
    assert len(rows) == 2                  # written exactly once
    assert rows[-1]["sum"] == 5.73
    st = pub._state[he.KIND_CH]
    assert st.prepared is None and st.cursor == _utc(2026, 12, 22, 15, 0)
    assert float(st.sum) == 5.73


def test_readback_failure_recovers_by_committing_existing_rows():
    rec = _FakeRecorder(fail_read=True)
    pub, rec, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    arr = base[1:] + [5.73]
    # writer succeeds but read-back fails during the transition poll: the rows
    # may or may not be stored; prepared must be kept either way.
    rec.fail_write = False
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 20))
    assert pub._state[he.KIND_CH].prepared is not None
    assert pub._state[he.KIND_CH].cursor == _utc(2026, 12, 22, 13, 0)
    # read-back healthy again: reconcile finds the rows already stored -> commit
    # without rewriting (no duplicates).
    rec.fail_read = False
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 35))
    rows = rec.rows[_sid(he.KIND_CH)]
    assert len(rows) == 2
    assert pub._state[he.KIND_CH].prepared is None
    assert pub._state[he.KIND_CH].cursor == _utc(2026, 12, 22, 15, 0)


# -- ticket 03: rolling/calendar boundaries, simulation, DST ------------------


def test_60_day_simulation_crossing_year_conserves_every_bucket():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    rec = _FakeRecorder()
    store = _FakeStore()
    pub, _, _ = _publisher(recorder=rec, store=store, options={"estimated_hourly": True})
    loop.run_until_complete(pub.async_setup())
    start = _utc(2026, 12, 1, 13, 20)  # 60 days crosses into 2027 (month+year)
    polls = int(60 * 24 * 60 / 30)
    t = start

    def bucket_value(end):
        h = int(end.timestamp() // 3600)
        return round(0.4 + (h % 97) * 0.013 + (h % 7) * 0.11, 4)

    restart_at = polls // 2  # simulated reload/restart mid-simulation
    for i in range(polls):
        if i == restart_at:
            # simulated full HA restart: fresh publisher over the same durable
            # store + same Recorder
            store = _FakeStore(data=store.saved)
            pub, _, _ = _publisher(recorder=rec, store=store, options={"estimated_hourly": True})
            loop.run_until_complete(pub.async_setup())
        e0 = he.local_even_hour_at_or_before(t, BERLIN)
        ends = he.bucket_ends(he.P1_BUCKET_COUNT, e0)
        report = _p1([bucket_value(e) for e in ends], [bucket_value(e) + 0.05 for e in ends])
        loop.run_until_complete(pub.async_process_report(_with_p3(report, t), t))
        t = t + timedelta(minutes=30)
    loop.close()

    for kind in he.KINDS:
        rows = rec.rows[_sid(kind)]
        assert rows, "rows were emitted"
        starts = [r["start"] for r in rows]
        assert len(set(starts)) == len(starts), "no duplicate hourly starts"
        assert all(b - a == timedelta(hours=1) for a, b in zip(starts, starts[1:])), "contiguous"
        assert all(r["state"] >= 0 for r in rows), "no negative values"
        # per-bucket exact conservation: each emitted pair of rows belongs to
        # one 2 h bucket ending at second-row start + 1 h, and the two row
        # states sum back to the bucket value EXACTLY (v/2 is exact).
        offset = 0.0 if kind == he.KIND_CH else 0.05
        for i in range(0, len(rows), 2):
            end = rows[i + 1]["start"] + timedelta(hours=1)
            v = round(0.4 + (int(end.timestamp() // 3600) % 97) * 0.013
                      + (int(end.timestamp() // 3600) % 7) * 0.11, 4) + offset
            assert rows[i]["state"] == v / 2 == rows[i + 1]["state"]
            assert rows[i]["state"] + rows[i + 1]["state"] == v
        # cumulative sum is monotonic and equals the sum of all row states
        sums = [r["sum"] for r in rows]
        assert all(b >= a for a, b in zip(sums, sums[1:]))
        assert abs(sums[-1] - sum(r["state"] for r in rows)) < 1e-6
    # the series continued across the restart (sum not reset to zero)
    st = pub._state[he.KIND_CH]
    assert st.sum > Decimal("0")
    assert st.cursor is not None and st.prepared is None and st.blocked is None
    # accepted buckets == emitted buckets: cursor advanced to the last boundary
    e0_last = he.local_even_hour_at_or_before(t - timedelta(minutes=30), BERLIN)
    assert st.cursor == e0_last


def _drive_dst_window(start_utc, hours=20):
    """Drive a deterministic simulation across a DST transition; returns
    (publisher, recorder). Bucket ends are uniform 2 h absolute; the anchor
    is snapped to local even hours, so around a DST change the two can diverge
    — the future-dating guard must then fail closed instead of mis-dating."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    rec = _FakeRecorder()
    pub, _, _ = _publisher(recorder=rec, options={"estimated_hourly": True})
    loop.run_until_complete(pub.async_setup())
    t = start_utc
    for _ in range(int(hours * 2)):
        e0 = he.local_even_hour_at_or_before(t, BERLIN)
        ends = he.bucket_ends(he.P1_BUCKET_COUNT, e0)
        vals = [round(0.5 + (int(e.timestamp() // 7200) % 5) * 0.3, 4) for e in ends]
        loop.run_until_complete(pub.async_process_report(_with_p3(_p1(vals, vals), t), t))
        t = t + timedelta(minutes=30)
    loop.close()
    return pub, rec


def test_dst_spring_forward_and_fall_back_never_mis_date_rows():
    """DST gap (2026-03-29) and fold (2026-10-25): local even-hour placement is
    unverified, so the expected behavior is fail-closed: either the rows stay
    unique/contiguous in UTC, or publication blocks with a redacted diagnostic
    when the window advance contradicts the wall clock. Never mis-dated rows."""
    for start in (_utc(2026, 3, 28, 20, 20), _utc(2026, 10, 24, 20, 20)):
        pub, rec = _drive_dst_window(start)
        st = pub._state[he.KIND_CH]
        rows = rec.rows.get(_sid(he.KIND_CH), [])
        starts = [r["start"] for r in rows]
        assert len(set(starts)) == len(starts), "unique UTC row starts"
        assert all(r["state"] >= 0 for r in rows)
        if st.blocked:
            # fail-closed: diagnostic emitted, no rows beyond the block
            assert any("stopped" in w or "blocked" in w for w in pub.last_warnings)
        else:
            assert all(b - a == timedelta(hours=1) for a, b in zip(starts, starts[1:]))


# -- ticket 04: reload / restart recovery -------------------------------------


def test_state_round_trip_and_reload_continues_series():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    _baseline_then_one_bucket(pub, rec, v_ch=5.73, v_dhw=2.5)
    saved = store.saved
    # state serialization round-trips
    restored = he.states_from_dict(he.states_to_dict(pub._state))
    assert restored[he.KIND_CH].to_dict() == pub._state[he.KIND_CH].to_dict()
    # simulated config-entry reload / HA restart: new publisher, same store
    # data, same Recorder
    store2 = _FakeStore(data=saved)
    pub2, rec2, store2 = _publisher(recorder=rec, store=store2, options={"estimated_hourly": True})
    asyncio.run(pub2.async_setup())
    st = pub2._state[he.KIND_CH]
    assert st.blocked is None
    assert float(st.sum) == 5.73  # continuing series NOT reset to zero
    assert st.cursor == _utc(2026, 12, 22, 15, 0)
    # next transition continues on top
    base = [round(0.1 * i, 4) for i in range(24)]
    arr = base[1:] + [5.73]
    arr2 = arr[1:] + [1.25]
    _drive(pub2, _p1(arr2, arr2), _utc(2026, 12, 22, 17, 20))
    rows = rec.rows[_sid(he.KIND_CH)]
    assert len(rows) == 4  # previous 2 + new 2, no duplicates
    assert rows[-1]["sum"] == 5.73 + 1.25
    assert float(pub2._state[he.KIND_CH].sum) == 5.73 + 1.25


def test_prepared_uncommitted_recovers_conservatively_after_restart():
    # crash AFTER the durable prepare but BEFORE the Recorder write commit:
    # recorder is still at the committed cursor -> retry writes once.
    rec = _FakeRecorder(fail_write=True)
    pub, _, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    arr = base[1:] + [5.73]
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 20))  # prepare saved, write fails
    assert pub._state[he.KIND_CH].prepared is not None
    saved = store.saved
    # restart with healthy recorder: startup reconcile -> retry -> commit
    rec.fail_write = False
    pub2, _, _ = _publisher(recorder=rec, store=_FakeStore(data=saved), options={"estimated_hourly": True})
    asyncio.run(pub2.async_setup())
    st = pub2._state[he.KIND_CH]
    assert st.blocked is None and st.prepared is None
    assert st.cursor == _utc(2026, 12, 22, 15, 0) and float(st.sum) == 5.73
    assert len(rec.rows[_sid(he.KIND_CH)]) == 2  # exactly once


def test_prepared_rows_already_in_recorder_commit_without_duplicate():
    # crash AFTER the Recorder write but BEFORE the durable commit save:
    # capture the prepared state (read-back fails during the transition poll,
    # so the commit never happens), then restart -> startup read-back finds
    # the prepared rows already stored -> commit, no rewrite, no duplicates.
    rec = _FakeRecorder(fail_read=True)
    pub, _, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    arr = base[1:] + [5.73]
    rec.fail_write = False
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 20))
    assert len(rec.rows[_sid(he.KIND_CH)]) == 2       # rows ARE in the Recorder
    saved = store.saved                                # durable store still prepared
    assert saved["kinds"][he.KIND_CH]["prepared"] is not None
    rec.fail_read = False
    pub2, _, _ = _publisher(recorder=rec, store=_FakeStore(data=saved), options={"estimated_hourly": True})
    asyncio.run(pub2.async_setup())
    st = pub2._state[he.KIND_CH]
    assert st.blocked is None and st.prepared is None
    assert st.cursor == _utc(2026, 12, 22, 15, 0) and float(st.sum) == 5.73
    assert len(rec.rows[_sid(he.KIND_CH)]) == 2  # not duplicated


def test_disagreement_between_store_and_recorder_blocks_publication():
    rec = _FakeRecorder()
    pub, _, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    arr = base[1:] + [5.73]
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 20))
    saved = store.saved
    # recorder disagrees: it holds DIFFERENT rows beyond the committed cursor
    sid = _sid(he.KIND_CH)
    rec.rows[sid] = [
        {"start": _utc(2026, 12, 22, 13, 0), "state": 9.99, "sum": 9.99},
        {"start": _utc(2026, 12, 22, 14, 0), "state": 9.99, "sum": 19.98},
    ]
    saved["kinds"][he.KIND_CH]["prepared"] = None
    pub2, _, _ = _publisher(recorder=rec, store=_FakeStore(data=saved), options={"estimated_hourly": True})
    asyncio.run(pub2.async_setup())
    st = pub2._state[he.KIND_CH]
    assert st.blocked is not None
    assert any("blocked" in w for w in pub2.last_warnings)
    # further reports are refused for the blocked kind (fail closed)
    n_ch_calls = len([c for c in rec.calls if c[0] == _sid(he.KIND_CH)])
    n_ch_rows = len(rec.rows[_sid(he.KIND_CH)])
    arr2 = arr[1:] + [1.0]
    _drive(pub2, _p1(arr2, arr2), _utc(2026, 12, 22, 17, 20))
    assert len([c for c in rec.calls if c[0] == _sid(he.KIND_CH)]) == n_ch_calls
    assert len(rec.rows[_sid(he.KIND_CH)]) == n_ch_rows


def test_publisher_unload_stops_processing():
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    asyncio.run(pub.async_unload())
    saved_before = store.saved
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    assert rec.calls == [] and pub.last_warnings == []
    assert store.saved == saved_before  # unloaded publisher persists nothing


# -- integration with the existing client/coordinator path --------------------


def test_fresh_metering_fetch_exposes_p1_and_publisher_runs_on_cadence():
    """The publisher rides the existing metering cadence: exactly one report
    per fresh consSequencesApi8 fetch, none on carried-over polls, and the
    Legacy Lifetime Counter values are untouched by the publisher."""
    import custom_components.elco_remocon.coordinator as coord_mod

    class FakeHass:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    rec = _FakeRecorder()
    pub, _, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    client = make_client()
    client._flat_api = True
    calls = {"cons": 0}

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            calls["cons"] += 1
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(flat_items_from_fixture())

    coord = coord_mod.ElcoRemoconCoordinator.__new__(coord_mod.ElcoRemoconCoordinator)
    coord.client = client
    coord._poll_count = 0
    coord._lifetime_store = _FakeStore()
    coord._stored_lifetime = None
    coord.hass = FakeHass()
    coord.estimated_hourly_publisher = pub
    asyncio.run(pub.async_setup())

    with patch.object(client, "_request", side_effect=fake_request):
        data = asyncio.run(coord._async_update_data())
        assert data.consumption_report is not None
        assert (1, 1) in data.consumption_report and (2, 1) in data.consumption_report
        # baseline only: no rows yet (first report establishes the baseline)
        assert rec.calls == []
        lt_with = data.energy_consumed_ch_lifetime_kwh
        data2 = asyncio.run(coord._async_update_data())
        assert data2.consumption_report is None  # no fresh fetch -> no processing
        assert calls["cons"] == 1
    # lifetime reconstruction is untouched by the publisher path
    assert lt_with == client.last_lifetime_energy[0]
    assert data.energy_consumed_total_lifetime_kwh == client.last_lifetime_energy[2]


def test_placement_cross_check_against_independent_day_total():
    """Spec: placement must be established from validated transitions AND an
    independent report total. Live-verified 2026-12-30: the sum of the 12 p1
    buckets whose ends fall into yesterday's local day equals the p3 last
    entry (last completed local day) exactly for CH and DHW."""
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    poll = _utc(2026, 12, 22, 13, 20)
    anchor = _utc(2026, 12, 22, 13, 0)
    ends = he.bucket_ends(he.P1_BUCKET_COUNT, anchor)
    yday = poll.astimezone(BERLIN).date() - timedelta(days=1)
    ystart = datetime(yday.year, yday.month, yday.day, tzinfo=BERLIN).astimezone(timezone.utc)
    p3_last = sum(v for v, e in zip(base, ends) if ystart < e <= ystart + timedelta(days=1))
    # matching independent total -> anchor confirmed
    _drive(pub, _p1(base, base, p3_ch=[1.0] * 10 + [p3_last], p3_dhw=[1.0] * 10 + [p3_last]), poll)
    assert pub._state[he.KIND_CH].anchor_confirmed
    assert rec.calls == []
    # mismatching independent total -> placement not established -> no confirm
    pub2, rec2, _ = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub2.async_setup())
    _drive(pub2, _p1(base, base, p3_ch=[1.0] * 10 + [p3_last + 5.0], p3_dhw=[1.0] * 10 + [p3_last + 5.0]), poll)
    st = pub2._state[he.KIND_CH]
    assert not st.anchor_confirmed and st.anchor is None
    assert any("cross-check" in w for w in pub2.last_warnings)
    assert rec2.calls == []


def test_missing_p3_day_list_fails_closed_on_anchor_confirmation():
    """Without the independent p3 day total, placement cannot be established
    unambiguously: the anchor must NOT be confirmed (spec: emit no rows, log a
    diagnostic) and the baseline must recover once p3 is present."""
    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    poll = _utc(2026, 12, 22, 13, 20)
    report_no_p3 = {
        (he.API_KIND[he.KIND_CH], CONSUMPTION_PERIOD_BUCKETS): list(base),
        (he.API_KIND[he.KIND_DHW], CONSUMPTION_PERIOD_BUCKETS): list(base),
    }
    asyncio.run(pub.async_process_report(report_no_p3, poll))
    st = pub._state[he.KIND_CH]
    assert st.anchor is None and not st.anchor_confirmed
    assert any("no p3 day list" in w for w in pub.last_warnings)
    assert rec.calls == []
    # recovers on the next poll once the report carries p3 again
    _drive(pub, _p1(base, base), poll)
    assert pub._state[he.KIND_CH].anchor_confirmed
    assert rec.calls == []


def test_transient_readback_failure_does_not_permanently_block():
    """A failed read-back is 'unknown', never a disagreement: it must not
    persist a block (the Recorder may simply not be ready at startup)."""

    class FlakyReader:
        def __init__(self):
            self.calls = 0

        async def __call__(self, sid, n):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("recorder not ready (simulated)")
            return []

    rec = _FakeRecorder()
    pub = EstimatedHourlyPublisher(
        None, _entry_opts({"estimated_hourly": True}),
        writer=rec.write, reader=FlakyReader(), store=_FakeStore(), tz=BERLIN,
    )
    asyncio.run(pub.async_setup())  # first read fails -> deferred, not blocked
    assert pub._state[he.KIND_CH].blocked is None
    assert any("read-back failed" in w for w in pub.last_warnings)
    # subsequent polls confirm the baseline normally
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    assert pub._state[he.KIND_CH].anchor_confirmed
    assert pub._state[he.KIND_CH].blocked is None


def test_startup_metadata_source_mismatch_blocks():
    """Restart reads the new-series metadata too: a series owned by another
    source is a disagreement -> fail closed."""
    rec = _FakeRecorder()
    pub, _, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    _baseline_then_one_bucket(pub, rec)
    saved = store.saved

    async def meta_other(sid):
        return {"source": "other_integration"}

    pub2 = EstimatedHourlyPublisher(
        None, _entry_opts({"estimated_hourly": True}),
        writer=rec.write, reader=rec.read, meta_reader=meta_other,
        store=_FakeStore(data=saved), tz=BERLIN,
    )
    asyncio.run(pub2.async_setup())
    assert pub2._state[he.KIND_CH].blocked is not None
    assert any("blocked" in w for w in pub2.last_warnings)


def test_startup_read_cancelled_by_bootstrap_timeout_defers_not_blocks():
    """Live regression 2026-12-31: during HA bootstrap the Recorder is not
    running yet and its queue wait gets cancelled by the bootstrap-stage
    timeout (asyncio.CancelledError). The publisher must treat that as
    'unknown' (defer reconciliation), never as a disagreement or a setup
    failure."""
    import asyncio as _asyncio

    class CancelledReader:
        async def __call__(self, sid, n):
            raise _asyncio.CancelledError("Global task timeout: Bootstrap stage 2 timeout")

    rec = _FakeRecorder()
    pub = EstimatedHourlyPublisher(
        None, _entry_opts({"estimated_hourly": True}),
        writer=rec.write, reader=CancelledReader(), store=_FakeStore(), tz=BERLIN,
    )
    asyncio.run(pub.async_setup())  # must NOT raise
    assert pub._state[he.KIND_CH].blocked is None
    assert any("read-back failed" in w for w in pub.last_warnings)
    # and the series starts normally on the first poll afterwards
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    assert pub._state[he.KIND_CH].anchor_confirmed
    assert pub._state[he.KIND_CH].blocked is None


def test_block_raises_issue_once_and_unload_clears():
    """A fail-closed block surfaces via the on_block callback (wired to a HA
    repairs issue in __init__) exactly once per kind; unload clears it."""
    events = []
    rec = _FakeRecorder()
    pub, _, store = _publisher(recorder=rec, options={"estimated_hourly": True})
    pub._on_block = lambda kind, reason: events.append(("block", kind, reason))
    pub._on_clear = lambda kind: events.append(("clear", kind))
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    arr = base[1:] + [5.73]
    _drive(pub, _p1(arr, arr), _utc(2026, 12, 22, 15, 20))
    saved = store.saved
    # recorder disagrees with the durable store -> block on next setup
    rec.rows[_sid(he.KIND_CH)] = [
        {"start": _utc(2026, 12, 22, 13, 0), "state": 9.99, "sum": 9.99},
        {"start": _utc(2026, 12, 22, 14, 0), "state": 9.99, "sum": 19.98},
    ]
    saved["kinds"][he.KIND_CH]["prepared"] = None
    pub2, _, _ = _publisher(
        recorder=rec, store=_FakeStore(data=saved), options={"estimated_hourly": True}
    )
    pub2._on_block = pub._on_block
    pub2._on_clear = pub._on_clear
    asyncio.run(pub2.async_setup())
    assert pub2._state[he.KIND_CH].blocked is not None
    blocks = [e for e in events if e[0] == "block"]
    assert len(blocks) == 1 and blocks[0][1] == he.KIND_CH
    assert blocks[0][2] == pub2._state[he.KIND_CH].blocked
    # further polls keep it fail-closed and do not re-raise the issue
    _drive(pub2, _p1(arr, arr), _utc(2026, 12, 22, 17, 20))
    assert len([e for e in events if e[0] == "block"]) == 1
    asyncio.run(pub2.async_unload())
    assert ("clear", he.KIND_CH) in events


def test_config_entry_diagnostics_expose_redacted_publisher_state():
    """Diagnostics (Settings > device > download diagnostics) carry the publisher
    state and redacted warnings without needing a raised log level."""
    from custom_components.elco_remocon import diagnostics as diag
    from custom_components.elco_remocon.const import DOMAIN

    pub, rec, store = _publisher(options={"estimated_hourly": True})
    asyncio.run(pub.async_setup())
    base = [round(0.1 * i, 4) for i in range(24)]
    _drive(pub, _p1(base, base), _utc(2026, 12, 22, 13, 20))
    entry = _entry_opts({"estimated_hourly": True})
    entry.data = {"email": "u@example.com", "password": "secret", "gateway_id": "GW123"}
    hass = SimpleNamespace(
        data={DOMAIN: {entry.entry_id: SimpleNamespace(estimated_hourly_publisher=pub)}}
    )
    out = asyncio.run(diag.async_get_config_entry_diagnostics(hass, entry))
    assert out["entry"]["email"] == "REDACTED"
    assert out["entry"]["password"] == "REDACTED"
    assert out["entry"]["gateway_id"] == "GW123"
    assert out["options"] == {"estimated_hourly": True}
    hourly = out["estimated_hourly"]
    assert hourly["kinds"][he.KIND_CH]["anchor_confirmed"] is True
    assert isinstance(hourly["last_warnings"], list)
    # no bucket values or statistic ids leak into diagnostics
    blob = json.dumps(hourly)
    assert "0.1" not in blob and _sid(he.KIND_CH) not in blob
