"""
Koyama Driving School slot watcher (Phase 1)

1. Logs into the e-license reservation site
2. Reads the 技能予約 table for this week and the next few weeks
3. Finds green (予約可能) slots
4. When something new opens, emails you new + still-open slots, grouped by date
5. Logs out (the site doesn't allow multiple sessions at once)
"""
import html
import json
import os
import re
import smtplib
import sys
from datetime import date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

LOGIN_URL = os.environ["KOYAMA_LOGIN_URL"]
STUDENT_ID = os.environ["KOYAMA_STUDENT_ID"]
PASSWORD = os.environ["KOYAMA_PASSWORD"]
GMAIL_ADDRESS = os.environ["GMAIL_ADDRESS"]
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]
NOTIFY_TO = os.environ.get("NOTIFY_TO", GMAIL_ADDRESS)

WEEKS_TO_CHECK = int(os.environ.get("WEEKS_TO_CHECK", "3"))
HEADLESS = os.environ.get("HEADLESS", "1") == "1"
STATE_FILE = Path(os.environ.get("STATE_FILE", "seen_slots.json"))
DEBUG = os.environ.get("DEBUG") == "1"

# Runs in the browser: finds green cells and returns the labels of their row
# and column. The page may contain the table in both orientations, so we
# don't assume which label is the date; Python figures that out.
FIND_GREEN_SLOTS_JS = """
() => {
  const isGreen = (color) => {
    const m = color.match(/\\d+/g);
    if (!m || m.length < 3) return false;
    const [r, g, b] = m.map(Number);
    return g > 180 && g > r + 40 && g > b + 40;
  };
  const text = (el) => (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const results = [];
  for (const table of document.querySelectorAll('table')) {
    const rows = [...table.rows];
    if (rows.length < 2) continue;
    const header = [...rows[0].cells].map(text);
    for (const row of rows.slice(1)) {
      const cells = [...row.cells];
      if (cells.length < 2) continue;
      const rowLabel = text(cells[0]);
      cells.slice(1).forEach((cell, i) => {
        const els = [cell, ...cell.querySelectorAll('*')];
        if (els.some(e => isGreen(getComputedStyle(e).backgroundColor))) {
          results.push({ row: rowLabel, col: header[i + 1] || '' });
        }
      });
    }
  }
  return results;
}
"""

DATE_RE = re.compile(r"(\d{1,2})月(\d{1,2})日\s*(?:[(（]\s*(\S)\s*[)）])?")
# Period + time, with or without a space: "4 11:40", "411:40", "1017:40", "18:40" (= 1 / 8:40)
PERIOD_RE = re.compile(r"(?<!\d)(\d{1,2}?)限?(\d{1,2}:\d{2})")


def parse_slot(row_label, col_label):
    """Return a slot dict, or None if the labels don't contain both a date and a period."""
    date_m = period_m = None
    for label in (row_label, col_label):
        d = DATE_RE.search(label)
        if d:
            date_m = d
        else:
            period_m = PERIOD_RE.search(re.sub(r"\s", "", label)) or period_m
    if not (date_m and period_m):
        return None
    month, day, weekday = int(date_m.group(1)), int(date_m.group(2)), date_m.group(3) or ""
    period, time = int(period_m.group(1)), period_m.group(2)
    return {
        "key": f"{month}/{day}-{period}",
        "month": month, "day": day, "weekday": weekday,
        "period": period, "time": time,
    }


def sort_key(slot):
    month = slot["month"]
    if month < date.today().month - 6:  # January slots seen in December
        month += 12
    return (month, slot["day"], slot["period"])


def login(page):
    page.goto(LOGIN_URL)
    page.locator("input[type='password']").wait_for()
    page.locator("input:visible:not([type='password']):not([type='hidden'])").first.fill(STUDENT_ID)
    page.locator("input[type='password']").fill(PASSWORD)

    button = page.get_by_role("button", name="ログイン")
    if button.count() == 0:
        button = page.get_by_role("link", name="ログイン")
    button.first.click()

    page.get_by_text("技能予約").first.wait_for(timeout=20000)
    page.wait_for_load_state("networkidle")


def read_open_slots(page):
    slots = {}
    for week in range(WEEKS_TO_CHECK):
        raws = page.evaluate(FIND_GREEN_SLOTS_JS)
        parsed_this_week = 0
        for raw in raws:
            if DEBUG:
                print(f"  [debug] row={raw['row']!r}  col={raw['col']!r}")
            slot = parse_slot(raw["row"], raw["col"])
            if slot:
                slots[slot["key"]] = slot
                parsed_this_week += 1
        if raws and not parsed_this_week:
            print(f"WARNING: found {len(raws)} green cells in week {week + 1} "
                  "but couldn't read their dates. Run with DEBUG=1 and share the output.")
        if week < WEEKS_TO_CHECK - 1:
            next_btn = page.get_by_text("次週へ")
            if next_btn.count() == 0:
                break
            next_btn.first.click()
            page.wait_for_load_state("networkidle")
    return slots


