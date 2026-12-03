# Full-History Twin Power Forecast

The experimental date forecast estimates `real_power_kw` and integrates the
daily forecast into kWh using all available non-null readings in
`twin_state_history`. It is separate from replay state and simulator data; it
does not write predictions to `twin_state` or `twin_state_history`.

## Model

`full_history_calendar_analog` regularizes the entire available history to its
detected cadence. It blends the historical matching-weekday profile across all
available years with analogs around the same season in prior years. The
seasonal profile gets more weight for farther forecast dates. If historical
seasonal analogs are unavailable, the model falls back to the weekly profile,
then the latest available reading.

The date-based response includes daily predicted energy (sum of predicted kW
times interval hours), a central 80% interval when enough matching-horizon
backtest days exist, and rolling-origin accuracy metrics compared with a
last-value baseline. It requires at least 14 days of history. Dates must be
after the latest source reading's local date and no more than 365 days ahead.
Backtest metrics require enough prior history to represent the requested lead
time; fewer than five matching holdout days are marked as limited, and no
matching holdouts are reported as unverified. In particular, reliable
year-ahead evaluation requires multiple years of data, not just a single
annual cycle.

The model does not guarantee accuracy. In particular, long-range forecasts
cannot know future operational changes, outages, holidays, weather, or
equipment changes unless those drivers are provided. A forecast is marked
stale when the newest input is older than 24 hours. Stale forecasts are
historical scenarios, not reliable predictions of current conditions.

## API

```text
GET /api/v2/twin/forecast/{asset_code}?target_date=2026-03-10&timezone=Asia%2FKolkata
```

For example:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/api/v2/twin/forecast/PH-01-MAIN-VCB?target_date=2026-03-10&timezone=Asia%2FKolkata"
```

The `forecast` array contains UTC and local timestamps, predicted real power,
and validation-derived lower and upper bounds. `daily_energy_kwh` integrates
the requested local calendar day. `source_as_of` is the latest input
timestamp; requested dates are forecasts from that source cutoff, not
re-anchored to the current wall-clock time.

The existing short-horizon form remains available when `target_date` is
omitted:

```text
GET /api/v2/twin/forecast/{asset_code}?horizon_hours=24
```

The dashboard exposes date selection in the **Powerhouse Digital Twin →
Real-power forecast (experimental)** section.
