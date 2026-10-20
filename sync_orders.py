"""Shopify -> Google Sheets order-fulfillment sync (dual-target).

INTERNAL sheet (Order Operations Tracker / VA master) — SLIM LAYOUT (Mike,
2026-08-13), same columns on every tab:
A Order # | B Order Date | C Customer Name | D Email | E Product Type
F Order Value | G Fulfillment Status | H Fulfillment Date
I Tracking Number | J Carrier | K Processing Time | L SLA Status
M Review Status | N+ free notes (VA-owned, carried along untouched)
THREE TABS, rows MOVED IN PLACE so the VA's manual columns survive (Mike,
2026-09-18):
  Orders_Master   = not yet shipped (no carrier scan / override). The only
                    tab that is ever colored red/yellow.
  In_Transit      = carrier has it, not delivered yet.
  Shipped_Archive = delivered, refunded/cancelled (grey), pre-tracking, or
                    shipped TRANSIT_MAX_DAYS+ ago with no delivery scan.
The legacy 'Archive' tab is renamed to Shipped_Archive on first run and its
rows (which had drifted one column to the right) are shifted back.
Retired columns (Review Rating, Issue Flag, Action Required, Owner, Notes,
Customer Type, Order Risk Level, Refund Issued) are deleted by a one-time
header-driven migration. G/H are SCAN-BASED for orders on/after ACTIVE_SINCE:
"Fulfilled" only once the carrier scans (fixes the VA revert bug); a real
scan or a Manual_Overrides row overrides manual edits ('scan wins').

SUPPLIER sheet — THREE TABS, all FULLY REBUILT each run (Mike, 2026-09-16):
  Orders_Master   = not yet shipped (no carrier scan). The only tab that is
                    ever colored red/yellow.
  In_Transit      = carrier has it (scan / manual override), not delivered.
  Shipped_Archive = delivered, refunded (grey), pre-tracking, legacy rows.
Columns on all three (A-M):
A Order # | B Order Date | C Customer Name | D Products
E Fulfillment Status | F Tracking Number | G Carrier | H Shipment Status
I Shipped Date | J Delivered Date | K Processing (Biz Days) | L SLA Status
M Priority ("HIGH — $X" when order total > PRIORITY_THRESHOLD; row bolded)

A fourth tab, Manual_Overrides, is HUMAN-OWNED and never rewritten by the
sync. Shopify often never receives the USPS scan for a label (or the
supplier ships with a label that was never attached to the Shopify order),
so a row there — Order #, Shipped Date, Tracking Number, Carrier, Delivered
Date, Note — is the way to tell the tracker the truth. A real Shopify scan
still wins when it is earlier. The tab exists on BOTH sheets (created if
missing); rows from both are merged, and the supplier email
(notify_supplier.py) honors them too.

Optional USPS direct tracking: when USPS_CLIENT_ID / USPS_CLIENT_SECRET are
set (developers.usps.com app with the Tracking API enabled), every label
that Shopify still shows as unscanned is checked against USPS itself, so a
package USPS accepted but Shopify never heard about flips to shipped
automatically. Without the secrets this is skipped silently.

Everywhere, Fulfilled/Shipped is SCAN-BASED (Mike's rule): a printed label
stays "Unfulfilled"; Shopify's own label-based fulfillment status is
deliberately ignored.

COLORS (Mike, 2026-09-16 — highlight problems only):
  no color = fine (on time pending, shipped, in transit, delivered)
  yellow   = 2-3 business days old, not shipped (approaching delay)
  red      = >3 business days old, not shipped (LATE)
  grey     = refunded / cancelled (archive tab only)
  orange   = VA sheet In_Transit only: USPS reported a delivery problem
             (attempted delivery / failure / delayed) — read from the
             fulfillment's tracking events; Carrier cell says what and when,
             and a NEW problem emails ALERT_TO (support@) once.
Bold rows = order total > PRIORITY_THRESHOLD. SLA text keeps history
("Shipped Late (4 bd)") without coloring it. Stale conditional-format rules
left in the sheet by hand are deleted on every rebuild so they can't fight
the script's colors.

Orders older than the API token's 60-day order window can't be re-fetched;
their existing sheet rows are carried forward. Read-only against Shopify.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

STORE = os.environ["SHOPIFY_STORE"]
SHEET_ID_INTERNAL = os.environ.get("SHEET_ID_INTERNAL", "")
SHEET_ID_SUPPLIER = os.environ.get("SHEET_ID_SUPPLIER", "")
TAB = os.environ.get("SHEET_TAB", "Orders_Master")
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "5") or "5")
SUPPLIER_SINCE = os.environ.get("SUPPLIER_SINCE", "2026-05-26")
ARCHIVE_TAB = os.environ.get("ARCHIVE_TAB", "Shipped_Archive")
IN_TRANSIT_TAB = os.environ.get("IN_TRANSIT_TAB", "In_Transit")
OVERRIDES_TAB = os.environ.get("OVERRIDES_TAB", "Manual_Overrides")
PRIORITY_THRESHOLD = float(os.environ.get("PRIORITY_THRESHOLD", "500") or "500")
# A shipped row with no delivery scan leaves In_Transit for the archive after
# this many days (USPS domestic is delivered long before then).
TRANSIT_MAX_DAYS = int(os.environ.get("TRANSIT_MAX_DAYS", "21") or "21")
# Orders placed before this date predate the new tracking system (Mike's call,
# 2026-08-07): they are auto-archived whatever their status, and the supplier
# email ignores them.
ACTIVE_SINCE = os.environ.get("ACTIVE_SINCE") or "2026-07-28"
ACTIVE_SINCE_DATE = datetime.strptime(ACTIVE_SINCE, "%Y-%m-%d").date()

# Optional direct USPS tracking (developers.usps.com, Tracking API v3).
USPS_CLIENT_ID = os.environ.get("USPS_CLIENT_ID", "").strip()
USPS_CLIENT_SECRET = os.environ.get("USPS_CLIENT_SECRET", "").strip()
USPS_API = os.environ.get("USPS_API", "https://apis.usps.com")

LOCAL_TZ = ZoneInfo(os.environ.get("LOCAL_TZ") or "America/Los_Angeles")
STORE_NAME = os.environ.get("STORE_NAME") or "Acme Store"
SLA_SHIP_WITHIN_BD = 2     # on time = first carrier scan within 2 business days
LATE_AFTER_BD = 3          # more than 3 business days with no scan = LATE

# Pinned Admin API version — bump each year before it leaves Shopify's
# 12-month support window (2026-07 is supported until July 2027).
API = f"https://{STORE}/admin/api/2026-07/graphql.json"

# Transient-error resilience (runs #183/185/187/192/198 all died on one-off
# Google 503s; same class of risk exists on the Shopify side):
# - SESSION retries Shopify POSTs on 429/5xx with exponential backoff.
# - gspread uses BackOffHTTPClient (see main()) so every Sheets call retries
#   on 408/429/5xx instead of killing the run.
SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(
    total=5, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["POST", "GET"], raise_on_status=False)))

# Fulfillment displayStatus buckets
MOVING = {
    "IN_TRANSIT": "In Transit",
    "OUT_FOR_DELIVERY": "Out for Delivery",
    "ATTEMPTED_DELIVERY": "Attempted Delivery",
    "DELIVERED": "Delivered",
    "PICKED_UP": "Picked Up",
    "DELAYED": "Delayed (carrier)",
    "FAILURE": "Delivery Failure",
    "NOT_DELIVERED": "Not Delivered",
}
LABEL_ONLY = {
    "CONFIRMED": "Label Printed",
    "LABEL_PRINTED": "Label Printed",
    "LABEL_PURCHASED": "Label Printed",
    "SUBMITTED": "Label Printed",
    "FULFILLED": "Label Printed",
    "MARKED_AS_FULFILLED": "Marked Fulfilled (no tracking)",
}

COLORS = {
    "white":  {"red": 1.0, "green": 1.0, "blue": 1.0},
    "yellow": {"red": 1.0, "green": 0.945, "blue": 0.463},   # approaching delay
    "red":    {"red": 1.0, "green": 0.30, "blue": 0.30},     # LATE
    "orange": {"red": 1.0, "green": 0.70, "blue": 0.35},     # carrier delivery problem
    "grey":   {"red": 0.85, "green": 0.85, "blue": 0.85},    # refunded / cancelled
    "header": {"red": 0.15, "green": 0.20, "blue": 0.22},
}

# Carrier delivery problems (Shopify fulfillment event / displayStatus ->
# text shown in the VA sheet's Carrier cell). The package is scanned and
# moving, so these are NOT a supplier problem — the customer must be
# contacted (redelivery / pickup) before USPS returns the package.
EXCEPTION_STATUSES = {
    "ATTEMPTED_DELIVERY": "ATTEMPTED DELIVERY",
    "FAILURE": "DELIVERY FAILURE",
    "NOT_DELIVERED": "NOT DELIVERED",
    "DELAYED": "DELAYED",
}
EXCEPTION_ADVICE = {
    "ATTEMPTED DELIVERY": ("USPS tried to deliver and could not (nobody home / no access / notice "
                           "left). Contact the customer: they can schedule a redelivery or pick it "
                           "up at their post office. USPS sends it back to us after ~15 days."),
    "DELIVERY FAILURE": ("USPS could not deliver (bad address, refused, or being returned). "
                         "Contact the customer to confirm the address and watch for a return."),
    "NOT DELIVERED": ("USPS reports the package was not delivered. Contact the customer and "
                      "check the tracking page for the reason."),
    "DELAYED": "USPS says the package is delayed. No action yet — check again tomorrow.",
}

# Delivery-problem email (sent from the sync when a NEW problem appears).
SMTP_HOST = os.environ.get("SMTP_HOST") or "smtp.example.com"
MAIL_USER = os.environ.get("MAIL_USER", "").strip()
MAIL_PASS = os.environ.get("MAIL_PASS", "").strip()
ALERT_TO = [a.strip() for a in (os.environ.get("ALERT_TO") or "support@example.com").split(",")
            if a.strip()]
ALERT_CC = [a.strip() for a in (os.environ.get("ALERT_CC") or "").split(",") if a.strip()]
INTERNAL_SHEET_URL = (f"https://docs.google.com/spreadsheets/d/{SHEET_ID_INTERNAL}/edit"
                      if SHEET_ID_INTERNAL else "")

SUPPLIER_HEADERS = ["Order #", "Order Date", "Customer Name", "Products",
                    "Fulfillment Status", "Tracking Number", "Carrier",
                    "Shipment Status", "Shipped Date", "Delivered Date",
                    "Processing (Biz Days)", "SLA Status", "Priority"]
SUPPLIER_NCOLS = len(SUPPLIER_HEADERS)

OVERRIDE_HEADERS = ["Order #", "Shipped Date", "Tracking Number", "Carrier",
                    "Delivered Date", "Note"]
OVERRIDE_NOTE = (
    "MANUAL OVERRIDES — this tab is yours; the sync never rewrites it.\n"
    "Use it when a package shipped but Shopify never got the USPS scan, or "
    "the supplier shipped with a label that isn't on the Shopify order.\n"
    "One row per order. Order # like #1001. Dates as M/D/YYYY.\n"
    "- Shipped Date  -> order counts as shipped that day (moves to In_Transit, "
    "no longer red/yellow, drops off the supplier email).\n"
    "- Tracking Number / Carrier -> shown on the row if Shopify has none.\n"
    "- Delivered Date -> row moves to Shipped_Archive.\n"
    "A real carrier scan in Shopify still wins if it is earlier. "
    "Takes effect on the next sync (every 2 hours).")


def resolve_token():
    """Static admin token if provided, else OAuth client-credentials grant
    (Dev Dashboard app; token valid 24h, fetched fresh every run)."""
    if os.environ.get("SHOPIFY_ADMIN_TOKEN"):
        return os.environ["SHOPIFY_ADMIN_TOKEN"]
    r = SESSION.post(
        f"https://{STORE}/admin/oauth/access_token",
        data={"grant_type": "client_credentials",
              "client_id": os.environ["SHOPIFY_CLIENT_ID"],
              "client_secret": os.environ["SHOPIFY_CLIENT_SECRET"]},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Token exchange failed {r.status_code}: {r.text[:500]}")
    return r.json()["access_token"]


HEADERS = {"X-Shopify-Access-Token": resolve_token(), "Content-Type": "application/json"}

QUERY = """
query($q: String!, $cursor: String) {
  orders(first: 50, query: $q, sortKey: CREATED_AT, reverse: true, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes {
      name email createdAt updatedAt cancelledAt
      displayFulfillmentStatus displayFinancialStatus
      totalPriceSet { shopMoney { amount } }
      customer { displayName numberOfOrders }
      lineItems(first: 20) { nodes { title quantity variantTitle } }
      fulfillments {
        createdAt updatedAt inTransitAt deliveredAt displayStatus
        trackingInfo { number company }
        events(first: 8, sortKey: HAPPENED_AT, reverse: true) {
          nodes { status happenedAt message }
        }
      }
      refunds { id }
    }
  }
}
"""


def fetch_orders():
    """One fetch covering the supplier backfill window. Paid + refunded so
    refunded rows keep showing the truth instead of silently vanishing."""
    q = (f"created_at:>={SUPPLIER_SINCE} AND "
         "(financial_status:paid OR financial_status:partially_refunded"
         " OR financial_status:refunded)")
    orders, cursor = [], None
    while True:
        r = SESSION.post(API, headers=HEADERS,
                         json={"query": QUERY, "variables": {"q": q, "cursor": cursor}},
                         timeout=60)
        r.raise_for_status()
        data = r.json()
        if "errors" in data:
            raise RuntimeError(json.dumps(data["errors"]))
        block = data["data"]["orders"]
        orders += block["nodes"]
        if not block["pageInfo"]["hasNextPage"]:
            return orders
        cursor = block["pageInfo"]["endCursor"]


def local_date(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(LOCAL_TZ).date()


def fmt_date(d):
    return f"{d.month}/{d.day}/{d.year}" if d else ""


def parse_sheet_date(s):
    s = (s or "").strip() if isinstance(s, str) else s
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def business_days(start, end):
    """Weekdays in (start, end] — matches NETWORKDAYS(start,end)-1 behavior."""
    if not start or not end or end <= start:
        return 0
    count, cur = 0, start
    while cur < end:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            count += 1
    return count


def fmt_item(li):
    """'(qty) variant clean-title', e.g. '(20) Large Product A'."""
    title = li["title"].split("—")[0].split("|")[0].strip()
    variant = li.get("variantTitle") or ""
    qty = li["quantity"]
    if variant and variant != "Default Title":
        return f"({qty}) {variant} {title}"
    return f"({qty}) {title}"


def norm_order_name(s):
    """'1001', '#1001', ' #1001 ' -> '#1001'."""
    s = str(s or "").strip()
    if not s:
        return ""
    digits = "".join(ch for ch in s if ch.isdigit())
    return f"#{digits}" if digits and s.lstrip("#").strip() == digits else s


# --------------------------------------------------------------------------
# Google Sheets client (shared by the sync and the supplier email)
# --------------------------------------------------------------------------

_CLIENT = None


def gspread_client():
    """gspread client from GOOGLE_SERVICE_ACCOUNT_JSON, or None when the
    secret isn't present (e.g. a workflow that only emails)."""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    if not raw.strip():
        return None
    creds = Credentials.from_service_account_info(
        json.loads(raw), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    # BackOffHTTPClient retries transient Sheets errors (408/429/5xx) with
    # exponential backoff instead of failing the whole run on one 503.
    _CLIENT = gspread.authorize(creds, http_client=gspread.BackOffHTTPClient)
    return _CLIENT


# --------------------------------------------------------------------------
# Manual overrides (human-owned tab; the sync never rewrites it)
# --------------------------------------------------------------------------

OVERRIDES = None  # order name -> dict(shipped_at, delivered_at, tracking, carrier, note)


def _ensure_overrides_tab(book):
    try:
        return book.worksheet(OVERRIDES_TAB)
    except gspread.WorksheetNotFound:
        pass
    ws = book.add_worksheet(title=OVERRIDES_TAB, rows=300, cols=len(OVERRIDE_HEADERS))
    ws.update(values=[OVERRIDE_HEADERS], range_name="A1", value_input_option="RAW")
    ws.batch_format([{
        "range": f"A1:{gspread.utils.rowcol_to_a1(1, len(OVERRIDE_HEADERS))}",
        "format": {"backgroundColor": COLORS["header"],
                   "textFormat": {"bold": True,
                                  "foregroundColor": {"red": 1, "green": 1, "blue": 1}}},
    }])
    ws.freeze(rows=1)
    try:
        ws.update_note("A1", OVERRIDE_NOTE)
    except Exception:
        pass
    print(f"Created {OVERRIDES_TAB} tab in {book.title}")
    return ws


def load_overrides(client=None):
    """Read Manual_Overrides from the supplier sheet (created if missing) and,
    if present, from the internal sheet. Later rows win on duplicates."""
    global OVERRIDES
    if OVERRIDES is not None:
        return OVERRIDES
    OVERRIDES = {}
    client = client or gspread_client()
    if client is None:
        return OVERRIDES
    for sheet_id in (SHEET_ID_SUPPLIER, SHEET_ID_INTERNAL):
        if not sheet_id:
            continue
        try:
            book = client.open_by_key(sheet_id)
            ws = _ensure_overrides_tab(book)
            rows = ws.get_all_values()[1:]
        except Exception as e:  # overrides are a convenience; never kill the run
            print(f"WARN: could not read {OVERRIDES_TAB} from {sheet_id}: {e}")
            continue
        for row in rows:
            row = [str(x).strip() for x in row] + [""] * len(OVERRIDE_HEADERS)
            name = norm_order_name(row[0])
            if not name.startswith("#"):
                continue
            ov = {"shipped_at": parse_sheet_date(row[1]),
                  "tracking": row[2], "carrier": row[3],
                  "delivered_at": parse_sheet_date(row[4]), "note": row[5]}
            if ov["delivered_at"] and not ov["shipped_at"]:
                ov["shipped_at"] = ov["delivered_at"]
            if not (ov["shipped_at"] or ov["tracking"]):
                continue  # nothing actionable on this row
            OVERRIDES[name] = ov
    if OVERRIDES:
        print(f"Loaded {len(OVERRIDES)} manual override(s): "
              + ", ".join(sorted(OVERRIDES, key=order_num)))
    return OVERRIDES


# --------------------------------------------------------------------------
# Optional direct USPS tracking (fills the gap when Shopify never gets the scan)
# --------------------------------------------------------------------------

USPS_CACHE = {}       # tracking number -> (shipped_at, delivered_at, label) | None
_USPS_TOKEN = None
_USPS_DISABLED = False
_USPS_PRESHIP = ("label created", "pre-shipment", "preshipment", "awaiting item",
                 "shipping label", "shipment received, package acceptance pending")


def _usps_token():
    global _USPS_TOKEN, _USPS_DISABLED
    if _USPS_TOKEN or _USPS_DISABLED:
        return _USPS_TOKEN
    try:
        r = SESSION.post(f"{USPS_API}/oauth2/v3/token", timeout=30,
                         json={"client_id": USPS_CLIENT_ID,
                               "client_secret": USPS_CLIENT_SECRET,
                               "grant_type": "client_credentials"})
        if r.status_code != 200:
            raise RuntimeError(f"{r.status_code}: {r.text[:200]}")
        _USPS_TOKEN = r.json()["access_token"]
    except Exception as e:
        print(f"WARN: USPS token failed, direct tracking disabled this run: {e}")
        _USPS_DISABLED = True
    return _USPS_TOKEN


def _usps_ts(s):
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(LOCAL_TZ).date()


def usps_lookup(number):
    """(shipped_at, delivered_at, status_label) from USPS Tracking v3, or
    None when unavailable. Cached per run; any error just means 'unknown'."""
    if not (USPS_CLIENT_ID and USPS_CLIENT_SECRET) or not number:
        return None
    if number in USPS_CACHE:
        return USPS_CACHE[number]
    token = _usps_token()
    if not token:
        return None
    result = None
    try:
        r = SESSION.get(f"{USPS_API}/tracking/v3/tracking/{number}",
                        params={"expand": "DETAIL"}, timeout=30,
                        headers={"Authorization": f"Bearer {token}",
                                 "Accept": "application/json"})
        if r.status_code == 200:
            data = r.json()
            events = data.get("trackingEvents") or []
            shipped_at, delivered_at = None, None
            for ev in events:
                typ = str(ev.get("eventType") or "").lower()
                d = _usps_ts(ev.get("eventTimestamp"))
                if not d or any(p in typ for p in _USPS_PRESHIP):
                    continue
                shipped_at = d if not shipped_at or d < shipped_at else shipped_at
                if "delivered" in typ and "agent" not in typ:
                    delivered_at = d if not delivered_at or d > delivered_at else delivered_at
            cat = str(data.get("statusCategory") or data.get("status") or "").strip()
            if shipped_at:
                label = "Delivered" if delivered_at else (
                    "In Transit" if not cat or "pre" in cat.lower() else cat)
                result = (shipped_at, delivered_at, label)
        elif r.status_code not in (404,):
            print(f"WARN: USPS {r.status_code} for {number}: {r.text[:120]}")
    except Exception as e:
        print(f"WARN: USPS lookup failed for {number}: {e}")
    USPS_CACHE[number] = result
    return result


# --------------------------------------------------------------------------
# Carrier delivery problems (attempted delivery, failure, delayed)
# --------------------------------------------------------------------------

def delivery_exception(o):
    """Newest carrier delivery problem on an UNDELIVERED fulfillment, or None.
    Reads the tracking event history rather than the headline displayStatus:
    Shopify keeps saying 'In Transit' after an attempted delivery once the
    next 'Out for Delivery' scan arrives (seen in production), but the customer still has
    to be contacted until it is actually delivered.
    Returns dict(label, date, message, tracking)."""
    best = None
    for f in o.get("fulfillments") or []:
        ds = f.get("displayStatus") or ""
        if f.get("deliveredAt") or ds in ("DELIVERED", "CANCELED", "LABEL_VOIDED"):
            continue
        tracking = " / ".join(t["number"] for t in (f.get("trackingInfo") or []) if t.get("number"))
        cand = None
        for ev in ((f.get("events") or {}).get("nodes") or []):  # newest first
            st = ev.get("status") or ""
            if st == "DELIVERED":
                break
            if st in EXCEPTION_STATUSES and ev.get("happenedAt"):
                cand = {"label": EXCEPTION_STATUSES[st], "date": local_date(ev["happenedAt"]),
                        "message": (ev.get("message") or "").strip(), "tracking": tracking}
                break
        if cand is None and ds in EXCEPTION_STATUSES:  # no event detail, headline only
            cand = {"label": EXCEPTION_STATUSES[ds],
                    "date": local_date(f.get("updatedAt") or f["createdAt"]),
                    "message": "", "tracking": tracking}
        if cand and (best is None or cand["date"] > best["date"]):
            best = cand
    return best


def exception_text(carrier, ex):
    """Carrier cell text on the VA sheet: 'USPS — ATTEMPTED DELIVERY 9/17'."""
    if not ex:
        return carrier
    return f"{carrier or 'Carrier'} — {ex['label']} {fmt_date(ex['date'])}"


def send_delivery_alert(items, today):
    """Email the VA about NEW delivery problems (one row per order). Skipped
    with a log line when MAIL_USER/MAIL_PASS are not configured."""
    if not items:
        return False
    if not (MAIL_USER and MAIL_PASS):
        print("ALERT (email skipped — MAIL_USER/MAIL_PASS not set): "
              + ", ".join(f"{i['name']} {i['label']}" for i in items))
        return False
    import html as html_lib
    import smtplib
    import time
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    n = len(items)
    subject = (f"Delivery problem: {n} package{'s' if n != 1 else ''} need"
               f"{'s' if n == 1 else ''} a customer follow-up")
    lines = [f"{today.strftime('%A, %B %d')} — USPS reported a delivery problem on "
             f"{n} package{'s' if n != 1 else ''}. These rows are ORANGE on the In_Transit tab.", ""]
    rows_html = []
    esc = html_lib.escape
    for it in items:
        advice = EXCEPTION_ADVICE.get(it["label"], "")
        lines += [f"{it['name']}  |  {it['customer']}  |  {it['email']}",
                  f"    {it['label']} on {fmt_date(it['date'])}"
                  + (f": {it['message']}" if it["message"] else ""),
                  f"    Tracking: {it['tracking'] or '—'}",
                  f"    What to do: {advice}", ""]
        rows_html.append(
            f'<tr><td style="padding:10px 12px;border-top:1px solid #d9dde3;vertical-align:top;'
            f'white-space:nowrap;"><b>{esc(it["name"])}</b><br>'
            f'<span style="font-size:12px;color:#6d7268;">{esc(it["customer"])}<br>{esc(it["email"])}</span></td>'
            f'<td style="padding:10px 12px;border-top:1px solid #d9dde3;vertical-align:top;">'
            f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;'
            f'font-weight:bold;color:#fff;background:#d9822b;">{esc(it["label"])}</span> '
            f'<span style="font-size:12px;">{esc(fmt_date(it["date"]))}</span>'
            + (f'<br><span style="font-size:12px;">{esc(it["message"])}</span>' if it["message"] else "")
            + f'<br><span style="font-size:11px;color:#9a9e93;">Tracking: {esc(it["tracking"] or "—")}</span>'
            f'<br><span style="font-size:12px;color:#2f3430;">{esc(advice)}</span></td></tr>')
    lines += [f"Tracker: {INTERNAL_SHEET_URL}", "", f"— {STORE_NAME} automated order tracker"]
    text = "\n".join(lines)
    html = (
        '<html><body style="margin:0;padding:20px;background:#f3f4f6;font-family:Arial,sans-serif;">'
        '<div style="max-width:660px;margin:0 auto;background:#fff;border-radius:10px;overflow:hidden;">'
        '<div style="background:#d9822b;padding:18px 22px;color:#fff;font-size:18px;font-weight:bold;">'
        f'Delivery problem — {n} package{"s" if n != 1 else ""} need a customer follow-up</div>'
        '<div style="padding:16px 22px;font-size:13px;color:#2f3430;">USPS could not complete delivery '
        'on the orders below. They are <b>orange</b> on the In_Transit tab. They turn white and move '
        'to the archive on their own once delivered.</div>'
        '<table cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;font-size:13px;">'
        + "".join(rows_html) +
        '</table><div style="padding:16px 22px;">'
        f'<a href="{esc(INTERNAL_SHEET_URL)}" style="display:inline-block;background:#3b5b7a;color:#fff;'
        'text-decoration:none;font-size:13px;font-weight:bold;padding:9px 16px;border-radius:6px;">'
        'Open the tracker</a><p style="margin:14px 0 0;font-size:11px;color:#9a9e93;">' + esc(STORE_NAME) + ' automated '
        'order tracker — sent only when a new delivery problem appears.</p></div></div></body></html>')
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = MAIL_USER
    msg["To"] = ", ".join(ALERT_TO)
    if ALERT_CC:
        msg["Cc"] = ", ".join(ALERT_CC)
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    last_err = None
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=60) as smtp:
                smtp.login(MAIL_USER, MAIL_PASS)
                smtp.sendmail(MAIL_USER, ALERT_TO + ALERT_CC, msg.as_string())
            print(f"ALERT emailed to {', '.join(ALERT_TO)}: {subject}")
            return True
        except (smtplib.SMTPException, OSError) as e:
            last_err = e
            if attempt < 3:
                time.sleep(20)
    print(f"WARN: delivery alert email failed: {last_err}")
    return False


