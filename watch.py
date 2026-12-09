import hashlib
import json
import os
import random
import re
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

STATE_FILE = Path("state.json")
FAIL_THRESHOLD = 6  # ~1hr of consecutive failures at a 10min schedule before we warn once
SHOWTIME_RE = re.compile(r"\b\d{1,2}:\d{2}\s?(AM|PM)\b", re.I)

TARGETS = [
    {
        "key": "BWCB_1216",
        "label": "Broadway Cinemas Coimbatore - 16 Dec",
        "url": "https://in.bookmyshow.com/cinemas/coim/broadway-cinemas-coimbatore/buytickets/BWCB/20261216",
        "type": "cinema_date",
        "date": "20261216",
    },
    {
        "key": "BWCB_1217",
        "label": "Broadway Cinemas Coimbatore - 17 Dec",
        "url": "https://in.bookmyshow.com/cinemas/coim/broadway-cinemas-coimbatore/buytickets/BWCB/20261217",
        "type": "cinema_date",
        "date": "20261217",
    },
    {
        "key": "DUNE3_BMS_1216",
        "label": "Dune: Part Three - BookMyShow (Coimbatore, English) - 16 Dec",
        "url": "https://in.bookmyshow.com/movies/coimbatore/dune-part-three/buytickets/ET00526290/20261216?etCodes=*&language=english&refEventCode=ET00526290",
        "type": "movie_listing",
    },
    {
        "key": "DUNE3_SEATS_1216",
        "label": "Dune: Part Three (Rows A-H, Coimbatore) - 16 Dec",
        "url": "https://in.bookmyshow.com/movies/coimbatore/dune-part-three/buytickets/ET00526290/20261216?etCodes=*&language=english&refEventCode=ET00526290",
        "type": "seat_check",
        "target_rows": ["A", "B", "C", "D", "E", "F", "G", "H"],
    },
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def new_page(browser):
    context = browser.new_context(
        user_agent=USER_AGENT,
        locale="en-IN",
        timezone_id="Asia/Kolkata",
        viewport={"width": 1366, "height": 900},
    )
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return context, context.new_page()


REDIRECT_POLL_SECONDS = 10
CONTENT_POLL_SECONDS = 12


def page_text(page):
    try:
        return page.inner_text("main")
    except Exception:
        return page.inner_text("body")


def check_cinema_date(page, target):
    deadline = time.monotonic() + REDIRECT_POLL_SECONDS
    while time.monotonic() < deadline:
        if target["date"] not in page.url:
            break
        page.wait_for_timeout(400)

    live = target["date"] in page.url
    text = page_text(page) if live else ""
    return live, text


def check_movie_listing(page, target):
    deadline = time.monotonic() + CONTENT_POLL_SECONDS
    text = ""
    live = False
    while time.monotonic() < deadline:
        text = page_text(page)
        live = bool(SHOWTIME_RE.search(text))
        if live:
            break
        page.wait_for_timeout(500)
    if not live:
        print(f"[debug] {target['key']} title={page.title()!r} url={page.url!r}")
        print(f"[debug] {target['key']} not-live snapshot: {text[:600]!r}")
    return live, (text if live else "")


def extract_rows_from_payload(data, target_rows):
    """Parse BookMyShow seat layout JSON for open seats in target_rows."""
    open_by_row = {}

    def walk(node):
        if isinstance(node, dict):
            if "PhyRowId" in node and "objSeat" in node:
                row_id = str(node["PhyRowId"]).strip().upper()
                if row_id in target_rows:
                    seats = node.get("objSeat") or []
                    avail = [
                        s.get("SeatId") or s.get("GridSeatNum") or "?"
                        for s in seats
                        if str(s.get("SeatStatus")) == "0"
                    ]
                    if avail:
                        open_by_row.setdefault(row_id, []).extend(avail)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return open_by_row


def check_seats(page, target):
    """Click each visible showtime on the page and check for open seats in target_rows."""
    if target.get("date"):
        live, _ = check_cinema_date(page, target)
    else:
        live, _ = check_movie_listing(page, target)

    if not live:
        return False, ""

    target_rows = {r.upper() for r in target.get("target_rows", ["A", "B", "C", "D", "E", "F", "G", "H"])}
    listing_url = page.url
    captured_layouts = []

    def handle_response(resp):
        if resp.status == 200 and "json" in resp.headers.get("content-type", ""):
            try:
                body = resp.json()
                if "objRow" in json.dumps(body):
                    captured_layouts.append(body)
            except Exception:
                pass

    page.on("response", handle_response)

    # Collect all showtime pills on the page (handles duplicate times across different cinemas)
    showtime_locators = page.locator("div, a, button").filter(has_text=re.compile(r"^\d{1,2}:\d{2}\s?(AM|PM)$", re.I))
    count = showtime_locators.count()

    matches = []
    for idx in range(count):
        captured_layouts.clear()
        try:
            pill = showtime_locators.nth(idx)
            if not pill.is_visible(timeout=1500):
                continue
            showtime_str = pill.inner_text().strip()
            pill.click(timeout=3000)
            page.wait_for_timeout(1200)

            for btn_label in ("Accept", "Select Seats", "Proceed"):
                btn = page.get_by_role("button", name=re.compile(btn_label, re.I)).first
                if btn.is_visible(timeout=800):
                    btn.click()
                    page.wait_for_timeout(1500)

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not captured_layouts:
                page.wait_for_timeout(300)

            open_by_row = {}
            for payload in captured_layouts:
                found = extract_rows_from_payload(payload, target_rows)
                for r, s_list in found.items():
                    open_by_row.setdefault(r, []).extend(s_list)

            if open_by_row:
                row_summary = ", ".join(
                    f"Row {r} ({len(open_by_row[r])} free)" for r in sorted(open_by_row)
                )
                matches.append(f"Slot #{idx + 1} ({showtime_str}): {row_summary}")

        except Exception as e:
            print(f"[debug] {target['key']} skipped slot #{idx + 1}: {e}")
        finally:
            if page.url != listing_url:
                page.goto(listing_url, wait_until="load", timeout=30000)
                page.wait_for_timeout(1500)
            else:
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)

    if not matches:
        return False, ""

    return True, "\n".join(matches)


