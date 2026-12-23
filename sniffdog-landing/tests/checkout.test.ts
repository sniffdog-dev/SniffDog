// Run: node --experimental-strip-types --test tests/checkout.test.ts
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { checkoutOptions, hasTeam } from '../src/checkout.ts';

test('a trial link with a founding code keeps both the team and the code', () => {
  const team = `t_abcdefgh23.${'a'.repeat(32)}`; // the signed form, as a trial's link carries it
  const o = checkoutOptions(`?team=${team}&code=FOUNDING`, 'pri_month');
  assert.deepEqual(o, { items: [{ priceId: 'pri_month', quantity: 1 }], customData: { team_id: team },
    discountCode: 'FOUNDING' });
});

test('a bare team id does not name a team', () => {
  assert.equal(checkoutOptions('?team=t_abcdefgh23', 'p').customData, undefined);
});

test('a plain visit opens a plain checkout', () => {
  assert.deepEqual(checkoutOptions('', 'pri_year'), { items: [{ priceId: 'pri_year', quantity: 1 }] });
});

test('a code that is not letters and digits (as Paddle requires), or is too long, is ignored', () => {
  assert.equal(checkoutOptions('?code=FOUND%3Cscript%3E', 'p').discountCode, undefined);
  assert.equal(checkoutOptions('?code=FOUNDING-10', 'p').discountCode, undefined);
  assert.equal(checkoutOptions(`?code=${'A'.repeat(33)}`, 'p').discountCode, undefined);
  assert.equal(checkoutOptions('?code=', 'p').discountCode, undefined);
});

test('a malformed team is ignored but the code still applies', () => {
  const o = checkoutOptions('?team=bogus&code=FOUNDING', 'p');
  assert.equal(o.customData, undefined);
  assert.equal(o.discountCode, 'FOUNDING');
});

test('the founding code only rides along with the monthly plan it was made for', () => {
  assert.equal(checkoutOptions('?code=FOUNDING', 'pri_year', { monthly: false }).discountCode, undefined);
  assert.equal(checkoutOptions('?code=FOUNDING', 'pri_month', { monthly: true }).discountCode, 'FOUNDING');
});

test('only the signed link of a team counts as keeping that team', () => {
  assert.equal(hasTeam(`?team=t_abcdefgh23.${'a'.repeat(32)}`), true);
  for (const link of ['', '?team=t_abcdefgh23', '?team=<b>x</b>', '?code=FOUNDING']) assert.equal(hasTeam(link), false, link);
});