# --------------------------------------------------------------------------
# INTERNAL sheet (slim A-M; scan-based G/H; I/J tracking; archive; colors)
# --------------------------------------------------------------------------

def order_bits(o):
    items = " / ".join(fmt_item(li) for li in o["lineItems"]["nodes"])
    cust = o.get("customer") or {}
    fulfilled = o["displayFulfillmentStatus"] == "FULFILLED"
    fdate = fmt_date(local_date(o["fulfillments"][0]["createdAt"])) \
        if fulfilled and o["fulfillments"] else ""
    return items, cust, fulfilled, fdate


def row_internal(o, n, today):
    items, cust, _, _ = order_bits(o)
    # Scan-based, same rule as the supplier sheet (fixes the VA's revert bug):
    # G = Fulfilled only on a real carrier scan; H = the scan date.
    tracking, carriers, _, shipped_at, _ = eval_shipping(o, today)
    tnum = " / ".join(tracking)
    # Slim layout (Mike, 2026-08-13): A-H as before, I Tracking / J Carrier,
    # K Processing, L SLA, M Review Status. Everything else deleted.
    return [
        o["name"], fmt_date(local_date(o["createdAt"])), cust.get("displayName", ""),
        o.get("email") or "", items,
        float(o["totalPriceSet"]["shopMoney"]["amount"]),
        "Fulfilled" if shipped_at else "Unfulfilled", fmt_date(shipped_at),
        ("'" + tnum) if tnum else "",  # leading ' keeps long numbers as text
        " / ".join(carriers),
        f'=IF($B{n}="","", MAX(0, NETWORKDAYS($B{n}, IF($H{n}="", TODAY(), $H{n})) - 1))',
        f'=IF($B{n}="","", IF($K{n}>3, "Late", "On Time"))',
        "Not Sent",
    ]

