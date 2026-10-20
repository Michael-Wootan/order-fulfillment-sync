"""Daily supplier email — priority orders (over PRIORITY_THRESHOLD) not yet shipped.

Runs from GitHub Actions every morning (9:00 AM ET). Finds orders over
PRIORITY_THRESHOLD (default $500) that have NO carrier scan yet — a printed
shipping label does NOT count as shipped — and emails the list to the
supplier as a styled HTML table (plain-text fallback included).

ORDER VALUES ARE NEVER SHOWN in the email (Mike's rule) — the dollar
threshold only decides which orders qualify. Orders placed before
ACTIVE_SINCE (pre-tracking-system) are never included.

An order keeps appearing every morning until USPS/UPS scans it, then moves
to a "Shipped — confirmed by carrier" section for one day so everyone SEES
it ship instead of it silently vanishing (Mike's fix, 2026-08-15). Waiting
orders are split into two states with different urgency clocks:
  - NO LABEL            -> supplier must act; LATE/AT RISK by ORDER age
  - LABEL PRINTED,      -> ball is with USPS (they bulk-accept days late);
    awaiting scan          neutral chip, escalates to "NO SCAN — CHECK
                           PACKAGE" only when the LABEL is over
                           LABEL_SCAN_GRACE_BD business days old (catches
                           labels that never got handed over).
If nothing is waiting and nothing just shipped, no email is sent.

Env (in addition to the Shopify auth vars sync_orders.py already uses):
  MAIL_USER / MAIL_PASS  — support@ mailbox credentials
  SMTP_HOST              — default smtp.example.com
  SUPPLIER_EMAIL         — default supplier@example.com
  NOTIFY_CC              — optional comma-separated CCs
  PRIORITY_THRESHOLD     — optional, default 500
  LABEL_SCAN_GRACE_BD    — optional, default 2 (biz days a label may wait
                           for its first USPS scan before being flagged)
  TEST_TO                — if set, send ONLY to this address with [TEST] banner
  SEND_TO                — if set, replaces the supplier recipients ([EOD copy])
  SHEET_URL              — link to the supplier tracker sheet
  STORE_NAME             — shown in the email header/footer (default "Acme Store")
"""
import html as html_lib
import os
import smtplib
import time
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

# Reuses the sync's Shopify fetch + shipped-truth logic so this email can
# never disagree with the sheet. (fetch_orders also brings along the sync's
# retrying HTTP session, so transient Shopify 429/5xx errors are absorbed.)
from sync_orders import (ACTIVE_SINCE_DATE, LOCAL_TZ, PRIORITY_THRESHOLD,
                         STORE_NAME, business_days, eval_shipping,
                         fetch_orders, fmt_item, local_date)

SMTP_HOST = os.environ.get("SMTP_HOST") or "smtp.example.com"
MAIL_USER = os.environ["MAIL_USER"]
MAIL_PASS = os.environ["MAIL_PASS"]
SUPPLIER_EMAIL = os.environ.get("SUPPLIER_EMAIL") or "supplier@example.com"
NOTIFY_CC = [a.strip() for a in (os.environ.get("NOTIFY_CC") or "").split(",") if a.strip()]
# TEST mode: workflow_dispatch input — real data, real send, but ONLY to this
# address (subject gets a [TEST] banner). The supplier is not emailed.
TEST_TO = (os.environ.get("TEST_TO") or "").strip()
# EOD copy mode: comma-separated recipients that REPLACE the supplier for this
# send (used by the 9 PM PT schedule to copy the owner + support@). Recomputed
# at send time, so it reflects the day's tracking updates.
SEND_TO = [a.strip() for a in (os.environ.get("SEND_TO") or "").split(",") if a.strip()]
SHEET_URL = (os.environ.get("SHEET_URL")
             or "https://example.com/your-supplier-tracker-sheet")
# Business days a printed label may sit with no USPS acceptance scan before
# the email flags it (USPS bulk-accepts every 1-2 days; beyond that the
# package probably never made it into their hands).
LABEL_SCAN_GRACE_BD = int(os.environ.get("LABEL_SCAN_GRACE_BD", "2") or "2")
# A scanned order shows in the "Shipped" confirmation section when its first
# scan is on/after (today - SHIPPED_SHOW_DAYS) — i.e. yesterday or today.
SHIPPED_SHOW_DAYS = 1

