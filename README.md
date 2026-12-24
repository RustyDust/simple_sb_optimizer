# PV Battery Optimizer (Home Assistant custom integration)

[![CI](https://github.com/RustyDust/simple_sb_optimizer/actions/workflows/ci.yml/badge.svg)](https://github.com/RustyDust/simple_sb_optimizer/actions/workflows/ci.yml)
[![Marketplace / HACS: custom repository](https://img.shields.io/badge/Marketplace%20%2F%20HACS-custom%20repository-41BDF5.svg)](#installation)

Plans when to charge the home battery from the grid, and how much, using
dynamic prices (from evcc/Tibber), a corrected PV forecast and a load forecast
built from recorder history. It carries out the plan through evcc's external
battery mode.

## How it works

- **Planning (every 5 min, and immediately when an EV starts or stops charging)**
  - Prices: `GET /api/tariff/grid` and `/api/tariff/feedin` from evcc (15-min slots, up to 48 h).
  - PV: hourly forecast from Forecast.Solar (or Solcast / Open-Meteo Solar Forecast), corrected by learned per-hour factors. Optionally, or in addition, an own model of your PV system trained on Open-Meteo weather forecasts and your production history (see *Open-Meteo PV model*).
  - Load: exponentially weighted average of the same hour on the same day type (weekday/weekend) from long-term statistics. EV energy is subtracted.
  - EV: running sessions (from live charge power) and evcc charging plans.
  - Optimizer: dynamic program (SoC resolution configurable, default 0.05 kWh; charge slots may be used partially) over battery SoC choosing `normal` / `hold` / `charge` for each slot to minimise grid cost, including efficiency losses and battery wear. Energy left at the end of the horizon is valued only at the cheapest price, so it never charges "just in case".
- **Control (every 20 s, only when the *Active control* switch is on)**
  - `POST /api/batterymode/{mode}`. evcc resets this after 60 s, so if HA stops, evcc takes control back automatically.
  - evcc 0.320.0 renamed the mode `hold` to `holddischarge`. The integration sends whichever name the running evcc accepts, so old and new versions both work. Its own sensors keep calling the mode `hold`.
  - In a `charge` slot it switches to `hold` as soon as the planned SoC is reached, so the battery is never charged past the plan.
  - Turning the switch off calls `DELETE /api/batterymode`.
  - The external mode overrides evcc's "prevent discharge during fast charging". Option `ev_discharge_policy` decides whether the optimizer may use the battery for the EV (`optimize`) or never does (`block`).
- **PV forecast learning:** each evening the day-ahead forecast is stored. The next day it's compared against the actual PV production statistics. Correction factors start at 1.0 and improve over the following weeks.

## Installation

Requires Home Assistant 2026.10 or newer.

1. Install the integration in one of the ways described below.
2. Add the integration (Settings → Devices & services → Add integration → *PV Battery Optimizer*).
3. Adjust the options (see below). Pay particular attention to **Grid charge power**.
4. Leave **Active control** off at first (dry run, see below).

### Home Assistant 2026.11 and newer: Marketplace

Since 2026.11, HACS is built into Home Assistant as the *Marketplace*. The integration isn't in the Marketplace catalog, so add it as a custom repository. This needs a GitHub connection; the Marketplace asks for it if there's none yet.

1. Go to *Settings → Marketplace* and select **Add from link** (top right).
2. Enter `RustyDust/simple_sb_optimizer` (or the full GitHub URL) and select **Add**. If asked for a type, choose *Integration*.
3. Open *PV Battery Optimizer* and select **Install**, confirm the version, then **Install** again.
4. On a first install the setup page usually opens right away. If a restart is needed, *Settings → System → Repairs* offers it.

Updates appear under *Settings → Updates*. Custom repositories are checked about every 48 hours. After an update, restart HA (a repair reminds you).

**Beta versions:** pre-releases are hidden by default. To test one, open *Settings → Devices & services → Marketplace*, go to the device *PV Battery Optimizer*, enable the disabled **Pre-release** entity, then turn the **Pre-release** switch on. Installing from a branch isn't possible in the Marketplace; use a pre-release or the manual installation.

**Coming from HACS:** when upgrading to 2026.11, HA migrates HACS automatically. This integration stays installed and keeps getting updates, nothing needs to be done.

### Home Assistant 2026.10: HACS

1. In HACS, open *⋮ → Custom repositories*, add `https://github.com/RustyDust/simple_sb_optimizer` with type *Integration*.
2. Search for *PV Battery Optimizer*, download it, and restart HA.

Updates then show up in HACS. To install a beta version, open the repository in HACS, choose *⋮ → Redownload* and select the version.

### Manual installation

Copy `custom_components/pv_battery_optimizer` into the `custom_components` folder of your HA config (e.g. via the Samba or SSH app) and restart HA. This also works for testing a branch. Your configuration, learned data and saved plans are in `.storage` and are not affected by replacing the folder.

## Configuration

### Step 1: evcc

- **evcc URL**: e.g. `http://192.168.1.10:7070`.
- **evcc admin password**: needed if evcc protects its API, which is required for setting the battery mode.

evcc must already be configured to control the battery (for sonnen: JSON Write API enabled and the token set in the evcc battery config). evcc must also provide a grid tariff (e.g. Tibber).

### Step 2: Forecast and history sources

All energy sensors must be cumulative kWh sensors with long-term statistics (`state_class` `total` or `total_increasing`, same requirement as the Energy dashboard).

- **PV forecast**: a Forecast.Solar, Solcast or Open-Meteo Solar Forecast entry.
- **PV production energy sensor**: actual PV production. Compared with the day-ahead forecast to learn the forecast's systematic error.
- **House consumption energy sensor**: total household consumption. The load forecast is built from its history.
- **EV charging energy sensor** (optional): total energy the wallbox has charged into the car. This can come from the wallbox's own integration, from evcc in HA (total charged energy per charging point), or be the sensor you added to the Energy dashboard as an individual device. Sensors that reset daily, monthly or yearly work too (HA's statistics handle the resets); prefer the one that resets least often.
- **House consumption includes EV charging** (default on): whether the house consumption sensor already contains the wallbox. See below.

- **Grid import / export energy sensors** (optional, both together): the meter readings of your grid connection, e.g. from a Tibber Pulse via [Tibber Pulse Local](https://github.com/marq24/ha-tibber-pulse-local) (*Import total (kWh)* and *Export total (kWh)*). They don't affect the plan; they enable two diagnostics: the battery's real efficiency (*Battery calibration*) and the actual grid cost per day. They can be added later via *Reconfigure*.
- **Battery maintenance sensor** (optional): a sensor that is on/true while the battery runs its own maintenance program and ignores evcc. With the [sonnenBatterie integration](https://github.com/weltmeyer/ha_sonnenbatterie) that is *Battery care active* (`sensor.sonnenbatterie_<serial>_battery_care`): the sonnenBatterie regularly charges itself fully from the grid and holds the charge for a while. During maintenance the optimizer doesn't send battery modes (evcc stays in charge); afterwards it takes over again. The maintenance hours are left out of the realized savings and the battery calibration. Accepted active states: `on`, `true`, `1`, `active`.

#### Why the EV charging sensor is needed

The load forecast is built from your house consumption history. A typical house consumption sensor includes EV charging. Without subtracting it, the forecast would treat past 11 kW charging sessions as normal household load. It would then expect a large load on the evenings you usually charge, and keep battery energy back for a car that might not be plugged in.

Subtracting the wallbox energy leaves the pure household load. EV charging is then added separately from what evcc actually reports: a session that is running right now (assumed to continue for the next 30 min, and re-planned when charging starts or stops), or an evcc charging plan.

**If your house consumption sensor excludes the EV**, turn *House consumption includes EV charging* off. That is the case e.g. with evcc's home power, which leaves the charging points out, or with a battery's own consumption meter that doesn't see the wallbox. If you're unsure, check whether the house consumption history shows the typical charging spikes; if it doesn't, it excludes the EV.

- **Switch off, EV sensor set:** the house consumption is used as is for the load forecast. The EV sensor only serves the plan-vs-reality evaluation and the battery calibration. With a grid meter configured, this is needed whenever an EV is charged: the meter sees the charging, the house sensor doesn't, and without the EV sensor the calibration would count the charging as energy going into the battery.
- **Switch off, no EV sensor:** fine without a grid meter.

The EV sensor's history should cover at least the load history window (option *Days of history for load forecast*, default 42 days).

### Options (battery and optimization parameters)

| Option | Default | Notes |
|---|---|---|
| Usable battery capacity | from evcc, else 20 kWh | Usable capacity on the same scale as the reported SoC (for sonnen: the capacity that 0–100 % USOC covers). |
| Minimum / maximum SoC | 10 % / 100 % | Range the optimizer may use, on the scale of the SoC evcc reports. For sonnen, evcc reports the user SoC (USOC), which already excludes the manufacturer's reserve. 0 % is therefore safe, and a higher minimum only acts as a buffer for forecast errors. |
| **Grid charge power** | 3.3 kW | **Must match `maxchargepower` of the battery in evcc** (in kW, e.g. 4600 W → 4.6). evcc doesn't report this value through its API, so it has to be entered here. When the optimizer says "charge now", evcc decides how fast; the optimizer uses this value to work out how many cheap slots to book. Too low: more charge slots are planned than needed (harmless, charging stops at the target). Too high: too few slots are booked and the battery is short when expensive hours begin. |
| Max. charge power (PV) | 3.3 kW | The battery's rated charge power. Used for how fast surplus PV is stored. |
| Max. discharge power | 3.3 kW | The battery's rated discharge power. |
| Charge / discharge efficiency | 0.95 / 0.95 | One-way efficiencies. Round trip ≈ their product. |
| Battery wear cost | 0.03 /kWh | Added per kWh discharged. Grid charging only happens if the price spread covers losses + wear. |
| Feed-in price (fallback) | 0.08 /kWh | Used if evcc has no feed-in tariff configured. |
| Minimum benefit for hold/charge | 0.01 per 15 min | `hold` or grid charging is only planned if it saves at least this much per 15 minutes compared with normal operation. Prevents the battery mode from switching back and forth for gains of fractions of a cent. Only affects the decision; costs and savings are reported without it. |
| EV charge power | 11 kW | Assumed power for evcc charging plans. |
| Battery discharge while EV charges | Let the optimizer decide | The optimizer's battery mode overrides evcc's "prevent discharge during fast charging". *Let the optimizer decide*: the battery may feed the EV when that is cheaper overall. *Never discharge into the EV*: battery is held whenever an EV is charging. |
| PV forecast safety factor | 1.0 | Applied on top of the learned correction. Below 1 = plan more conservatively (more grid charging). |
| Days of history for load forecast | 42 | |
| Use Open-Meteo PV model | off | See *Open-Meteo PV model* below. Sends your home location to open-meteo.com. |
| PV forecast used for planning | Forecast integration | *Forecast integration*: Forecast.Solar etc. with the learned correction. *Open-Meteo PV model*: the own model. *Average of both*. The Open-Meteo choices need the model enabled; whenever it is unavailable, the forecast integration is used. |
| Planning resolution | 0.05 kWh | SoC step of the optimizer. Smaller = more precise charge amounts, more CPU (0.05: ~1.5 s per 48 h plan on a fast machine, several seconds on a Raspberry Pi; 0.02: ~5× that). |

### Open-Meteo PV model (optional)

The learned correction of Forecast.Solar has two weaknesses: it can only start learning after installation (HA doesn't keep old forecasts), and it is one factor per hour of the day, so it can't tell a hazy day from a clear one. The Open-Meteo model addresses both:

- **Training data:** Open-Meteo's *Historical Forecast API* has archived weather forecasts back to 2022. They are paired with your actual hourly production from the recorder statistics of the PV production sensor, up to two years back. The model is usable immediately after the first training.
- **Model:** for a given position of the sun, the output of any PV system is roughly `a × direct irradiance + b × diffuse irradiance`. `a` and `b` are estimated for every forecast hour from past hours with a similar sun position, with recent hours weighted more. This learns orientation, several arrays, shading by trees or buildings, and the inverter's maximum (output is capped at the highest hourly production seen) from the data alone. No panel configuration is needed.
- **Not learned:** effects unrelated to the sun position, such as snow on the panels, only enter as an average.
- **Updates:** the weather history is fetched once (about 0.5 MB) and then topped up daily; it is stored in `.storage/pv_battery_optimizer.<entry_id>.weather`. The model is retrained daily, the weather forecast for the next 3 days is fetched hourly. If Open-Meteo is unreachable, an older forecast is used for up to 6 hours, then planning falls back to the forecast integration.
- **Privacy and terms:** only HA's home location, rounded to two decimals (about 1 km), is sent. Open-Meteo's free API is for non-commercial use.

**How to choose:** enable the model but keep *PV forecast used for planning* at *Forecast integration* at first. Every evening the day-ahead forecasts of the forecast integration (raw and corrected) and of the model are recorded. After a few days the diagnostics (`pv_forecast.day_ahead_comparison`) show which one is closer to reality; switch accordingly. `pv_forecast.open_meteo_model` additionally contains a backtest over the last 30 days. It is somewhat optimistic, because the archive holds short-range forecasts, while the plan relies on day-ahead ones.

The sensor "PV forecast next 24h" shows the forecast used for planning, with the source and both individual forecasts as attributes.

### Changing the configuration later

- **Battery and optimization parameters:** *Settings → Devices & services → PV Battery Optimizer → Configure*.
- **evcc connection, PV forecast and sensors:** *⋮ → Reconfigure*. Options, saved plans and the battery level log are kept.
  - **Password:** leave the field empty to keep the stored one.
  - **EV sensor:** clear the field to stop subtracting EV energy.
  - **Load forecast:** changing the house consumption or EV sensor takes effect immediately, because the history is read from the recorder again.
  - **PV correction:** changing the PV forecast or the PV production sensor resets the learned correction, which then starts again from 1.0. Samples from the old pairing would distort it.

## Dry run and going live

With **Active control** off, the plan is calculated and published but evcc keeps full control of the battery. Watch `sensor.pv_battery_optimizer_planned_battery_mode`:

- `schedule`: the planned modes as blocks (start, end, mode, expected SoC at the end).
- `slots`: every 15-min slot with price, PV, load, EV, expected SoC and grid energy.

Other sensors: charge target, planned grid charge (kWh), estimated savings compared with plain self-consumption, PV and load forecast for the next 24 h (with the learned PV correction factors as an attribute).

### Viewing the plan

Paste this into **Developer Tools → Template** to print the whole plan as a readable table. It finds the plan sensor by itself, so it works regardless of the sensor's entity ID:

```jinja
{% set ns = namespace(entity=none) %}
{% for e in integration_entities('pv_battery_optimizer') if state_attr(e, 'slots') is not none %}{% set ns.entity = e %}{% endfor %}
{% if ns.entity is none -%}
No plan found. Entities of the integration:
{% for e in integration_entities('pv_battery_optimizer') %}  {{ e }}: {{ states(e) }}
{% endfor %}
{%- else -%}
Plan from {{ ns.entity }}:
{% for s in state_attr(ns.entity, 'slots') -%}
{{ as_local(as_datetime(s.start)).strftime('%a %H:%M') }}  {{ s.mode.ljust(6) }}  price {{ '%.3f' % s.price }}  pv {{ '%.2f' % s.pv }}  load {{ '%.2f' % s.load }}  ev {{ '%.2f' % s.ev }}  soc {{ s.soc }}%
{% endfor %}
{%- endif %}
```

PV, load and EV are kWh per 15-minute slot. `soc` is the battery level expected at the end of the slot.

If it prints "No plan found", the list below it shows the integration's entities and their states. A plan sensor that is `unavailable` means planning failed; check the log for `pv_battery_optimizer`.

The first line of the output shows the plan sensor's entity ID. If it differs from `sensor.pv_battery_optimizer_planned_battery_mode`, use that ID in the dashboard chart as well.

### Dashboard chart

[`dashboard/battery-plan-card.yaml`](dashboard/battery-plan-card.yaml) is a chart of the current plan for the next 48 h:

- **PV forecast:** yellow area.
- **House load:** blue line, without the EV.
- **EV charging:** purple columns.
- **Grid charging:** red columns.
- **Planned battery level:** green line, right axis.
- **Price:** grey step line.

It needs the custom card [ApexCharts Card](https://github.com/RomRider/apexcharts-card), available through the Marketplace (HA 2026.11+) or HACS. Add it via *Edit dashboard → Add card → Manual* and paste the file's content.

### Plan vs. reality (diagnostics)

The integration keeps two records for later comparison:

- **Evening plan:** the first plan after 21:00 that covers the whole next day, which includes tonight's charging decisions. One per day, kept for 30 days.
- **Battery level:** the measured battery level at the start of every 15-minute slot, kept for 31 days.

To compare, go to *Settings → Devices & services → PV Battery Optimizer → ⋮ → Download diagnostics*. The JSON file contains:

- `plan_vs_reality`: for each saved evening plan, keyed by the day it was made for:
  - `pv_source`: the PV forecast the plan was based on (`forecast`, `open_meteo`, `average`, or `… (fallback)` if the chosen one was unavailable). For plans saved before 0.2.0 beta 4 this is the configured source.
  - `options_changed`: settings at the time of the plan that differ from the current ones, with their old values. Empty if nothing has changed since.
  - `hours`: for each hour, the planned and actual values of `pv`, `house` (load without EV), `ev`, and the battery level at the end of the hour (`soc_end_plan` / `soc_end_actual`). Actual energies come from the recorder statistics of the configured sensors. The battery level comes from the integration's own log.
  - `summary`: totals over all complete hours that are over, plus the mean and largest deviation of the battery level. A positive deviation means the battery was fuller than planned.
  - `realized_savings`: what the optimizer's decisions actually brought, based on what really happened rather than on forecasts. Both sides are simulated with the same battery model on the actual PV production and consumption, 15 minutes at a time, in one continuous run over all plans since the mode log exists (see `savings_total`). Each plan supplies the prices from its start until the next plan begins.
    - `cost_with_optimizer`: with the battery modes that were really sent to evcc (logged every 15 minutes). In charge slots the battery takes in what it actually charged.
    - `cost_baseline`: plain self-consumption all the time (evcc's normal mode, no discharge while the EV charges).
    - `soc_start_*`, `soc_end_*`: battery level of both sides at the start and end of the period. Both sides start once from the measured level; after that each keeps its own.
    - `carried_out`: value of the extra energy the optimizer side has in the battery at the end (negative: less), at the plan's terminal price. It is deducted again in the next period as `carried_in`, so energy bought on one day and used on the next counts for the day it is used.
    - `maintenance_hours`, `maintenance_settled` (with a battery maintenance sensor): hours left out because the battery ran its own maintenance. Afterwards both sides start again from the measured battery level; the value of the battery difference they had before is credited once as `maintenance_settled`.
    - `savings`: cost difference plus `carried_out` minus `carried_in`. Positive = the decisions saved money. Battery wear is included in both. The days add up exactly to `savings_total.realized`.
    - `slots`, `mode_log_coverage`: how many 15-min slots were normal / hold / charge, and the share with a logged mode (missing slots count as normal).
    - Because both sides share the model, its imperfections (efficiency, control lag, sensor differences) largely cancel out. Days without any hold or charge give exactly 0.
    - Needs the mode log, which exists from 0.2.0 beta 7 on; earlier plans show `null`.
  - `grid_actual` (only with grid meter sensors): measured grid import and export and their cost at the plan's prices, over the plan's complete hours that are over.
  - Hours the plan covers only partly (e.g. the first hour of a plan made at 21:07) are listed with `partial: true` and left out of the summary.
- `battery_calibration` (only with grid meter sensors): measured over the period of the battery level log (up to 31 days). For every hour, *import − export + PV − house consumption* is the energy that really went into or out of the battery; compared with the change in battery level this gives:
  - `charge.efficiency`, `discharge.efficiency`, `round_trip`: the real efficiencies (hours with EV charging are left out). Compare them with `configured`. The round trip is the most reliable figure: if the configured capacity is off, charge and discharge efficiency are off by the same factor in opposite directions, but their product isn't. Needs at least 10 charge and 10 discharge hours.
  - `by_power`: the same efficiencies split by the battery's mean power in the hour (`0.3-1`, `1-3`, `>=3` kW). Inverters are much less efficient at low power, so the overall figure mixes e.g. a night of 300 W base load with grid charging at 8 kW. The planning cares most about the `>=3` kW charge band (grid charging). An efficiency is only given once a band has at least 3 kWh of battery level change. With a wrong capacity setting all charge bands are off by the same factor, so compare the bands with each other.
  - `maintenance_hours`: hours left out because the battery ran its own maintenance (only with a battery maintenance sensor).
  - `ev_skipped_hours`: hours left out because the EV sensor has no value for them (e.g. it went backwards) or the EV charged in the hour before (counters that report late).
  - `implausible_hours`, `implausible`: hours left out because the balance shows more energy going into or out of the battery than it can handle (`max(Max charge power, Grid charge power)` × 1.3 + 0.5 kWh). Usually a consumer the sensors don't see, typically EV charging. Each entry is `[hour, battery AC kWh, battery level change kWh]`.
  - `standby_kwh_per_hour`: the battery's own consumption while idle (already taken out of the efficiencies).
  - `balance_offset_kwh_per_hour`: mean balance in hours without a change in battery level. It should be close to 0; a clear offset means PV, house consumption and meter don't add up (e.g. a consumer missing from the house sensor).
  - `meter_whole_kwh_only`: `true` if the meter only reports whole kWh. Many meters do that until the PIN from the metering operator is entered; the hourly figures are then useless.
  - To adopt the result, set *Charge efficiency* and *Discharge efficiency* in the options. Let a few weeks of data accumulate first.
- `sensor_check`: hours in the last 31 days in which a configured energy sensor went backwards (negative energy), with the value. Such hours are ignored everywhere (forecasts, evaluation, calibration). A typical cause is a wallbox counter that first counts a running session and later drops it again. With a battery maintenance sensor, `battery_maintenance` lists the maintenance periods (start, end).
- `savings_total`: the continuous simulation over all saved evening plans since the mode log exists (up to 30 days): `realized` savings, the `planned` savings of the same days, total costs of both sides, `carried_out` (value of the battery difference at the end, already included) `skipped_hours` (hours without PV or consumption data) and `maintenance_hours`.
- `current_plan`: the current plan, slot by slot.
- `pv_correction`: the learned PV correction factors and how many samples they're based on.
- `pv_forecast`:
  - `source_used`: the PV forecast the current plan is based on.
  - `errors`: current problems of the forecast integration or the Open-Meteo model.
  - `next_24h_kwh`: PV forecast for the next 24 h: `used` for planning (including the safety factor), `forecast_integration` (with learned correction) and `open_meteo_model` (`null` if off or unavailable).
  - `open_meteo_model`: training status, last error and a backtest over the last 30 days (only if enabled).
  - `day_ahead_comparison`: the forecasts made at 18:00 for the next day compared with the actual production. Per source (`forecast`, `forecast_corrected`, `open_meteo`), over all its hours and over the hours all sources have in common. Lower `mae_kwh` (mean absolute error per hour) and `relative_error` are better; `bias_kwh` > 0 means the forecast is too high.
- Configuration and options (password removed), live evcc values, and the desired and applied battery mode.

What to look for:

- **Battery level consistently below plan before or during expensive hours:** it charged too little. Check whether load was higher or PV lower than forecast.
- **Battery level above plan and full around midday:** it charged too much, typically because PV was underestimated.

### Dry run checklist

**1. Is it running?**

- **Sensors:** none of the sensors is `unavailable`.
- **`planned_at`:** this attribute of "Planned battery mode" updates about every 5 minutes.
- **Log:** no errors or warnings from `pv_battery_optimizer`.

**2. Are the inputs right?**

- **Battery level:** the first slot's starting level matches what evcc or the sonnen app shows. If it's off, the capacity setting is probably wrong.
- **Prices:** they match the Tibber/evcc prices for the same 15-minute slots. Before about 13:00–14:00 the plan ends at midnight; after that it runs through the next day.
- **PV:**
  - The PV values peak around midday.
  - "PV forecast next 24h" roughly matches Forecast.Solar's own figures. Until the correction has learned something, it matches exactly (times the PV safety factor).
- **Load:**
  - "Load forecast next 24h" is in the range of your usual daily consumption without the EV.
  - Individual slots look like normal household use (around 0.1–0.3 kWh per slot), with no car-sized spikes.
  - If you see spikes, the EV energy sensor isn't subtracting properly (see *Why the EV charging sensor is needed*).
- **EV:** the `ev` column is only non-zero while the car is charging or has an evcc charging plan. When charging starts, the plan is recalculated within about 20 s.

**3. Do the plans make sense?**

- **Charging only when worth it.** The expensive hours must cost more than the cheap price ÷ ~0.9 (round-trip efficiency), plus the wear cost. Otherwise it doesn't charge at all, and on many days that's correct.
- **Charge target:**
  - It covers the expensive hours in the plan, not automatically up to 100 %.
  - Before a sunny day it charges little or nothing.
  - Before a dark, expensive day it charges more.
- **Hold before expensive periods:** it may hold the battery during cheap hours, saving it for the expensive ones. If the cheap window is longer than needed for charging, it holds first and charges in the last part of the window.
- **Stability:** the charge target and plan don't jump around much between recalculations when nothing has changed. The history graphs of "Charge target" and "Planned battery mode" show this.
- **Savings:** "Estimated savings" is positive but modest, from a few cents to around a euro per day. Much more than that usually points to a wrong input.

**4. Next day: plan versus reality**

This is the most important check. Look at:

- **Battery:** did it run empty before the expensive period ended (charged too little)? Or was it full at midday and exporting PV after grid charging (charged too much)?
- **Load:** actual consumption compared with the load forecast.
- **PV:** actual production compared with the forecast.

Use the diagnostics download for this (see *Plan vs. reality*). The `slots` and `schedule` attributes are excluded from the recorder because they're large, so past plans are only available through the saved evening plans in the diagnostics.

### Turning on Active control

Once the plans look reasonable, turn on **Active control**. Do it at a time when you can watch:

- **evcc:** the battery shows the externally set mode.
- **`charge`:** the battery charges at `maxchargepower` and switches to `hold` when the target is reached.
- **`hold`:**
  - The battery doesn't discharge.
  - Also note whether it still takes up surplus PV. The optimizer assumes it doesn't.
- **Turning the switch off:** evcc takes over again immediately.

For problems, filter the HA log for `pv_battery_optimizer`.

## Notes and limitations

- **PV correction starts from zero.** HA doesn't store past Forecast.Solar forecasts, so the correction can only learn from installation onwards and needs a few weeks to become meaningful. The Open-Meteo model doesn't have this problem.
- **Forecast.Solar timestamps:** the raw API labels each value with the end of its period. HA's Forecast.Solar integration converts this to period start, which is what this integration expects (partial sunrise/sunset periods are handled).
- **Planning horizon:** prices for the next day are published in the early afternoon. Before that, the plan ends at midnight. The plan is recalculated every 5 min and picks up new prices automatically.
- **No grid power limit:** EV and battery may charge from the grid at the same time.

## Tests

```
uv venv -p python3.14 .venv        # Python >= 3.14.2 (HA 2026.11 requires it)
uv pip install -p .venv -r requirements_test.txt
.venv/bin/pytest
```

- `tests/test_optimizer.py`, `tests/test_forecast.py`, `tests/test_evaluation.py`, `tests/test_pvmodel.py`: optimizer, forecasting, plan evaluation and the PV model (pure Python, the PV model is tested against a simulated system with two arrays, morning shading and inverter clipping).
- `tests/test_integration.py`: config/options flow, setup, sensors, control loop, evening plan snapshot, diagnostics and the Open-Meteo model (including outage fallback) against a real HA core with mocked evcc API, Open-Meteo, PV forecast and recorder statistics.

### Continuous integration

On every push to `main` and every pull request, GitHub Actions (`.github/workflows/ci.yml`) runs:

- **Tests:** the test suite above.
- **hassfest:** HA's validation of `manifest.json`, translations and config flow.
- **HACS validation:** checks the repository against the HACS requirements, which the Marketplace also uses for custom repositories (e.g. `hacs.json`). The `brands` check is skipped because no logo has been submitted to `home-assistant/brands`.

`hassfest` can also be run locally with Docker:

```
docker run --rm -v "$PWD":/github/workspace ghcr.io/home-assistant/hassfest
```

### HA version used for testing

Target: **HA 2026.11.1 or newer**. `pytest-homeassistant-custom-component` pins an exact HA version, and its newest release (0.13.375) is built for HA 2026.10.4. It does not run on 2026.11: it imports `respx`/`httpx` before HA aliases `httpx` to `httpx2`, and it uses internals removed in 2026.11 (`homeassistant.components.logger._clear_logger_overwrites`). Until a 2026.11-compatible release is published, tests run against **HA 2026.10.4**. Once it is out, upgrade with:

```
uv pip install -p .venv -U -r requirements_test.txt
```

and check that `.venv/bin/python -c "import homeassistant.const as c; print(c.__version__)"` reports 2026.11.x.