INTERNAL_NCOLS = 13  # A..M: A-H | I Tracking | J Carrier | K Processing | L SLA | M Review Status
INTERNAL_COPY_COLS = 20  # A..T: everything the VA may have typed to the right of M rides along
# Columns retired by Mike (2026-08-13); the sync deletes them once if present.
DROP_HEADERS = {"review rating", "issue flag", "action required", "owner",
                "notes", "customer type", "order risk level", "refund issued"}
INTERNAL_ARCHIVE_TAB = os.environ.get("INTERNAL_ARCHIVE_TAB", "Shipped_Archive")
INTERNAL_LEGACY_ARCHIVE_TAB = os.environ.get("INTERNAL_LEGACY_ARCHIVE_TAB", "Archive")
INTERNAL_TRANSIT_TAB = os.environ.get("INTERNAL_TRANSIT_TAB", "In_Transit")
# Delivered rows leave In_Transit for the archive after this many days
# (0 = the run that sees the delivery scan; Mike, 2026-09-18).
ARCHIVE_AFTER_DELIVERED_DAYS = int(os.environ.get("ARCHIVE_AFTER_DELIVERED_DAYS", "0") or "0")
INTERNAL_HEADER = ["Order #", "Order Date", "Customer Name", "Email", "Product Type",
                   "Order Value", "Fulfillment Status", "Fulfillment Date",
                   "Tracking Number", "Carrier", "Processing Time (Days)",
                   "SLA Status", "Review Status"]