# Transient SMTP failures (dropped connection, momentary 4xx) get retried
# this many times, waiting SMTP_RETRY_WAIT_S between attempts, before the
# run is allowed to fail. Same resilience pass as sync_orders' 503 fix.
SMTP_TRIES = 3
SMTP_RETRY_WAIT_S = 30

# Neutral palette for the email template
ACCENT = "#3b5b7a"
BG = "#f3f4f6"
TEXT = "#2f3430"


def earliest_label_date(o):
    """Local date the first (non-voided) shipping label was created, or None."""
    dates = []
    for f in o["fulfillments"]:
        if (f.get("displayStatus") or "") in ("CANCELED", "LABEL_VOIDED"):
            continue
        dates.append(local_date(f["createdAt"]))
    return min(dates) if dates else None


def split_high_priority(orders, today):
    """Qualifying orders (over the threshold, post-cutoff, not cancelled or
    refunded), split into (pending, shipped_recently).
    pending  = no carrier scan yet, worst-first
    shipped  = first carrier scan within the last SHIPPED_SHOW_DAYS days —
               shown once as confirmation, then gone.
    (Total used ONLY for qualification — never displayed.)"""
    pending, shipped = [], []
    shipped_since = today - timedelta(days=SHIPPED_SHOW_DAYS)
    for o in orders:
        if o.get("cancelledAt") or o["displayFinancialStatus"] == "REFUNDED":
            continue
        total = float(o["totalPriceSet"]["shopMoney"]["amount"])
        if total <= PRIORITY_THRESHOLD:
            continue
        order_date = local_date(o["createdAt"])
        if order_date < ACTIVE_SINCE_DATE:
            continue  # predates the tracking system — handled the old way
        tracking, carriers, status, shipped_at, _ = eval_shipping(o, today)
        base = {
            "name": o["name"], "date": order_date,
            "status": status, "tracking": " / ".join(tracking) or "—",
            "carrier": " / ".join(carriers),
            "items": " / ".join(fmt_item(li) for li in o["lineItems"]["nodes"]),
        }
        if shipped_at:
            if shipped_at >= shipped_since:
                shipped.append({**base, "shipped_at": shipped_at,
                                "bd": business_days(order_date, shipped_at)})
            continue  # carrier has it — off the reminder list
        ld = earliest_label_date(o)
        pending.append({**base, "bd": business_days(order_date, today),
                        "label_date": ld,
                        "label_bd": business_days(ld, today) if ld else None})
    # No-label rows first (supplier must act), oldest first; then label rows
    # by how long the label has waited for a scan.
    pending.sort(key=lambda x: (x["label_date"] is not None,
                                -(x["label_bd"] if x["label_date"] else x["bd"])))
    shipped.sort(key=lambda x: x["shipped_at"], reverse=True)
    return pending, shipped


def urgency(r):
    """Chip label. No-label rows run on ORDER age (supplier must ship).
    Label-printed rows run on LABEL age (ball is with USPS until the grace
    window runs out — then someone must check the physical package)."""
    if r.get("label_date"):
        if r["label_bd"] > LABEL_SCAN_GRACE_BD:
            return "NO SCAN — CHECK PACKAGE"
        return "AWAITING USPS SCAN"
    if r["bd"] > 3:
        return "LATE"
    if r["bd"] >= 2:
        return "AT RISK"
    return "ON TIME"


# urgency -> (chip text color, chip background, row background)
URGENCY_STYLE = {
    "LATE": ("#ffffff", "#d84334", "#fdecea"),
    "AT RISK": ("#5f4b00", "#ffe08a", "#fff8e1"),
    "ON TIME": ("#2e6b34", "#dcefdd", "#ffffff"),
    "AWAITING USPS SCAN": ("#1f4e79", "#d7e6f4", "#ffffff"),
    "NO SCAN — CHECK PACKAGE": ("#ffffff", "#c96a1f", "#fdf1e7"),
    "SHIPPED": ("#ffffff", "#2e7d32", "#eef7ee"),
}


def label_note(r, today):
    """One-line explanation for label-printed rows: when the label was made
    and that USPS has not accepted the package yet."""
    if not r.get("label_date"):
        return ""
    d = r["label_date"].strftime("%b %d")
    bd = r["label_bd"]
    note = (f"Label printed {d} ({bd} biz day{'s' if bd != 1 else ''} ago) — "
            "USPS has NOT scanned the package yet.")
    if bd > LABEL_SCAN_GRACE_BD:
        note += " Confirm it was actually handed to USPS."
    return note


