const assert = require("node:assert/strict");
const vm = require("node:vm");
const { loadDashboard } = require("./cold_load_smoke");
const nodes = {};
const { context } = loadDashboard(({ document }) => {
  const get = document.getElementById;
  document.getElementById = id => id.startsWith("evcs-")
    ? (nodes[id] ??= {textContent: "—"}) : get(id);
});
const live = {
  connected: true, ev_l1_a: 9.8, ev_l2_a: 10, ev_l3_a: 9.9, ev_phase_age_s: 2,
  evcs_balance: {enabled: true, timestamp: Date.now() / 1000, limiting: 2,
    allowed: 11, reason: "Limited by household load"}
};
function render() {
  vm.runInContext(`renderEvcsBalance(${JSON.stringify(live)})`, context);
  return nodes["evcs-reason"].textContent;
}
assert.match(render(), /L2.*11 A/);
assert.deepEqual([1, 2, 3].map(i => nodes["evcs-l" + i].textContent), ["9.8 A", "10.0 A", "9.9 A"]);
live.evcs_balance.timestamp -= 30;
assert.match(render(), /status unavailable/);
assert.equal(nodes["evcs-l1"].textContent, "9.8 A");
live.ev_l1_a = null;
assert.match(render(), /Last reading/);
assert.equal(nodes["evcs-l1"].textContent, "9.8 A");
live.ev_l1_a = 0;
live.evcs_balance = {timestamp: Date.now() / 1000, enabled: false};
assert.match(render(), /balancing off/);
assert.equal(nodes["evcs-l1"].textContent, "0.0 A");
live.ev_phase_age_s = 46;
assert.match(render(), /Last reading/);