REFUND_NOTE_RE = re.compile(r"refund|refound|cancel", re.I)
# Review Status (col M) dropdown — same list on all three tabs, full height,
# re-applied every run so it never drifts as rows move (Mike, 2026-09-18).
REVIEW_STATUS_OPTIONS = [v.strip() for v in (os.environ.get("REVIEW_STATUS_OPTIONS")
                         or "Not Eligible,Not Sent,Sent (Email 1),Sent (Email 2),Left Review,No Response"
                         ).split(",") if v.strip()]


def _kl_formulas(n):
    """K/L formulas for sheet row n (Processing Time, SLA Status)."""
    return [
        f'=IF($B{n}="","", MAX(0, NETWORKDAYS($B{n}, IF($H{n}="", TODAY(), $H{n})) - 1))',
        f'=IF($B{n}="","", IF($K{n}>3, "Late", "On Time"))',
    ]


def _text_guard(v):
    """Keep long digit-only strings (tracking numbers) as text under
    USER_ENTERED — otherwise Sheets turns them into 9.4E+21."""
    s = "" if v is None else str(v)
    if s and s.replace(" / ", "").replace("/", "").isdigit() and len(s) >= 12:
        return "'" + s
    return s


def internal_row_color(row, today, refunded=False):
    """Same simplified palette as the supplier sheet. `refunded` comes from
    Shopify (or a refund note in the VA's free-text columns)."""
    row = row + [""] * (INTERNAL_NCOLS - len(row))
    order_date = parse_sheet_date(row[1])
    if refunded:
        return "grey"
    if not order_date:
        return "white"
    shipped = (row[6] or "").strip() == "Fulfilled"
    ship_date = parse_sheet_date(row[7])
    if shipped and not ship_date:
        return "white"  # manually marked fulfilled without a date — no judgment
    label_only = bool((row[8] or "").strip()) and not shipped
    return sla_and_color(order_date, ship_date if shipped else None, today,
                         label_only=label_only)[2]


def _high_value(row):
    try:
        return float(str(row[5]).replace("$", "").replace(",", "")) > PRIORITY_THRESHOLD
    except (ValueError, IndexError):
        return False


def _row_refund_note(row):
    """True when the VA wrote refund/refound/cancel anywhere right of M."""
    return any(REFUND_NOTE_RE.search(str(x or "")) for x in row[INTERNAL_NCOLS:])


def _ensure_internal_layout(ws):
    """One-time migration to the slim layout: delete the retired columns
    (matched by header name), then insert Tracking Number / Carrier at I/J
    (right of Fulfillment Date). Sheets shifts data and rewrites formula
    references automatically on both operations. Also fills in any blank
    header cell (the VA sheet had A1=' ' and no 'Review Status' header)."""
    vals = ws.get_all_values()
    if not vals or not any(str(x).strip() for x in vals[0]):
        ws.update(values=[INTERNAL_HEADER], range_name="A1", value_input_option="RAW")
        return ws.get_all_values()
    # 1) drop retired columns, rightmost first
    drop = [i for i, h in enumerate(vals[0])
            if str(h).strip().lower() in DROP_HEADERS]
    if drop:
        ws.spreadsheet.batch_update({"requests": [
            {"deleteDimension": {"range": {"sheetId": ws.id, "dimension": "COLUMNS",
                                           "startIndex": i, "endIndex": i + 1}}}
            for i in sorted(drop, reverse=True)]})
        vals = ws.get_all_values()
    # 2) tracking/carrier at I/J
    hdr = vals[0] + [""] * (INTERNAL_NCOLS - len(vals[0]))
    if not str(hdr[8]).strip().lower().startswith("tracking"):
        if any(str(h).strip() for h in hdr[8:]):  # columns exist beyond H — shift them
            ws.spreadsheet.batch_update({"requests": [{"insertDimension": {
                "range": {"sheetId": ws.id, "dimension": "COLUMNS",
                          "startIndex": 8, "endIndex": 10},
                "inheritFromBefore": False}}]})
        ws.update(values=[["Tracking Number", "Carrier"]], range_name="I1:J1",
                  value_input_option="RAW")
        vals = ws.get_all_values()
        hdr = vals[0] + [""] * (INTERNAL_NCOLS - len(vals[0]))
    # 3) blank header cells (A1 was ' ', M1 was empty on the VA sheet)
    fixes = [{"range": f"{gspread.utils.rowcol_to_a1(1, i + 1)}", "values": [[INTERNAL_HEADER[i]]]}
             for i in range(INTERNAL_NCOLS) if not str(hdr[i]).strip()]
    if fixes:
        ws.batch_update(fixes, value_input_option="RAW")
        vals = ws.get_all_values()
    return vals


