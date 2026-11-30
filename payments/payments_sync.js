// ============================================================
// PAYMENTS SHEET SYNC (supplier cost per order)
// ============================================================
// GitHub port of the Google Apps Script that was bound to the "Payments"
// sheet (syncShopifyOrders at 6 AM + applyRefundRules at 7 AM Pacific).
//
//   1. Appends one row per new Shopify order to the data tab:
//        A "Order #N" | B unit costs | C total supplier cost | D date
//      Costs come from the "Cost Map" tab; non-wholesale orders add a flat per-order fee.
//   2. Applies the refund / cancellation rules (2026-09-22) to column C,
//      with a label in E and the original cost kept in N.
//
// The refund and order-total logic below the "VERBATIM" line is copied unchanged
// from the Apps Script, so the numbers stay identical. Only the plumbing
// (Shopify fetch, Google Sheets access) was rewritten for Node. In this public copy
// the product-specific cost rules are replaced by a plain Cost Map lookup.
//
// MODE=verify  read-only: recompute every order Shopify still returns and
//              compare with what is already in the sheet. Writes nothing.
// MODE=sync    append new orders, then apply the refund rules.
// DRY_RUN=1    with MODE=sync: log what would be written, write nothing.
//
// Env: SHOPIFY_STORE, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET,
//      GOOGLE_SERVICE_ACCOUNT_JSON, PAYMENTS_SHEET_ID, and optionally
//      PAYMENTS_TAB, COST_MAP_TAB, START_ORDER_NUMBER, RULES_START, ORDER_FEE. Run with
//      TZ=America/Los_Angeles: dates use local time, like the Apps Script did.
// ============================================================

const crypto = require('crypto');

var CONFIG = {
  SHOPIFY_STORE: process.env.SHOPIFY_STORE,
  SHEET_ID: process.env.PAYMENTS_SHEET_ID,
  DATA_SHEET_NAME: process.env.PAYMENTS_TAB || 'Payments',
  COST_MAP_SHEET_NAME: process.env.COST_MAP_TAB || 'Cost Map',
  START_ORDER_NUMBER: parseInt(process.env.START_ORDER_NUMBER || '1001', 10),   // orders before this are not in the sheet
  ORDER_FEE: parseFloat(process.env.ORDER_FEE || '2')                            // flat supplier fee on a non-wholesale order
};
var RULES = {
  RULES_START: process.env.RULES_START || '2026-01-01T00:00:00-08:00',   // refunds before this were settled by hand
  COL_COST: 'C', COL_NOTE: 'E', COL_ORIG: 'N',
  MIN_ORDER: CONFIG.START_ORDER_NUMBER
};
const MODE = (process.env.MODE || 'verify').toLowerCase();
const DRY_RUN = /^(1|true|yes|on)$/i.test(process.env.DRY_RUN || '');
const API_VERSION = '2026-07';
const Logger = { log: (m) => console.log(m) };
const TAB = "'" + CONFIG.DATA_SHEET_NAME + "'";

