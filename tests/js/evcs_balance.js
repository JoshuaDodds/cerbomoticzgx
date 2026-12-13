const assert = require("node:assert/strict");
const vm = require("node:vm");
const { loadDashboard } = require("./cold_load_smoke");
const nodes = {};
const { context } = loadDashboard(({ document }) => {
  const get = document.getElementById;
  document.getElementById = id => id.startsWith("evcs-")
    ? (nodes[id] ??= {textContent: "—"}) : get(id);
});
const b = {
  enabled: true, timestamp: Date.now() / 1000, limiting: 2, limit: 24,
  minimum: 6, maximum: 16, evcs_max: 16, configured_max: 25,
  allowed: 16, setpoint: 12, reason: "Available if charging starts",
  phases: [0.31, 7.11, 5.5].map(house => ({house, available: 24 - house, path: "AC-out"}))
};
const live = {connected: true, ev_l1_a: 0, ev_l2_a: 0, ev_l3_a: 0,
  ev_phase_age_s: 2, evcs_balance: b};
const read = id => nodes["evcs-" + id].textContent;
function render() {
  vm.runInContext(`renderEvcsBalance(${JSON.stringify(live)})`, context);
  return read("reason");
}
assert.equal(render(), "Idle");
assert.equal(read("available"), "16 A");
assert.equal(read("source"), "EVCS maximum");
assert.equal(read("setting"), "12 A");
assert.equal(read("house-label"), "House on L2");
assert.equal(read("house"), "7.1 A");
assert.match(read("free"), /16.9 A free of 24 A/);
Object.assign(live, {ev_l1_a: 9.8, ev_l2_a: 10, ev_l3_a: 9.9});
Object.assign(b, {evcs_max: 24, maximum: 24, permitted: true, reason: "Limited by household load"});
assert.equal(render(), "Charging");
assert.equal(read("source"), "House load on L2");
assert.deepEqual([1, 2, 3].map(i => read("l"+i)), ["9.8 A", "10.0 A", "9.9 A"]);
Object.assign(b.phases[1], {path: "Grid", available: 10.1});
b.allowed = 10;
render();
assert.equal(read("source"), "Grid load on L2");
assert.equal(read("house"), "7.1 A");
Object.assign(b, {maximum: 9, configured_max: 9, allowed: 9, enabled: false});
assert.match(render(), /Balancing off/);
assert.equal(read("source"), "Configured EV limit");
live.ev_l1_a = null;
assert.match(render(), /Last draw/);
assert.equal(read("l1"), "9.8 A");
b.timestamp -= 30;
assert.match(render(), /Last capacity/);
assert.equal(read("available"), "9 A");

vm.runInContext('updateLocalTargetNotice({value: "35"})', context);
const notice = vm.runInContext('document.getElementById("ev-smart-local-target")', context);
assert.equal(notice.hidden, false);
vm.runInContext('updateLocalTargetNotice({value: "50"})', context);
assert.equal(notice.hidden, true);
