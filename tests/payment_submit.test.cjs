const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const base = fs.readFileSync('templates/base.html', 'utf8');
test('a second tap during a payment or its reload is ignored; a rejected request can be corrected', async () => {
  const source = base.slice(base.indexOf('async function saveReceivedPayment'), base.indexOf('var activeActionMenu'));
  const button = {textContent: 'Guardar pago', disabled: false};
  const event = {preventDefault() {}, currentTarget: {querySelector: () => button}};
  const requests = [];
  let reloads = 0;
  const page = {flashToast() {}, location: {reload: () => reloads++},
    apiPost: (url, data) => new Promise((resolve, reject) => requests.push({url, data, resolve, reject}))};
  vm.runInNewContext(source, page);
  const submit = () => page.saveReceivedPayment(event, 'boda', 'cuota', '250', '2026-11-29');
  const pending = submit();
  await submit();
  assert.equal(requests.length, 1);
  assert.equal(button.textContent, 'Guardando…');
  requests[0].reject(new Error('Importe inválido'));
  await pending;
  assert.equal(button.disabled, false);
  const retry = submit();
  requests[1].resolve();
  await retry;
  await submit();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].url, '/api/jobs/boda/record-payment');
  assert.equal(reloads, 1);
});