def _unshift_rows(ws, vals):
    """The legacy Archive tab's rows had drifted one column right (A empty,
    order # in B). Delete the empty A cell on every such run of rows so
    everything slides back under the right header."""
    runs, start = [], None
    for i, row in enumerate(vals[1:], start=2):
        shifted = (len(row) > 1 and not str(row[0]).strip()
                   and str(row[1]).strip().startswith("#"))
        if shifted and start is None:
            start = i
        elif not shifted and start is not None:
            runs.append((start, i - 1)); start = None
    if start is not None:
        runs.append((start, len(vals)))
    if not runs:
        return vals
    ws.spreadsheet.batch_update({"requests": [
        {"deleteRange": {"range": {"sheetId": ws.id, "startRowIndex": a - 1, "endRowIndex": b,
                                   "startColumnIndex": 0, "endColumnIndex": 1},
                         "shiftDimension": "COLUMNS"}}
        for a, b in sorted(runs, reverse=True)]})
    print(f"Un-shifted {sum(b - a + 1 for a, b in runs)} row(s) on '{ws.title}'")
    return ws.get_all_values()


def _internal_tabs(book, master):
    """Return (transit_ws, archive_ws), creating/renaming as needed:
    - legacy 'Archive' -> 'Shipped_Archive' (rename keeps the VA's history)
    - new 'In_Transit' right after Orders_Master, header copied."""
    try:
        archive = book.worksheet(INTERNAL_ARCHIVE_TAB)
    except gspread.WorksheetNotFound:
        try:
            archive = book.worksheet(INTERNAL_LEGACY_ARCHIVE_TAB)
            archive.update_title(INTERNAL_ARCHIVE_TAB)
            print(f"Renamed '{INTERNAL_LEGACY_ARCHIVE_TAB}' -> '{INTERNAL_ARCHIVE_TAB}'")
        except gspread.WorksheetNotFound:
            archive = book.add_worksheet(title=INTERNAL_ARCHIVE_TAB, rows=2000,
                                         cols=INTERNAL_COPY_COLS)
            archive.update(values=[master.row_values(1) or INTERNAL_HEADER],
                           range_name="A1", value_input_option="RAW")
    try:
        transit = book.worksheet(INTERNAL_TRANSIT_TAB)
    except gspread.WorksheetNotFound:
        transit = book.add_worksheet(title=INTERNAL_TRANSIT_TAB, rows=1000,
                                     cols=INTERNAL_COPY_COLS, index=master.index + 1)
        transit.update(values=[master.row_values(1) or INTERNAL_HEADER],
                       range_name="A1", value_input_option="RAW")
        transit.freeze(rows=1)
        print(f"Created '{INTERNAL_TRANSIT_TAB}' tab")
    return transit, archive


def _classify_internal(row, o, today):
    """Which tab a row belongs on. Uses Shopify truth (scans + overrides)
    when the order was fetched, the sheet's own G/H otherwise.
    Returns (bucket, refunded, shipped_at, delivered_at)."""
    row = row + [""] * (INTERNAL_NCOLS - len(row))
    od = parse_sheet_date(row[1])
    refunded = _row_refund_note(row)
    shipped_at = delivered_at = None
    if o:
        refunded = refunded or o["displayFinancialStatus"] == "REFUNDED" or bool(o.get("cancelledAt"))
        _, _, _, shipped_at, delivered_at = eval_shipping(o, today)
    else:  # older than the API window: trust the sheet
        if (row[6] or "").strip() == "Fulfilled":
            shipped_at = parse_sheet_date(row[7])
    if od and od < ACTIVE_SINCE_DATE:
        return "archive", refunded, shipped_at, delivered_at
    if refunded:
        return "archive", refunded, shipped_at, delivered_at
    if delivered_at and (today - delivered_at).days >= ARCHIVE_AFTER_DELIVERED_DAYS:
        return "archive", refunded, shipped_at, delivered_at
    if shipped_at:
        if (today - shipped_at).days >= TRANSIT_MAX_DAYS:
            return "archive", refunded, shipped_at, delivered_at
        return "transit", refunded, shipped_at, delivered_at
    return "active", refunded, shipped_at, delivered_at


def _last_data_row(vals):
    last = 1
    for i, row in enumerate(vals[1:], start=2):
        if row and str(row[0]).strip().startswith("#"):
            last = i
    return last


def _write_rows(ws, vals, rows):
    """Append `rows` (lists of cell values, A..) below the last order row of
    `ws`, K/L rewritten as formulas for their new row. Returns the updated
    local copy of vals."""
    if not rows:
        return vals
    if ws.col_count < INTERNAL_COPY_COLS:  # the legacy Archive tab only had 14 columns
        ws.add_cols(INTERNAL_COPY_COLS - ws.col_count)
    start = _last_data_row(vals) + 1
    out = []
    for k, r in enumerate(rows):
        n = start + k
        r = list(r) + [""] * (INTERNAL_COPY_COLS - len(r))
        r = r[:INTERNAL_COPY_COLS]
        r[8] = _text_guard(r[8])
        r[10], r[11] = _kl_formulas(n)
        out.append(r)
    end = gspread.utils.rowcol_to_a1(start + len(out) - 1, INTERNAL_COPY_COLS)
    ws.update(values=out, range_name=f"A{start}:{end}", value_input_option="USER_ENTERED")
    while len(vals) < start - 1:
        vals.append([])
    for r in out:
        vals.append([("" if str(x).startswith("=") else str(x).lstrip("'")) for x in r])
    return vals


def _sort_newest_first(ws, vals):
    """Sort the data rows of a tab newest order first (column A descending —
    order numbers are same-width '#NNNN' strings, so a text sort is a
    numeric sort). Row colors travel with the cells; K/L formulas that
    reference their own row are rewritten for the new positions. Rows
    whose K is a literal (legacy history) are left alone."""
    last = _last_data_row(vals)
    if last < 3:
        return vals
    try:
        ws.spreadsheet.batch_update({"requests": [{"sortRange": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": last,
                      "startColumnIndex": 0, "endColumnIndex": INTERNAL_COPY_COLS},
            "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "DESCENDING"}]}}]})
        kl = ws.get_values(f"K2:L{last}", value_render_option="FORMULA")
        fixes = [{"range": f"K{i}:L{i}", "values": [_kl_formulas(i)]}
                 for i, pair in enumerate(kl, start=2)
                 if pair and str(pair[0]).startswith("=")]
        if fixes:
            ws.batch_update(fixes, value_input_option="USER_ENTERED")
    except Exception as e:
        print(f"WARN: could not sort '{ws.title}': {e}")
    return ws.get_all_values()


def _delete_rows(ws, row_idxs):
    if not row_idxs:
        return
    ws.spreadsheet.batch_update({"requests": [
        {"deleteDimension": {"range": {"sheetId": ws.id, "dimension": "ROWS",
                                       "startIndex": i - 1, "endIndex": i}}}
        for i in sorted(set(row_idxs), reverse=True)]})


def _review_dropdown(ws):
    """Put the Review Status dropdown on M2:M<end> of this tab (the VA's
    original rule only covered M2:M108 on Orders_Master and nothing on the
    archive). Cosmetic — never fails the run."""
    try:
        ws.spreadsheet.batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": max(ws.row_count, 2),
                      "startColumnIndex": INTERNAL_NCOLS - 1, "endColumnIndex": INTERNAL_NCOLS},
            "rule": {"condition": {"type": "ONE_OF_LIST",
                                   "values": [{"userEnteredValue": v} for v in REVIEW_STATUS_OPTIONS]},
                     "showCustomUi": True, "strict": False}}}]})
    except Exception as e:
        print(f"WARN: could not set Review Status dropdown on '{ws.title}': {e}")


