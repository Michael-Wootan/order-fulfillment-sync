# Order Fulfillment Sync

Shopify orders and carrier tracking, reconciled into shared Google Sheets every two hours, with business-day SLA tracking, a three-stage order lifecycle, and automated supplier and delivery-exception emails.

## The problem

A multi-channel e-commerce business shipped orders through an outside supplier. The supplier, a customer-service rep and the owner each needed to see the same answer to "has this order actually shipped?", and Shopify could not give it reliably:

- Printing a label marks an order "Fulfilled" in Shopify, even if the package sits on a shelf for days.
- Shopify often never receives the carrier's acceptance scan, or the supplier ships on a label that was never attached to the Shopify order.
- After a failed delivery attempt, Shopify resets the headline status to "In Transit" on the next scan, so delivery problems disappear from view while the customer still needs a call.
- The internal tracker was maintained by hand. Columns drifted, conditional formats conflicted, and manual edits were overwritten or reverted.

The result was late orders found by customers instead of by the team, and no shared definition of "on time."

## What it does

- **Pulls orders** from the Shopify Admin GraphQL API (paginated, read-only), including fulfillments, tracking numbers and the carrier event history.
- **Decides shipping status from carrier scans, not labels.** An order counts as shipped only when USPS/UPS scans it. Shopify's label-based status is ignored.
- **Fills the scan gap** with an optional direct lookup to the USPS Tracking API v3, and a human-owned `Manual_Overrides` tab for packages neither system saw.
- **Tracks SLA in business days** (ship within 2 business days, late after 3) in the store's local time zone, and colors only current problems: yellow for at-risk, red for late, grey for refunded.
- **Moves each order through three tabs** (`Orders_Master` → `In_Transit` → `Shipped_Archive`) on two spreadsheets: an internal tracker where the team's own columns travel with the row, and a supplier view that is rebuilt from scratch on every run.
- **Flags delivery exceptions** (attempted delivery, failure, not delivered, delayed) from the tracking event history, turns the row orange, and emails customer service once per new problem with the customer details and the next step.
- **Emails the supplier a daily digest** of high-value orders with no carrier scan, sorted by urgency. Order values are never shown. Orders stay on the list until scanned, then appear once in a "Shipped" section so the team sees them leave.

### Supplier cost per order (added November 2026)

A third job, `payments/payments_sync.js`, keeps the "Payments" sheet that the supplier is paid from. It replaced a Google Apps Script that was bound to the sheet and ran on the sheet's own triggers.

- **Appends one row per new Shopify order:** the order number, the supplier's unit cost for each line item, the total owed and the date. Unit costs come from a `Cost Map` tab in the same sheet, so a price change is a cell edit. A line item with no matching rule is written as `?(product title)` and never guessed.
- **Applies the refund and cancellation rules** to rows already in the sheet: a cancelled or never-paid order is zeroed, a full refund or a return is zeroed, a partial refund is prorated, a refused package keeps its cost because it was still shipped, and a discount that was processed as a partial refund changes nothing. The original cost is parked in its own column before any change.
- **Has a read-only `verify` mode** that recomputes every order Shopify still returns and compares it with what is in the sheet, cell by cell.

## Architecture

```mermaid
flowchart LR
    subgraph Sources
        SH[Shopify Admin<br/>GraphQL API]
        USPS[USPS Tracking API v3<br/>optional]
        OV[Manual_Overrides tab<br/>human-owned]
    end

    subgraph GH[GitHub Actions]
        CRON1[sync_orders.py<br/>every 2 hours]
        CRON2[notify_supplier.py<br/>9 AM ET + 9 PM PT]
    end

    SH --> CRON1
    USPS --> CRON1
    OV --> CRON1
    CRON1 --> TRUTH{{eval_shipping<br/>scan-based truth}}
    TRUTH --> SLA[Business-day SLA<br/>+ row color]
    SLA --> INT[Internal tracker<br/>rows moved in place]
    SLA --> SUP[Supplier tracker<br/>full rebuild]
    TRUTH --> EXC[Delivery-exception<br/>detector]
    EXC -->|new problems only| CS[Alert email<br/>to customer service]

    SH --> CRON2
    CRON2 -->|imports the same<br/>eval_shipping| TRUTH
    CRON2 --> DIG[Supplier digest email<br/>priority orders, no scan]
```

Both scripts share one function, `eval_shipping`, so the supplier email and the spreadsheets cannot disagree about whether an order has shipped.

## Key design decisions

**One definition of "shipped," with a fixed order of precedence.** `eval_shipping` combines three sources: Shopify carrier scans, then a direct USPS lookup for labels Shopify still shows as unscanned, then the manual override tab. The earliest shipped date wins and the latest delivered date wins. A printed label alone is reported as "Label Printed," never as "Fulfilled."

**Three-stage state machine.** Every order is in one of three states: not shipped (`Orders_Master`), carrier has it (`In_Transit`), or done (`Shipped_Archive`: delivered, refunded, pre-dating the system, or in transit longer than `TRANSIT_MAX_DAYS` with no delivery scan). Each run re-classifies every row. The archive is terminal, so nothing moves back out and its history is never downgraded. Only the not-shipped tab is ever colored red or yellow.

**Business-day SLA in local time.** Order age is counted in weekdays in `America/Los_Angeles`, matching the `NETWORKDAYS(start, end) - 1` formula that the sheet uses for its own Processing Time column. The status text keeps history ("Shipped Late (4 bd)") while the color reflects only problems that still need action. Label-printed orders get different wording ("LATE — label printed, no carrier scan") so the reader knows whether the missing step is shipping or the carrier.

