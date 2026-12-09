"""Diagnostics: current plan, saved evening plans and plan vs. reality."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import OptimizerConfigEntry
from .const import CONF_PASSWORD
from .coordinator import DAY_AHEAD
from .optimizer import plan_rows
from .pvmodel import compare_day_ahead

TO_REDACT = {CONF_PASSWORD}


def _savings_total(plan_vs_reality: dict[str, Any]) -> dict[str, Any]:
    """Planned vs. realized savings over all saved plans with a result."""
    days = [d for d in plan_vs_reality.values() if d.get("realized_savings")]
    return {
        "days": len(days),
        "hours": sum(d["realized_savings"]["hours"] for d in days),
        "planned": round(sum(d["planned_savings"] for d in days), 2),
        "realized": round(sum(d["realized_savings"]["savings"] for d in days), 2),
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OptimizerConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    data = coordinator.data
    live = coordinator.live
    stored = coordinator.stored

    plan_vs_reality = await coordinator.async_evaluate_plans()
    current: dict[str, Any] | None = None
    if data is not None:
        current = {
            "created": data.created.isoformat(),
            "soc_kwh": round(data.soc_kwh, 3),
            "cost": round(data.plan.cost, 4),
            "baseline_cost": round(data.plan.baseline_cost, 4),
            "terminal_price": data.plan.terminal_price,
            "rows": plan_rows(data.plan, coordinator.params.capacity_kwh),
        }

    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "control": {
            "enabled": coordinator.control_enabled,
            "applied_mode": coordinator.applied_mode.value if coordinator.applied_mode else None,
            "desired_mode": (m.value if (m := coordinator.desired_mode()) else None),
        },
        "live": None
        if live is None
        else {
            "soc_percent": live.soc_percent,
            "capacity_kwh": live.capacity_kwh,
            "battery_mode": live.battery_mode,
            "ev_charging": live.ev_charging,
        },
        "pv_correction": {
            "factors": data.pv_factors if data else None,
            "samples": len(stored["samples"]),
            "pending_forecast_snapshots": sorted(stored["snapshots"]),
        },
        "pv_forecast": {
            "source_used": data.pv_source if data else None,
            "errors": coordinator.pv_errors,
            "next_24h_kwh": None
            if data is None
            else {
                "used": round(data.pv_next_24h_kwh, 2),
                "forecast_integration": _round(data.pv_forecast_24h_kwh),
                "open_meteo_model": _round(data.pv_open_meteo_24h_kwh),
            },
            "open_meteo_model": coordinator.weather_pv.diagnostics()
            if coordinator.weather_pv
            else None,
            # day-ahead forecast (made at 18:00) vs. actual production
            "day_ahead_comparison": compare_day_ahead(
                {name: stored[sample_key] for name, (_, sample_key) in DAY_AHEAD.items()}
            ),
        },
        "current_plan": current,
        "savings_total": _savings_total(plan_vs_reality),
        # only with grid import/export sensors configured
        "battery_calibration": await coordinator.async_battery_calibration(),
        # energy sensors that went backwards; those hours are ignored
        "sensor_check": await coordinator.async_sensor_check(),
        "plan_vs_reality": plan_vs_reality,
    }