def _paint_internal(ws, vals, today, refunded_names, problems=True, exception_names=frozenset()):
    """Row colors: Orders_Master gets red/yellow (and grey for refunds that
    have not moved yet); In_Transit gets orange for carrier delivery problems;
    otherwise white with grey refunds. Bold = order over PRIORITY_THRESHOLD.
    Then drop any stale conditional formats."""
    n = max(len(vals), 2)
    colors = ["header"]
    for r in vals[1:]:
        name = (r[0] if r else "").strip()
        if not name.startswith("#"):
            colors.append("white"); continue
        refunded = name in refunded_names or _row_refund_note(r + [""] * (INTERNAL_NCOLS - len(r)))
        if refunded:
            colors.append("grey")
        elif name in exception_names:
            colors.append("orange")
        elif problems:
            colors.append(internal_row_color(r, today))
        else:
            colors.append("white")
    formats = [{
        "range": f"A2:{gspread.utils.rowcol_to_a1(max(ws.row_count, n), INTERNAL_COPY_COLS)}",
        "format": {"backgroundColor": COLORS["white"], "textFormat": {"bold": False}},
    }]
    r = 2
    while r <= n:
        color = colors[r - 1] if r - 1 < len(colors) else "white"
        run_start = r
        while r + 1 <= n and (colors[r] if r < len(colors) else "white") == color:
            r += 1
        if color not in ("white", "header"):
            formats.append({
                "range": f"A{run_start}:{gspread.utils.rowcol_to_a1(r, INTERNAL_COPY_COLS)}",
                "format": {"backgroundColor": COLORS[color]},
            })
        r += 1
    for i, row in enumerate(vals[1:], start=2):
        if row and str(row[0]).strip().startswith("#") and _high_value(row):
            formats.append({
                "range": f"A{i}:{gspread.utils.rowcol_to_a1(i, INTERNAL_COPY_COLS)}",
                "format": {"textFormat": {"bold": True}},
            })
    ws.batch_format(formats)
    clear_conditional_formats(ws)
    _review_dropdown(ws)


def sync_internal(ws, orders, today):
    """Order Operations Tracker (VA master), three tabs, rows moved in place.
    - G/H SCAN-BASED (scan or Manual_Overrides wins over manual edits).
    - I/J tracking + carrier, sync-owned.
    - Every order row on every tab is re-bucketed each run:
        not shipped -> Orders_Master; shipped -> In_Transit;
        delivered / refunded / pre-tracking / stale -> Shipped_Archive.
      Whole rows (A..T) travel, so Review Status and the VA's notes survive.
    - New paid orders from the last LOOKBACK_DAYS are appended straight into
      the tab they belong on.
    - Colors: problems only on Orders_Master; grey refunds; bold > $500;
      orange on In_Transit for carrier delivery problems (Carrier cell says
      e.g. 'USPS — ATTEMPTED DELIVERY 9/17').
    - In_Transit and Shipped_Archive are sorted newest order first.
    Returns (appended, scan-updated, moved, new_exceptions) where
    new_exceptions are delivery problems not yet written on the sheet
    (i.e. first seen this run) — the caller emails them."""
    fetched = {o["name"]: o for o in orders}
    refunded_names = {o["name"] for o in orders
                      if o["displayFinancialStatus"] == "REFUNDED" or o.get("cancelledAt")}
    exception_names, new_exceptions = set(), []
    book = ws.spreadsheet

    # ---- 0) tabs + one-time layout migrations ----
    transit_ws, archive_ws = _internal_tabs(book, ws)
    tabs = {"active": ws, "transit": transit_ws, "archive": archive_ws}
    vals = {}
    for key, tab in tabs.items():
        v = _ensure_internal_layout(tab)
        if key == "archive":
            v = _unshift_rows(tab, v)
        vals[key] = v
        if key != "active":
            try:
                tab.freeze(rows=1)
            except Exception:
                pass

    # ---- 1) scan-truth sync of G/H + tracking I/J on every tab (post-cutoff) ----
    updated = 0
    for key, tab in tabs.items():
        g_updates, t_updates = [], []
        for i, row in enumerate(vals[key][1:], start=2):
            row = row + [""] * (INTERNAL_NCOLS - len(row))
            name = row[0].strip()
            o = fetched.get(name) if name.startswith("#") else None
            if not o:
                continue
            od = parse_sheet_date(row[1])
            if od and od < ACTIVE_SINCE_DATE:
                continue  # pre-tracking rows are never touched (and get archived)
            tracking, carriers, _, shipped_at, _ = eval_shipping(o, today)
            want = ["Fulfilled" if shipped_at else "Unfulfilled", fmt_date(shipped_at)]
            if key == "archive" and not shipped_at:
                continue  # the archive is terminal: never downgrade history
            if [row[6].strip(), row[7].strip()] != want:
                g_updates.append((i, want)); updated += 1
            ex = delivery_exception(o) if shipped_at and key != "archive" else None
            if ex:
                exception_names.add(name)
                marker = f"{ex['label']} {fmt_date(ex['date'])}"
                if marker not in row[9]:  # not on the sheet yet -> new this run
                    new_exceptions.append({"name": name, "customer": row[2].strip(),
                                           "email": row[3].strip(), **ex,
                                           "tracking": ex["tracking"] or " / ".join(tracking)})
            want_t = [" / ".join(tracking), exception_text(" / ".join(carriers), ex)]
            if want_t[0] and [row[8].strip(), row[9].strip()] != want_t:
                t_updates.append((i, want_t))
        if g_updates:
            tab.batch_update([{"range": f"G{i}:H{i}", "values": [w]} for i, w in g_updates],
                             value_input_option="USER_ENTERED")
            for i, w in g_updates:
                r = vals[key][i - 1]; r += [""] * (INTERNAL_NCOLS - len(r)); r[6:8] = w
        if t_updates:
            tab.batch_update([{"range": f"I{i}:J{i}", "values": [t]} for i, t in t_updates],
                             value_input_option="RAW")  # RAW: tracking stays text
            for i, t in t_updates:
                r = vals[key][i - 1]; r += [""] * (INTERNAL_NCOLS - len(r)); r[8:10] = t

    # ---- 2) re-bucket every row; collect moves ----
    moves = {k: [] for k in tabs}          # dest -> rows to append
    deletes = {k: [] for k in tabs}        # src  -> row idxs to delete
    present = set()
    for key, tab in tabs.items():
        for i, row in enumerate(vals[key][1:], start=2):
            name = (row[0] if row else "").strip()
            if not name.startswith("#"):
                continue
            present.add(name)
            o = fetched.get(name)
            if key == "archive":
                continue  # the archive is terminal — nothing comes back out
            bucket, _, _, _ = _classify_internal(list(row), o, today)
            if bucket != key:
                moves[bucket].append(list(row))
                deletes[key].append(i)
    moved = sum(len(v) for v in moves.values())

    # ---- 3) new orders (recent + paid), straight into the right tab ----
    cut = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    appended = 0
    for o in sorted(orders, key=lambda x: x["createdAt"]):
        if (o["name"] in present or o["createdAt"] < cut
                or o["displayFinancialStatus"] != "PAID" or o.get("cancelledAt")):
            continue
        row = row_internal(o, 0, today)
        row[8] = row[8].lstrip("'")
        bucket, _, _, _ = _classify_internal([str(x) for x in row], o, today)
        moves[bucket].append(row)
        present.add(o["name"])
        appended += 1

    # ---- 4) apply: append to destinations first, then delete sources ----
    for key, tab in tabs.items():
        vals[key] = _write_rows(tab, vals[key], moves[key])
    for key, tab in tabs.items():
        if deletes[key]:
            _delete_rows(tab, deletes[key])
            vals[key] = tab.get_all_values()
    # In_Transit / Shipped_Archive read newest-first (Mike, 2026-09-18);
    # Orders_Master stays oldest-first so the reddest rows are on top.
    for key in ("transit", "archive"):
        vals[key] = _sort_newest_first(tabs[key], vals[key])

    # ---- 5) colors ----
    for key, tab in tabs.items():
        _paint_internal(tab, vals[key], today, refunded_names, problems=(key == "active"),
                        exception_names=exception_names if key == "transit" else frozenset())
    stamp = datetime.now(LOCAL_TZ).strftime("%m/%d/%Y %I:%M %p %Z")
    try:
        ws.update_note("A1", "ORDERS WAITING TO SHIP — nothing here has a carrier scan yet.\n"
                       f"Last refreshed from Shopify: {stamp}\n"
                       "Colors: red = >3 business days not shipped (LATE); yellow = 2-3 business days "
                       "(ship today); grey = refunded/cancelled (moves to the archive); no color = fine.\n"
                       f"Rows move to '{INTERNAL_TRANSIT_TAB}' on the carrier scan and to "
                       f"'{INTERNAL_ARCHIVE_TAB}' on delivery. Your columns M onward travel with them.\n"
                       f"Shipped but Shopify doesn't know? Add the order to the '{OVERRIDES_TAB}' tab.")
        transit_ws.update_note("A1", "IN TRANSIT — the carrier has these packages.\n"
                               f"Last refreshed from Shopify: {stamp}\n"
                               "ORANGE row = USPS reported a delivery problem (attempted delivery, "
                               "failure, delayed). The Carrier cell says what and when. Contact the "
                               "customer (redelivery or pickup) — USPS returns the package after ~15 days.\n"
                               f"Rows move to '{INTERNAL_ARCHIVE_TAB}' on delivery, or after "
                               f"{TRANSIT_MAX_DAYS} days with no delivery scan.")
    except Exception:
        pass
    return appended, updated, moved, new_exceptions

