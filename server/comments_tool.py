#!/usr/bin/env python3
"""Load checked LinkedIn comments into a sidekick's Comment list.

    python3 comments_tool.py load COMMENTS.json POSTS.json --account a1 [--data DIR]
    python3 comments_tool.py hold [--keep KEEP.json] [--data DIR]
    python3 comments_tool.py status [--data DIR]

COMMENTS.json: [{"lead_id", "comment"}] written and passed by the comment gate.
POSTS.json: [{"lead_id", "sender", "name", "product", "post_url", "post_date", "post_text"}].
Loading is safe to repeat: a comment already in the list keeps its status
(posted or skipped stay as they are); a waiting one gets the new text.
Nothing here opens LinkedIn or posts anything.
"""
import argparse, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
POST_URL_RE = re.compile(r"^https://(www\.)?linkedin\.com/(posts|feed/update)/[^\s\"'#]+$")


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def read_items(path):
    if not os.path.exists(path):
        return []
    d = json.load(open(path, encoding="utf-8"))
    return d.get("items", []) if isinstance(d, dict) else d


def write_items(path, items):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": now(), "items": items}, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def load(a):
    path = os.path.join(a.data, "li-comments.json")
    posts = {p["lead_id"]: p for p in json.load(open(a.posts, encoding="utf-8"))}
    have = read_items(path)
    by_id = {c["id"]: c for c in have}
    added = updated = kept = refused = 0
    for c in json.load(open(a.comments, encoding="utf-8")):
        p = posts.get(c.get("lead_id"))
        text = (c.get("comment") or "").strip()
        if not p or not text or not POST_URL_RE.match(p.get("post_url") or ""):
            refused += 1
            print("refused (no post link or no comment):", c.get("lead_id"))
            continue
        if p.get("sender") and p["sender"] != a.account:
            refused += 1
            print("refused (post belongs to %s):" % p["sender"], c["lead_id"])
            continue
        old = by_id.get(c["lead_id"])
        if old and old.get("status") not in ("ready", "held"):
            kept += 1
            continue
        row = {
            "id": c["lead_id"], "sender": a.account, "name": p.get("name") or "",
            "product": p.get("product") or "", "post_url": p["post_url"],
            "post_date": p.get("post_date") or "", "post_text": (p.get("post_text") or "")[:1500],
            "comment": text, "status": "ready", "batch": a.batch,
            "added_ts": (old or {}).get("added_ts") or now(), "updated_ts": now(),
        }
        if old:
            if old.get("comment") != text:   # new text: the old tab no longer counts
                for k in ("opened_ts", "fill_token", "fill_state", "fill_why", "fill_ts"):
                    old.pop(k, None)
            old.update(row)
            updated += 1
        else:
            have.append(row)
            by_id[row["id"]] = row
            added += 1
    write_items(path, have)
    print("added %d, updated %d, kept as they were %d, refused %d -> %s" % (added, updated, kept, refused, path))


def hold(a):
    """Take waiting comments off the list (status held) except the ids in KEEP.json.

    Used when a batch is being rewritten: the old text must not be opened.
    `load` puts a held comment back with its new text."""
    path = os.path.join(a.data, "li-comments.json")
    keep = {c.get("lead_id") or c.get("id") for c in json.load(open(a.keep, encoding="utf-8"))} if a.keep else set()
    items = read_items(path)
    n = 0
    for c in items:
        if c.get("status") == "ready" and c.get("id") not in keep:
            c["status"] = "held"
            c["updated_ts"] = now()
            n += 1
    write_items(path, items)
    print("held %d, kept %d waiting -> %s" % (n, sum(1 for c in items if c.get("status") == "ready"), path))


def status(a):
    items = read_items(os.path.join(a.data, "li-comments.json"))
    counts = {}
    for c in items:
        k = (c.get("sender"), c.get("status"))
        counts[k] = counts.get(k, 0) + 1
    for (s, st), n in sorted(counts.items()):
        print(s, st, n)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    l = sub.add_parser("load")
    l.add_argument("comments")
    l.add_argument("posts")
    l.add_argument("--account", required=True)
    l.add_argument("--batch", default=time.strftime("comments %d %b"))
    l.add_argument("--data", default=os.environ.get("SIDEKICK_DATA_DIR") or os.path.join(HERE, "data"))
    h = sub.add_parser("hold")
    h.add_argument("--keep", default="")
    h.add_argument("--data", default=os.environ.get("SIDEKICK_DATA_DIR") or os.path.join(HERE, "data"))
    s = sub.add_parser("status")
    s.add_argument("--data", default=os.environ.get("SIDEKICK_DATA_DIR") or os.path.join(HERE, "data"))
    a = ap.parse_args()
    if not os.path.isdir(a.data):
        sys.exit("no data folder at " + a.data)
    {"load": load, "hold": hold, "status": status}[a.cmd](a)


if __name__ == "__main__":
    main()
