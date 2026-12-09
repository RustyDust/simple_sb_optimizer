"""Realized savings of a finished plan period.

Pure Python, no Home Assistant imports.

Compares what the grid actually cost with what plain self consumption (evcc's
normal mode, no optimizer) would have cost under the *same actual* PV
production and consumption:

* actual: grid energy per hour from the energy balance
  ``house + EV - PV + battery flow``, with the battery flow derived from the
  measured SoC change (charge losses / discharge losses applied).
* baseline: the same hours simulated in NORMAL mode, starting from the same
  measured SoC. In hours with EV charging the battery does not discharge
  (evcc's "prevent discharge during fast charging").

Different end SoCs are valued at the plan's terminal price, exactly like the
optimizer does, so energy left in the battery isn't counted as a loss.
Battery wear is included in both.

Everything is computed per hour with the hour's mean price. Mixed charge and
discharge within one hour and the 1 % SoC resolution make single hours
noisy; totals over days are what matter. On dry-run days (no active control)
the result should be close to zero - a check of the method itself.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .optimizer import BatteryParams, Mode, Slot, simulate_slot

HOUR = timedelta(hours=1)
EV_CHARGING_KWH = 0.1  # EV energy per hour above which evcc blocks discharge


def _terminal_value(soc_kwh: float, p: BatteryParams, price: float) -> float:
    return max(0.0, soc_kwh - p.min_soc_kwh) * p.discharge_efficiency * price


def realized_savings(
    rows: list[dict[str, Any]],
    actual_pv: dict[datetime, float],
    actual_house: dict[datetime, float],
    actual_ev: dict[datetime, float],
    soc_log: dict[datetime, float],
    now: datetime,
    params: BatteryParams,
    terminal_price: float,
    default_export_price: float,
) -> dict[str, Any] | None:
    """Realized savings over the plan's complete hours that are over.

    ``actual_house`` is the household load without EV, ``soc_log`` maps UTC
    15-min slot starts to the SoC (%) measured at that moment. Evaluation
    stops at the first hour without data. None if no hour can be evaluated.
    """
    # rows per hour and how much of the hour they cover (tariff slots may be
    # 15 min or 1 h, the first one of a plan starts at an odd time)
    by_hour: dict[datetime, list[dict[str, Any]]] = {}
    covered: dict[datetime, float] = {}
    starts = [datetime.fromisoformat(row["start"]) for row in rows]
    for i, row in enumerate(rows):
        start = starts[i]
        end = starts[i + 1] if i + 1 < len(rows) else start + timedelta(minutes=15)
        hour = start.replace(minute=0, second=0, microsecond=0)
        by_hour.setdefault(hour, []).append(row)
        covered[hour] = covered.get(hour, 0.0) + (end - start).total_seconds()

    cap = params.capacity_kwh
    actual_cost = baseline_cost = 0.0
    hours = 0
    soc_first: float | None = None
    soc_actual: float | None = None
    soc_baseline: float | None = None
    for hour in sorted(by_hour):
        hour_rows = by_hour[hour]
        if hour + HOUR > now:
            break
        if covered[hour] < HOUR.total_seconds() - 1:
            if hours:
                break
            continue  # partially covered first hour of the plan
        pv = actual_pv.get(hour)
        house = actual_house.get(hour)
        soc_start = soc_log.get(hour)
        soc_end = soc_log.get(hour + HOUR)
        if pv is None or house is None or soc_start is None or soc_end is None:
            if hours:
                break
            continue
        ev = actual_ev.get(hour, 0.0)
        import_price = sum(r["price"] for r in hour_rows) / len(hour_rows)
        export_price = sum(r.get("export", default_export_price) for r in hour_rows) / len(hour_rows)
        load = house + ev

        if soc_first is None:
            soc_first = soc_baseline = soc_start / 100 * cap

        # actual: battery flow from the measured SoC change
        delta = (soc_end - soc_start) / 100 * cap
        charge = delta / params.charge_efficiency if delta > 0 else 0.0
        discharge = -delta * params.discharge_efficiency if delta < 0 else 0.0
        grid = load - pv + charge - discharge
        actual_cost += (
            max(grid, 0.0) * import_price
            - max(-grid, 0.0) * export_price
            + discharge * params.wear_cost_per_kwh
        )
        soc_actual = soc_end / 100 * cap

        # baseline: plain self consumption with the same PV and load
        result = simulate_slot(
            soc_baseline,
            Mode.NORMAL,
            Slot(
                start=hour,
                end=hour + HOUR,
                import_price=import_price,
                export_price=export_price,
                pv_kwh=pv,
                load_kwh=load,
                ev_kwh=ev,
                allow_discharge=ev < EV_CHARGING_KWH,
            ),
            params,
        )
        baseline_cost += result.cost
        soc_baseline = result.soc_end
        hours += 1

    if not hours or soc_actual is None or soc_baseline is None:
        return None
    value_actual = _terminal_value(soc_actual, params, terminal_price)
    value_baseline = _terminal_value(soc_baseline, params, terminal_price)
    return {
        "hours": hours,
        "actual_cost": round(actual_cost, 3),
        "baseline_cost": round(baseline_cost, 3),
        "battery_value_actual": round(value_actual, 3),
        "battery_value_baseline": round(value_baseline, 3),
        "soc_end_actual": round(soc_actual / cap * 100, 1),
        "soc_end_baseline": round(soc_baseline / cap * 100, 1),
        # > 0: the optimizer saved money compared with plain self consumption
        "savings": round((baseline_cost - value_baseline) - (actual_cost - value_actual), 3),
    }
