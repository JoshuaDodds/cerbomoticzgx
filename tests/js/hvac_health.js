const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = {innerHTML: ''};
let unit = {unit: 'study', display_name: 'Study', power: 'on', cloud_connected: true,
  health: {caution: true, error_code: 'U0-00'}};
const context = {console, Map, setTimeout, clearTimeout,
  document: {getElementById: id => id === 'hvac-dashboard' ? root : null, addEventListener() {}},
  window: {setInterval() {}},
  fetch: async () => ({ok: true, json: async () => ({enabled: true, available: true,
    fetched_at: '2026-12-04T09:30:00Z', units: [unit]})})};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../frontend/static/js/hvac.js'), 'utf8'), context);
(async () => {
  await context.window.refreshHvac();
  assert.match(root.innerHTML, /Caution · Details/);
  assert.match(root.innerHTML, /<summary[^>]+title="Daikin reports: caution/);
  assert.match(root.innerHTML, /Reported code: U0-00/);
  assert.match(root.innerHTML, /may be a stored code/);
  assert.match(root.innerHTML, /contact your installer/);
  unit.health = {error_code: 'U0-00'};
  await context.window.refreshHvac();
  assert.match(root.innerHTML, />Running<\/span>/);
  assert.doesNotMatch(root.innerHTML, /<details/);
  unit.health = {warning: true};
  await context.window.refreshHvac();
  assert.match(root.innerHTML, /Warning · Details/);
  assert.match(root.innerHTML, /No diagnostic code was supplied/);
  unit.health = {error: true, error_code: '<img src=x onerror="bad">'};
  await context.window.refreshHvac();
  assert.match(root.innerHTML, /Error · Details/);
  assert.doesNotMatch(root.innerHTML, /<img/);
  assert.match(root.innerHTML, /&lt;img/);
  unit.cloud_connected = false;
  await context.window.refreshHvac();
  assert.match(root.innerHTML, /Offline · Details/);
  assert.match(root.innerHTML, /Daikin reports: error/);
  console.log('HVAC health rendering passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