// ---------------- Google Sheets (service account, no dependencies) ----------------
let _gToken = null;
async function googleToken() {
  if (_gToken) return _gToken;
  const sa = JSON.parse(process.env.GOOGLE_SERVICE_ACCOUNT_JSON);
  const now = Math.floor(Date.now() / 1000);
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
  const unsigned = b64({ alg: 'RS256', typ: 'JWT' }) + '.' + b64({
    iss: sa.client_email, scope: 'https://www.googleapis.com/auth/spreadsheets',
    aud: 'https://oauth2.googleapis.com/token', iat: now, exp: now + 3000 });
  const sig = crypto.createSign('RSA-SHA256').update(unsigned).sign(sa.private_key).toString('base64url');
  const r = await fetch('https://oauth2.googleapis.com/token', {
    method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: 'grant_type=' + encodeURIComponent('urn:ietf:params:oauth:grant-type:jwt-bearer') + '&assertion=' + unsigned + '.' + sig });
  const j = await r.json();
  if (!j.access_token) throw new Error('Google token error: ' + JSON.stringify(j).slice(0, 200));
  _gToken = j.access_token;
  return _gToken;
}
async function sheets(method, path, body) {
  const r = await fetch('https://sheets.googleapis.com/v4/spreadsheets/' + CONFIG.SHEET_ID + path, {
    method, headers: { authorization: 'Bearer ' + await googleToken(), 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined });
  const text = await r.text();
  if (!r.ok) throw new Error('Sheets ' + method + ' ' + path.split('?')[0] + ' -> ' + r.status + ': ' + text.slice(0, 300));
  return JSON.parse(text);
}
async function getValues(range, render) {
  const j = await sheets('GET', '/values/' + encodeURIComponent(range) + '?valueRenderOption=' + (render || 'UNFORMATTED_VALUE'));
  return j.values || [];
}
async function loadCostMap() {
  const data = await getValues("'" + CONFIG.COST_MAP_SHEET_NAME + "'!A:E");
  const costMap = [];
  for (let i = 1; i < data.length; i++) {
    const row = data[i];
    if ((row[0] === undefined || row[0] === '') && (row[1] === undefined || row[1] === '')) continue;
    costMap.push({
      keyword: String(row[0] || ''),
      variant: String(row[1] || ''),
      cost: parseFloat(row[2]) || 0,
      matchType: String(row[3] || 'category'),
      perUnit: String(row[4] || 'false').toLowerCase() === 'true'
    });
  }
  Logger.log('Loaded ' + costMap.length + ' cost rules');
  return costMap;
}

// ---------------- Shopify ----------------
async function getAccessToken() {
  const r = await fetch('https://' + CONFIG.SHOPIFY_STORE + '/admin/oauth/access_token', {
    method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ grant_type: 'client_credentials',
      client_id: process.env.SHOPIFY_CLIENT_ID, client_secret: process.env.SHOPIFY_CLIENT_SECRET }) });
  const j = await r.json();
  if (!j.access_token) throw new Error('Shopify token error: ' + JSON.stringify(j).slice(0, 200));
  return j.access_token;
}
async function fetchOrders(token, query) {
  let url = 'https://' + CONFIG.SHOPIFY_STORE + '/admin/api/' + API_VERSION + '/orders.json?limit=250&status=any&' + query;
  const out = [];
  for (let guard = 0; url && guard < 40; guard++) {
    const r = await fetch(url, { headers: { 'X-Shopify-Access-Token': token } });
    if (!r.ok) throw new Error('Shopify orders ' + r.status + ': ' + (await r.text()).slice(0, 200));
    out.push(...((await r.json()).orders || []));
    const next = (r.headers.get('link') || '').match(/<([^>]+)>;\s*rel="next"/);
    url = next ? next[1] : null;
  }
  return out;
}
const ORDER_FIELDS = 'fields=id,order_number,name,line_items,created_at,tags';
const RULE_FIELDS = 'fields=id,order_number,financial_status,cancelled_at,created_at,total_price,refunds';

