"""Tests for the realized savings calculation (pure Python)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.pv_battery_optimizer.optimizer import BatteryParams
from custom_components.pv_battery_optimizer.savings import Period, realized_savings

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)
Q = timedelta(minutes=15)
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
                out.append({"start": (start + i * H + q * Q).isoformat(), "price": price, "export": 0.08})
        else:
            out.append({"start": (start + i * H).isoformat(), "price": price})
    return out


def series(values: list[float]) -> dict:
    return {T0 + i * H: v for i, v in enumerate(values)}


def modes(per_hour: list[str]) -> dict:
    return {T0 + i * H + q * Q: [m] for i, m in enumerate(per_hour) for q in range(4)}


def single(plan, pv, load, ev, soc_log, mode_log, now, terminal):
    """One plan period: its result, checked against the total."""
    per_day, total = realized_savings(
        [Period("d", plan, P, terminal, 0.08)], pv, load, ev, soc_log, mode_log, now
    )
    if total is None:
        return None
    assert total["realized"] == pytest.approx(per_day["d"]["savings"], abs=0.006)
    return per_day["d"]


def evaluate(prices, pv, load, soc_log, mode_log, ev=None, terminal=0.10):
    return single(
        rows(prices), series(pv), series(load), ev or {}, soc_log, mode_log, T0 + len(prices) * H, terminal
    )


def test_normal_operation_saves_exactly_nothing() -> None:
    """Without interventions both sides are identical, whatever the real
    battery did - the model's imperfections cancel out."""
    result = evaluate(
        [0.2, 0.2, 0.3, 0.3, 0.3, 0.4, 0.4, 0.3],
        [0, 0, 2.0, 5.0, 3.0, 0, 0, 0],
        [0.5, 0.5, 1.0, 1.0, 1.5, 2.0, 2.0, 1.0],
        {T0: 30.0},
        modes(["normal"] * 8),
    )
    assert result["hours"] == 8
    assert result["savings"] == 0.0
    assert result["mode_log_coverage"] == 1.0
    assert result["slots"] == {"normal": 32, "hold": 0, "charge": 0}


def test_holding_in_cheap_hours_saves_money() -> None:
    # battery 6 kWh usable; cheap hours first, then expensive ones
    prices = [0.10] * 4 + [0.40] * 4
    load = [1.0] * 8
    result = evaluate(prices, [0.0] * 8, load, {T0: 35.0}, modes(["hold"] * 4 + ["normal"] * 4))
    # 7 kWh stored, 1 kWh minimum: 5.7 kWh deliverable (AC).
    # baseline: battery covers the 4 cheap hours, 1.7 kWh of the evening,
    # buys 2.3 kWh at 0.40, ends at the minimum.
    base = 2.3 * 0.40 + 5.7 * 0.03
    # optimizer: buys the cheap hours, battery covers the evening (4 kWh),
    # 1.79 kWh stay in the battery, valued at the terminal price 0.10
    left = 7.0 - 4.0 / 0.95 - 1.0
    opt = 4 * 0.10 + 4.0 * 0.03 - left * 0.95 * 0.10
    assert result["savings"] == pytest.approx(base - opt, abs=0.005)


def test_grid_charging_uses_the_measured_amount() -> None:
    prices = [0.10] * 2 + [0.40] * 4
    load = [0.5] * 2 + [2.0] * 4
    soc_log = {T0: 5.0}
    # charged 1 kWh (5 %) in each of the first 4 slots, then hold (target reached)
    for q in range(1, 5):
        soc_log[T0 + q * Q] = 5.0 + 5 * q
    mode_log = modes(["normal"] * 6)
    for q in range(4):
        mode_log[T0 + q * Q] = ["charge", "hold"] if q == 3 else ["charge"]
    for q in range(4, 8):
        mode_log[T0 + q * Q] = ["hold"]
    result = evaluate(prices, [0.0] * 6, load, soc_log, mode_log)
    assert result["slots"]["charge"] == 4
    # 4 kWh SoC = 4.21 kWh AC bought at 0.10, delivers 3.8 kWh in the
    # evening instead of buying at 0.40, wear on 3.8 kWh
    expected = 4 * 0.95 * 0.40 - 4 / 0.95 * 0.10 - 4 * 0.95 * 0.03
    assert result["savings"] == pytest.approx(expected, abs=0.005)


