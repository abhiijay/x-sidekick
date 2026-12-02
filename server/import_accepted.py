#!/usr/bin/env python3
"""Move people who accepted (from a list of names) into Message, for one account.

For older LinkedIn "accepted your invitation" emails that never reached the
accept check (e.g. Kshetez's, read on another Mac into a CSV with columns
name,headline,email_date,subject,opened). Those emails carry names, not profile
links, so a person moves only when exactly ONE of that account's requested
people has that full name (accents and case ignored). First names alone never
count. Everything else is listed for a check by hand.

Also reads LinkedIn's own export, Connections.csv (Settings, Data privacy, Get a
copy of your data, Connections): those rows carry the profile link, so a match is
by link, which is exact. Anyone there who is still on the connect list unsent is
taken off it (skipped: already connected), and anyone requested moves to Message.

Dry run by default; --apply moves them through the running server
(/api/dm/update, status accepted), the same move as tapping Accepted.

  python3 import_accepted.py names.csv --account k1            # dry run
  python3 import_accepted.py names.csv --account k1 --apply    # move them
"""
import argparse, csv, io, json, os, re, sys, unicodedata, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).lower().replace(".", " ").split())


def slug(u):
    m = re.search(r"linkedin\.com/in/([^/?#]+)", u or "", re.I)
    return urllib.request.unquote(m.group(1)).lower().strip("/") if m else ""


def rows_from_text(t):
    """Names CSV (name,...) or LinkedIn's Connections.csv (notes, then First Name,Last Name,URL,...)."""
    csv.field_size_limit(10 ** 9)
    t = t.lstrip("\ufeff")
    i = t.find("First Name,")
    if i >= 0:
        return [{"name": (r.get("First Name", "") + " " + r.get("Last Name", "")).strip(), "url": r.get("URL", "")}
                for r in csv.DictReader(io.StringIO(t[i:]))]
    return [{"name": r.get("name") or "", "url": r.get("url") or r.get("URL") or ""} for r in csv.DictReader(io.StringIO(t))]


def read_rows(path):
    return rows_from_text(open(path, encoding="utf-8-sig").read())


def plan(leads, rows, acct):
    """Who to take off the connect list (already connected, never sent) and who to move to Message."""
    acct = acct.lower()
    mine = [l for l in leads if l.get("channel") == "linkedin" and str(l.get("sender") or "a1").lower() == acct]
    requested = {}
    for l in mine:
        if l.get("kind") == "connect" and l.get("status") == "requested":
            requested.setdefault(fold(l.get("name")), []).append(l)
    already = {fold(l.get("name")) for l in mine if l.get("kind") == "message"}
    already_slugs = {slug(l.get("profile_url")) for l in mine if l.get("kind") == "message"} - {""}
    links = {slug(r["url"]) for r in rows} - {""}
    by_link = {l["id"]: l for l in mine if l.get("kind") == "connect" and slug(l.get("profile_url")) in links}
    linked = {slug(l.get("profile_url")) for l in by_link.values()}
    unsent = [l for l in by_link.values() if l.get("status") == "ready"]
    move = [l for l in by_link.values() if l.get("status") == "requested" and slug(l.get("profile_url")) not in already_slugs]
    names = []
    for r in rows:
        n = r["name"].strip()
        if r["url"] and slug(r["url"]) in linked:
            continue
        if n and fold(n) not in {fold(x) for x in names}:
            names.append(n)
    two, already_in, none, short = [], [], [], []
    for n in names:
        k = fold(n)
        if len(k.split()) < 2:
            short.append(n)
        elif k in already:
            already_in.append(n)
        elif len(requested.get(k, [])) == 1:
            if requested[k][0] not in move:
                move.append(requested[k][0])
        elif len(requested.get(k, [])) > 1:
            two.append(n)
        else:
            none.append(n)
    return {"rows": len(rows), "by_link": len(by_link), "unsent": unsent, "move": move,
            "names": len(names), "already_in": already_in, "none": none, "short": short, "two": two}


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
    p = plan(leads, read_rows(a.csv), acct)
    unsent, move = p["unsent"], p["move"]
    print(f"{p['rows']} rows | matched by profile link: {p['by_link']} | already connected, off the connect list: {len(unsent)}")
    for l in unsent:
        print("  off the connect list:", l.get("name"), "|", l.get("product"))
    print(f"{p['names']} names without a link match | move to Message: {len(move)} | already in Message: {len(p['already_in'])} | "
          f"not among {acct}'s requests: {len(p['none'])} | first name only: {len(p['short'])} | two people with that name: {len(p['two'])}")
    for l in move:
        print("  move:", l.get("name"), "|", l.get("product"))
    for label, xs in (("first name only, check by hand", p["short"]), ("two requested people share this name", p["two"])):
        for n in xs:
            print(f"  {label}: {n}")
    if not a.apply:
        print("dry run, nothing moved (add --apply)")
        return
    port = setting("SIDEKICK_APP_PORT", a.env) or "7790"
    key = setting("SIDEKICK_APP_PASSWORD", a.env)
    ok = 0
    for l in unsent:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/dm/update",
                                     data=json.dumps({"id": l["id"], "status": "skipped",
                                                      "reason": "already connected (LinkedIn connections export)"}).encode(),
                                     headers={"Content-Type": "application/json", "X-Sidekick-Key": key})
        try:
            urllib.request.urlopen(req, timeout=20)
        except Exception as e:
            print("  failed:", l.get("name"), e)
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