# --------------------------------------------------------------------------
# SUPPLIER sheet (full rebuild: tracking, carrier-scan SLA, urgency colors,
# priority bolding, three-tab routing)
# --------------------------------------------------------------------------

def eval_shipping(o, today):
    """Extract tracking + real shipped state. Truth order:
    1. Shopify carrier scans (inTransitAt / deliveredAt / moving displayStatus)
    2. USPS direct lookup for labels Shopify still shows unscanned (optional)
    3. Manual_Overrides tab (human says it shipped / was delivered)
    The earliest shipped date wins; delivered is the latest known."""
    tracking, carriers = [], []
    shipped_at, delivered_at = None, None
    any_label, moving_label = False, ""
    for f in o["fulfillments"]:
        for t in f.get("trackingInfo") or []:
            if t.get("number") and t["number"] not in tracking:
                tracking.append(t["number"])
            if t.get("company") and t["company"] not in carriers:
                carriers.append(t["company"])
        ds = f.get("displayStatus") or ""
        if ds in MOVING or f.get("inTransitAt") or f.get("deliveredAt"):
            moving_label = MOVING.get(ds, moving_label or "In Transit")
            scan_iso = f.get("inTransitAt") or f.get("deliveredAt") or f["createdAt"]
            scan = local_date(scan_iso)
            if not shipped_at or scan < shipped_at:
                shipped_at = scan
        elif ds and ds not in ("CANCELED", "LABEL_VOIDED"):
            any_label = True
        if f.get("deliveredAt"):
            d = local_date(f["deliveredAt"])
            if not delivered_at or d > delivered_at:
                delivered_at = d

    # 2) USPS itself, for labels Shopify never saw move (optional, cached)
    if not shipped_at and any_label:
        for num in tracking:
            hit = usps_lookup(num)
            if hit:
                s, d, label = hit
                if not shipped_at or s < shipped_at:
                    shipped_at = s
                if d and (not delivered_at or d > delivered_at):
                    delivered_at = d
                moving_label = moving_label or f"{label} (USPS)"

    # 3) Manual override (human-owned tab)
    ov = (OVERRIDES or load_overrides()).get(o["name"])
    if ov:
        if ov["tracking"] and ov["tracking"] not in tracking:
            tracking.append(ov["tracking"])
            any_label = True  # a human-supplied tracking number = a label exists
            if ov["carrier"] and ov["carrier"] not in carriers:
                carriers.append(ov["carrier"])
        if ov["shipped_at"] and (not shipped_at or ov["shipped_at"] < shipped_at):
            shipped_at = ov["shipped_at"]
            moving_label = moving_label or "Shipped (manual)"
        if ov["delivered_at"] and (not delivered_at or ov["delivered_at"] > delivered_at):
            delivered_at = ov["delivered_at"]
        if shipped_at and not moving_label:
            moving_label = "Shipped (manual)"

    if shipped_at:
        status = "Delivered" if delivered_at else (moving_label or "In Transit")
    elif any_label:
        status = LABEL_ONLY.get(
            next((f["displayStatus"] for f in o["fulfillments"] if f.get("displayStatus")), ""),
            "Label Printed")
    else:
        status = "No Label"
    return tracking, carriers, status, shipped_at, delivered_at


def sla_and_color(order_date, shipped_at, today, refunded=False, label_only=False):
    """Mike's scheme (2026-09-16): colors mean CURRENT problems only.
    white  = fine (on time pending, shipped — even if it shipped late)
    yellow = approaching delay (2-3 bd, not shipped)
    red    = LATE (>3 bd, not shipped)
    grey   = refunded (any state)
    The SLA text still records history; it just isn't colored.
    `label_only` = a label exists but no carrier scan, so the text says
    exactly what is missing (a scan, not a label)."""
    if refunded:
        if shipped_at:
            return (business_days(order_date, shipped_at),
                    f"Refunded (shipped {fmt_date(shipped_at)})", "grey")
        return 0, "Refunded — do not ship", "grey"
    if shipped_at:
        bd = business_days(order_date, shipped_at)
        if bd <= SLA_SHIP_WITHIN_BD:
            return bd, "Shipped On Time", "white"
        return bd, f"Shipped Late ({bd} bd)", "white"
    bd = business_days(order_date, today)
    if bd > LATE_AFTER_BD:
        return bd, ("LATE — label printed, no carrier scan" if label_only
                    else "LATE — NOT SHIPPED"), "red"
    if bd >= SLA_SHIP_WITHIN_BD:
        return bd, ("AT RISK — awaiting carrier scan" if label_only
                    else "AT RISK — ship today"), "yellow"
    return bd, "On Time (pending)", "white"


def supplier_row(o, today):
    items, cust, fulfilled, _ = order_bits(o)
    order_date = local_date(o["createdAt"])
    tracking, carriers, status, shipped_at, delivered_at = eval_shipping(o, today)
    refunded = o["displayFinancialStatus"] == "REFUNDED"
    label_only = bool(tracking) and not shipped_at
    bd, sla, color = sla_and_color(order_date, shipped_at, today, refunded, label_only)
    total = float(o["totalPriceSet"]["shopMoney"]["amount"])
    priority = f"HIGH — ${total:,.0f}" if total > PRIORITY_THRESHOLD else ""
    values = [
        o["name"], fmt_date(order_date), cust.get("displayName", ""), items,
        "Fulfilled" if shipped_at else "Unfulfilled",
        " / ".join(tracking), " / ".join(carriers), status,
        fmt_date(shipped_at), fmt_date(delivered_at), bd, sla, priority,
    ]
    return values, color


def carry_forward_row(row, new_layout, today):
    """Rebuild a row for an order the API can't return anymore (older than the
    token's 60-day order window). Manual overrides still apply."""
    row = row + [""] * (SUPPLIER_NCOLS - len(row))
    order_date = parse_sheet_date(row[1])
    if new_layout:
        name, cust, products = row[0], row[2], row[3]
        tracking, carrier, status = row[5], row[6], row[7]
        shipped_at = parse_sheet_date(row[8])
        delivered_at = parse_sheet_date(row[9])
    else:  # legacy A-H layout: E status, F fulfillment (label) date
        name, cust, products = row[0], row[2], row[3]
        tracking, carrier = "", ""
        shipped_at = parse_sheet_date(row[5])
        status = "Shipped (no scan data)" if shipped_at else "No Label"
        delivered_at = None
    ov = (OVERRIDES or {}).get(name.strip())
    if ov:
        if ov["tracking"] and not tracking:
            tracking, carrier = ov["tracking"], ov["carrier"] or carrier
            if status == "No Label":
                status = "Label Printed"
        if ov["shipped_at"] and (not shipped_at or ov["shipped_at"] < shipped_at):
            shipped_at = ov["shipped_at"]
            status = "Shipped (manual)"
        if ov["delivered_at"] and (not delivered_at or ov["delivered_at"] > delivered_at):
            delivered_at = ov["delivered_at"]
            status = "Delivered"
    refunded = "refunded" in (row[11] or "").lower()
    label_only = bool(tracking.strip()) and not shipped_at
    bd, sla, color = sla_and_color(order_date, shipped_at, today, refunded, label_only)
    if not order_date:
        bd, sla, color = "", "", "white"
    priority = row[12] if new_layout else ""
    fstat = "Fulfilled" if shipped_at else "Unfulfilled"  # scan-based, same rule
    values = [name, row[1], cust, products, fstat, tracking, carrier, status,
              fmt_date(shipped_at), fmt_date(delivered_at), bd, sla, priority]
    return values, color


def order_num(name):
    digits = "".join(ch for ch in str(name) if ch.isdigit())
    return int(digits) if digits else 0


def classify(values, color, today):
    """Which supplier tab a row belongs on.
    archive = delivered, refunded (grey), legacy pre-scan-data, any order
              placed before ACTIVE_SINCE, or shipped TRANSIT_MAX_DAYS+ ago with
              no delivery scan (delivered unreported or lost — either way it
              is not 'in transit' any more)
    transit = carrier has it (Shipped Date set), not delivered yet
    active  = not shipped — the only tab that can be red/yellow"""
    delivered = bool(str(values[9]).strip())
    legacy_done = values[7] == "Shipped (no scan data)"
    order_date = parse_sheet_date(values[1])
    pre_tracking = bool(order_date and order_date < ACTIVE_SINCE_DATE)
    if delivered or legacy_done or pre_tracking or color == "grey":
        return "archive"
    shipped_at = parse_sheet_date(values[8])
    if shipped_at:
        if (today - shipped_at).days >= TRANSIT_MAX_DAYS:
            return "archive"
        return "transit"
    return "active"


