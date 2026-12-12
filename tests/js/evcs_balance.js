const assert = require("node:assert/strict");
const vm = require("node:vm");
const { loadDashboard } = require("./cold_load_smoke");
const { context } = loadDashboard();
const state = {
  enabled: true, timestamp: Date.now() / 1000, limiting: 2, limit: 24,
  minimum: 6, maximum: 16, allowed: 11, setpoint: 10, reason: "Limited <test>",
  phases: [2, 13, 5].map(house => ({house, grid: house + 10, ev: 10, out: house + 10,
    available: 24 - house, path: "AC-out"}))
};
function panel() {
  return vm.runInContext(`evcsBalancePanel(${JSON.stringify(state)})`, context);
}
assert.match(panel(), /11 A/);
assert.match(panel(), /7.6 kW/);
assert.match(panel(), /Tightest phase L2/);
assert.match(panel(), /Limited &lt;test&gt;/);
state.enabled = false;
assert.match(panel(), /estimate only/);
state.timestamp -= 30;
assert.doesNotMatch(panel(), /11 A/);
