"""Tests for the realized savings calculation (pure Python)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.pv_battery_optimizer.optimizer import (
    BatteryParams,
    Mode,
    Slot,
    simulate_slot,
)
from custom_components.pv_battery_optimizer.savings import realized_savings

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)
P = BatteryParams(
    capacity_kwh=20.0,
    min_soc_kwh=1.0,
    max_soc_kwh=20.0,
    max_charge_kw=8.0,
    max_discharge_kw=8.0,
    grid_charge_kw=8.0,
    wear_cost_per_kwh=0.03,
)


def rows(prices: list[float], start: datetime = T0, quarter: bool = True) -> list[dict]:
    """Plan rows; ``prices`` per hour, as 15-min or hourly slots."""
    out = []
    for i, price in enumerate(prices):
        if quarter:
            for q in range(4):
                ts = start + i * H + timedelta(minutes=15 * q)
                out.append({"start": ts.isoformat(), "price": price, "export": 0.08})
        else:
            out.append({"start": (start + i * H).isoformat(), "price": price})
    return out


def normal_soc_log(pv, load, soc0_kwh, ev=None) -> dict:
    """SoC log (%) as plain self consumption would produce it."""
    log = {T0: soc0_kwh / P.capacity_kwh * 100}
    soc = soc0_kwh
    for i in range(len(pv)):
        ev_i = (ev or {}).get(T0 + i * H, 0.0)
        r = simulate_slot(
            soc,
            Mode.NORMAL,
            Slot(T0 + i * H, T0 + (i + 1) * H, 0.3, 0.08, pv[i], load[i] + ev_i, ev_i, ev_i < 0.1),
            P,
        )
        soc = r.soc_end
        log[T0 + (i + 1) * H] = soc / P.capacity_kwh * 100
    return log


def series(values: list[float]) -> dict:
    return {T0 + i * H: v for i, v in enumerate(values)}


def test_dry_run_saves_nothing() -> None:
    pv = [0, 0, 2.0, 5.0, 3.0, 0, 0, 0]
    load = [0.5, 0.5, 1.0, 1.0, 1.5, 2.0, 2.0, 1.0]
    result = realized_savings(
        rows([0.2, 0.2, 0.3, 0.3, 0.3, 0.4, 0.4, 0.3]),
        series(pv),
        series(load),
        {},
        normal_soc_log(pv, load, 6.0),
        T0 + 8 * H,
        P,
        terminal_price=0.2,
        default_export_price=0.08,
    )
    assert result["hours"] == 8
    assert result["savings"] == pytest.approx(0.0, abs=1e-6)
    assert result["soc_end_actual"] == result["soc_end_baseline"]


def test_charging_cheap_and_using_it_later_saves_money() -> None:
    # 4 cheap night hours, then 4 expensive hours with 2 kWh load each
    prices = [0.10] * 4 + [0.40] * 4
    load = [0.5] * 4 + [2.0] * 4
    pv = [0.0] * 8
    # actual: charged 2 kWh per hour (10 % -> 48 %), then covered the evening
    soc = [10.0]
    for _ in range(4):
        soc.append(soc[-1] + 2 * P.charge_efficiency / 20 * 100)
    for _ in range(4):
        soc.append(soc[-1] - 2.0 / P.discharge_efficiency / 20 * 100)
    log = {T0 + i * H: s for i, s in enumerate(soc)}

    result = realized_savings(
        rows(prices), series(pv), series(load), {}, log, T0 + 8 * H, P, 0.10, 0.08
    )
    # baseline: 1 kWh usable at the start, the evening is bought at 0.40
    assert result["baseline_cost"] > result["actual_cost"]
    # night: 2 kWh charged + 0.5 kWh load at 0.10, evening from the battery
    assert result["actual_cost"] == pytest.approx(4 * 2.5 * 0.10 + 8 * 0.03, abs=0.01)
    assert result["soc_end_actual"] == pytest.approx(5.9, abs=0.1)
    assert result["savings"] > 1.5
    assert result["soc_end_baseline"] == pytest.approx(5.0)  # empty


def test_partial_first_hour_hourly_tariff_and_gap() -> None:
    plan = rows([0.3, 0.3, 0.3, 0.3], quarter=False)
    plan[0]["start"] = (T0 + timedelta(minutes=7)).isoformat()  # plan made at 00:07
    load = [1.0] * 4
    log = normal_soc_log([0] * 4, load, 10.0)
    del log[T0 + 3 * H]  # SoC missing at 03:00: hour 2 can't be evaluated
    result = realized_savings(
        plan, series([0] * 4), series(load), {}, log, T0 + 4 * H, P, 0.2, 0.08
    )
    assert result["hours"] == 1  # only 01:00-02:00
    assert result["savings"] == pytest.approx(0.0, abs=1e-6)


def test_baseline_does_not_discharge_into_the_ev() -> None:
    ev = {T0: 11.0}
    load = [0.5]
    log = normal_soc_log([0.0], load, 10.0, ev)  # battery untouched while EV charges
    result = realized_savings(
        rows([0.3]), series([0.0]), series(load), ev, log, T0 + H, P, 0.2, 0.08
    )
    assert result["savings"] == pytest.approx(0.0, abs=1e-6)
    assert result["soc_end_baseline"] == pytest.approx(50.0)


def test_nothing_to_evaluate() -> None:
    assert realized_savings(rows([0.3]), {}, {}, {}, {}, T0 + H, P, 0.2, 0.08) is None
    # hour not over yet
    assert (
        realized_savings(
            rows([0.3]), series([0.0]), series([1.0]), {}, {T0: 10, T0 + H: 5}, T0, P, 0.2, 0.08
        )
        is None
    )
