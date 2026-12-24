#!/usr/bin/env python3
"""
Export Surgeon's Supabase tables to CSV files, read-only.

Usage (from the folder where you keep the bot, or anywhere):
    pip install requests
    python export_surgeon.py

It reads SUPABASE_URL and SUPABASE_KEY from your environment, the same
values the bot uses. If they are not set, it asks for them.
It never writes to the database; it only reads.

Output: surgeon_export_<date>.zip containing one CSV per table.
"""

import csv
import io
import os
import sys
import time
import zipfile
from datetime import datetime

try:
    import requests
except ImportError:
    sys.exit("The 'requests' package is missing. Run: pip install requests")

TABLES = ["signals", "watch_events", "mentions", "smart_wallets"]
PAGE = 1000


def get_credentials():
    url = os.getenv("SUPABASE_URL", "").strip()
    key = os.getenv("SUPABASE_KEY", "").strip()
    if not url or not key:
        sys.exit("SUPABASE_URL and SUPABASE_KEY must be set.")
    if not url or not key:
        sys.exit("SUPABASE_URL and SUPABASE_KEY are both required.")
    return url.rstrip("/"), key


def fetch_table(session, url, table):
    """Read every row of a table, 1000 at a time, ordered by id."""
    rows = []
    start = 0
    while True:
        headers = {"Range-Unit": "items", "Range": f"{start}-{start + PAGE - 1}"}
        params = {"select": "*", "order": "id.asc"}
        for attempt in range(4):
            try:
                r = session.get(f"{url}/rest/v1/{table}", params=params,
                                headers=headers, timeout=60)
                break
            except requests.RequestException as e:
                if attempt == 3:
                    raise
                print(f"  {table}: network error ({e}), retrying...")
                time.sleep(2 * (attempt + 1))

        if r.status_code == 404:
            print(f"  {table}: table not found, skipping")
            return None
        if r.status_code not in (200, 206):
            print(f"  {table}: error {r.status_code}: {r.text[:300]}")
            return None

        batch = r.json()
        rows.extend(batch)
        if len(batch) < PAGE:
            return rows
        start += PAGE


def to_csv(rows):
    columns = []
    for row in rows:
        for col in row:
            if col not in columns:
                columns.append(col)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buf.getvalue()


def main():
    url, key = get_credentials()
    session = requests.Session()
    session.headers.update({
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    })

    out_name = f"surgeon_export_{datetime.now():%Y%m%d_%H%M}.zip"
    exported = 0
    with zipfile.ZipFile(out_name, "w", zipfile.ZIP_DEFLATED) as z:
        for table in TABLES:
            print(f"Exporting {table}...")
            rows = fetch_table(session, url, table)
            if rows is None:
                continue
            z.writestr(f"{table}.csv", to_csv(rows))
            print(f"  {table}: {len(rows)} rows")
            exported += 1

    if exported == 0:
        os.remove(out_name)
        sys.exit("Nothing was exported. Check the URL and key above.")
    print(f"\nDone: {os.path.abspath(out_name)}")
    send_to_telegram(out_name)


def send_to_telegram(path):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("Telegram not configured; file saved but not sent.")
        return
    with open(path, "rb") as f:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": chat, "caption": "Surgeon data export"},
            files={"document": (os.path.basename(path), f, "application/zip")},
            timeout=120,
        )
    if r.ok and r.json().get("ok"):
        print("Sent to Telegram.")
    else:
        sys.exit(f"Telegram send failed: {r.status_code} {r.text[:300]}")


if __name__ == "__main__":
    main()