def check(browser, target):
    context, page = new_page(browser)
    try:
        wait_until = "networkidle" if target["type"] == "cinema_date" else "load"
        page.goto(target["url"], wait_until=wait_until, timeout=45000)

        title = page.title().lower()
        blocked_titles = ("moment", "checking", "attention required", "access denied", "blocked")
        if any(t in title for t in blocked_titles):
            raise RuntimeError(f"blocked by challenge/block page (title={title!r})")

        if target["type"] == "cinema_date":
            live, text = check_cinema_date(page, target)
        elif target["type"] == "seat_check":
            live, text = check_seats(page, target)
        else:
            live, text = check_movie_listing(page, target)

        digest = hashlib.sha256(text.encode()).hexdigest() if text else None
        return live, digest, text
    finally:
        context.close()


def main():
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    state = load_state()
    meta = state.setdefault("_meta", {"consecutive_failures": 0, "warned": False})
    notifications = []
    any_success = False
    any_failure = False

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )

        for target in TARGETS:
            key = target["key"]
            prev = state.get(key, {"live": False, "hash": None})
            try:
                live, digest, text = check(browser, target)
                any_success = True
            except Exception as e:
                print(f"[warn] {key} check failed: {e}")
                any_failure = True
                time.sleep(random.uniform(3, 6))
                continue

            t_type = target["type"]
            if t_type == "seat_check":
                if live and (not prev.get("live") or digest != prev.get("hash")):
                    notifications.append(
                        f"Seats available in rows A-H for {target['label']}:\n{text}\n\n{target['url']}"
                    )
            else:
                is_movie = t_type == "movie_listing"
                if live and not prev.get("live"):
                    verb = "Shows just opened" if is_movie else "Booking page is now LIVE"
                    notifications.append(f"{verb} for {target['label']}:\n{target['url']}")
                elif live and prev.get("live") and digest != prev.get("hash"):
                    verb = "Showtimes changed" if is_movie else "Booking page changed"
                    notifications.append(f"{verb} for {target['label']}:\n{target['url']}")

            state[key] = {"live": live, "hash": digest}
            time.sleep(random.uniform(2, 4))

        browser.close()

    if any_success:
        meta["consecutive_failures"] = 0
        meta["warned"] = False
    elif any_failure:
        meta["consecutive_failures"] = meta.get("consecutive_failures", 0) + 1
        if meta["consecutive_failures"] >= FAIL_THRESHOLD and not meta.get("warned"):
            notifications.append(
                "Watcher has failed to load BookMyShow pages for a while "
                "(likely blocked or the site changed). Check it manually."
            )
            meta["warned"] = True

    state["_meta"] = meta
    save_state(state)

    for msg in notifications:
        try:
            send_telegram(token, chat_id, msg)
        except Exception as e:
            print(f"[error] failed to send telegram message: {e}")
        time.sleep(1)

    print(f"Sent {len(notifications)} notification(s)." if notifications else "No changes detected.")


if __name__ == "__main__":
    main()
