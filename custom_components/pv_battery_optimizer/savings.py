"""Realized savings of the optimizer's decisions.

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

The simulation runs continuously over all saved evening plans, from the
first logged mode on; both sides start once from the measured SoC. Each
plan supplies the prices from its start until the next plan begins. Energy
one side has more in the battery at the end of a plan period is valued at
that plan's terminal price and carried into the next period, where its
value is deducted again - so it counts for the day it is used, and the
days add up exactly to the total.

During battery maintenance the battery follows its own program, whatever
the optimizer or evcc want. Those hours are skipped; afterwards both sides
start again from the measured SoC, and the value of the battery difference
they had before is credited once (``maintenance_settled``). Battery wear is included on both sides.
Hourly PV and consumption are spread evenly over the four slots of an hour.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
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


@dataclass
class Period:
    """One saved evening plan."""

    key: str
    rows: list[dict[str, Any]]
    params: BatteryParams
    terminal_price: float
    default_export_price: float


@dataclass
class _Acc:
    hours: int = 0
    logged: int = 0
    cost_opt: float = 0.0
    cost_base: float = 0.0
    counts: dict[str, int] = field(default_factory=lambda: {m.value: 0 for m in Mode})
    soc_start: tuple[float, float] = (0.0, 0.0)
    soc_end: tuple[float, float] = (0.0, 0.0)
    settled: float = 0.0
    maintenance_hours: int = 0


def _ceil_hour(ts: datetime) -> datetime:
    hour = ts.replace(minute=0, second=0, microsecond=0)
    return hour if hour == ts else hour + HOUR


def realized_savings(
    periods: list[Period],
    actual_pv: dict[datetime, float],
    actual_house: dict[datetime, float],
    actual_ev: dict[datetime, float],
    soc_log: dict[datetime, float],
    mode_log: dict[datetime, list[str]],
    now: datetime,
    maintenance: set[datetime] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Realized savings per plan period and in total.

    ``actual_house`` is the household load without EV, ``soc_log`` maps UTC
    15-min slot starts to the SoC (%) measured at that moment, ``mode_log``
    to the battery modes sent to evcc during the slot. Hours without PV or
    consumption data are skipped, as are hours with a battery maintenance
    slot (``maintenance``: UTC 15-min slot starts). Periods before the first
    logged mode get no result.
    """
    maintenance = maintenance or set()
    periods = sorted((p for p in periods if p.rows), key=lambda p: p.rows[0]["start"])
    if not periods or not mode_log:
        return {}, None
    starts = [[datetime.fromisoformat(r["start"]) for r in p.rows] for p in periods]
    first_hours = [_ceil_hour(s[0]) for s in starts]
    ends = [s[-1] + QUARTER for s in starts]

    def period_of(hour: datetime) -> int | None:
        i = bisect_right(first_hours, hour) - 1
        return i if i >= 0 else None

    def row_at(i: int, ts: datetime) -> dict[str, Any] | None:
        j = bisect_right(starts[i], ts) - 1
        return periods[i].rows[j] if j >= 0 and ts < ends[i] else None

    last_data = max(actual_house, default=None)
    hour = max(first_hours[0], _ceil_hour(min(mode_log)))
    soc_opt: float | None = None
    soc_base = 0.0
    acc: dict[int, _Acc] = {}
    skipped = maintenance_total = 0
    resync = False
    last_i: int | None = None
    while hour + HOUR <= now and last_data is not None and hour <= last_data:
        i = period_of(hour)
        pv, house = actual_pv.get(hour), actual_house.get(hour)
        if i is None or hour + HOUR > ends[i]:
            hour += HOUR
            continue
        p = periods[i].params
        if any(hour + q * QUARTER in maintenance for q in range(4)):
            maintenance_total += 1
            if i in acc:
                acc[i].maintenance_hours += 1
            resync = soc_opt is not None
            hour += HOUR
            continue
        settle = 0.0
        if soc_opt is None or resync:
            soc0 = soc_log.get(hour)
            if soc0 is None or pv is None or house is None:
                skipped += soc_opt is not None
                hour += HOUR
                continue
            if resync and last_i is not None:
                lp = periods[last_i]
                settle = _terminal_value(soc_opt, lp.params, lp.terminal_price) - _terminal_value(
                    soc_base, lp.params, lp.terminal_price
                )
            soc_opt = soc_base = soc0 / 100 * p.capacity_kwh
            resync = False
        if pv is None or house is None:
            skipped += 1
            hour += HOUR
            continue
        if i not in acc:
            acc[i] = _Acc(soc_start=(soc_opt, soc_base))
        a = acc[i]
        a.settled += settle
        ev = actual_ev.get(hour, 0.0)
        slots = []
        for q in range(4):
            start = hour + q * QUARTER
            row = row_at(i, start)
            if row is None:
                break
            slots.append((start, row))
        if len(slots) < 4:
            skipped += 1
            hour += HOUR
            continue
        for start, row in slots:
            modes = mode_log.get(start)
            if modes:
                a.logged += 1
            mode = _applied_mode(modes)
            a.counts[mode.value] += 1
            slot = Slot(
                start=start,
                end=start + QUARTER,
                import_price=row["price"],
                export_price=row.get("export", periods[i].default_export_price),
                pv_kwh=pv / 4,
                load_kwh=(house + ev) / 4,
                ev_kwh=ev / 4,
                allow_discharge=ev < EV_CHARGING_KWH,
            )
            charge_cap = None
            if mode is Mode.CHARGE:
                before, after = soc_log.get(start), soc_log.get(start + QUARTER)
                if before is not None and after is not None:
                    charge_cap = max(0.0, (after - before) / 100 * p.capacity_kwh) / p.charge_efficiency
            r_opt = simulate_slot(soc_opt, mode, slot, p, charge_cap)
            r_base = simulate_slot(soc_base, Mode.NORMAL, slot, p)
            a.cost_opt += r_opt.cost
            a.cost_base += r_base.cost
            soc_opt, soc_base = r_opt.soc_end, r_base.soc_end
        a.hours += 1
        a.soc_end = (soc_opt, soc_base)
        last_i = i
        hour += HOUR

    results: dict[str, dict[str, Any]] = {}
    carried_in = 0.0
    total = cost_opt = cost_base = 0.0
    hours = 0
    for i in sorted(acc):
        a = acc[i]
        period = periods[i]
        p, cap = period.params, period.params.capacity_kwh
        end_opt, end_base = a.soc_end
        value_opt = _terminal_value(end_opt, p, period.terminal_price)
        value_base = _terminal_value(end_base, p, period.terminal_price)
        carried_out = value_opt - value_base
        savings = (a.cost_base - a.cost_opt) + carried_out - carried_in + a.settled
        results[period.key] = {
            "hours": a.hours,
            # share of slots with a logged mode; the rest counts as normal
            "mode_log_coverage": round(a.logged / (a.hours * 4), 2),
            "slots": a.counts,
            "cost_with_optimizer": round(a.cost_opt, 3),
            "cost_baseline": round(a.cost_base, 3),
            "soc_start_with_optimizer": round(a.soc_start[0] / cap * 100, 1),
            "soc_start_baseline": round(a.soc_start[1] / cap * 100, 1),
            "soc_end_with_optimizer": round(end_opt / cap * 100, 1),
            "soc_end_baseline": round(end_base / cap * 100, 1),
            # value of the extra battery energy the optimizer side has
            # (< 0: less) at the start and end, at the terminal prices
            "carried_in": round(carried_in, 3),
            "carried_out": round(carried_out, 3),
            # battery maintenance: hours left out, and the value of the
            # battery difference credited when both sides restarted
            "maintenance_hours": a.maintenance_hours,
            "maintenance_settled": round(a.settled, 3),
            # > 0: the optimizer's decisions saved money
            "savings": round(savings, 3),
        }
        carried_in = carried_out
        total += savings
        cost_opt += a.cost_opt
        cost_base += a.cost_base
        hours += a.hours
    if not results:
        return {}, None
    return results, {
        "days": len(results),
        "hours": hours,
        "skipped_hours": skipped,
        "maintenance_hours": maintenance_total,
        "cost_with_optimizer": round(cost_opt, 2),
        "cost_baseline": round(cost_base, 2),
        # value of the battery difference at the end, already in the total
        "carried_out": round(carried_in, 2),
        "realized": round(total, 2),
    }