def logout(page):
    try:
        page.get_by_text("ログアウト").first.click(timeout=5000)
        page.wait_for_load_state("networkidle")
    except Exception:
        pass


# ---------- Email ----------

def date_label(s):
    return f"{s['month']}/{s['day']} ({s['weekday']})" if s["weekday"] else f"{s['month']}/{s['day']}"


def group_by_date(slots):
    groups = []
    for s in slots:
        label = date_label(s)
        if groups and groups[-1][0] == label:
            groups[-1][1].append(s)
        else:
            groups.append((label, [s]))
    return groups


WEEKEND_COLOR = {"土": "#1a56c4", "日": "#c62828"}


def html_section(title, slots, chip_bg, chip_fg):
    out = [f'<h2 style="font-size:16px;margin:24px 0 8px;color:#222;">{title}</h2>']
    if not slots:
        return out[0] + '<p style="color:#888;margin:0;">None</p>'
    out.append('<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;">')
    for label, day_slots in group_by_date(slots):
        color = WEEKEND_COLOR.get(day_slots[0]["weekday"], "#222")
        chips = "".join(
            f'<span style="display:inline-block;padding:4px 10px;margin:2px 6px 2px 0;'
            f'border-radius:12px;background:{chip_bg};color:{chip_fg};font-weight:600;">'
            f'{s["time"]}</span>'
            for s in day_slots
        )
        out.append(
            f'<tr><td style="padding:6px 16px 6px 0;white-space:nowrap;font-weight:600;'
            f'color:{color};vertical-align:middle;">{html.escape(label)}</td>'
            f'<td style="padding:6px 0;">{chips}</td></tr>'
        )
    out.append("</table>")
    return "".join(out)


def text_section(title, slots):
    lines = [title]
    if not slots:
        return title + "\n  None"
    for label, day_slots in group_by_date(slots):
        lines.append(f"  {label:<10} " + ", ".join(s["time"] for s in day_slots))
    return "\n".join(lines)


def build_email(new_slots, still_open):
    short = lambda s: f"{s['month']}/{s['day']}({s['weekday']}) {s['time']}"
    if len(new_slots) <= 2:
        subject = "🚗 New slot: " + ", ".join(short(s) for s in new_slots)
    else:
        subject = f"🚗 {len(new_slots)} new slots · earliest {short(new_slots[0])}"

    text = (
        text_section(f"NEW ({len(new_slots)})", new_slots)
        + "\n\n"
        + text_section(f"STILL OPEN ({len(still_open)})", still_open)
        + f"\n\n予約サイト: {LOGIN_URL}"
    )

    body = (
        '<div style="font-family:-apple-system,Helvetica,Arial,sans-serif;font-size:15px;'
        'line-height:1.4;max-width:520px;">'
        + html_section(f"🆕 New ({len(new_slots)})", new_slots, "#d6f5cc", "#1b5e20")
        + html_section(f"Still open ({len(still_open)})", still_open, "#eeeeee", "#555555")
        + f'<p style="margin:28px 0 0;"><a href="{html.escape(LOGIN_URL)}" '
        'style="display:inline-block;background:#1a73e8;color:#ffffff;padding:10px 20px;'
        'border-radius:6px;text-decoration:none;font-weight:600;">予約サイトを開く</a></p>'
        "</div>"
    )
    return subject, text, body


def send_email(subject, text, body):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = NOTIFY_TO
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.send_message(msg)


def main():
    seen = set(json.loads(STATE_FILE.read_text())) if STATE_FILE.exists() else set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        page = browser.new_page(locale="ja-JP")
        try:
            login(page)
            current = read_open_slots(page)
        except Exception as e:
            page.screenshot(path="error.png", full_page=True)
            print(f"Failed: {e}\nSaved error.png for debugging.", file=sys.stderr)
            raise
        finally:
            logout(page)
            browser.close()

    new_slots = sorted((s for k, s in current.items() if k not in seen), key=sort_key)
    still_open = sorted((s for k, s in current.items() if k in seen), key=sort_key)

    subject, text, body = build_email(new_slots, still_open)
    print(subject + "\n\n" + text)

    if new_slots:
        send_email(subject, text, body)
        print("\nEmail sent.")
    else:
        print("\nNo new slots, no email.")

    STATE_FILE.write_text(json.dumps(sorted(current), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
