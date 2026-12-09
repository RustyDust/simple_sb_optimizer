"""Realized savings of a finished plan period.

Pure Python, no Home Assistant imports.

What did the optimizer's decisions actually bring? Both sides are simulated
with the same battery model on the same *actual* PV production and
consumption, 15-min slot by slot:

* with optimizer: the battery modes that were really sent to evcc (from the
  mode log). In charge slots the battery takes in what it actually did
  (measured SoC increase), not the nominal charge power.
* baseline: plain self consumption (evcc's normal mode) all the time. In
  hours with EV charging the battery does not discharge ("prevent discharge
  during fast charging").

Because both sides share the model, its imperfections (efficiency, control
lag, standby losses, sensor mismatches) largely cancel out; what remains is
the effect of the decisions. Comparing the *real* battery with a simulated
ideal one instead would mostly measure how far the real battery is from
ideal.

Different end SoCs are valued at the plan's terminal price, exactly like the
optimizer does. Battery wear is included in both. Hourly PV and consumption
are spread evenly over the four slots of an hour.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta
from typing import Any

from .optimizer import BatteryParams, Mode, Slot, simulate_slot

HOUR = timedelta(hours=1)
QUARTER = timedelta(minutes=15)
EV_CHARGING_KWH = 0.1  # EV energy per hour above which evcc blocks discharge


def _terminal_value(soc_kwh: float, p: BatteryParams, price: float) -> float:
    return max(0.0, soc_kwh - p.min_soc_kwh) * p.discharge_efficiency * price


def _applied_mode(modes: list[str] | None) -> Mode:
    """Mode to simulate for a slot. A slot that started charging and then
    switched to hold (target reached) is a charge slot with the measured
    amount; missing entries mean evcc was in control (normal)."""
    if not modes:
        return Mode.NORMAL
    if Mode.CHARGE.value in modes:
        return Mode.CHARGE
    if Mode.HOLD.value in modes:
        return Mode.HOLD
    return Mode.NORMAL


def realized_savings(
    rows: list[dict[str, Any]],
    actual_pv: dict[datetime, float],
    actual_house: dict[datetime, float],
    actual_ev: dict[datetime, float],
    soc_log: dict[datetime, float],
    mode_log: dict[datetime, list[str]],
    now: datetime,
    params: BatteryParams,
    terminal_price: float,
    default_export_price: float,
) -> dict[str, Any] | None:
    """Realized savings over the plan's complete hours that are over.

    ``actual_house`` is the household load without EV, ``soc_log`` maps UTC
    15-min slot starts to the SoC (%) measured at that moment, ``mode_log``
    to the battery modes sent to evcc during the slot. Evaluation stops at
    the first hour without PV/consumption data. None if nothing can be
    evaluated, e.g. for periods before modes were logged.
    """
    if not rows:
        return None
    starts = [datetime.fromisoformat(row["start"]) for row in rows]
    plan_end = starts[-1] + QUARTER

    def row_at(ts: datetime) -> dict[str, Any] | None:
        i = bisect_right(starts, ts) - 1
        return rows[i] if i >= 0 and ts < plan_end else None

    first_hour = starts[0].replace(minute=0, second=0, microsecond=0)
    if first_hour < starts[0]:
        first_hour += HOUR  # partially covered first hour
    cap = params.capacity_kwh
    p = params

    cost_opt = cost_base = 0.0
    soc_opt: float | None = None
    soc_base: float | None = None
    hours = logged = 0
    counts = {m.value: 0 for m in Mode}
    hour = first_hour
    while hour + HOUR <= min(now, plan_end):
        pv = actual_pv.get(hour)
        house = actual_house.get(hour)
        if pv is None or house is None:
            if hours:
                break
            hour += HOUR
            continue
        if soc_opt is None:
            soc0 = soc_log.get(hour)
            if soc0 is None:
                hour += HOUR
                continue
            soc_opt = soc_base = soc0 / 100 * cap
        ev = actual_ev.get(hour, 0.0)
        for q in range(4):
            start = hour + q * QUARTER
            row = row_at(start)
            if row is None:
                return None
            modes = mode_log.get(start)
            if modes:
                logged += 1
            mode = _applied_mode(modes)
            counts[mode.value] += 1
            slot = Slot(
                start=start,
                end=start + QUARTER,
                import_price=row["price"],
                export_price=row.get("export", default_export_price),
                pv_kwh=pv / 4,
                load_kwh=(house + ev) / 4,
                ev_kwh=ev / 4,
                allow_discharge=ev < EV_CHARGING_KWH,
            )
            charge_cap = None
            if mode is Mode.CHARGE:
                before, after = soc_log.get(start), soc_log.get(start + QUARTER)
                if before is not None and after is not None:
                    charge_cap = max(0.0, (after - before) / 100 * cap) / p.charge_efficiency
            r_opt = simulate_slot(soc_opt, mode, slot, p, charge_cap)
            r_base = simulate_slot(soc_base, Mode.NORMAL, slot, p)
            cost_opt += r_opt.cost
            cost_base += r_base.cost
            soc_opt, soc_base = r_opt.soc_end, r_base.soc_end
        hours += 1
        hour += HOUR

    if not hours or not logged or soc_opt is None or soc_base is None:
        return None
    value_opt = _terminal_value(soc_opt, p, terminal_price)
    value_base = _terminal_value(soc_base, p, terminal_price)
    return {
        "hours": hours,
        # share of slots with a logged mode; the rest counts as normal
        "mode_log_coverage": round(logged / (hours * 4), 2),
        "slots": counts,
        "cost_with_optimizer": round(cost_opt, 3),
        "cost_baseline": round(cost_base, 3),
        "battery_value_with_optimizer": round(value_opt, 3),
        "battery_value_baseline": round(value_base, 3),
        "soc_end_with_optimizer": round(soc_opt / cap * 100, 1),
        "soc_end_baseline": round(soc_base / cap * 100, 1),
        # > 0: the optimizer's decisions saved money
        "savings": round((cost_base - value_base) - (cost_opt - value_opt), 3),
    }
