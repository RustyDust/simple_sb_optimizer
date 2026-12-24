"""Battery calibration and grid cost from a grid meter (import/export).

Pure Python, no Home Assistant imports.

With a grid meter the energy that really went into or came out of the
battery (AC side) follows from the energy balance of every hour:

    battery_ac = grid_import - grid_export + pv - house

Compared with the change of the measured SoC this gives the real charge and
discharge efficiency. If the configured capacity is off, charge and
discharge efficiency are off by the same factor in opposite directions; the
round trip (their product) does not depend on the capacity.

Hours with EV charging are skipped: whether the house sensor includes the
EV or not, those hours carry large energies that would distort the result.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

HOUR = timedelta(hours=1)
MIN_FLOW_KWH = 0.3  # battery energy per hour to count as a charge/discharge hour
EV_CHARGING_KWH = 0.05
MIN_HOURS = 10
# power bands (mean kW over the hour = kWh in the hour); converters are much
# less efficient at low power, so a single figure mixes very different cases
POWER_BANDS = ((0.3, 1.0), (1.0, 3.0), (3.0, None))
# SoC comes in 1 % steps; below this much energy a band's figure is noise
MIN_BAND_KWH = 3.0
# an hour whose battery energy is beyond what the battery can do has a
# consumer the sensors don't see (typically EV charging); margin for losses
PLAUSIBLE_FACTOR = 1.3
PLAUSIBLE_MARGIN_KWH = 0.5
MAX_LISTED = 24


def _ratio(num: float, den: float) -> float | None:
    return round(num / den, 3) if den > 0 else None


def _add(bands: list[list[float]], ac: float, soc_change: float) -> None:
    for i, (low, high) in enumerate(POWER_BANDS):
        if ac >= low and (high is None or ac < high):
            bands[i][0] += 1
            bands[i][1] += ac
            bands[i][2] += soc_change
            return


def _band(index: int, hours: int, ac: float, soc_change: float, efficiency: float | None) -> dict[str, Any]:
    low, high = POWER_BANDS[index]
    return {
        "kw": f"{low:g}-{high:g}" if high is not None else f">={low:g}",
        "hours": hours,
        "ac_kwh": round(ac, 2),
        "battery_kwh": round(soc_change, 2),
        # only with enough energy for the 1 % SoC steps to average out
        "efficiency": efficiency if soc_change >= MIN_BAND_KWH else None,
    }


def battery_calibration(
    grid_import: dict[datetime, float],
    grid_export: dict[datetime, float],
    pv: dict[datetime, float],
    house: dict[datetime, float],
    ev: dict[datetime, float],
    soc_log: dict[datetime, float],
    capacity_kwh: float,
    max_power_kw: float | None = None,
    ev_configured: bool = False,
    maintenance_hours: set[datetime] | None = None,
) -> dict[str, Any]:
    """Efficiencies, standby consumption and data checks from hourly data
    (kWh keyed by UTC hour start) and the SoC log (% at 15-min slot starts).

    With an EV sensor, hours it has no value for (e.g. dropped as negative)
    and the hour after EV charging (counters reporting late) are skipped as
    well. Hours with more battery energy than max_power_kw allows are
    skipped and listed, hours with battery maintenance (the battery follows
    its own program) are skipped."""
    limit = max_power_kw * PLAUSIBLE_FACTOR + PLAUSIBLE_MARGIN_KWH if max_power_kw else None
    implausible: list[list[Any]] = []
    ev_skipped = 0
    maintenance_skipped = 0
    # a sensor without any statistics would otherwise block everything
    ev_gaps = ev_configured and bool(ev)
    charge_ac = charge_stored = 0.0
    discharge_ac = discharge_drawn = 0.0
    charge_hours = discharge_hours = 0
    idle_drain: list[float] = []
    unchanged_balance: list[float] = []
    imports: list[float] = []
    # per band: [hours, ac, soc change]
    charge_bands = [[0, 0.0, 0.0] for _ in POWER_BANDS]
    discharge_bands = [[0, 0.0, 0.0] for _ in POWER_BANDS]

    for hour in sorted(grid_import):
        imp = grid_import[hour]
        imports.append(imp)
        exp = grid_export.get(hour)
        p = pv.get(hour)
        h = house.get(hour)
        soc0, soc1 = soc_log.get(hour), soc_log.get(hour + HOUR)
        if exp is None or p is None or h is None or soc0 is None or soc1 is None:
            continue
        if maintenance_hours and hour in maintenance_hours:
            maintenance_skipped += 1
            continue
        if ev.get(hour, 0.0) > EV_CHARGING_KWH:
            continue
        if ev_gaps and (hour not in ev or ev.get(hour - HOUR, 0.0) > EV_CHARGING_KWH):
            ev_skipped += 1
            continue
        ac = imp - exp + p - h  # > 0: into the battery
        stored = (soc1 - soc0) / 100 * capacity_kwh
        if limit is not None and abs(ac) > limit:
            implausible.append([hour.isoformat(), round(ac, 2), round(stored, 2)])
            continue
        if ac > MIN_FLOW_KWH and stored > 0:
            charge_hours += 1
            charge_ac += ac
            charge_stored += stored
            _add(charge_bands, ac, stored)
        elif ac < -MIN_FLOW_KWH and stored < 0:
            discharge_hours += 1
            discharge_ac += -ac
            discharge_drawn += -stored
            _add(discharge_bands, -ac, -stored)
        if abs(ac) < 0.05:
            idle_drain.append(-stored)
        if soc0 == soc1:
            # battery unchanged: the balance should be ~0 (within the 1 % SoC
            # steps); a consistent offset means the sensors don't add up
            unchanged_balance.append(ac)

    standby = sum(idle_drain) / len(idle_drain) if len(idle_drain) >= MIN_HOURS else 0.0
    # the battery's own consumption runs during charging and discharging as
    # well; without this correction it would show up as conversion loss
    stored_net = charge_stored + max(standby, 0.0) * charge_hours
    drawn_net = discharge_drawn - max(standby, 0.0) * discharge_hours
    charge_eff = _ratio(stored_net, charge_ac) if charge_hours >= MIN_HOURS else None
    discharge_eff = _ratio(discharge_ac, drawn_net) if discharge_hours >= MIN_HOURS else None
    standby_used = max(standby, 0.0)
    by_power = {
        "charge": [
            _band(i, hours, ac, stored, _ratio(stored + standby_used * hours, ac))
            for i, (hours, ac, stored) in enumerate(charge_bands)
        ],
        "discharge": [
            _band(i, hours, ac, drawn, _ratio(ac, drawn - standby_used * hours))
            for i, (hours, ac, drawn) in enumerate(discharge_bands)
        ],
    }
    nonzero = [v for v in imports if v > 0.001]
    whole = sum(1 for v in nonzero if abs(v - round(v)) < 0.001)
    return {
        "charge": {
            "hours": charge_hours,
            "ac_kwh": round(charge_ac, 2),
            "stored_kwh": round(charge_stored, 2),
            "efficiency": charge_eff,
        },
        "discharge": {
            "hours": discharge_hours,
            "drawn_kwh": round(discharge_drawn, 2),
            "ac_kwh": round(discharge_ac, 2),
            "efficiency": discharge_eff,
        },
        # the same split by mean power of the hour; with a wrong capacity
        # setting all charge bands are off by the same factor, so compare
        # the bands with each other rather than with the configured value
        "by_power": by_power,
        "round_trip": round(charge_eff * discharge_eff, 3)
        if charge_eff is not None and discharge_eff is not None
        else None,
        # SoC loss per hour while the battery is idle (standby consumption)
        "standby_kwh_per_hour": round(sum(idle_drain) / len(idle_drain), 3)
        if len(idle_drain) >= MIN_HOURS
        else None,
        "idle_hours": len(idle_drain),
        # skipped: no EV value, or right after EV charging
        "ev_skipped_hours": ev_skipped,
        "maintenance_hours": maintenance_skipped,
        # skipped: more battery energy than the battery can take or give
        # [hour, battery AC kWh, SoC change kWh], most recent last
        "implausible_hours": len(implausible),
        "implausible": implausible[-MAX_LISTED:],
        # mean balance in hours without SoC change; far from 0 = sensors
        # (PV, house, meter) don't add up
        "balance_offset_kwh_per_hour": round(sum(unchanged_balance) / len(unchanged_balance), 3)
        if len(unchanged_balance) >= MIN_HOURS
        else None,
        "unchanged_hours": len(unchanged_balance),
        # meters without PIN often report whole kWh only - useless per hour
        "meter_whole_kwh_only": whole / len(nonzero) > 0.8 if len(nonzero) >= 24 else None,
    }


def grid_cost(
    rows: list[dict[str, Any]],
    grid_import: dict[datetime, float],
    grid_export: dict[datetime, float],
    now: datetime,
    default_export_price: float,
) -> dict[str, Any] | None:
    """Measured grid energy and cost over the plan's complete hours that are
    over (hourly mean prices of the plan). None without data."""
    by_hour: dict[datetime, list[dict[str, Any]]] = {}
    covered: dict[datetime, float] = {}
    starts = [datetime.fromisoformat(row["start"]) for row in rows]
    for i, row in enumerate(rows):
        start = starts[i]
        end = starts[i + 1] if i + 1 < len(rows) else start + timedelta(minutes=15)
        hour = start.replace(minute=0, second=0, microsecond=0)
        by_hour.setdefault(hour, []).append(row)
        covered[hour] = covered.get(hour, 0.0) + (end - start).total_seconds()

    hours = 0
    imp_total = exp_total = cost = 0.0
    for hour in sorted(by_hour):
        if hour + HOUR > now:
            break
        if covered[hour] < HOUR.total_seconds() - 1:
            continue
        imp, exp = grid_import.get(hour), grid_export.get(hour)
        if imp is None or exp is None:
            if hours:
                break
            continue
        hour_rows = by_hour[hour]
        price = sum(r["price"] for r in hour_rows) / len(hour_rows)
        export_price = sum(r.get("export", default_export_price) for r in hour_rows) / len(hour_rows)
        imp_total += imp
        exp_total += exp
        cost += imp * price - exp * export_price
        hours += 1
    if not hours:
        return None
    return {
        "hours": hours,
        "import_kwh": round(imp_total, 2),
        "export_kwh": round(exp_total, 2),
        "cost": round(cost, 2),
    }
