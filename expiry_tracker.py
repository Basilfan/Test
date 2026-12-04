#!/usr/bin/env python3
"""
Expiry tracker for domains and website subscriptions (e.g. Squarespace).

- Domains: expiry date is looked up automatically via RDAP (public registry data).
- Sites / anything else: put the renewal date in the CSV yourself.
- A date in the CSV always overrides the lookup (useful for ccTLDs like .uk
  whose registries often don't publish an expiry date over RDAP).

Usage:
    python expiry_tracker.py tracker.csv                 # report to console + report.html/report.csv
    python expiry_tracker.py tracker.csv --email         # also email anything inside the alert window
    python expiry_tracker.py tracker.csv --alert-days 45 --workers 5

Email settings (environment variables): SMTP_HOST, SMTP_PORT (default 587),
SMTP_USER, SMTP_PASS, MAIL_FROM, MAIL_TO (comma separated).

Run it daily with cron, e.g.:  0 8 * * *  /usr/bin/python3 /path/expiry_tracker.py /path/tracker.csv --email
"""
import argparse
import csv
import html
import json
import os
import smtplib
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
CACHE_FILE = Path(".rdap_cache.json")
CACHE_HOURS = 20
UA = {"User-Agent": "expiry-tracker/1.0", "Accept": "application/rdap+json, application/json"}


def http_json(url, timeout=20):
    req = Request(url, headers=UA)
    with urlopen(req, timeout=timeout) as r:
        return json.load(r)


def load_bootstrap():
    data = http_json(BOOTSTRAP_URL)
    mapping = {}
    for tlds, urls in data["services"]:
        for t in tlds:
            mapping[t.lower()] = urls[0]
    return mapping


def lookup_expiry(domain, bootstrap):
    """Return (iso_date or None, error or None)."""
    domain = domain.strip().lower()
    tld = domain.rsplit(".", 1)[-1]
    base = bootstrap.get(tld)
    if not base:
        return None, f"No RDAP server for .{tld}"
    url = base.rstrip("/") + "/domain/" + domain
    for attempt in range(3):
        try:
            data = http_json(url)
            for ev in data.get("events", []):
                if ev.get("eventAction", "").lower() == "expiration":
                    return ev["eventDate"][:10], None
            return None, "Registry doesn't publish an expiry date"
        except HTTPError as e:
            if e.code == 429:
                time.sleep(3 * (attempt + 1))
                continue
            if e.code == 404:
                return None, "Domain not found"
            return None, f"HTTP {e.code}"
        except (URLError, TimeoutError) as e:
            if attempt == 2:
                return None, f"Network error: {e}"
            time.sleep(2)
    return None, "Rate limited"


def load_cache():
    try:
        return json.loads(CACHE_FILE.read_text())
    except Exception:
        return {}


def status_for(days):
    if days is None:
        return "UNKNOWN"
    if days < 0:
        return "EXPIRED"
    if days <= 7:
        return "CRITICAL"
    if days <= 30:
        return "SOON"
    if days <= 60:
        return "WARNING"
    return "OK"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_file")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--alert-days", type=int, default=60)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--out", default="report")
    args = ap.parse_args()

    with open(args.csv_file, newline="", encoding="utf-8-sig") as f:
        rows = [{k.strip().lower(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]

    cache = load_cache()
    now = time.time()
    need = []
    for r in rows:
        r.setdefault("type", "domain")
        if r["type"].lower() == "domain" and not r.get("renewal_date") and r.get("domain"):
            c = cache.get(r["domain"].lower())
            if not (c and c.get("expiry") and now - c["checked"] < CACHE_HOURS * 3600):
                need.append(r["domain"].lower())
    need = sorted(set(need))

    if need:
        print(f"Looking up {len(need)} domains via RDAP...")
        bootstrap = load_bootstrap()

        def work(d):
            time.sleep(0.2)  # be polite to registries
            return d, lookup_expiry(d, bootstrap)

        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for d, (expiry, err) in ex.map(work, need):
                cache[d] = {"expiry": expiry, "error": err, "checked": now}
        CACHE_FILE.write_text(json.dumps(cache))

    today = date.today()
    results = []
    for r in rows:
        source, err, expiry = "", "", ""
        if r.get("renewal_date"):
            expiry, source = r["renewal_date"][:10], "manual"
        elif r.get("domain"):
            c = cache.get(r["domain"].lower(), {})
            expiry, err, source = c.get("expiry") or "", c.get("error") or "", "rdap"
        days = None
        if expiry:
            try:
                days = (datetime.strptime(expiry, "%Y-%m-%d").date() - today).days
            except ValueError:
                err = f"Bad date: {expiry}"
                expiry = ""
        results.append({
            "name": r.get("name") or r.get("domain", ""),
            "type": r["type"], "domain": r.get("domain", ""), "client": r.get("client", ""),
            "expiry": expiry, "days_left": days, "status": status_for(days),
            "source": source, "note": err or r.get("notes", ""),
        })

    results.sort(key=lambda x: (x["days_left"] is None, x["days_left"] if x["days_left"] is not None else 0))

    # Console
    print(f"\n{'STATUS':9} {'DAYS':>5}  {'EXPIRES':10}  {'NAME':32} CLIENT")
    for x in results:
        d = "" if x["days_left"] is None else x["days_left"]
        print(f"{x['status']:9} {d!s:>5}  {x['expiry']:10}  {x['name'][:32]:32} {x['client']}")

    # CSV + HTML
    with open(args.out + ".csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()) if results else [])
        w.writeheader()
        w.writerows(results)

    colours = {"EXPIRED": "#f8b4b4", "CRITICAL": "#fcd5b5", "SOON": "#fde9a9",
               "WARNING": "#fff6c7", "OK": "#e3f4e1", "UNKNOWN": "#e5e5e5"}
    trs = "".join(
        f"<tr style='background:{colours[x['status']]}'>"
        + "".join(f"<td>{html.escape(str(x[k]) if x[k] is not None else '')}</td>"
                  for k in ("status", "days_left", "expiry", "name", "type", "client", "source", "note"))
        + "</tr>" for x in results)
    Path(args.out + ".html").write_text(
        "<meta charset='utf-8'><title>Expiry report</title>"
        "<style>body{font:14px sans-serif;margin:24px}table{border-collapse:collapse;width:100%}"
        "td,th{padding:6px 10px;border-bottom:1px solid #ccc;text-align:left}</style>"
        f"<h2>Expiry report – {today}</h2><table><tr><th>Status<th>Days<th>Expires<th>Name<th>Type"
        f"<th>Client<th>Source<th>Note</tr>{trs}</table>", encoding="utf-8")
    print(f"\nWrote {args.out}.html and {args.out}.csv")

    # Email
    if args.email:
        due = [x for x in results if x["days_left"] is not None and x["days_left"] <= args.alert_days]
        unknown = [x for x in results if x["status"] == "UNKNOWN"]
        if not due:
            print("Nothing inside the alert window; no email sent.")
            return
        lines = [f"{x['status']:9} {x['days_left']:>4}d  {x['expiry']}  {x['name']}  ({x['client']})" for x in due]
        if unknown:
            lines += ["", f"{len(unknown)} items have no known expiry date (check the report)."]
        msg = EmailMessage()
        msg["Subject"] = f"{len(due)} domains/sites expiring within {args.alert_days} days"
        msg["From"], msg["To"] = os.environ["MAIL_FROM"], os.environ["MAIL_TO"]
        msg.set_content("\n".join(lines))
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 587))) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            s.send_message(msg)
        print(f"Emailed {len(due)} items.")


if __name__ == "__main__":
    main()
