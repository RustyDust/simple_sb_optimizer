"""Tests for battery calibration and grid cost from a grid meter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

import pytest

from custom_components.pv_battery_optimizer.calibration import battery_calibration, grid_cost

T0 = datetime(2026, 11, 1, tzinfo=UTC)
H = timedelta(hours=1)
CAP = 20.0


def simulate(days: int, eta_c: float, eta_d: float, standby: float, house_bias: float = 0.0, seed: int = 1):
    """Battery following plain self consumption; returns meter, PV, house,
    SoC log rounded to whole % like evcc reports it."""
    rng = random.Random(seed)
    imp, exp, pv, house, soc_log = {}, {}, {}, {}, {}
    soc = 10.0  # kWh
    for i in range(days * 24):
        hour = T0 + i * H
        hod = i % 24
        p = max(0.0, rng.uniform(0, 4) * (1 - abs(hod - 12) / 6)) if 6 <= hod <= 18 else 0.0
        load = rng.uniform(0.3, 2.0)
        soc_log[hour] = round(soc / CAP * 100)
        net = p - load
        if net > 0:  # charge from surplus
            ac = min(net, (CAP - soc) / eta_c)
            soc += ac * eta_c
            grid = -(net - ac)
        else:  # discharge
            ac = min(-net, max(0.0, soc - 1.0) * eta_d)
            soc -= ac / eta_d
            grid = -net - ac
        soc = max(0.0, soc - standby)
        imp[hour], exp[hour] = max(grid, 0.0), max(-grid, 0.0)
        pv[hour] = p
        house[hour] = load * (1 - house_bias)  # sensor reads too little
    soc_log[T0 + days * 24 * H] = round(soc / CAP * 100)
    return imp, exp, pv, house, soc_log


def test_recovers_efficiency_and_standby() -> None:
    imp, exp, pv, house, soc_log = simulate(30, 0.92, 0.90, 0.03)
    result = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP)
    assert result["charge"]["hours"] > 50
    assert result["discharge"]["hours"] > 50
    # 1 % SoC steps (0.2 kWh) make single hours coarse; sums are accurate.
    # Standby drain is measured separately and not counted as conversion loss.
    assert result["standby_kwh_per_hour"] == pytest.approx(0.03, abs=0.01)
    assert result["charge"]["efficiency"] == pytest.approx(0.92, abs=0.015)
    assert result["discharge"]["efficiency"] == pytest.approx(0.90, abs=0.015)
    assert result["round_trip"] == pytest.approx(0.92 * 0.90, abs=0.02)
    assert result["meter_whole_kwh_only"] is False
    assert abs(result["balance_offset_kwh_per_hour"]) < 0.1


def test_wrong_capacity_keeps_round_trip() -> None:
    imp, exp, pv, house, soc_log = simulate(30, 0.92, 0.90, 0.0)
    right = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP)
    wrong = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP * 1.1)
    assert wrong["charge"]["efficiency"] > right["charge"]["efficiency"]
    assert wrong["discharge"]["efficiency"] < right["discharge"]["efficiency"]
    assert wrong["round_trip"] == pytest.approx(right["round_trip"], abs=0.01)


def test_detects_sensors_that_dont_add_up() -> None:
    imp, exp, pv, house, soc_log = simulate(30, 0.92, 0.90, 0.0, house_bias=0.2)
    result = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP)
    assert result["balance_offset_kwh_per_hour"] > 0.1


def test_detects_whole_kwh_meter_and_skips_ev_hours() -> None:
    imp, exp, pv, house, soc_log = simulate(5, 0.92, 0.90, 0.0)
    whole = {h: float(round(v)) or 1.0 for h, v in imp.items()}
    result = battery_calibration(whole, exp, pv, house, {}, soc_log, CAP)
    assert result["meter_whole_kwh_only"] is True

    ev_everywhere = {h: 11.0 for h in imp}
    result = battery_calibration(imp, exp, pv, house, ev_everywhere, soc_log, CAP)
    assert result["charge"]["hours"] == result["discharge"]["hours"] == 0
    assert result["round_trip"] is None


def test_grid_cost() -> None:
    rows = []
    for i, price in enumerate([0.10, 0.40, 0.30]):
        for q in range(4):
            start = T0 + i * H + timedelta(minutes=15 * q)
            rows.append({"start": start.isoformat(), "price": price, "export": 0.08})
    imp = {T0: 2.0, T0 + H: 1.0, T0 + 2 * H: 0.5}
    exp = {T0: 0.0, T0 + H: 0.5, T0 + 2 * H: 0.0}
    result = grid_cost(rows, imp, exp, T0 + 2 * H, 0.08)  # third hour not over
    assert result == {
        "hours": 2,
        "import_kwh": 3.0,
        "export_kwh": 0.5,
        "cost": round(2 * 0.10 + 1 * 0.40 - 0.5 * 0.08, 2),
    }
    assert grid_cost(rows, {}, {}, T0 + 3 * H, 0.08) is None


def test_ev_outside_the_house_sensor() -> None:
    """EV sessions that only the grid meter sees (house sensor without the
    wallbox): with the EV sensor added to the balance and EV hours skipped
    the result is unaffected; without it the balance is badly off."""
    imp, exp, pv, house, soc_log = simulate(30, 0.92, 0.90, 0.03)
    ev = {}
    for day in range(0, 30, 3):  # 11 kWh for 4 evening hours every third day
        for hod in (18, 19, 20, 21):
            hour = T0 + (day * 24 + hod) * H
            ev[hour] = 11.0
            imp[hour] += 11.0
    with_ev = {h: v + ev.get(h, 0.0) for h, v in house.items()}
    good = battery_calibration(imp, exp, pv, with_ev, ev, soc_log, CAP)
    assert good["round_trip"] == pytest.approx(0.92 * 0.90, abs=0.02)
    assert abs(good["balance_offset_kwh_per_hour"]) < 0.1

    blind = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP)
    assert blind["balance_offset_kwh_per_hour"] > 0.3


def test_efficiency_by_power() -> None:
    """Poor efficiency at low power, good efficiency when grid charging at
    8 kW: the overall figure mixes both, the bands separate them."""
    rng = random.Random(3)
    imp, exp, pv, house, soc_log = {}, {}, {}, {}, {}
    soc = 4.0
    for i in range(30 * 24):
        hour = T0 + i * H
        hod = i % 24
        load = rng.uniform(0.3, 0.9)
        soc_log[hour] = round(soc / CAP * 100)
        if hod in (3, 4) and i // 24 % 2 == 0:  # grid charge every other night
            ac = min(8.0, (CAP - soc) / 0.95)
            soc += ac * 0.95
            grid = load + ac
        else:  # low-power discharge for the base load
            ac = min(load, max(0.0, soc - 1.0) * 0.70)
            soc -= ac / 0.70
            grid = load - ac
        imp[hour], exp[hour] = max(grid, 0.0), max(-grid, 0.0)
        pv[hour] = 0.0
        house[hour] = load
    soc_log[T0 + 30 * 24 * H] = round(soc / CAP * 100)

    result = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP)
    charge = {b["kw"]: b for b in result["by_power"]["charge"]}
    discharge = {b["kw"]: b for b in result["by_power"]["discharge"]}
    assert charge[">=3"]["hours"] > 10
    assert charge[">=3"]["efficiency"] == pytest.approx(0.95, abs=0.02)
    assert charge["0.3-1"]["efficiency"] is None  # no low-power charging
    assert discharge["0.3-1"]["efficiency"] == pytest.approx(0.70, abs=0.03)
    assert discharge[">=3"]["hours"] == 0


def test_unseen_ev_charging_is_skipped() -> None:
    """EV charging the sensors miss: a dropped (missing) EV hour, a counter
    reporting an hour late, and an hour nobody sees at all."""
    imp, exp, pv, house, soc_log = simulate(30, 0.92, 0.90, 0.03)
    ev = {h: 0.0 for h in imp}
    unseen = []
    for day in range(0, 30, 3):
        base = T0 + (day * 24 + 18) * H
        for k in range(4):
            imp[base + k * H] += 11.0
        ev[base] = 11.0
        ev.pop(base + H)  # dropped as negative
        ev[base + 3 * H] = 22.0  # 19:00 and 20:00 reported late
        unseen.append(base + 2 * H)
    with_ev = {h: v + ev.get(h, 0.0) for h, v in house.items()}

    result = battery_calibration(imp, exp, pv, with_ev, ev, soc_log, CAP, max_power_kw=4.0, ev_configured=True)
    assert result["ev_skipped_hours"] == 20  # missing + hour after an EV hour
    assert result["implausible_hours"] == 10  # 20:00, no EV value at all
    assert result["implausible"][0][0] == unseen[0].isoformat()
    assert result["round_trip"] == pytest.approx(0.92 * 0.90, abs=0.02)


def test_maintenance_hours_are_skipped() -> None:
    imp, exp, pv, house, soc_log = simulate(30, 0.92, 0.90, 0.03)
    full = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP)
    maintenance = {T0 + i * H for i in range(48, 72)}
    result = battery_calibration(imp, exp, pv, house, {}, soc_log, CAP, maintenance_hours=maintenance)
    assert result["maintenance_hours"] == 24
    assert result["charge"]["hours"] + result["discharge"]["hours"] < (
        full["charge"]["hours"] + full["discharge"]["hours"]
    )
