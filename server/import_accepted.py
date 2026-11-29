#!/usr/bin/env python3
"""Move people who accepted (from a list of names) into Message, for one account.

For older LinkedIn "accepted your invitation" emails that never reached the
accept check (e.g. Kshetez's, read on another Mac into a CSV with columns
name,headline,email_date,subject,opened). Those emails carry names, not profile
links, so a person moves only when exactly ONE of that account's requested
people has that full name (accents and case ignored). First names alone never
count. Everything else is listed for a check by hand.

Dry run by default; --apply moves them through the running server
(/api/dm/update, status accepted), the same move as tapping Accepted.

  python3 import_accepted.py names.csv --account k1            # dry run
  python3 import_accepted.py names.csv --account k1 --apply    # move them
"""
import argparse, csv, json, os, sys, unicodedata, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).lower().replace(".", " ").split())


def setting(name, envf):
    for line in open(HERE / envf, encoding="utf-8"):
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--account", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--env", default=".env", help="settings file of the server that will make the move")
    a = ap.parse_args()
    data = Path(os.environ.get("SIDEKICK_DATA_DIR") or setting("SIDEKICK_DATA_DIR", a.env))
    leads = json.load(open(data / "dm-leads.json", encoding="utf-8"))["leads"]
    acct = a.account.lower()
    mine = [l for l in leads if l.get("channel") == "linkedin" and str(l.get("sender") or "a1").lower() == acct]
    requested = {}
    for l in mine:
        if l.get("kind") == "connect" and l.get("status") == "requested":
            requested.setdefault(fold(l.get("name")), []).append(l)
    already = {fold(l.get("name")) for l in mine if l.get("kind") == "message"}
    names = []
    with open(a.csv, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            n = (row.get("name") or "").strip()
            if n and fold(n) not in {fold(x) for x in names}:
                names.append(n)
    move, two, already_in, none, short = [], [], [], [], []
    for n in names:
        k = fold(n)
        if len(k.split()) < 2:
            short.append(n)
        elif k in already:
            already_in.append(n)
        elif len(requested.get(k, [])) == 1:
            move.append(requested[k][0])
        elif len(requested.get(k, [])) > 1:
            two.append(n)
        else:
            none.append(n)
    print(f"{len(names)} names | move to Message: {len(move)} | already in Message: {len(already_in)} | "
          f"not among {acct}'s requests: {len(none)} | first name only: {len(short)} | two people with that name: {len(two)}")
    for l in move:
        print("  move:", l.get("name"), "|", l.get("product"))
    for label, xs in (("first name only, check by hand", short), ("two requested people share this name", two)):
        for n in xs:
            print(f"  {label}: {n}")
    if not a.apply:
        print("dry run, nothing moved (add --apply)")
        return
    port = setting("SIDEKICK_APP_PORT", a.env) or "7790"
    key = setting("SIDEKICK_APP_PASSWORD", a.env)
    ok = 0
    for l in move:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/dm/update",
                                     data=json.dumps({"id": l["id"], "status": "accepted"}).encode(),
                                     headers={"Content-Type": "application/json", "X-Sidekick-Key": key})
        try:
            urllib.request.urlopen(req, timeout=20)
            ok += 1
        except Exception as e:
            print("  failed:", l.get("name"), e)
    print(f"moved {ok} of {len(move)}")


if __name__ == "__main__":
    main()