def build_subject(pending, shipped):
    no_label = [r for r in pending if not r["label_date"]]
    late = sum(1 for r in no_label if r["bd"] > 3)
    stale = sum(1 for r in pending
                if r["label_date"] and r["label_bd"] > LABEL_SCAN_GRACE_BD)
    awaiting = len(pending) - len(no_label)
    bits = []
    if no_label:
        bits.append(f"{len(no_label)} no label"
                    + (f" ({late} LATE)" if late else ""))
    if awaiting:
        bits.append(f"{awaiting} awaiting USPS scan"
                    + (f" ({stale} overdue)" if stale else ""))
    if shipped:
        bits.append(f"{len(shipped)} shipped")
    if no_label or stale:
        return "ACTION NEEDED: " + " · ".join(bits)
    if pending:
        return "Priority orders: " + " · ".join(bits)
    return ("All clear: " + " · ".join(bits)
            + (" — none waiting" if shipped else ""))


def build_text(pending, shipped, today):
    lines = [f"Good morning — {today.strftime('%A, %B %d')}.", ""]
    if pending:
        lines += [
            "These orders have NOT been scanned by the carrier yet.",
            "An order drops off this list the moment USPS scans it "
            "(a printed label alone does not count).",
            "",
        ]
        for r in pending:
            lines += [
                f"{r['name']}  |  ordered {r['date'].strftime('%m/%d')}  |  "
                f"{r['bd']} business day{'s' if r['bd'] != 1 else ''} waiting  |  "
                f"{urgency(r)}",
                f"    Status: {r['status']}   Tracking: {r['tracking']}"
                + (f" ({r['carrier']})" if r["carrier"] else ""),
            ]
            note = label_note(r, today)
            if note:
                lines.append(f"    {note}")
            lines += [f"    {r['items'][:300]}", ""]
    else:
        lines += ["No priority orders are waiting to ship. Nice work.", ""]
    if shipped:
        lines += ["SHIPPED — confirmed by USPS scan "
                  "(these just dropped off the reminder list):", ""]
        for r in shipped:
            lines += [
                f"{r['name']}  |  ordered {r['date'].strftime('%m/%d')}  |  "
                f"scanned {r['shipped_at'].strftime('%m/%d')}  |  {r['status']}",
                f"    Tracking: {r['tracking']}"
                + (f" ({r['carrier']})" if r["carrier"] else ""),
                "",
            ]
    lines += [f"Live tracker: {SHEET_URL}", "", f"— {STORE_NAME} automated order tracker"]
    return "\n".join(lines)


def _pending_rows_html(pending, today):
    esc = html_lib.escape
    row_html = []
    for r in pending:
        u = urgency(r)
        chip_fg, chip_bg, row_bg = URGENCY_STYLE[u]
        note = label_note(r, today)
        note_html = (('<br><span style="color:#1f4e79;">' + esc(note) + '</span>')
                     if note else '')
        row_html.append(f"""
        <tr style="background:{row_bg};">
          <td style="padding:12px 10px 4px 14px;border-top:1px solid #d9dde3;
                     font-weight:bold;font-size:15px;color:{TEXT};
                     white-space:nowrap;vertical-align:top;">{esc(r['name'])}</td>
          <td style="padding:12px 10px 4px 10px;border-top:1px solid #d9dde3;
                     font-size:13px;color:{TEXT};white-space:nowrap;
                     vertical-align:top;">{r['date'].strftime('%b %d')}</td>
          <td style="padding:12px 10px 4px 10px;border-top:1px solid #d9dde3;
                     font-size:13px;color:{TEXT};white-space:nowrap;
                     vertical-align:top;">{r['bd']} biz day{'s' if r['bd'] != 1 else ''}</td>
          <td style="padding:12px 10px 4px 10px;border-top:1px solid #d9dde3;
                     font-size:13px;color:{TEXT};vertical-align:top;">{esc(r['status'])}</td>
          <td style="padding:12px 14px 4px 10px;border-top:1px solid #d9dde3;
                     vertical-align:top;text-align:right;">
            <span style="display:inline-block;padding:3px 10px;border-radius:12px;
                         font-size:11px;font-weight:bold;letter-spacing:.5px;
                         color:{chip_fg};background:{chip_bg};">{u}</span>
          </td>
        </tr>
        <tr style="background:{row_bg};">
          <td colspan="5" style="padding:0 14px 12px 14px;font-size:12px;
                                 color:#6d7268;line-height:1.5;">
            {esc(r['items'][:300])}{note_html}
            {('<br><span style="color:#9a9e93;">Tracking: ' + esc(r['tracking'])
              + (' (' + esc(r['carrier']) + ')' if r['carrier'] else '') + '</span>')
             if r['tracking'] != '—' else ''}
          </td>
        </tr>""")
    return "".join(row_html)


