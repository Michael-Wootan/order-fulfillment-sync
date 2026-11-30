// Offline tests for the payments sync: cost lookup, order totals and the refund rules.
// No Shopify, no Google. Run: node payments/test_payments.js
const assert = require('node:assert/strict');
const P = require('./payments_sync.js');

const COST_MAP = [
  { keyword: 'House Blend', variant: '12 oz', cost: 6.5, matchType: 'category', perUnit: true },
  { keyword: 'House Blend', variant: 'per gram', cost: 0.02, matchType: 'category', perUnit: false },
  { keyword: 'Cold Brew Can', variant: 'per unit', cost: 1.1, matchType: 'category', perUnit: true },
  { keyword: 'Mug', variant: '', cost: 4, matchType: 'category', perUnit: true },
];
const item = (title, variant_title, quantity = 1, price = '10.00') => ({ title, variant_title, quantity, price });
const order = (line_items, extra = {}) => ({ order_number: 1500, created_at: '2026-03-05T18:00:00Z', line_items, ...extra });

// cost lookup: exact variant first, then per gram, then per unit, and null when no rule fits
assert.deepEqual(P.lookupCost('House Blend Whole Bean', '12 oz', 1, 0, COST_MAP), { unitCost: 6.5, perUnit: true });
assert.deepEqual(P.lookupCost('House Blend Whole Bean', '1 lb', 1, 0, COST_MAP), { unitCost: 9.08, perUnit: true });
assert.deepEqual(P.lookupCost('Cold Brew Can', '6-pack', 1, 0, COST_MAP), { unitCost: 6.6, perUnit: true });
assert.deepEqual(P.lookupCost('Enamel Mug', 'Blue', 1, 0, COST_MAP), { unitCost: 4, perUnit: true });
assert.deepEqual(P.lookupCost('Gift Card', '$50', 1, 0, COST_MAP), { unitCost: 0, perUnit: true });
assert.equal(P.lookupCost('Pour-Over Kettle', '', 1, 0, COST_MAP), null);

// weights and pack counts read from variant text
assert.equal(P.parseWeightGrams('250 g'), 250);
assert.equal(P.parseWeightGrams('1/2 oz'), 14);
assert.equal(P.parseWeightGrams('5 lb'), 2268);
assert.equal(P.parseWeightGrams('Blue'), null);
assert.equal(P.parsePackCount('12 ct'), 12);

// order totals: unit costs joined with "/", flat fee added once, an unknown item is flagged, not guessed
let r = P.processOrder(order([item('House Blend Whole Bean', '12 oz', 2), item('Enamel Mug', 'Blue')]), COST_MAP);
assert.equal(r.unitCostStr, '$6.50/$4.00');
assert.equal(r.totalCost, '$19');                       // 2 x 6.50 + 4 + the $2 order fee
r = P.processOrder(order([item('Pour-Over Kettle', '')]), COST_MAP);
assert.match(r.unitCostStr, /^\?\(Pour-Over Kettle\)$/);
assert.equal(r.totalCost, '$0');                        // no fee on an order with no known cost
r = P.processOrder(order([item('House Blend Wholesale', '5 lb', 1)]), COST_MAP);
assert.equal(r.totalCost, '$45.36');                    // wholesale: no order fee

// refund rules
const START = new Date('2026-01-01T00:00:00-08:00').getTime();
const refund = (amount, note, when = '2026-03-10T00:00:00Z') =>
  ({ created_at: when, note, transactions: [{ kind: 'refund', status: 'success', amount: String(amount) }] });
const paid = (extra) => ({ financial_status: 'paid', total_price: '100.00', created_at: '2026-03-01T00:00:00Z', refunds: [], ...extra });

assert.equal(P.decideRule_(paid(), START), null);
assert.equal(P.decideRule_(paid({ cancelled_at: '2026-03-02T00:00:00Z' }), START).action, 'zero');
assert.equal(P.decideRule_(paid({ financial_status: 'refunded', refunds: [refund(100, 'customer changed mind')] }), START).label, 'Refund');
assert.equal(P.decideRule_(paid({ financial_status: 'refunded', refunds: [refund(100, 'Return received')] }), START).label, 'Return');
// a refused package was still shipped, so the supplier is still owed
assert.equal(P.decideRule_(paid({ financial_status: 'refunded', refunds: [refund(100, 'refused, return to sender')] }), START).action, 'keep');
// a discount given as a partial refund does not reduce what the supplier is owed
assert.equal(P.decideRule_(paid({ financial_status: 'partially_refunded', refunds: [refund(10, 'promo code applied late')] }), START).action, 'keep');
const part = P.decideRule_(paid({ financial_status: 'partially_refunded', refunds: [refund(25, 'one item missing')] }), START);
assert.deepEqual([part.action, part.fraction], ['prorate', 0.25]);
// refunds from before the rules started were settled by hand and are left alone
assert.equal(P.decideRule_(paid({ financial_status: 'refunded', refunds: [refund(100, '', '2025-12-01T00:00:00Z')] }), START), null);

assert.equal(P.moneyToNumber_('$1,250.50'), 1250.5);
console.log('payments tests passed');