def mark_pre_tracking(built):
    """Pre-cutoff rows that never shipped stop being LATE/red — relabeled
    'Pre-tracking (archived)', no color."""
    out = []
    for values, color in built:
        order_date = parse_sheet_date(values[1])
        if (order_date and order_date < ACTIVE_SINCE_DATE
                and not str(values[8]).strip()
                and not str(values[11]).startswith("Refunded")):
            values = values[:11] + ["Pre-tracking (archived)"] + values[12:]
            color = "white"
        out.append((values, color))
    return out


def clear_conditional_formats(ws):
    """Delete every conditional-format rule on the tab. Rules left behind by
    hand (e.g. an old '$H2=\"Late\"' on rows 2-16) reference columns that no
    longer mean that, and would silently fight the script's colors."""
    try:
        meta = ws.spreadsheet.fetch_sheet_metadata(
            {"fields": "sheets(properties(sheetId),conditionalFormats)"})
        n = 0
        for s in meta.get("sheets", []):
            if s.get("properties", {}).get("sheetId") == ws.id:
                n = len(s.get("conditionalFormats") or [])
        if n:
            ws.spreadsheet.batch_update({"requests": [
                {"deleteConditionalFormatRule": {"sheetId": ws.id, "index": i}}
                for i in range(n - 1, -1, -1)]})
            print(f"Removed {n} stale conditional-format rule(s) from '{ws.title}'")
    except Exception as e:  # cosmetic; never fail the run over it
        print(f"WARN: could not clear conditional formats on '{ws.title}': {e}")


def write_tab(ws, built, note_title, legend):
    values = [SUPPLIER_HEADERS] + [v for v, _ in built]
    colors = ["header"] + [c for _, c in built]

    ws.clear()
    end = gspread.utils.rowcol_to_a1(len(values), SUPPLIER_NCOLS)
    ws.update(values=values, range_name=f"A1:{end}", value_input_option="RAW")

    # ---- formatting: reset old formats, then color contiguous runs ----
    full = f"A1:{gspread.utils.rowcol_to_a1(max(ws.row_count, len(values)), SUPPLIER_NCOLS)}"
    formats = [{
        "range": full,
        "format": {"backgroundColor": COLORS["white"],
                   "textFormat": {"bold": False}},
    }, {
        "range": f"A1:{gspread.utils.rowcol_to_a1(1, SUPPLIER_NCOLS)}",
        "format": {"backgroundColor": COLORS["header"],
                   "textFormat": {"bold": True,
                                  "foregroundColor": {"red": 1, "green": 1, "blue": 1}}},
    }]
    r = 2
    while r <= len(values):
        color = colors[r - 1]
        run_start = r
        while r + 1 <= len(values) and colors[r] == color:
            r += 1
        if color not in ("white", "header"):
            formats.append({
                "range": f"A{run_start}:{gspread.utils.rowcol_to_a1(r, SUPPLIER_NCOLS)}",
                "format": {"backgroundColor": COLORS[color]},
            })
        r += 1
    # bold whole row for high-priority orders (Priority column set)
    for i, v in enumerate(values[1:], start=2):
        if str(v[12]).startswith("HIGH"):
            formats.append({
                "range": f"A{i}:{gspread.utils.rowcol_to_a1(i, SUPPLIER_NCOLS)}",
                "format": {"textFormat": {"bold": True}},
            })
    ws.batch_format(formats)
    ws.freeze(rows=1)
    clear_conditional_formats(ws)
    try:
        ws.update_note("A1", note_title + "\nLast refreshed from Shopify: "
                       + datetime.now(LOCAL_TZ).strftime("%m/%d/%Y %I:%M %p %Z")
                       + "\n" + legend + "\n"
                       "'Fulfilled'/'Shipped' = carrier scan (or a Manual_Overrides row). "
                       "'Label Printed' is NOT shipped.\n"
                       f"Bold rows = HIGH priority (order over ${PRIORITY_THRESHOLD:,.0f}).\n"
                       f"Orders before {ACTIVE_SINCE} predate the tracking system and are archived.\n"
                       f"Shipped but Shopify doesn't know? Add the order to the '{OVERRIDES_TAB}' tab.")
    except Exception:
        pass  # note is cosmetic; never fail the run over it


def _get_or_create_tab(book, title, index=None):
    try:
        return book.worksheet(title)
    except gspread.WorksheetNotFound:
        kwargs = {"title": title, "rows": 1000, "cols": SUPPLIER_NCOLS + 2}
        if index is not None:
            kwargs["index"] = index
        return book.add_worksheet(**kwargs)


def rebuild_supplier(ws, orders, today):
    fetched = {o["name"]: o for o in orders if not o.get("cancelledAt")}
    cancelled = {o["name"] for o in orders if o.get("cancelledAt")}

    # Existing rows from ALL tabs feed carry-forward, so archived orders
    # older than the token's 60-day window survive rebuilds too.
    book = ws.spreadsheet
    transit_ws = _get_or_create_tab(book, IN_TRANSIT_TAB, index=ws.index + 1)
    archive_ws = _get_or_create_tab(book, ARCHIVE_TAB)
    load_overrides()

    carried, seen = [], set()
    for source in (ws, transit_ws, archive_ws):
        existing = source.get_all_values()
        new_layout = bool(existing) and len(existing[0]) > 6 and \
            str(existing[0][5]).strip().lower().startswith("tracking")
        for row in existing[1:]:
            name = (row[0] if row else "").strip()
            if name.startswith("#") and name not in fetched \
                    and name not in cancelled and name not in seen:
                seen.add(name)
                carried.append(carry_forward_row(row, new_layout, today))

    built = carried + [supplier_row(o, today) for o in fetched.values()]
    built.sort(key=lambda vc: order_num(vc[0][0]))
    built = mark_pre_tracking(built)

    buckets = {"active": [], "transit": [], "archive": []}
    for values, color in built:
        buckets[classify(values, color, today)].append((values, color))

    problem_legend = ("Colors: red = >3 business days, not shipped (LATE); "
                      "yellow = 2-3 business days, not shipped (ship today); "
                      "no color = on time. Rows leave this tab the moment the "
                      f"carrier scans them (-> '{IN_TRANSIT_TAB}').")
    write_tab(ws, buckets["active"],
              "ORDERS WAITING TO SHIP — nothing here has a carrier scan yet.",
              problem_legend)
    write_tab(transit_ws, buckets["transit"],
              f"IN TRANSIT — carrier has the package; moves to '{ARCHIVE_TAB}' on delivery.",
              "No colors here: these are fine. SLA Status keeps the shipping history. "
              f"Rows shipped {TRANSIT_MAX_DAYS}+ days ago with no delivery scan are archived.")
    write_tab(archive_ws, buckets["archive"],
              "ARCHIVE — delivered, refunded, pre-tracking and legacy rows.",
              "Grey = refunded/cancelled. Everything else here is done.")
    return len(buckets["active"]), len(buckets["transit"]), len(buckets["archive"]), len(carried)


def main():
    client = gspread_client()
    if client is None:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is required for the sync")
    load_overrides(client)
    orders = fetch_orders()
    today = datetime.now(LOCAL_TZ).date()

    flags = []
    for o in orders:
        val = float(o["totalPriceSet"]["shopMoney"]["amount"])
        if val > PRIORITY_THRESHOLD:
            flags.append(f"{o['name']} (${val:,.2f}) -> route to owner (T2)")
        cust = (o.get("customer") or {}).get("displayName", "")
        parts = cust.lower().split()
        if len(parts) == 2 and parts[0] == parts[1]:
            flags.append(f"{o['name']} customer name '{cust}' -> verify before shipping")

    if SHEET_ID_INTERNAL:
        # Cancelled orders stay in the list so their existing rows get greyed
        # and archived; sync_internal never appends them as new rows.
        internal_orders = [o for o in orders if o["displayFinancialStatus"] != "PENDING"]
        a, u, z, new_ex = sync_internal(open_tab(client, SHEET_ID_INTERNAL),
                                        internal_orders, today)
        print(f"INTERNAL: appended {a}, scan-updated {u}, moved {z}, "
              f"new delivery problems {len(new_ex)}")
        send_delivery_alert(new_ex, today)
    if SHEET_ID_SUPPLIER:
        a, t, z, c = rebuild_supplier(open_tab(client, SHEET_ID_SUPPLIER), orders, today)
        print(f"SUPPLIER: rebuilt — {a} waiting, {t} in transit, {z} archived "
              f"({c} carried-forward)")
    if USPS_CLIENT_ID and USPS_CLIENT_SECRET:
        hits = sum(1 for v in USPS_CACHE.values() if v)
        print(f"USPS: checked {len(USPS_CACHE)} unscanned label(s), {hits} moved per USPS")
    for fl in sorted(set(flags)):
        print("FLAG:", fl)


def open_tab(client, sheet_id):
    book = client.open_by_key(sheet_id)
    try:
        return book.worksheet(TAB)
    except gspread.WorksheetNotFound:
        return book.get_worksheet(0)


if __name__ == "__main__":
    main()
