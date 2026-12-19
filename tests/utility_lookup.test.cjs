const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/app.js', 'utf8');

function page(selected, result) {
  const events = {};
  const input = (name, value) => ({value, addEventListener(type, fn) { events[`${name}:${type}`] = fn; }});
  const zip = input('zip', '27526');
  const address = input('address', 'Example Street');
  const company = {value:selected, options:['Chosen Utility', 'Suggested Utility'].map(value => ({value}))};
  const choice = {open: Boolean(selected)};
  const output = {textContent:'', append() {}};
  const fields = {'[data-utility-zip]':zip, '[data-utility-address]':address, '[data-utility-match]':output,
    'select[name="energy_company"]':company, '[data-utility-choice]':choice};
  const form = {dataset:{utilityUrl:'/api/utility-lookup'}, querySelector: key => fields[key] || null};
  let pending;
  const document = {querySelectorAll: key => key === '[data-utility-lookup]' ? [form] : [],
    querySelector: () => null, getElementById: () => null, addEventListener() {},
    createElement: () => ({textContent:'', append() {}, addEventListener() {}})};
  vm.runInNewContext(source, {document, URLSearchParams, AbortController,
    window:{location:{search:""}, setTimeout(fn) { pending = fn; }, clearTimeout() {}},
    fetch: async () => ({ok:true, json:async () => result})});
  return {company, choice, output, run: () => pending(), change: name => events[`${name}:input`]({type:'input'})};
}

for (const candidates of [['Suggested Utility'], ['Suggested Utility', 'Chosen Utility']]) {
  test(`validation rerender preserves chosen company with ${candidates.length} lookup candidates`, async () => {
    const p = page('Chosen Utility', {energy_company:'Suggested Utility', candidates});
    assert.equal(p.company.value, 'Chosen Utility');
    await p.run();
    assert.equal(p.company.value, 'Chosen Utility');
    assert.equal(p.choice.open, true);
    assert.equal(p.output.textContent, 'Chosen Utility (chosen)');
  });
}

test('changing the address or ZIP clears an outdated selection and looks up the new address', async () => {
  for (const field of ['address', 'zip']) {
    const p = page('Chosen Utility', {energy_company:'Suggested Utility', candidates:['Suggested Utility']});
    await p.run();
    p.change(field);
    assert.equal(p.company.value, '');
    await p.run();
    assert.equal(p.choice.open, false);
  }
});

test('a choice made while a lookup is pending is not overwritten', async () => {
  const p = page('', {energy_company:'Suggested Utility', candidates:['Suggested Utility']});
  p.company.value = 'Chosen Utility';
  await p.run();
  assert.equal(p.company.value, 'Chosen Utility');
  assert.equal(p.choice.open, true);
});