def _shipped_rows_html(shipped):
    esc = html_lib.escape
    chip_fg, chip_bg, row_bg = URGENCY_STYLE["SHIPPED"]
    row_html = []
    for r in shipped:
        row_html.append(f"""
        <tr style="background:{row_bg};">
          <td style="padding:10px 10px 10px 14px;border-top:1px solid #dceadd;
                     font-weight:bold;font-size:14px;color:{TEXT};
                     white-space:nowrap;vertical-align:top;">{esc(r['name'])}</td>
          <td style="padding:10px;border-top:1px solid #dceadd;font-size:13px;
                     color:{TEXT};white-space:nowrap;
                     vertical-align:top;">{r['date'].strftime('%b %d')}</td>
          <td style="padding:10px;border-top:1px solid #dceadd;font-size:13px;
                     color:{TEXT};white-space:nowrap;vertical-align:top;">
                     scanned {r['shipped_at'].strftime('%b %d')}</td>
          <td style="padding:10px;border-top:1px solid #dceadd;font-size:12px;
                     color:#6d7268;vertical-align:top;">{esc(r['tracking'])}
                     {('(' + esc(r['carrier']) + ')') if r['carrier'] else ''}</td>
          <td style="padding:10px 14px 10px 10px;border-top:1px solid #dceadd;
                     vertical-align:top;text-align:right;">
            <span style="display:inline-block;padding:3px 10px;border-radius:12px;
                         font-size:11px;font-weight:bold;letter-spacing:.5px;
                         color:{chip_fg};background:{chip_bg};">{esc(r['status'].upper())}</span>
          </td>
        </tr>""")
    return "".join(row_html)


def build_html(pending, shipped, today):
    esc = html_lib.escape
    n = len(pending)
    no_label = sum(1 for r in pending if not r["label_date"])
    late = sum(1 for r in pending if not r["label_date"] and r["bd"] > 3)
    summary_bits = []
    if n:
        summary_bits.append(f"{n} order{'s' if n != 1 else ''} waiting")
    if late:
        summary_bits.append(f"{late} LATE")
    if n - no_label:
        summary_bits.append(f"{n - no_label} awaiting USPS scan")
    if shipped:
        summary_bits.append(f"{len(shipped)} shipped")
    if not summary_bits:
        summary_bits.append("nothing waiting")

    if pending:
        pending_block = f"""
        <p style="margin:0 0 14px 0;font-size:13px;line-height:1.6;color:{TEXT};">
          These orders have <b>NOT been scanned by USPS</b>. An order drops off
          this list the moment USPS scans it &mdash; a printed label alone does
          not count. This email repeats every morning until then.</p>
        <table role="presentation" cellpadding="0" cellspacing="0"
               style="width:100%;border-collapse:collapse;">
          <tr>
            <th align="left" style="padding:6px 10px 6px 14px;font-size:11px;
                letter-spacing:1px;color:#8b9083;text-transform:uppercase;">Order</th>
            <th align="left" style="padding:6px 10px;font-size:11px;
                letter-spacing:1px;color:#8b9083;text-transform:uppercase;">Ordered</th>
            <th align="left" style="padding:6px 10px;font-size:11px;
                letter-spacing:1px;color:#8b9083;text-transform:uppercase;">Waiting</th>
            <th align="left" style="padding:6px 10px;font-size:11px;
                letter-spacing:1px;color:#8b9083;text-transform:uppercase;">Status</th>
            <th style="padding:6px 14px 6px 10px;"></th>
          </tr>
          {_pending_rows_html(pending, today)}
        </table>"""
    else:
        pending_block = f"""
        <p style="margin:0 0 14px 0;font-size:14px;line-height:1.6;color:{TEXT};">
          <b>No priority orders are waiting to ship.</b></p>"""

    shipped_block = ""
    if shipped:
        shipped_block = f"""
        <div style="margin-top:18px;padding-top:4px;">
          <div style="font-size:12px;font-weight:bold;letter-spacing:1px;
                      color:#2e7d32;text-transform:uppercase;margin:8px 0 2px 0;">
            Shipped &mdash; confirmed by USPS scan</div>
          <p style="margin:2px 0 8px 0;font-size:12px;color:#6d7268;">
            These just dropped off the reminder list.</p>
          <table role="presentation" cellpadding="0" cellspacing="0"
                 style="width:100%;border-collapse:collapse;">
            {_shipped_rows_html(shipped)}
          </table>
        </div>"""

    return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:{BG};">