**Two update strategies for two audiences.** The internal sheet is edited by a person, so rows are moved whole (columns A–T), and their notes and review-status column travel with them. Writes are appended to destinations before sources are deleted, so a failed run cannot lose a row. The supplier sheet is read-only for its audience, so it is cleared and rebuilt each run. Rows older than the API's 60-day order window are carried forward from the existing sheet so history survives rebuilds.

**Human override merged, never overwritten.** The `Manual_Overrides` tab (Order #, Shipped Date, Tracking, Carrier, Delivered Date, Note) is read from both spreadsheets and merged. The sync creates it with instructions if it is missing and never writes to it again. A real carrier scan still wins when it is earlier.

**Exceptions read from event history.** The delivery-exception check walks each undelivered fulfillment's tracking events newest-first and stops at "Delivered." This catches an attempted delivery that Shopify's headline status has already hidden. The sheet cell (for example `USPS — ATTEMPTED DELIVERY 9/17/2026`) records that a problem has been seen, so each problem is emailed only once, with no separate state store.

**Failures absorbed where they are cosmetic, surfaced where they matter.** Shopify calls retry on 429/5xx with exponential backoff, Sheets calls use gspread's `BackOffHTTPClient`, and SMTP sends retry three times. Notes, dropdowns, sorting and conditional-format cleanup are wrapped so they cannot fail a run. Stale conditional-format rules are deleted on every run so they cannot conflict with the script's colors. Orders over the priority threshold and implausible customer names (identical first and last name) are printed as flags in the run log, which the supplier does not see.

**Verify before taking over as the writer.** The payments job was a port of a script that people already trusted with money. It ran in `verify` mode first, comparing its own numbers with the sheet's and logging every difference, and was scheduled only once the two agreed. The refund and order-total logic was carried over unchanged so the numbers could not drift, and the old triggers were deleted the same day the new schedule was turned on, because two writers would double every row.

**Rows are written to explicit cells.** New order rows are placed directly under the last order row with a ranged write. An append call can land below unrelated content elsewhere on the tab.

**No dependencies for the sheet access.** The Node job signs its own service-account token with `crypto` and calls the Sheets REST API with `fetch`, so there is no package install step and nothing to keep patched.

## Setup

1. **Shopify:** create a Dev Dashboard app with `read_orders` (and fulfillment read) scopes. Use its client ID/secret (client-credentials grant), or a static `SHOPIFY_ADMIN_TOKEN`.
2. **Google:** create a service account, share both spreadsheets with it as Editor, and copy its JSON key.
3. **Email:** an SMTP mailbox (SSL, port 465) for the supplier digest and exception alerts.
4. **Optional:** an app on developers.usps.com with the Tracking API enabled.
5. Copy `.env.example` to `.env` and fill it in. All configuration is read from environment variables. The key ones are:

| Variable | Purpose |
|---|---|
| `SHOPIFY_STORE` | `your-store.myshopify.com` |
| `SHOPIFY_CLIENT_ID` / `SHOPIFY_CLIENT_SECRET` or `SHOPIFY_ADMIN_TOKEN` | Shopify auth |
| `SHEET_ID_INTERNAL`, `SHEET_ID_SUPPLIER` | Target spreadsheets (either may be omitted) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Service-account key, as one line of JSON |
| `MAIL_USER`, `MAIL_PASS`, `SMTP_HOST` | Outgoing mail |
| `SUPPLIER_EMAIL`, `NOTIFY_CC`, `ALERT_TO`, `ALERT_CC` | Recipients |
| `USPS_CLIENT_ID`, `USPS_CLIENT_SECRET` | Optional direct USPS tracking |
| `PRIORITY_THRESHOLD`, `TRANSIT_MAX_DAYS`, `LOOKBACK_DAYS`, `ACTIVE_SINCE`, `SUPPLIER_SINCE` | Tuning |

**Run locally**

```bash
pip install -r requirements.txt
set -a; source .env; set +a
python sync_orders.py        # update both spreadsheets
python notify_supplier.py    # send the supplier digest (set TEST_TO first to send only to yourself)
```

**Payments sheet (optional)**

```bash
node payments/test_payments.js                      # offline tests
MODE=verify node payments/payments_sync.js          # read-only comparison with the sheet
MODE=sync DRY_RUN=1 node payments/payments_sync.js  # log what would be written
```

It reads `PAYMENTS_SHEET_ID` plus the Shopify and Google variables above, and optionally `PAYMENTS_TAB`, `COST_MAP_TAB`, `START_ORDER_NUMBER`, `RULES_START` and `ORDER_FEE`. Its daily schedule stays off until the repository variable `ENABLE_PAYMENTS_SYNC` is `true`. This copy looks costs up in the Cost Map only; the production version also carries product-specific cost rules and the supplier's price tables, which are business data and are not published.

**Run on a schedule:** the two workflows in `.github/workflows/` run the sync every two hours and the digest at 9 AM ET (with an end-of-day copy at 9 PM PT). Add the credentials as repository secrets, and `SUPPLIER_EMAIL`, `SHEET_URL`, `STORE_NAME`, `ALERT_TO` and `EOD_SEND_TO` as repository variables. Both workflows also have a manual "Run workflow" button.

## Results

- Replaced manual order tracking with a sync that runs 12 times a day across two spreadsheets and three audiences (supplier, customer service, owner).
Built and run in production for a live e-commerce business, 2026.

© Michael Wootan. Source shared for portfolio review; all rights reserved.