// ---------------- sheet helpers ----------------
function orderRowIndex(colA) {
  const map = {};
  for (let i = 0; i < colA.length; i++) {
    const m = String((colA[i] || [])[0] || '').match(/Order\s*#\s*(\d+)/i);
    if (m) map[parseInt(m[1])] = i + 1;
  }
  return map;
}
function partsToNumbers(s) {
  return String(s === undefined ? '' : s).split('/').map((p) => moneyToNumber_(p));
}

// ---------------- 1. append new orders ----------------
async function syncShopifyOrders(token, costMap) {
  const colA = await getValues(TAB + '!A:A');
  const rows = orderRowIndex(colA);
  const nums = Object.keys(rows).map(Number);
  const lastOrderNum = nums.length ? Math.max(...nums) : 0;
  const sinceOrderNum = Math.max(lastOrderNum, CONFIG.START_ORDER_NUMBER - 1);
  Logger.log('Last order in sheet: #' + sinceOrderNum);
  const orders = (await fetchOrders(token, 'order=created_at+asc&' + ORDER_FIELDS))
    .filter((o) => o.order_number > sinceOrderNum)
    .sort((a, b) => a.order_number - b.order_number);
  Logger.log('Found ' + orders.length + ' new orders to process');
  if (!orders.length) return 0;
  const values = orders.map((o) => {
    const r = processOrder(o, costMap);
    Logger.log((DRY_RUN ? '[DRY RUN] ' : '') + 'Order #' + o.order_number + ': ' + r.unitCostStr + ' | ' + r.totalCost + ' | ' + r.date);
    return ['Order #' + o.order_number, r.unitCostStr, r.totalCost, r.date];
  });
  if (!DRY_RUN) {
    // Explicit rows right under the last order row: values.append could land
    // below unrelated content elsewhere on the tab.
    const start = (rows[lastOrderNum] || colA.length) + 1;
    await sheets('PUT', '/values/' + encodeURIComponent(TAB + '!A' + start + ':D' + (start + values.length - 1)) +
      '?valueInputOption=USER_ENTERED', { values });
  }
  Logger.log((DRY_RUN ? 'Would add ' : 'Added ') + values.length + ' new order rows.');
  return values.length;
}

// ---------------- 2. refund / cancellation rules ----------------
async function applyRefundRules(token) {
  const grid = await getValues(TAB + '!A:N');
  const rowByOrder = orderRowIndex(grid);
  const orders = await fetchOrders(token, 'updated_at_min=' + encodeURIComponent(RULES.RULES_START) + '&' + RULE_FIELDS);
  const startMs = new Date(RULES.RULES_START).getTime();
  const data = [];
  let changes = 0;
  for (const o of orders) {
    const num = o.order_number;
    if (num < RULES.MIN_ORDER) continue;
    const row = rowByOrder[num];
    if (!row) continue;
    const decision = decideRule_(o, startMs);
    if (!decision || decision.action === 'keep') continue;
    const cells = grid[row - 1] || [];
    const costVal = cells[2], noteVal = cells[4], origVal = cells[13];
    const current = moneyToNumber_(costVal === undefined ? '' : costVal);
    let orig = moneyToNumber_(origVal === undefined ? '' : origVal);
    const origEmpty = origVal === undefined || origVal === '';
    if (isNaN(orig) || origEmpty) orig = current;
    let newCost = current;
    if (decision.action === 'zero') newCost = 0;
    else if (decision.action === 'prorate') newCost = Math.round(orig * (1 - decision.fraction) * 100) / 100;
    const existingNote = String(noteVal || '').trim();
    let newNote = existingNote;
    if (existingNote.indexOf(decision.label) === -1) newNote = existingNote ? existingNote + ' / ' + decision.label : decision.label;
    const costChanged = Math.abs(newCost - current) > 0.005;
    const noteChanged = newNote !== existingNote;
    if (!costChanged && !noteChanged) continue;
    Logger.log((DRY_RUN ? '[DRY RUN] ' : '') + 'Order #' + num + ' row ' + row + ': ' + decision.why +
      ' -> C ' + current + ' => ' + newCost + ', E "' + newNote + '"');
    changes++;
    if (origEmpty) data.push({ range: TAB + '!' + RULES.COL_ORIG + row, values: [[orig]] });
    if (costChanged) data.push({ range: TAB + '!' + RULES.COL_COST + row, values: [[newCost]] });
    if (noteChanged) data.push({ range: TAB + '!' + RULES.COL_NOTE + row, values: [[newNote]] });
  }
  if (data.length && !DRY_RUN) await sheets('POST', '/values:batchUpdate', { valueInputOption: 'USER_ENTERED', data });
  Logger.log('applyRefundRules: ' + orders.length + ' orders checked, ' + changes + ' change(s)' + (DRY_RUN ? ' (dry run, nothing written)' : ''));
}

// ---------------- verify (read-only) ----------------
async function verify(token, costMap) {
  const fmt = await getValues(TAB + '!A:N', 'FORMATTED_VALUE');
  const raw = await getValues(TAB + '!A:N', 'UNFORMATTED_VALUE');
  const rowByOrder = orderRowIndex(fmt);
  const orders = (await fetchOrders(token, 'order=created_at+asc&' + ORDER_FIELDS))
    .sort((a, b) => a.order_number - b.order_number);
  let checked = 0, okAll = 0, badCost = 0, badTotal = 0, badDate = 0, missing = 0;
  for (const o of orders) {
    const row = rowByOrder[o.order_number];
    if (!row) { missing++; continue; }
    checked++;
    const r = processOrder(o, costMap);
    const f = fmt[row - 1] || [], u = raw[row - 1] || [];
    const a = partsToNumbers(r.unitCostStr), b = partsToNumbers(f[1]);
    const costOk = a.length === b.length && a.every((x, i) => Math.abs(x - b[i]) < 0.005 || (isNaN(x) && isNaN(b[i])));
    // the refund rules overwrite C and park the original in N
    const sheetTotal = moneyToNumber_(u[13] !== undefined && u[13] !== '' ? u[13] : (u[2] === undefined ? '' : u[2]));
    const totalOk = Math.abs(moneyToNumber_(r.totalCost) - sheetTotal) < 0.005;
    const dateOk = String(f[3] || '').trim() === r.date;
    if (costOk && totalOk && dateOk) { okAll++; continue; }
    if (!costOk) badCost++;
    if (!totalOk) badTotal++;
    if (!dateOk) badDate++;
    Logger.log('DIFF #' + o.order_number + ': github [' + r.unitCostStr + ' | ' + r.totalCost + ' | ' + r.date +
      '] sheet [' + (f[1] || '') + ' | ' + sheetTotal + ' | ' + (f[3] || '') + ']');
  }
  Logger.log('VERIFY: ' + orders.length + ' orders from Shopify (#' + (orders[0] || {}).order_number + ' to #' +
    (orders[orders.length - 1] || {}).order_number + '), ' + checked + ' found in the sheet, ' + okAll + ' identical, ' +
    (checked - okAll) + ' different (unit costs ' + badCost + ', total ' + badTotal + ', date ' + badDate + '), ' +
    missing + ' not in the sheet yet');
}

async function main() {
  for (const k of ['SHOPIFY_STORE', 'SHOPIFY_CLIENT_ID', 'SHOPIFY_CLIENT_SECRET', 'GOOGLE_SERVICE_ACCOUNT_JSON', 'PAYMENTS_SHEET_ID']) {
    if (!process.env[k]) throw new Error('missing env ' + k);
  }
  Logger.log('mode=' + MODE + (DRY_RUN ? ' (dry run)' : '') + ' tz=' + (process.env.TZ || 'system'));
  const token = await getAccessToken();
  const costMap = await loadCostMap();
  if (MODE === 'verify') return verify(token, costMap);
  await syncShopifyOrders(token, costMap);
  await applyRefundRules(token);
}

if (require.main === module) {
  main().catch((e) => { console.error('FAILED: ' + e.message); process.exit(1); });
}

// ============================================================
// VERBATIM from the Apps Script (do not "tidy": the sheet's numbers depend on it)
// ============================================================

function processOrder(order, costMap) {
  var lineItems = order.line_items || [];
  var unitCosts = [];
  var isWholesale = false;
  var totalUnitCost = 0;

  for (var i = 0; i < lineItems.length; i++) {
    var item = lineItems[i];
    var title = item.title || '';
    var variant = item.variant_title || '';
    var qty = item.quantity || 1;
    var price = parseFloat(item.price) || 0;

    // Check if wholesale (by title keyword OR by a bulk variant size)
    var tl = title.toLowerCase();
    var vl = variant.toLowerCase();
    if (tl.indexOf('wholesale') !== -1 || /\b\d+\s*lb\b/.test(vl)) {
      isWholesale = true;
    }

    // Look up supplier cost
    var cost = lookupCost(title, variant, qty, price, costMap);

    if (cost !== null) {
      if (cost.perUnit) {
        unitCosts.push('$' + cost.unitCost.toFixed(2));
        totalUnitCost += cost.unitCost * qty;
      } else {
        unitCosts.push('$' + cost.unitCost);
        totalUnitCost += cost.unitCost * qty;
      }
    } else {
      unitCosts.push('?(' + title.substring(0, 30) + ')');
    }
  }

  var unitCostStr = unitCosts.join('/');
  unitCostStr = unitCostStr.replace(/\$/g, '$');

  // Calculate total: sum of costs + the flat order fee (unless wholesale)
  var fee = 0;
  if (!isWholesale && totalUnitCost > 0) {
    fee = CONFIG.ORDER_FEE;
  }
  var totalCost = totalUnitCost + fee;

  var totalStr = '$' + totalCost.toFixed(0);
  if (totalCost !== Math.floor(totalCost)) {
    totalStr = '$' + totalCost.toFixed(2);
  }

  var dateStr = formatDate(order.created_at);

  return {
    unitCostStr: unitCostStr,
    totalCost: totalStr,
    date: dateStr
  };
}

// --- Normalize Unicode fractions and variant text ---
function normalizeVariant(text) {
  return text
    .replace(/¼/g, '1/4')
    .replace(/½/g, '1/2')
    .replace(/⅛/g, '1/8')
    .replace(/⅓/g, '1/3')
    .replace(/⅔/g, '2/3')
    .replace(/¾/g, '3/4')
    .replace(/(\d)\s*(g|oz|lb|ib)\b/gi, '$1 $2')
    .replace(/\bib\b/gi, 'lb');   // "Ib" (capital i) typed for "lb" in a variant name
}

// --- Parse weight in grams from variant text ---
function parseWeightGrams(variantText) {
  var text = normalizeVariant(variantText.toLowerCase());

  // Match "Xg" or "X g" patterns (e.g., "250 g", "14g", "1000 g")
  var gMatch = text.match(/(\d+)\s*g\b/);
  if (gMatch) return parseInt(gMatch[1]);

  // Match parenthetical grams like "1 oz (28g)"
  var parenMatch = text.match(/\((\d+)\s*g\)/);
  if (parenMatch) return parseInt(parenMatch[1]);

  // Match oz patterns
  if (text.indexOf('1/8') !== -1) return 3.5;
  if (text.indexOf('1/4') !== -1 && text.indexOf('oz') !== -1) return 7;
  if (text.indexOf('1/2') !== -1 && text.indexOf('oz') !== -1) return 14;
  if (text.indexOf('2 oz') !== -1 || text.indexOf('2oz') !== -1) return 56;
  if (text.indexOf('4 oz') !== -1 || text.indexOf('4oz') !== -1) return 112;
  if (text.indexOf('1 oz') !== -1 || text.indexOf('1oz') !== -1) return 28;

  // Match lb patterns
  if (text.indexOf('5 lb') !== -1 || text.indexOf('5 ib') !== -1) return 2268;
  if (text.indexOf('1/2 lb') !== -1 || text.indexOf('1/2 ib') !== -1) return 227;
  if (text.indexOf('1 lb') !== -1 || text.indexOf('1 ib') !== -1) return 454;

  return null;
}

// --- Supplier cost of one line item, from the Cost Map tab ---
// Each rule: keyword (must appear in the product title), variant, cost, matchType, perUnit.
//   variant "per gram"   cost x the weight parsed from the variant ("1 lb", "250 g", "1/2 oz")
//   variant "per unit"   cost x the pack count parsed from the variant ("5-pack", "12 ct")
//   any other variant    a fixed cost for that exact variant text; empty matches every variant
// The first matching rule wins, exact variants before the per-gram and per-unit rules, so the
// order of rows in the sheet is the order of precedence. No rule means null: the row shows
// "?(title)" and a person adds the missing rule to the Cost Map.
// (The production version also carries several hundred lines of product-specific rules and the
// supplier's price tables. They are business data, not logic, and are left out of this copy.)
function lookupCost(title, variant, qty, sellingPrice, costMap) {
  var titleLower = (title || '').toLowerCase();
  var variantLower = normalizeVariant((variant || '').toLowerCase());
  if (titleLower.indexOf('gift card') >= 0) return { unitCost: 0, perUnit: true };
  var rules = costMap.filter(function (r) { return r.keyword && titleLower.indexOf(r.keyword.toLowerCase()) >= 0; });
  var i, r, v;
  for (i = 0; i < rules.length; i++) {
    r = rules[i];
    v = normalizeVariant(r.variant.toLowerCase());
    if (v === 'per gram' || v === 'per unit') continue;
    if (v === '' || variantLower.indexOf(v) >= 0) return { unitCost: r.cost, perUnit: r.perUnit };
  }
  for (i = 0; i < rules.length; i++) {
    r = rules[i];
    v = r.variant.toLowerCase();
    if (v === 'per gram') {
      var grams = parseWeightGrams(variantLower) || parseWeightGrams(titleLower);
      if (grams) return { unitCost: Math.round(r.cost * grams * 100) / 100, perUnit: true };
    }
    if (v === 'per unit') return { unitCost: Math.round(r.cost * parsePackCount(variantLower) * 100) / 100, perUnit: true };
  }
  return null;
}

function parsePackCount(variantText) {
  var m = variantText.match(/(\d+)\s*-?\s*pack/i) ||
          variantText.match(/(\d+)\s*ct\b/i) ||
          variantText.match(/(\d+)\s*count/i) ||
          variantText.match(/(\d+)\s*x\s/i);
  if (m) return parseInt(m[1], 10);
  return 1;
}

// --- Format date from ISO string to "Mon DD" ---
function formatDate(isoStr) {
  var d = new Date(isoStr);
  var months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  return months[d.getMonth()] + ' ' + d.getDate();
}

// Decide what to do with one Shopify order. Returns null when nothing applies.
function decideRule_(o, startMs) {
  var status = String(o.financial_status || '').toLowerCase();
  var total = parseFloat(o.total_price) || 0;
  var refunds = o.refunds || [];

  // ---- cancelled / never paid ----
  var cancelledMs = o.cancelled_at ? new Date(o.cancelled_at).getTime() : 0;
  var neverPaid = (status === 'pending' || status === 'authorized' || status === 'voided') &&
                  (Date.now() - new Date(o.created_at).getTime()) > 7 * 86400000;
  if ((cancelledMs && cancelledMs >= startMs) || (status === 'voided' && cancelledMs >= startMs) ||
      (neverPaid && new Date(o.created_at).getTime() >= startMs)) {
    return { action: 'zero', label: 'Cancelled order', why: 'cancelled/never paid' };
  }

  // ---- refunds (only ones on/after RULES_START) ----
  var refundedTotal = 0, recent = false, notes = [];
  for (var i = 0; i < refunds.length; i++) {
    var r = refunds[i];
    var amt = 0;
    var tx = r.transactions || [];
    for (var t = 0; t < tx.length; t++) {
      if (tx[t].kind === 'refund' && tx[t].status === 'success') amt += parseFloat(tx[t].amount) || 0;
    }
    refundedTotal += amt;
    if (new Date(r.created_at).getTime() >= startMs) recent = true;
    if (r.note) notes.push(String(r.note).toLowerCase());
  }
  if (!recent || refundedTotal <= 0) return null;
  var note = notes.join(' | ');

  if (status === 'refunded' || (total > 0 && refundedTotal >= total - 0.01)) {
    if (/refus|return to sender|\brts\b|returned to sender/.test(note)) {
      return { action: 'keep', label: '', why: 'refused package - supplier still paid' };
    }
    if (/\breturn/.test(note)) return { action: 'zero', label: 'Return', why: 'customer return' };
    return { action: 'zero', label: 'Refund', why: 'full refund' };
  }

  if (status === 'partially_refunded' || refundedTotal > 0) {
    if (/discount|veteran|coupon|promo|price match/.test(note)) {
      return { action: 'keep', label: '', why: 'discount processed as refund - no deduction' };
    }
    var fraction = total > 0 ? Math.min(1, refundedTotal / total) : 0;
    return { action: 'prorate', fraction: fraction, label: 'Partial refund',
             why: 'partial refund $' + refundedTotal.toFixed(2) + ' of $' + total.toFixed(2) };
  }
  return null;
}

function moneyToNumber_(v) {
  if (typeof v === 'number') return v;
  var n = parseFloat(String(v).replace(/[$,\s]/g, ''));
  return isNaN(n) ? NaN : n;
}

module.exports = { processOrder, lookupCost, decideRule_, moneyToNumber_, formatDate, parseWeightGrams, parsePackCount };
