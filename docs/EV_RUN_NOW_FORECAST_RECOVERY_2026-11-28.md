# Run Now forecast failure — 28 November 2026

## Incident and evidence

After the 10:55 restart the optimizer successfully published plans at 10:55 and
10:56. At 10:56:44, Run Now/grid assist was activated. Winter planning then failed
with `No physically feasible self-sufficiency plan`. Its safe RETAIN fallback
cleared charge slots and published an empty schedule. The dashboard derived its
daily summary exclusively from scheduled dates, so even measured daily totals
disappeared from that summary despite remaining present in the plan payload.

Run Now bypassed the EV planner's household headroom constraint, assuming 16 kW
EV delivery in addition to household load. ESS discharge for EV charging was
disabled. A read-only replay of the saved 11:30 inputs reproduced a maximum net
forecast demand of 19.991 kW against the configured 17 kW grid-import ceiling,
leaving no feasible ESS trajectory. This was a cross-component planning defect;
the immediately preceding EVCS change touched the controller, not this forecast
path. Prior tests explicitly expected the incompatible full-power forecast and
did not run its output through the real Winter planner.

## Correction

- Run Now changes charging priority and timing, but respects household/PV grid
  headroom whenever ESS supply to the EV is prohibited, just like scheduled jobs.
- Run Now rebuilds its chronological plan from the present instant rather than
  reinserting a previous partial slot with an obsolete power allowance. A known
  zero headroom value is no longer mistaken for missing data during commitment.
- Daily summaries retain measured import/export totals even without forecast
  slots. The dashboard labels these as **Today so far**, shows **Forecast
  unavailable**, and does not present measured cost as a complete-day forecast.
- No reserve, hardware current limit, grid-import ceiling, or live configuration
  was raised. Forecast headroom is not a replacement for hardware protection or
  future real-time phase load balancing.

## Validation

The same saved 11:30 inputs now produce 50 Winter schedule intervals, with maximum
net forecast demand at 17 kW. The replay stubbed configuration publication and
EV plan writes, and sent no device commands. Read-only dashboard processing of
the failed plan retained EUR21.827 measured imports while marking the forecast
unavailable.

Regression coverage runs the real EV planner followed by the real Winter planner
with discharge blocked and a previous partial Run Now slot. Additional Python
and JavaScript coverage verifies actual-only daily summaries and unknown forecast
values. Restart the service to load the backend fix; refresh the dashboard for
the JavaScript update. The running process was not restarted during diagnosis.

Checks passed: 125 targeted broker/dashboard tests, all 1,164 tests in
`DEV=1 python -m pytest -s -q`, JavaScript cold-load and timeline regression
checks, and `git diff --check`.
