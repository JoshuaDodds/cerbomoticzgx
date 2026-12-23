const assert = require("assert");
const vm = require("vm");
const { loadDashboard } = require("./cold_load_smoke");

const { context } = loadDashboard();

const actual = vm.runInContext(
  `hourRowInner({
    is_current: false,
    label: "Sat 15:00",
    planned_ev_kwh: 0,
    actual_ev_kwh: 6.98,
    ev_target_kw: 0,
    ev_supply: null,
    ev_tentative: false,
    avg_price: 0.13,
    grid_kwh: 1,
    production_kwh: 2,
    consumption_kwh: 7,
    soc_start: 50,
    soc_end: 60,
    net_cost: 0.2
  })`,
  context,
);
assert.match(actual, /ev-actual/);
assert.match(actual, /EV 6\.98 kWh actual/);

const standbyNoise = vm.runInContext(
  `hourRowInner({
    is_current: false,
    label: "Sat 18:00",
    planned_ev_kwh: 0,
    actual_ev_kwh: 0.01,
    ev_target_kw: 0,
    ev_supply: null,
    ev_tentative: false,
    avg_price: 0.25,
    grid_kwh: 0,
    production_kwh: 0,
    consumption_kwh: 1,
    soc_start: 90,
    soc_end: 90,
    net_cost: 0
  })`,
  context,
);
assert.doesNotMatch(standbyNoise, /ev-actual/);

const exactTiming = vm.runInContext(
  `evObservedTiming({
    actual_ev_observed_from: "2026-07-25T11:53:00+02:00",
    actual_ev_observed_until: "2026-07-25T12:34:00+02:00",
    actual_ev_timing_quality: "meter_transition"
  })`,
  context,
);
assert.match(exactTiming, /11:53–12:34 · ABB power transitions/);

const intervalTiming = vm.runInContext(
  `evObservedTiming({
    actual_ev_observed_from: "2026-07-25T11:45:00+02:00",
    actual_ev_observed_until: "2026-07-25T12:00:00+02:00",
    actual_ev_timing_quality: "settlement_interval"
  })`,
  context,
);
assert.match(intervalTiming, /Energy measured during 11:45–12:00; exact start\/stop was not recorded/);

console.log("timeline EV history rendering: PASS");

vm.runInContext(`document.createElement = () => ({
  style: {}, innerHTML: "", addEventListener() {}
})`, context);
const gapRow = vm.runInContext(`makeSlotRow({
  time: "2026-11-23T08:43:46+01:00", settled: true, incomplete: true,
  control_action: "UNKNOWN", price: .4, grid_energy: null,
  actual_cost: null, actual_reward: null, soc_start: null, soc_end: null,
  reason: "Measurement gap"
})[0].innerHTML`, context);
assert.match(gapRow, /UNKNOWN/);
assert.doesNotMatch(gapRow, /0\.00|5→46|cost<\/span>/);

const comparison = vm.runInContext(`makeSlotRow({
  time: "2026-12-20T03:45:00+01:00", settled: true,
  control_action: "BUY", planned_control_action: "BUY",
  final_controller_action: "BUY", planned_reason: "Below 10 < 12 cents",
  price: .1, sell: 0, planned_grid_kwh: 2, planned_net_eur: -.2,
  actual_import_kwh: 0, actual_export_kwh: null,
  actual_cost: 0, actual_reward: null,
  soc_start: 40, soc_end: 40,
  execution_status: "Charge not observed", execution_detail: "Cause unknown"
}).map(row => row.innerHTML)`, context);
assert.match(comparison[0], /Charge not observed/);
assert.match(comparison[1], /Below 10 &lt; 12 cents/);
assert.match(comparison[1], /€0\.1000 \/ €0\.0000/);
assert.match(comparison[1], /Final controller instruction<\/small>BUY/);
assert.match(comparison[1], /Planned net grid energy[^<]*<\/small>\+2\.00 kWh/);
assert.match(comparison[1], /Measured grid import \/ export<\/small>0\.00 kWh \/ —/);
assert.match(comparison[1], /Planned net cost<\/small>.*€0\.20 cost/);
assert.match(comparison[1], /Meter-based net cost<\/small>—/);

const unavailableExport = vm.runInContext(`makeSlotRow({
  time: "2027-01-01T03:45:00+01:00", control_action: "IDLE",
  price: .1, sell: 0, export_price_available: false,
  grid_energy: -1, soc_end: 100
}).map(row => row.innerHTML)`, context);
assert.match(unavailableExport[0], /Export price unavailable/);
assert.doesNotMatch(unavailableExport[0], /<span class="cost">/);
assert.match(unavailableExport[1], /€0\.1000 \/ —/);

assert.strictEqual(
  vm.runInContext(`headerTariffText({current: {price: .10, sell: -.02}})`, context),
  "Buy 10.00¢/kWh · Sell -2.00¢/kWh (export costs money)",
);
assert.strictEqual(
  vm.runInContext(`headerTariffText({current: {price: .10, sell: 0}})`, context),
  "Buy 10.00¢/kWh · Sell 0.00¢/kWh",
);
assert.strictEqual(
  vm.runInContext(`headerTariffText({current: {price: .10, sell: null}})`, context),
  "Buy 10.00¢/kWh · Sell unavailable",
);
assert.strictEqual(
  vm.runInContext(`headerTariffText({current: {price: .10, sell: 0,
    price_valid_until: "2027-01-01T03:45:00+01:00"}}, Date.parse("2027-01-01T03:45:00+01:00"))`, context),
  "Tariff prices unavailable",
);

const noForecast = `({available: true, day_summary: {days: [{
  is_today: true, forecast_available: false, net: 21.827,
  actual: {import_cost: 21.827, export_rev: 0}
}]}})`;
assert.strictEqual(vm.runInContext(`todayNet(${noForecast})`, context), 21.827);
assert.strictEqual(vm.runInContext(`todayRunningNet(${noForecast})`, context), 21.827);
assert.strictEqual(vm.runInContext(`todayForecastedNet(${noForecast})`, context), null);

const nowCard = vm.runInContext(`(() => {
  const createElement = document.createElement;
  document.createElement = () => ({});
  function render(action, setpoint, batt) {
    lastLive = {connected: true, control_action: action, setpoint_w: setpoint, batt_w: batt};
    renderDecision({available: true, current: {price: .3, control_action: action, applied_setpoint: setpoint}});
    return document.querySelector("#decision").childNodes.filter(node => node.className === "row").at(-1).innerHTML;
  }
  try {
    return {
      retain: render("RETAIN", 2500, 0),
      planned: render("BUY", 0, 0),
      charging: render("BUY", 0, 2500),
    };
  } finally {
    document.createElement = createElement;
  }
})()`, context);
assert.doesNotMatch(nowCard.retain, /charging|schedule/i);
assert.match(nowCard.retain, /house load covered from the grid/);
assert.match(nowCard.retain, /2\.50 kW<\/b><small>Grid Setpoint/);
assert.match(nowCard.planned, /grid charging planned/);
assert.match(nowCard.charging, /charging from the grid/);