<div style="padding:28px 12px;background:{BG};
            font-family:Arial,Helvetica,sans-serif;">
  <table role="presentation" cellpadding="0" cellspacing="0" align="center"
         style="width:100%;max-width:660px;margin:0 auto;background:#ffffff;
                border-radius:10px;overflow:hidden;
                box-shadow:0 2px 8px rgba(47,52,48,.12);">
    <tr>
      <td style="background:{ACCENT};padding:22px 24px;">
        <div style="font-size:20px;font-weight:bold;color:#ffffff;">
          {esc(STORE_NAME)} &mdash; Orders Waiting to Ship</div>
        <div style="font-size:13px;color:#eef1ea;margin-top:4px;">
          {today.strftime('%A, %B %d')} &nbsp;&middot;&nbsp; {' &middot; '.join(summary_bits)}</div>
      </td>
    </tr>
    <tr>
      <td style="padding:20px 24px 8px 24px;">
        {pending_block}
        {shipped_block}
      </td>
    </tr>
    <tr>
      <td style="padding:6px 24px 24px 24px;">
        <a href="{SHEET_URL}"
           style="display:inline-block;background:{ACCENT};color:#ffffff;
                  text-decoration:none;font-size:13px;font-weight:bold;
                  padding:10px 18px;border-radius:6px;">Open live tracker</a>
        <p style="margin:16px 0 0 0;font-size:11px;color:#9a9e93;line-height:1.5;">
          {esc(STORE_NAME)} automated order tracker &middot; sent each morning at 9:00 AM ET
          only when orders are waiting or have just shipped.</p>
      </td>
    </tr>
  </table>
</div>
</body></html>"""


def send(subject, text, html):
    if TEST_TO:
        recipients = [TEST_TO]
        subject = f"[TEST — daily send goes to {SUPPLIER_EMAIL}] {subject}"
        cc = []
    elif SEND_TO:
        recipients, cc = SEND_TO, []
        subject = f"[EOD copy] {subject}"
    else:
        recipients, cc = [SUPPLIER_EMAIL], NOTIFY_CC
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = MAIL_USER
    msg["To"] = ", ".join(recipients)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    # Transient SMTP failures (dropped connection, greylisting, momentary
    # server errors) get SMTP_TRIES attempts before the run fails — same
    # resilience pass as the sync's Google-503 fix.
    last_err = None
    for attempt in range(1, SMTP_TRIES + 1):
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=60) as smtp:
                smtp.login(MAIL_USER, MAIL_PASS)
                smtp.sendmail(MAIL_USER, recipients + cc, msg.as_string())
            return
        except (smtplib.SMTPException, OSError) as e:
            last_err = e
            if attempt < SMTP_TRIES:
                print(f"SMTP attempt {attempt} failed ({e}); "
                      f"retrying in {SMTP_RETRY_WAIT_S}s")
                time.sleep(SMTP_RETRY_WAIT_S)
    raise last_err


def main():
    today = datetime.now(LOCAL_TZ).date()
    pending, shipped = split_high_priority(fetch_orders(), today)
    if not pending and not shipped:
        print("No priority orders waiting or freshly shipped — no email sent.")
        return
    subject = build_subject(pending, shipped)
    send(subject, build_text(pending, shipped, today),
         build_html(pending, shipped, today))
    dest = TEST_TO or (", ".join(SEND_TO) if SEND_TO else SUPPLIER_EMAIL)
    print(f"Sent to {dest}"
          + (f" (cc {', '.join(NOTIFY_CC)})" if NOTIFY_CC and not TEST_TO and not SEND_TO else "")
          + f": {subject}")
    for r in pending:
        print(f"  WAITING {r['name']} {r['bd']}bd {r['status']} [{urgency(r)}]")
    for r in shipped:
        print(f"  SHIPPED {r['name']} scanned {r['shipped_at']} {r['status']}")


if __name__ == "__main__":
    main()