def test_charging_without_price_spread_costs_money() -> None:
    soc_log = {T0: 5.0, T0 + Q: 10.0}
    mode_log = modes(["normal"] * 2)
    mode_log[T0] = ["charge"]
    result = evaluate([0.30, 0.30], [0.0, 0.0], [0.5, 0.5], soc_log, mode_log, terminal=0.30)
    assert result["savings"] < 0  # losses + wear are not covered


def test_periods_before_mode_logging_are_not_evaluated() -> None:
    assert evaluate([0.3] * 4, [0.0] * 4, [1.0] * 4, {T0: 30.0}, {}) is None


def test_partial_first_hour_hourly_tariff_and_gap() -> None:
    plan = rows([0.3] * 5, quarter=False)  # last hourly row counts as 15 min
    plan[0]["start"] = (T0 + timedelta(minutes=7)).isoformat()  # plan made at 00:07
    result = single(
        plan,
        {T0 + i * H: 0.0 for i in (0, 1, 3)},  # 02:00 missing: skipped
        series([1.0] * 4),
        {},
        {T0 + H: 30.0},
        modes(["hold"] * 4),
        T0 + 4 * H,
        0.2,
    )
    assert result["hours"] == 2  # 01:00 and 03:00
    assert result["slots"]["hold"] == 8


def test_energy_carried_into_the_next_day_counts_there() -> None:
    """Day 1 charges cheaply late in the period, day 2 uses the energy at
    high prices. Per day, day 1 only gets the terminal value of the extra
    energy; day 2 gets the rest. The days add up to the total."""
    day1 = rows([0.30, 0.30, 0.10, 0.10])
    day2 = rows([0.45, 0.45, 0.45, 0.45], start=T0 + 4 * H)
    soc_log = {T0: 5.0}
    mode_log = modes(["normal"] * 8)
    for q in range(8, 12):  # charge 1 kWh per slot in the first cheap hour
        mode_log[T0 + q * Q] = ["charge"]
        soc_log[T0 + q * Q] = 5.0 + 5 * (q - 8)
        soc_log[T0 + (q + 1) * Q] = 5.0 + 5 * (q - 7)
    for q in range(12, 16):
        mode_log[T0 + q * Q] = ["hold"]
    pv = {T0 + i * H: 0.0 for i in range(8)}
    load = {T0 + i * H: 1.0 for i in range(8)}
    per_day, total = realized_savings(
        [Period("1", day1, P, 0.25, 0.08), Period("2", day2, P, 0.25, 0.08)],
        pv,
        load,
        {},
        soc_log,
        mode_log,
        T0 + 8 * H,
    )
    d1, d2 = per_day["1"], per_day["2"]
    assert d1["carried_out"] > 0
    assert d2["carried_in"] == d1["carried_out"]
    assert d2["soc_start_with_optimizer"] == d1["soc_end_with_optimizer"]
    assert d2["savings"] > 0
    assert total["days"] == 2
    assert total["hours"] == 8
    assert total["realized"] == pytest.approx(d1["savings"] + d2["savings"], abs=0.01)
    # cheap charge at 0.10 used at 0.45 pays off overall
    assert total["realized"] > 0


def test_baseline_does_not_discharge_into_the_ev() -> None:
    result = evaluate(
        [0.3], [0.0], [0.5], {T0: 50.0}, modes(["normal"]), ev={T0: 11.0}
    )
    assert result["savings"] == 0.0
    assert result["soc_end_baseline"] == pytest.approx(50.0)
