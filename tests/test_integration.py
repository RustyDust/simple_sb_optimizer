"""Home Assistant level tests: config flow, setup, sensors, control loop.

Run: .venv/bin/pytest tests
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.pv_battery_optimizer.const import (
    CONF_EV_ENERGY_ENTITY,
    CONF_EVCC_URL,
    CONF_HOUSE_ENERGY_ENTITY,
    CONF_PV_ENERGY_ENTITY,
    CONF_PV_FORECAST_ENTRY,
    DEFAULT_OPTIONS,
    DOMAIN,
)

URL = "http://evcc.test:7070"
PKG = "custom_components.pv_battery_optimizer"


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def evcc_state(soc: float = 30.0, charging: bool = False) -> dict:
    return {
        "battery": {"soc": soc, "capacity": 20.0, "power": 0},
        "batteryMode": "normal",
        "loadpoints": [{"mode": "pv", "charging": charging, "chargePower": 11000 if charging else 0}],
    }


def grid_rates(now: datetime, hours: int = 24) -> dict:
    """15-min prices: cheap first 6 h, expensive 4 h, then medium."""
    start = now.replace(minute=0, second=0, microsecond=0)
    rates = []
    for i in range(hours * 4):
        s = start + timedelta(minutes=15 * i)
        price = 0.10 if i < 24 else (0.45 if i < 40 else 0.25)
        rates.append({"start": _iso(s), "end": _iso(s + timedelta(minutes=15)), "value": price})
    return {"rates": rates}


def mock_evcc(aioclient_mock, soc: float = 30.0, hours: int = 24) -> None:
    aioclient_mock.get(f"{URL}/api/state", json=evcc_state(soc))
    aioclient_mock.get(f"{URL}/api/tariff/grid", json=grid_rates(dt_util.utcnow(), hours))
    aioclient_mock.get(f"{URL}/api/tariff/feedin", status=404)


async def test_config_flow(hass: HomeAssistant, aioclient_mock) -> None:
    MockConfigEntry(domain="forecast_solar", title="Roof").add_to_hass(hass)
    aioclient_mock.get(f"{URL}/api/state", json=evcc_state())

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EVCC_URL: URL + "/"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sources"

    fs_entry = hass.config_entries.async_entries("forecast_solar")[0]
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_PV_FORECAST_ENTRY: fs_entry.entry_id,
                CONF_PV_ENERGY_ENTITY: "sensor.pv_energy",
                CONF_HOUSE_ENERGY_ENTITY: "sensor.house_energy",
                **GRID_METER,
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["grid_import_entity"] == "sensor.grid_import"
    assert result["data"][CONF_EVCC_URL] == URL
    assert result["options"]["capacity_kwh"] == 20.0


async def test_config_flow_cannot_connect(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(f"{URL}/api/state", status=500)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_EVCC_URL: URL})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EVCC_URL: URL}, options=DEFAULT_OPTIONS)
    entry.add_to_hass(hass)
    with patch(f"{PKG}.async_setup_entry", return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        new = {**DEFAULT_OPTIONS, "grid_charge_kw": 4.6}
        result = await hass.config_entries.options.async_configure(result["flow_id"], new)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["grid_charge_kw"] == 4.6


@pytest.fixture
def rate_hours() -> int:
    """Hours of grid prices evcc returns (override via parametrize)."""
    return 24


@pytest.fixture
def start_time() -> datetime | None:
    """Frozen start time (override via parametrize), None = real time."""
    return None


@pytest.fixture
def stored_data() -> dict | None:
    """Pre-existing persisted integration data (override via parametrize)."""
    return None


@pytest.fixture
def options() -> dict:
    """Integration options (override via parametrize)."""
    return DEFAULT_OPTIONS


@pytest.fixture
def extra_data() -> dict:
    """Additional config entry data (override via parametrize)."""
    return {}


@pytest.fixture
def energy_queries() -> list:
    """Statistic IDs of every batched statistics query, in call order."""
    return []


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant,
    energy_queries,
    aioclient_mock,
    freezer,
    hass_storage,
    rate_hours,
    start_time,
    stored_data,
    options,
    extra_data,
):
    """Set up the integration with mocked evcc, PV forecast and history."""
    if start_time is not None:
        freezer.move_to(start_time)
    if stored_data is not None:
        hass_storage[f"{DOMAIN}.test_entry"] = {
            "version": 1, "minor_version": 1, "key": f"{DOMAIN}.test_entry", "data": stored_data
        }
    mock_evcc(aioclient_mock, hours=rate_hours)
    aioclient_mock.post(f"{URL}/api/batterymode/normal", json=1)
    aioclient_mock.post(f"{URL}/api/batterymode/holddischarge", json=2)
    aioclient_mock.post(f"{URL}/api/batterymode/charge", json=3)
    aioclient_mock.delete(f"{URL}/api/batterymode", json=0)

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_entry",
        unique_id=URL,
        data={
            CONF_EVCC_URL: URL,
            CONF_PV_FORECAST_ENTRY: "fs",
            CONF_PV_ENERGY_ENTITY: "sensor.pv_energy",
            CONF_HOUSE_ENERGY_ENTITY: "sensor.house_energy",
            CONF_EV_ENERGY_ENTITY: "sensor.ev_energy",
            **extra_data,
        },
        options=options,
    )
    entry.add_to_hass(hass)

    async def fake_history(hass, statistic_id, start, end):
        """1 kWh per hour for house and PV, no EV."""
        if statistic_id == "sensor.ev_energy":
            return {}
        hour = start.replace(minute=0, second=0, microsecond=0)
        out = {}
        while hour < end:
            out[hour] = 1.0
            hour += timedelta(hours=1)
        return out

    async def fake_energies(hass, statistic_ids, start, end, negatives=None):
        energy_queries.append(list(statistic_ids))
        return {sid: await fake_history(hass, sid, start, end) for sid in statistic_ids}

    with (
        patch(f"{PKG}.coordinator.async_pv_forecast", return_value={}),
        patch(f"{PKG}.coordinator.async_hourly_energies", side_effect=fake_energies),
        patch(f"{PKG}.coordinator.async_hourly_energy", side_effect=fake_history),
        patch(f"{PKG}.weather_pv.async_hourly_energy", side_effect=fake_history),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry


async def test_setup_creates_plan_and_sensors(hass: HomeAssistant, setup_entry) -> None:
    mode = hass.states.get("sensor.pv_battery_optimizer_planned_battery_mode")
    assert mode is not None
    # cheap now, expensive later, no PV: hold (don't drain the battery in cheap
    # hours), then charge in the cheap window, then use it
    assert mode.state == "hold"
    assert mode.attributes["control_active"] is False
    modes = [b["mode"] for b in mode.attributes["schedule"]]
    assert modes == ["hold", "charge", "normal"]

    grid_charge = hass.states.get("sensor.pv_battery_optimizer_planned_grid_charge")
    assert float(grid_charge.state) > 0

    target = hass.states.get("sensor.pv_battery_optimizer_charge_target")
    assert 30 < float(target.state) <= 100

    switch = hass.states.get("switch.pv_battery_optimizer_active_control")
    assert switch.state == "off"


async def test_dry_run_sends_nothing(hass: HomeAssistant, setup_entry, aioclient_mock) -> None:
    coordinator = setup_entry.runtime_data
    await coordinator._async_control_tick()
    assert not [c for c in aioclient_mock.mock_calls if c[0] in ("POST", "DELETE")]


async def test_active_control_sends_mode_and_releases(
    hass: HomeAssistant, setup_entry, aioclient_mock
) -> None:
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.pv_battery_optimizer_active_control"}, blocking=True
    )
    planned = hass.states.get("sensor.pv_battery_optimizer_planned_battery_mode").state
    posts = [c for c in aioclient_mock.mock_calls if c[0] == "POST"]
    sent = {"hold": "holddischarge"}.get(planned, planned)
    assert posts and str(posts[-1][1]).endswith(f"/api/batterymode/{sent}")
    assert hass.states.get("switch.pv_battery_optimizer_active_control").state == "on"

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.pv_battery_optimizer_active_control"}, blocking=True
    )
    assert any(c[0] == "DELETE" for c in aioclient_mock.mock_calls)


async def test_unload_releases_control(hass: HomeAssistant, setup_entry, aioclient_mock) -> None:
    await setup_entry.runtime_data.async_set_control(True)
    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    assert any(c[0] == "DELETE" for c in aioclient_mock.mock_calls)



@pytest.mark.parametrize(
    ("rate_hours", "start_time"),
    # 05:00 UTC = 21:00 in the test time zone (US/Pacific, PST)
    [(48, datetime(2026, 11, 20, 5, 30, tzinfo=dt_util.UTC))],
)
async def test_evening_plan_snapshot_and_diagnostics(
    hass: HomeAssistant, setup_entry, freezer
) -> None:
    from custom_components.pv_battery_optimizer.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    coordinator = setup_entry.runtime_data
    assert dt_util.now().hour == 21
    plans = coordinator.stored["plans"]
    assert list(plans) == ["2026-11-20"]  # tomorrow in local time
    assert plans["2026-11-20"]["rows"][0]["mode"] in ("hold", "charge", "normal")

    # log SoC during the next hours, then evaluate
    for minutes in range(0, 3 * 60, 15):
        freezer.move_to(datetime(2026, 11, 20, 5, 45, tzinfo=dt_util.UTC) + timedelta(minutes=minutes))
        await coordinator._async_control_tick()
    freezer.move_to(datetime(2026, 11, 20, 9, 0, tzinfo=dt_util.UTC))

    diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert "password" not in diag["entry"]["data"]
    assert diag["current_plan"]["rows"]
    day = diag["plan_vs_reality"]["2026-11-20"]
    assert day["pv_source"] == "forecast"
    assert "realized_savings" in day
    assert "savings_total" in diag
    assert day["options_changed"] == {}
    summary = day["summary"]
    assert summary["hours_evaluated"] >= 2
    assert summary["pv_actual"] > 0
    assert "soc_error_mean" in summary
    assert day["hours"][0]["partial"] is True


async def test_no_snapshot_before_evening(hass: HomeAssistant, setup_entry) -> None:
    coordinator = setup_entry.runtime_data
    if dt_util.now().hour < 21:
        assert coordinator.stored["plans"] == {}


def _reconfigure_entry(hass: HomeAssistant) -> tuple[MockConfigEntry, MockConfigEntry]:
    fs = MockConfigEntry(domain="forecast_solar", title="Roof")
    fs.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=URL,
        data={
            CONF_EVCC_URL: URL,
            "password": "secret",
            CONF_PV_FORECAST_ENTRY: fs.entry_id,
            CONF_PV_ENERGY_ENTITY: "sensor.pv_energy",
            CONF_HOUSE_ENERGY_ENTITY: "sensor.wrong_house",
            CONF_EV_ENERGY_ENTITY: "sensor.ev_energy",
        },
        options={**DEFAULT_OPTIONS, "grid_charge_kw": 4.6},
    )
    entry.add_to_hass(hass)
    return entry, fs


async def test_reconfigure_changes_sources_keeps_password_and_options(
    hass: HomeAssistant, aioclient_mock
) -> None:
    entry, fs = _reconfigure_entry(hass)
    aioclient_mock.post(f"{URL}/api/auth/login", json=True, cookies={"auth": "token"})
    aioclient_mock.get(f"{URL}/api/state", json=evcc_state())

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    with patch(f"{PKG}.async_setup_entry", return_value=True) as setup:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EVCC_URL: URL,
                CONF_PV_FORECAST_ENTRY: fs.entry_id,
                CONF_PV_ENERGY_ENTITY: "sensor.pv_energy",
                CONF_HOUSE_ENERGY_ENTITY: "sensor.house_energy",
                # EV sensor cleared
            },
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOUSE_ENERGY_ENTITY] == "sensor.house_energy"
    assert CONF_EV_ENERGY_ENTITY not in entry.data
    assert entry.data["password"] == "secret"
    assert entry.options["grid_charge_kw"] == 4.6
    assert setup.called  # reloaded


async def test_reconfigure_cannot_connect(hass: HomeAssistant, aioclient_mock) -> None:
    entry, fs = _reconfigure_entry(hass)
    aioclient_mock.post(f"{URL}/api/auth/login", status=500)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EVCC_URL: URL,
            CONF_PV_FORECAST_ENTRY: fs.entry_id,
            CONF_PV_ENERGY_ENTITY: "sensor.pv_energy",
            CONF_HOUSE_ENERGY_ENTITY: "sensor.house_energy",
        },
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_HOUSE_ENERGY_ENTITY] == "sensor.wrong_house"


SAMPLE = ["2026-11-19T11:00:00+00:00", 1.0, 0.8]


@pytest.mark.parametrize(
    "stored_data",
    [{"samples": [SAMPLE], "pv_learning_basis": ["fs", "sensor.old_pv"]}],
)
async def test_pv_learning_reset_when_pv_sensor_changed(hass: HomeAssistant, setup_entry) -> None:
    stored = setup_entry.runtime_data.stored
    assert stored["samples"] == []
    assert stored["pv_learning_basis"] == ["fs", "sensor.pv_energy"]


@pytest.mark.parametrize(
    "stored_data",
    [{"samples": [SAMPLE], "pv_learning_basis": ["fs", "sensor.pv_energy"]}],
)
async def test_pv_learning_kept_when_basis_unchanged(hass: HomeAssistant, setup_entry) -> None:
    assert setup_entry.runtime_data.stored["samples"] == [SAMPLE]


@pytest.mark.parametrize("stored_data", [{"samples": [SAMPLE]}])
async def test_pv_learning_kept_for_existing_installs(hass: HomeAssistant, setup_entry) -> None:
    """Data saved before the basis was tracked is kept and gets a basis."""
    stored = setup_entry.runtime_data.stored
    assert stored["samples"] == [SAMPLE]
    assert stored["pv_learning_basis"] == ["fs", "sensor.pv_energy"]


def open_meteo_payload(lat: float, lon: float) -> dict:
    """Hourly irradiance following the sun, from 2 years ago to 3 days ahead."""
    from custom_components.pv_battery_optimizer.pvmodel import hour_sun_vector

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    times, ghi, dni, dhi = [], [], [], []
    h = now - timedelta(days=732)
    while h < now + timedelta(days=3):
        up = max(0.0, hour_sun_vector(h, lat, lon)[2])
        times.append(int((h + timedelta(hours=1)).timestamp()))  # stamped at period end
        ghi.append(round(800 * up, 1))
        dni.append(round(700 * up**0.5, 1) if up > 0 else 0.0)
        dhi.append(round(100 * up, 1))
        h += timedelta(hours=1)
    return {
        "hourly": {
            "time": times,
            "shortwave_radiation": ghi,
            "direct_normal_irradiance": dni,
            "diffuse_radiation": dhi,
        }
    }


OPEN_METEO = {**DEFAULT_OPTIONS, "open_meteo": True, "pv_source": "open_meteo"}


@pytest.fixture
def open_meteo_ok(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.pv_battery_optimizer.open_meteo import FORECAST_URL, HISTORY_URL

    payload = open_meteo_payload(round(hass.config.latitude, 2), round(hass.config.longitude, 2))
    aioclient_mock.get(HISTORY_URL, json=payload)
    aioclient_mock.get(FORECAST_URL, json=payload)


@pytest.mark.parametrize("options", [OPEN_METEO])
async def test_open_meteo_model_used_for_planning(
    hass: HomeAssistant, open_meteo_ok, setup_entry, aioclient_mock
) -> None:
    from custom_components.pv_battery_optimizer.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    pv = hass.states.get("sensor.pv_battery_optimizer_pv_forecast_next_24h")
    assert setup_entry.runtime_data.pv_errors == {}
    assert pv.attributes["source"] == "open_meteo"
    # fake production is 1 kWh in every hour, the model has learnt that
    assert pv.attributes["open_meteo_model_kwh"] > 5
    assert float(pv.state) == pytest.approx(pv.attributes["open_meteo_model_kwh"], abs=0.01)

    # sends only the rounded location, no other data
    urls = [str(c[1]) for c in aioclient_mock.mock_calls if "open-meteo" in str(c[1])]
    assert len(urls) == 2

    diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    totals = diag["pv_forecast"]["next_24h_kwh"]
    assert totals["open_meteo_model"] == pv.attributes["open_meteo_model_kwh"]
    assert totals["used"] == pytest.approx(totals["open_meteo_model"], abs=0.01)
    model = diag["pv_forecast"]["open_meteo_model"]
    assert model["training_hours"] > 1000
    assert model["last_error"] is None
    assert model["backtest_last_30_days"]["hours"] > 0
    assert str(hass.config.latitude)[:5] not in str(diag)
    assert set(diag["pv_forecast"]["day_ahead_comparison"]) == {
        "forecast",
        "forecast_corrected",
        "open_meteo",
    }


@pytest.fixture
def open_meteo_down(aioclient_mock) -> None:
    from custom_components.pv_battery_optimizer.open_meteo import FORECAST_URL, HISTORY_URL

    aioclient_mock.get(HISTORY_URL, status=502, json={"error": True, "reason": "down"})
    aioclient_mock.get(FORECAST_URL, status=502, json={"error": True, "reason": "down"})


@pytest.mark.parametrize("options", [OPEN_METEO])
async def test_open_meteo_down_falls_back_to_forecast(
    hass: HomeAssistant, open_meteo_down, setup_entry
) -> None:
    pv = hass.states.get("sensor.pv_battery_optimizer_pv_forecast_next_24h")
    assert pv.attributes["source"] == "forecast (fallback)"
    assert pv.attributes["open_meteo_model_kwh"] is None
    assert "down" in setup_entry.runtime_data.pv_errors["open_meteo"]
    # the plan is made anyway
    assert hass.states.get("sensor.pv_battery_optimizer_planned_battery_mode").state in (
        "normal",
        "hold",
        "charge",
    )
@pytest.mark.parametrize(
    ("rejected", "accepted"),
    [
        ("hold", "holddischarge"),  # evcc >= 0.320.0
        ("holddischarge", "hold"),  # older evcc
    ],
)
async def test_hold_mode_name_follows_evcc_version(
    hass: HomeAssistant, aioclient_mock, rejected: str, accepted: str
) -> None:
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pv_battery_optimizer.evcc_api import EvccClient

    aioclient_mock.post(f"{URL}/api/batterymode/{rejected}", status=400, text="invalid mode")
    aioclient_mock.post(f"{URL}/api/batterymode/{accepted}", json=2)
    client = EvccClient(async_get_clientsession(hass), URL, None)

    await client.set_battery_mode("hold")
    await client.set_battery_mode("hold")
    posts = [str(c[1]).rsplit("/", 1)[-1] for c in aioclient_mock.mock_calls if c[0] == "POST"]
    if accepted == "holddischarge":
        assert posts == ["holddischarge", "holddischarge"]
    else:
        # first tries the new name, then remembers the old one
        assert posts == ["holddischarge", "hold", "hold"]


async def test_hold_mode_rejected_under_both_names(hass: HomeAssistant, aioclient_mock) -> None:
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.pv_battery_optimizer.evcc_api import EvccClient, EvccError

    aioclient_mock.post(f"{URL}/api/batterymode/holddischarge", status=400)
    aioclient_mock.post(f"{URL}/api/batterymode/hold", status=400)
    client = EvccClient(async_get_clientsession(hass), URL, None)
    with pytest.raises(EvccError):
        await client.set_battery_mode("hold")


PLAN_ROW = {
    "start": "2026-11-19T12:00:00+00:00", "mode": "hold", "price": 0.3, "pv": 0.5,
    "load": 0.2, "ev": 0.0, "soc": 30.0, "grid": 0.0,
}


@pytest.mark.parametrize(
    "stored_data",
    [
        {
            "plans": {
                # saved by an older version: no pv_source_used, other settings
                "2026-11-19": {
                    "created": "2026-11-18T20:00:00+00:00",
                    "soc_start": 20.0,
                    "options": {**DEFAULT_OPTIONS, "pv_source": "average", "min_soc": 3.0},
                    "terminal_price": 0.2,
                    "savings": 0.1,
                    "rows": [PLAN_ROW],
                },
                "2026-11-20": {
                    "created": "2026-11-19T20:00:00+00:00",
                    "soc_start": 20.0,
                    "options": DEFAULT_OPTIONS,
                    "pv_source_used": "forecast (fallback)",
                    "terminal_price": 0.2,
                    "savings": 0.1,
                    "rows": [{**PLAN_ROW, "start": "2026-11-20T12:00:00+00:00"}],
                },
            }
        }
    ],
)
async def test_plan_vs_reality_shows_pv_source_and_changed_options(
    hass: HomeAssistant, setup_entry, energy_queries
) -> None:
    energy_queries.clear()
    result, _total = await setup_entry.runtime_data.async_evaluate_plans()
    # all plans and sensors in one statistics query
    assert energy_queries == [["sensor.pv_energy", "sensor.house_energy", "sensor.ev_energy"]]
    # the actual energies still reach each plan
    assert result["2026-11-19"]["hours"][0]["pv_actual"] == 1.0
    assert result["2026-11-20"]["hours"][0]["pv_actual"] == 1.0
    old, new = result["2026-11-19"], result["2026-11-20"]
    assert old["pv_source"] == "average"
    assert old["options_changed"] == {"pv_source": "average", "min_soc": 3.0}
    assert new["pv_source"] == "forecast (fallback)"
    assert new["options_changed"] == {}


async def test_hourly_energies_reads_several_sensors_in_one_query(
    hass: HomeAssistant,
) -> None:
    """Against the real recorder: hourly changes of two energy sensors."""
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    from custom_components.pv_battery_optimizer.sources import async_hourly_energies

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=dt_util.UTC)
    for sid, step in (("test:pv_energy", 2.0), ("test:house_energy", 0.5)):
        async_add_external_statistics(
            hass,
            StatisticMetaData(
                has_mean=False,
                has_sum=True,
                name=None,
                source="test",
                statistic_id=sid,
                unit_of_measurement="kWh",
                unit_class="energy",
                mean_type=0,
            ),
            [
                StatisticData(start=t0 + timedelta(hours=i), state=step * (i + 1), sum=step * (i + 1))
                for i in range(4)
            ],
        )
    await async_wait_recording_done(hass)

    result = await async_hourly_energies(
        hass, ["test:pv_energy", "test:house_energy", "test:missing"], t0, t0 + timedelta(hours=4)
    )
    assert result["test:pv_energy"][t0 + timedelta(hours=1)] == pytest.approx(2.0)
    assert result["test:house_energy"][t0 + timedelta(hours=3)] == pytest.approx(0.5)
    assert len(result["test:pv_energy"]) >= 3
    assert result["test:missing"] == {}


async def test_negative_hourly_energy_is_ignored_and_reported(hass: HomeAssistant) -> None:
    """A counter that drops back (e.g. a wallbox losing a session again)."""
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    from custom_components.pv_battery_optimizer.sources import async_hourly_energies

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=dt_util.UTC)
    sums = [100.0, 109.0, 118.0, 70.0, 70.0]  # +9, +9, -48, 0
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_mean=False,
            has_sum=True,
            name=None,
            source="test",
            statistic_id="test:charger",
            unit_of_measurement="kWh",
            unit_class="energy",
            mean_type=0,
        ),
        [StatisticData(start=t0 + timedelta(hours=i), state=v, sum=v) for i, v in enumerate(sums)],
    )
    await async_wait_recording_done(hass)

    negatives: dict = {}
    result = await async_hourly_energies(
        hass, ["test:charger"], t0, t0 + timedelta(hours=5), negatives
    )
    series = result["test:charger"]
    assert series[t0 + timedelta(hours=1)] == pytest.approx(9.0)
    assert t0 + timedelta(hours=3) not in series  # the drop is left out
    assert series[t0 + timedelta(hours=4)] == 0.0
    assert negatives == {"test:charger": [(t0 + timedelta(hours=3), pytest.approx(-48.0))]}


@pytest.mark.parametrize("start_time", [datetime(2026, 11, 20, 12, 5, tzinfo=dt_util.UTC)])
async def test_mode_log_records_applied_modes(hass: HomeAssistant, setup_entry) -> None:
    coordinator = setup_entry.runtime_data
    await coordinator._async_control_tick()  # dry run: evcc decides
    log = coordinator.stored["mode_log"]
    assert list(log.values()) == ["normal"]

    await coordinator.async_set_control(True)
    await coordinator._async_control_tick()
    planned = hass.states.get("sensor.pv_battery_optimizer_planned_battery_mode").state
    expected = "normal" if planned == "normal" else f"normal,{planned}"
    assert list(log.values()) == [expected]


GRID_METER = {"grid_import_entity": "sensor.grid_import", "grid_export_entity": "sensor.grid_export"}


@pytest.mark.parametrize(
    ("extra_data", "start_time"),
    [(GRID_METER, datetime(2026, 11, 20, 12, 5, tzinfo=dt_util.UTC))],
)
async def test_grid_meter_calibration_in_diagnostics(
    hass: HomeAssistant, setup_entry, freezer
) -> None:
    from custom_components.pv_battery_optimizer.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    coordinator = setup_entry.runtime_data
    for minutes in range(0, 3 * 60, 15):
        freezer.move_to(datetime(2026, 11, 20, 12, 5, tzinfo=dt_util.UTC) + timedelta(minutes=minutes))
        await coordinator._async_control_tick()
    diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diag["sensor_check"]["negative_hours"] == {}
    calibration = diag["battery_calibration"]
    assert calibration["configured"]["capacity_kwh"] == 20.0
    # fake data: 1 kWh everywhere, SoC constant -> balance 1 - 1 + 1 - 1 = 0
    assert calibration["unchanged_hours"] >= 2
    assert calibration["round_trip"] is None  # no charge/discharge hours


async def test_no_calibration_without_grid_meter(hass: HomeAssistant, setup_entry) -> None:
    assert await setup_entry.runtime_data.async_battery_calibration() is None


async def test_reconfigure_loaded_entry_reloads_once_without_warning(
    hass: HomeAssistant, setup_entry
) -> None:
    """Regression (HA 2026.12): an update listener plus the reload of the
    reconfigure flow reloaded the entry twice and left entities unavailable."""
    MockConfigEntry(domain="forecast_solar", entry_id="fs", title="Roof").add_to_hass(hass)
    reloads = []
    original = hass.config_entries.async_reload

    async def counting_reload(entry_id):
        reloads.append(entry_id)
        return await original(entry_id)

    with (
        patch.object(hass.config_entries, "async_reload", side_effect=counting_reload),
        patch("homeassistant.config_entries.report_usage") as report_usage,
    ):
        result = await setup_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EVCC_URL: URL,
                CONF_PV_FORECAST_ENTRY: "fs",
                CONF_PV_ENERGY_ENTITY: "sensor.pv_energy",
                CONF_HOUSE_ENERGY_ENTITY: "sensor.house_energy",
                CONF_EV_ENERGY_ENTITY: "sensor.ev_energy",
                **GRID_METER,
            },
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert setup_entry.data["grid_import_entity"] == "sensor.grid_import"
    assert reloads == [setup_entry.entry_id]
    assert not report_usage.called
    mode = hass.states.get("sensor.pv_battery_optimizer_planned_battery_mode")
    assert mode.state in ("normal", "hold", "charge")


async def test_options_change_reloads_loaded_entry(hass: HomeAssistant, setup_entry) -> None:
    result = await hass.config_entries.options.async_init(setup_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**DEFAULT_OPTIONS, "grid_charge_kw": 4.6}
    )
    await hass.async_block_till_done()
    assert setup_entry.runtime_data.params.grid_charge_kw == 4.6  # new coordinator
    mode = hass.states.get("sensor.pv_battery_optimizer_planned_battery_mode")
    assert mode.state in ("normal", "hold", "charge")


T = datetime(2026, 12, 1, 18, 0, tzinfo=dt_util.UTC)


@pytest.mark.parametrize(
    ("extra_data", "expected"),
    [({}, {T: 1.0}), ({"house_includes_ev": False}, {T: 3.0})],
)
async def test_house_includes_ev_setting(
    hass: HomeAssistant, setup_entry, expected
) -> None:
    house, ev = {T: 3.0}, {T: 2.0}
    assert setup_entry.runtime_data._house_without_ev(house, ev) == expected


async def test_maintenance_periods_from_history(hass: HomeAssistant, freezer) -> None:
    """Against the real recorder: the sonnen battery care sensor reports a
    bool, which HA stores as "True"/"False"."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    from custom_components.pv_battery_optimizer.sources import active_slots, async_active_periods

    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=dt_util.UTC)
    for offset, state in ((0, "False"), (130, "True"), (1700, "False"), (1800, "True")):
        freezer.move_to(t0 + timedelta(minutes=offset))
        hass.states.async_set("sensor.battery_care", state)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    end = t0 + timedelta(minutes=1830)
    periods = await async_active_periods(hass, "sensor.battery_care", t0, end)
    assert periods == [
        (t0 + timedelta(minutes=130), t0 + timedelta(minutes=1700)),
        (t0 + timedelta(minutes=1800), end),  # still active
    ]
    slots = active_slots(periods[:1])
    assert min(slots) == t0 + timedelta(minutes=120)  # 12:10 lies in the 12:00 slot
    assert max(slots) == t0 + timedelta(minutes=1695)
    assert await async_active_periods(hass, "sensor.unknown", t0, end) == []


MAINTENANCE = {"maintenance_entity": "sensor.battery_care"}


@pytest.mark.parametrize("extra_data", [MAINTENANCE])
async def test_no_control_during_battery_maintenance(
    hass: HomeAssistant, setup_entry, aioclient_mock
) -> None:
    from custom_components.pv_battery_optimizer.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    coordinator = setup_entry.runtime_data
    hass.states.async_set("sensor.battery_care", "True")
    calls_before = len(aioclient_mock.mock_calls)
    await coordinator.async_set_control(True)
    await coordinator._async_control_tick()
    mode_calls = [c for c in aioclient_mock.mock_calls[calls_before:] if "batterymode" in str(c[1])]
    assert mode_calls == []
    assert coordinator.applied_mode is None

    diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diag["control"]["maintenance_active"] is True
    assert "battery_maintenance" in diag["sensor_check"]

    hass.states.async_set("sensor.battery_care", "False")
    await coordinator._async_control_tick()
    assert coordinator.applied_mode is not None  # back in control
