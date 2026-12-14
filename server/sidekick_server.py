#!/usr/bin/env python3
"""X reply sidekick server - phone app backend + legacy extension queue.

Replaces tools/x-reply-extension/queue-server.py. Python stdlib only.

Two listeners, one process (so every write goes through one lock):

  LEGACY  127.0.0.1:7781  exact queue-server.py API, no auth, for the Chrome
                          extension on this Mac. Never expose this port.
  APP     127.0.0.1:7790  the Android app (PWA) + its API + Claude callbacks.
                          This is the port you expose through ngrok.
                          /app/*    static PWA files (no secrets in them)
                          /api/*    needs header  X-Sidekick-Key: <APP_PASSWORD>
                          /agent/*  needs header  Authorization: Bearer <job token>
                                    (one random token per job, expires, never stored
                                    anywhere but this server's data dir)
                          anything else -> forwarded to Armory when
                                    ARMORY_PASSTHROUGH is set (optional)

Secrets come from environment variables or a `.env` file next to this script
(gitignored). Nothing secret is ever committed. See ../README.md.

SAFETY: never posts, likes, follows or DMs on X, and never messages anyone on
LinkedIn. Claude only writes drafts and shortlists back into the queue, and DM
leads are loaded by server/dm_tool.py; a human presses Reply or Send.
"""
import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_SIDEKICK = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import dm_gate  # noqa: E402  the message gate (2026-12-13)
APP_DIR = os.path.join(REPO_SIDEKICK, "app")
KNOWLEDGE_DIR = os.path.join(REPO_SIDEKICK, "knowledge")


# ---------------------------------------------------------------- config

def load_dotenv(path):
    """Minimal KEY=VALUE loader. Real env vars win over the file."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), v)


# A second sidekick on the same computer (another LinkedIn account) runs the
# same code with its own settings file: SIDEKICK_ENV_FILE=.env.a2 ./start.sh
load_dotenv(os.path.join(HERE, os.environ.get("SIDEKICK_ENV_FILE") or ".env"))


def env(name, default=""):
    return os.environ.get(name, default).strip()


APP_PASSWORD = env("SIDEKICK_APP_PASSWORD")
APP_PORT = int(env("SIDEKICK_APP_PORT", "7790"))
LEGACY_PORT = int(env("SIDEKICK_LEGACY_PORT", "7781"))  # 0 disables
# "Open 20 in Chrome" on the LinkedIn connect list opens profiles in this Mac browser.
TABS_BROWSER = env("SIDEKICK_TABS_BROWSER", "Google Chrome")
# Another account's LinkedIn mail forwarded into this inbox: "k1:kshetez@x.com, a2:jai@y.com".
LI_ACCEPT_FORWARDED = {m.group(2).lower(): m.group(1).lower() for m in
                       re.finditer(r"(\w+)\s*:\s*([^\s,]+@[^\s,]+)", env("LI_ACCEPT_FORWARDED"))}
PUBLIC_URL = env("SIDEKICK_PUBLIC_URL").rstrip("/")
DATA_DIR = env("SIDEKICK_DATA_DIR") or os.path.join(HERE, "data")
# Files a lead carries (report PDFs). Put there by Cowork; the app only reads them.
ATTACH_DIR = os.path.join(DATA_DIR, "attachments")
ATTACH_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
EXTRA_ORIGINS = tuple(o.strip().rstrip("/") for o in env("SIDEKICK_ALLOWED_ORIGINS").split(",") if o.strip())

ARMORY_URL = env("ARMORY_URL").rstrip("/")
ARMORY_USER = env("ARMORY_USER")
# DataForSEO login, used only for the one-question ChatGPT check a write job may
# ask for (see chatgpt_ask). Optional: without it that check is simply off.
DFS_LOGIN = env("DATAFORSEO_LOGIN")
DFS_PASSWORD = env("DATAFORSEO_PASSWORD")
ASK_PER_LEAD = 2            # buyer questions one write job may ask per person
ARMORY_PASS = env("ARMORY_PASS")
ARMORY_PASSTHROUGH = env("ARMORY_PASSTHROUGH").rstrip("/")

ROUTINE_FIRE_URL = env("ROUTINE_FIRE_URL")
ROUTINE_TOKEN = env("ROUTINE_TOKEN")
# LinkedIn accepts, read from LinkedIn's emails (accept_watch.py). The address is
# the Gmail the LinkedIn account uses; the password is a Gmail app password.
LI_ACCEPT_EMAIL = env("LI_ACCEPT_EMAIL")
LI_ACCEPT_APP_PASSWORD = env("LI_ACCEPT_APP_PASSWORD").replace(" ", "")
LI_ACCEPT_EVERY_MIN = max(5, int(env("LI_ACCEPT_EVERY_MIN", "10") or 10))
# Accepted people are moved at once, but Write with Claude starts at most this often,
# so a run covers everyone accepted since the last one instead of one run each.
LI_ACCEPT_WRITE_EVERY_MIN = max(10, int(env("LI_ACCEPT_WRITE_EVERY_MIN", "120") or 120))

# Two-device sync. The server that cannot be reached from outside (the Mac)
# names the one that can (the phone, behind ngrok) as its peer and does all the
# calling: it pulls what changed there and pushes what changed here.
PEER_URL = env("SIDEKICK_PEER_URL").rstrip("/")
PEER_PASSWORD = env("SIDEKICK_PEER_PASSWORD") or APP_PASSWORD
PEER_EVERY_S = max(10, int(env("SIDEKICK_PEER_EVERY_S", "40") or 40))
# Google Sheet of every LinkedIn person (sheet/Code.gs deployed as a web app).
SHEET_URL = env("SIDEKICK_SHEET_URL")
SHEET_TOKEN = env("SIDEKICK_SHEET_TOKEN")
SHEET_EVERY_S = max(20, int(env("SIDEKICK_SHEET_EVERY_S", "60") or 60))
# The sheet's Sender column: which LinkedIn account this phone works from.
SHEET_SENDER = (env("SIDEKICK_SHEET_SENDER", "a1") or "a1").strip().lower()
# How established this LinkedIn account is. A "new" account (few connections,
# no history) gets few accepts from big founders, and every request counts
# against the weekly limit, so Find more only offers people it can reach.
ACCOUNT_STAGE = "new" if (env("SIDEKICK_ACCOUNT_STAGE", "") or "").strip().lower() == "new" else "established"
# More than one LinkedIn account on one sidekick. Each browser picks the account
# it works as (the app sends it as X-Sidekick-Account, remembered per browser),
# and everyone still lives in one people list, so a person one account has is
# never offered to another. SIDEKICK_ACCOUNTS="a1:Name, a2:Name:new" names them
# for the app's switch; names stay in .env, never in this public repo. A code a
# browser asks for that is not listed still works and counts as a new account.
ACCOUNT_CODE_RE = re.compile(r"^[a-z][0-9]{1,2}$")


def parse_accounts(raw):
    out = {}
    for part in (raw or "").split(","):
        bits = [b.strip() for b in part.split(":")]
        code = bits[0].lower() if bits else ""
        if not ACCOUNT_CODE_RE.match(code):
            continue
        rest = bits[1:]
        stage = "new" if any(b.lower() == "new" for b in rest) else "established"
        label = next((b for b in rest if b and b.lower() not in ("new", "established")), "")
        out[code] = {"label": label[:40], "stage": stage}
    if SHEET_SENDER not in out:
        out = dict([(SHEET_SENDER, {"label": "", "stage": ACCOUNT_STAGE})] + list(out.items()))
    return out


ACCOUNTS = parse_accounts(env("SIDEKICK_ACCOUNTS"))
REQ = threading.local()


def account():
    """The LinkedIn account this request works as (a1, a2, ...). Background
    work (the sheet, the acceptance emails) is this device's own account."""
    return getattr(REQ, "account", None) or SHEET_SENDER


def account_stage(code=None):
    code = code or account()
    if code in ACCOUNTS:
        return ACCOUNTS[code]["stage"]
    return ACCOUNT_STAGE if code == SHEET_SENDER else "new"


def request_account(raw):
    code = str(raw or "").strip().lower()
    return code if ACCOUNT_CODE_RE.match(code) else None


def accounts_list():
    codes = list(ACCOUNTS) + ([account()] if account() not in ACCOUNTS else [])
    return [{"code": c, "label": (ACCOUNTS.get(c) or {}).get("label") or "", "stage": account_stage(c),
             "home": c == SHEET_SENDER} for c in codes]
if PEER_URL and PEER_URL == PUBLIC_URL:
    # The public URL belongs to the peer, so Claude's callbacks would land there
    # and not here. Find more and Write with Claude stay on the peer.
    PUBLIC_URL = ""

JOB_TOKEN_TTL = 3 * 3600
SCOUT_WINDOW_HOURS = 24
SCOUT_CHUNK = 10
SCOUT_MAX_CANDIDATES = 60
# Scout keeps posts in this language only ("en" by default, empty = any).
SCOUT_LANG = (os.environ.get("SIDEKICK_SCOUT_LANG", "en") or "").strip().lower()
VOICE_EXAMPLES = 80
DRAFT_CHUNK = 20            # items per routine run; keeps each payload draftable

# Retention. These were sized for a handful of replies a day. At 100/day every
# one of them went binding inside a month, and the two corpora are the ones that
# actually hurt: dropping old sends is the same history loss that archiving the
# queue already caused once. Files stay under 10MB and load in tens of ms at
# these sizes, so the headroom is nearly free.
SENDS_KEEP = 20000          # ~200 days at 100/day
REJECTS_KEEP = 20000
JOBS_KEEP = 400             # ~2 months at 5 chunked runs/day
SCOUT_RUNS_KEEP = 60

QUEUE_FILE = os.path.join(DATA_DIR, "reply-queue.json")
OUTREACH_FILE = os.path.join(DATA_DIR, "outreach-queue.json")
JOBS_FILE = os.path.join(DATA_DIR, "jobs.json")
SCOUT_FILE = os.path.join(DATA_DIR, "scout-runs.json")
BLOCK_FILE = os.path.join(DATA_DIR, "blocklist.json")
# Every reply he actually sends, kept outside the queue. The queue gets archived
# and trimmed, which silently dropped 92 of 102 real sends out of the drafting
# context; the voice corpus must not be able to lose history that way again.
SENDS_FILE = os.path.join(DATA_DIR, "voice-sends.json")
# Drafts he threw away, with the reason. The negative half of the voice corpus.
REJECTS_FILE = os.path.join(DATA_DIR, "rejected-drafts.json")
# One bounded record per builder he replies to. See the people section below.
PEOPLE_FILE = os.path.join(DATA_DIR, "people.json")
# Read-only baseline shipped in the repo, used to seed and to backfill.
SENDS_BASELINE = os.path.join(KNOWLEDGE_DIR, "voice-corpus", "abhiijay-real-sends.json")
WATCHLIST_FILE = env("SIDEKICK_WATCHLIST") or os.path.join(KNOWLEDGE_DIR, "tools", "x-reply-scout-watchlist.md")

LEGACY_ORIGINS = ("https://x.com", "https://twitter.com", "https://pro.x.com",
                  "https://www.reddit.com", "https://old.reddit.com",
                  "https://new.reddit.com", "https://reddit.com",
                  "https://www.linkedin.com", "https://linkedin.com")
MAX_ITEMS = 500
MAX_OUTREACH_ITEMS = 500

LOCK = threading.RLock()  # every read-modify-write of a data file


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    sys.stderr.write("[sidekick] %s\n" % msg)


# ---------------------------------------------------------------- storage

def _load(path, key="items"):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get(key, []) if isinstance(data, dict) else data
    except (json.JSONDecodeError, OSError):
        # Never destroy a corrupt file silently; move it aside.
        os.rename(path, path + ".corrupt-" + time.strftime("%Y%m%d-%H%M%S"))
        return []


def _save(path, items, key="items"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": now_str(), key: items}, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def load_queue():
    return _load(QUEUE_FILE)


def save_queue(items):
    _save(QUEUE_FILE, items[:MAX_ITEMS])


def load_outreach():
    return _load(OUTREACH_FILE)


def save_outreach(items):
    _save(OUTREACH_FILE, items[:MAX_OUTREACH_ITEMS])


def load_jobs():
    return _load(JOBS_FILE, "jobs")


def save_jobs(jobs):
    _save(JOBS_FILE, jobs[:JOBS_KEEP], "jobs")


def handle_key(value):
    """Lowercase bare handle for comparisons ("@Foo" -> "foo")."""
    return str(value or "").strip().lstrip("@").lower()


def load_blocklist():
    return _load(BLOCK_FILE)


def blocked_set():
    return {handle_key(b.get("handle")) for b in load_blocklist()}


def block_handle(body):
    handle = normalize_x_handle(body.get("handle"))
    if not handle:
        return 400, {"error": "valid X handle required"}
    items = load_blocklist()
    if handle.lower() not in {handle_key(b.get("handle")) for b in items}:
        items.insert(0, {"handle": handle, "ts": now_str(),
                         "reason": str(body.get("reason") or "")[:300]})
        _save(BLOCK_FILE, items[:2000])
    # Drop anything of theirs still waiting for a reply.
    queue = load_queue()
    skipped = 0
    for i in queue:
        if handle_key(i.get("author")) == handle.lower() and i.get("status") in ("queued", "drafted"):
            i["status"] = "skipped"
            i["agent_note"] = "blocked author"
            skipped += 1
    if skipped:
        save_queue(queue)
    return 200, {"ok": True, "handle": handle, "skipped": skipped}


def unblock_handle(body):
    key = handle_key(body.get("handle"))
    items = load_blocklist()
    kept = [b for b in items if handle_key(b.get("handle")) != key]
    _save(BLOCK_FILE, kept)
    return 200, {"ok": True, "removed": len(items) - len(kept)}


def engagement_gap(views, likes, replies, retweets):
    """High views + low engagement = people see it but few have replied yet,
    so a good reply is likely to be seen. Returns (flag, ratio)."""
    views = views or 0
    eng = (likes or 0) + (replies or 0) + (retweets or 0)
    ratio = round(views / (eng + 1), 1)
    flag = views >= 1000 and (replies or 0) <= 10 and eng <= views * 0.02
    return flag, ratio


def load_scout_runs():
    return _load(SCOUT_FILE, "runs")


def save_scout_runs(runs):
    _save(SCOUT_FILE, runs[:SCOUT_RUNS_KEEP], "runs")


# ---------------------------------------------------------------- X helpers

def normalize_x_handle(value):
    handle = str(value or "").strip()
    handle = re.sub(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/", "", handle, flags=re.I)
    handle = handle.split("/")[0].split("?")[0].lstrip("@").strip()
    return handle if re.fullmatch(r"[A-Za-z0-9_]{1,50}", handle) else None


def tweet_id_from_url(url):
    m = re.search(r"/status(?:es)?/(\d+)", url or "")
    return m.group(1) if m else None


def item_key_from_url(platform, url):
    url = url or ""
    if platform == "reddit":
        m = re.search(r"/comments/([a-z0-9]+)", url)
        if m:
            return "t3_" + m.group(1)
    elif platform == "linkedin":
        m = re.search(r"(urn:li:[a-zA-Z]+:\d+)", url)
        if m:
            return m.group(1)
    return url.split("?")[0].rstrip("/")[:300] or None


def clean_tweet_url(url):
    """Canonical https://x.com/<handle>/status/<id> (drops ?s=20 share junk)."""
    m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,50})/status(?:es)?/(\d+)", url or "")
    if not m:
        return url
    return "https://x.com/%s/status/%s" % (m.group(1), m.group(2))


def first_url(text):
    m = re.search(r"https?://\S+", text or "")
    return m.group(0).rstrip(").,") if m else ""


def parse_x_time(value):
    try:
        return datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y")
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- queue ops (shared by both ports)

def queue_add(body):
    """Same rules as queue-server.py /queue/add. Returns (code, payload)."""
    platform = str(body.get("platform", "x")).lower()
    items = load_queue()
    if platform == "x" or body.get("tweet_url"):
        if not body.get("tweet_url") or not (body.get("tweet_text") or body.get("text_missing")):
            return 400, {"error": "tweet_url and tweet_text required"}
        tid = tweet_id_from_url(body["tweet_url"])
        # Any status counts as a duplicate, not just queued/drafted. Limiting it to
        # those two let a post he had already replied to or skipped be queued again
        # and re-drafted from scratch.
        dup = next((i for i in items if tid and i.get("tweet_id") == tid), None)
        if dup:
            return 200, {"ok": True, "duplicate": True, "id": dup.get("id"),
                         "status": dup.get("status")}
        item = {
            "id": uuid.uuid4().hex[:8],
            "ts": now_str(),
            "platform": "x",
            "tweet_url": str(body["tweet_url"])[:500],
            "tweet_id": tid,
            "tweet_text": str(body.get("tweet_text") or "")[:4000],
            "author": str(body.get("author", ""))[:100],
            "author_followers": body.get("author_followers"),
            "note": str(body.get("note", ""))[:500],
            "status": "queued",
            "drafts": [],
        }
        if body.get("text_missing"):
            item["text_missing"] = True
        if body.get("source"):
            item["source"] = str(body["source"])[:40]
    elif platform in ("reddit", "linkedin"):
        if not body.get("url") or not (body.get("text") or body.get("title")):
            return 400, {"error": "url and text/title required"}
        key = (str(body["item_key"])[:300] if body.get("item_key")
               else item_key_from_url(platform, body["url"]))
        if key and any(i.get("item_key") == key and i.get("status") in ("queued", "drafted") for i in items):
            return 200, {"ok": True, "duplicate": True}
        item = {
            "id": uuid.uuid4().hex[:8],
            "ts": now_str(),
            "platform": platform,
            "url": str(body["url"])[:500],
            "item_key": key,
            "title": str(body.get("title", ""))[:400],
            "text": str(body.get("text", ""))[:3000],
            "author": str(body.get("author", ""))[:100],
            "subreddit": str(body.get("subreddit", ""))[:100],
            "meta": str(body.get("meta", ""))[:200],
            "note": str(body.get("note", ""))[:500],
            "link_missing": bool(body.get("link_missing", False)),
            "status": "queued",
            "drafts": [],
        }
    else:
        return 400, {"error": "unknown platform"}
    items.insert(0, item)
    save_queue(items)
    return 200, {"ok": True, "id": item["id"]}


def queue_update(body):
    if not body.get("id"):
        return 400, {"error": "id required"}
    items = load_queue()
    for i in items:
        if i.get("id") == body["id"]:
            new_status = body.get("status")
            if new_status in ("posted", "skipped", "queued"):
                i["status"] = new_status
                if new_status == "posted":
                    i["posted_ts"] = now_str()
                    if isinstance(body.get("chosen_index"), int):
                        i["chosen_index"] = body["chosen_index"]
            if isinstance(body.get("posted_text"), str):
                i["posted_text"] = body["posted_text"][:2000]
            if isinstance(body.get("sent_verbatim"), bool):
                i["sent_verbatim"] = body["sent_verbatim"]
            if isinstance(body.get("note"), str):
                i["note"] = body["note"][:500]
            # What he thinks of the post, said before drafting. The drafts are
            # written from it, and it is kept with the send so later runs learn
            # what he tends to think about each kind of post.
            if isinstance(body.get("take"), str):
                i["take"] = body["take"].strip()[:800]
            # How he got from the post to what he sent, typed after sending.
            # Optional; it shows the writer the reasoning, not just the result.
            if isinstance(body.get("thinking"), str):
                i["thinking"] = body["thinking"].strip()[:2000]
            save_queue(items)
            # The learning loop: his real wording goes straight into the durable
            # voice corpus, so it survives the queue being archived or trimmed.
            if i.get("status") == "posted":
                record_send(i)
                record_person(i)
            return 200, {"ok": True}
    return 404, {"error": "id not found"}


def reject_draft(body):
    """Drop one bad draft from an item and keep it as a negative example.

    The corpus of what he sends teaches the voice; the corpus of what he throws
    away teaches the tells. Only the first half existed.
    """
    item_id, idx = body.get("id"), body.get("index")
    if not item_id or not isinstance(idx, int):
        return 400, {"error": "id and index required"}
    with LOCK:
        items = load_queue()
        it = next((i for i in items if i.get("id") == item_id), None)
        if not it:
            return 404, {"error": "id not found"}
        drafts = it.get("drafts") or []
        if idx < 0 or idx >= len(drafts):
            return 400, {"error": "index out of range"}
        dead = drafts.pop(idx)
        it["drafts"] = drafts
        if isinstance(it.get("chosen_index"), int):
            if it["chosen_index"] == idx:
                it.pop("chosen_index", None)
            elif it["chosen_index"] > idx:
                it["chosen_index"] -= 1
        if not drafts and it.get("status") == "drafted":
            it["status"] = "queued"          # nothing usable left; send it back
        save_queue(items)

        rejects = _load(REJECTS_FILE, "rejects")
        rejects.insert(0, {"ts": now_str(),
                           "post": (it.get("tweet_text") or it.get("text") or "")[:600],
                           "author": it.get("author"),
                           "url": it.get("tweet_url") or it.get("url"),
                           "text": dead.get("text", ""), "angle": dead.get("angle", ""),
                           "reason": str(body.get("reason", ""))[:300]})
        _save(REJECTS_FILE, rejects[:REJECTS_KEEP], "rejects")
    return 200, {"ok": True, "left": len(drafts)}


REPLY_FEEDBACK_FILE = os.path.join(DATA_DIR, "reply-feedback.json")
REPLY_FEEDBACK_SENT = 30     # newest batch notes sent to each draft run
REJECTS_SENT = 40            # newest rejected drafts sent to each draft run


def _retire_drafts(it, note, rejects):
    """Drops a post's drafts (kept as rejected examples) and queues it to redraft."""
    old = it.get("drafts") or []
    for d in old:
        rejects.insert(0, {"ts": now_str(),
                           "post": (it.get("tweet_text") or it.get("text") or "")[:600],
                           "author": it.get("author"),
                           "url": it.get("tweet_url") or it.get("url"),
                           "text": d.get("text", ""), "angle": d.get("angle", ""),
                           "reason": note or "redo asked, no reason given"})
    if old:
        it["previous_drafts"] = [d.get("text", "") for d in old][:6]
    it["retry_note"] = note
    it["drafts"] = []
    it["status"] = "queued"
    # Nothing went out for this post yet, so a pre-filled "what you sent" goes too.
    for k in ("chosen_index", "drafted_ts", "posted_text", "sent_verbatim", "thinking"):
        it.pop(k, None)


def draft_retry_all(body):
    """"Redo all with Claude": the whole Ready batch was written wrong.

    The note is kept in reply-feedback.json as a standing rule that every
    future draft run reads, then every drafted post (or `ids`) is redrafted.
    """
    note = str(body.get("note") or "").strip()[:1000]
    ids = set(body.get("ids") or []) if isinstance(body.get("ids"), list) else None
    with LOCK:
        if note:
            notes = _load(REPLY_FEEDBACK_FILE, "notes")
            notes.insert(0, {"ts": now_str(), "text": note})
            _save(REPLY_FEEDBACK_FILE, notes[:2000], "notes")
        items = load_queue()
        todo = [i for i in items if i.get("status") == "drafted" and (not ids or i.get("id") in ids)]
        if not todo:
            return 400, {"error": "no drafted posts to redo"}
        rejects = _load(REJECTS_FILE, "rejects")
        for it in todo:
            _retire_drafts(it, note, rejects)
        _save(REJECTS_FILE, rejects[:REJECTS_KEEP], "rejects")
        save_queue(items)
    code, res = start_draft_job([i["id"] for i in todo], body.get("account"), note)
    res["redone"] = len(todo)
    return code, res


def draft_retry(body):
    """"Retry with Claude" on one post: redraft it, with his note on what to change.

    The drafts he is throwing away go to rejected-drafts.json with the note as
    the reason (the negative half of the learning loop, same as Reject), and
    ride along as `previous_drafts` with `retry_note` so the new three are not
    the old three reworded.
    """
    item_id = body.get("id")
    note = str(body.get("note") or "").strip()[:500]
    with LOCK:
        items = load_queue()
        it = next((i for i in items if i.get("id") == item_id), None)
        if not it:
            return 404, {"error": "id not found"}
        if it.get("status") not in ("drafted", "queued"):
            return 400, {"error": "only a post waiting for a reply can be redrafted"}
        rejects = _load(REJECTS_FILE, "rejects")
        _retire_drafts(it, note, rejects)
        _save(REJECTS_FILE, rejects[:REJECTS_KEEP], "rejects")
        save_queue(items)
    return start_draft_job([item_id], body.get("account"), note)


def queue_clear_done():
    cutoff = time.time() - 7 * 86400
    items = load_queue()

    def keep(i):
        if i.get("status") in ("queued", "drafted"):
            return True
        try:
            return time.mktime(time.strptime(i["ts"], "%Y-%m-%d %H:%M:%S")) > cutoff
        except (KeyError, ValueError):
            return True

    kept = [i for i in items if keep(i)]
    save_queue(kept)
    return 200, {"ok": True, "removed": len(items) - len(kept)}


def outreach_add(body):
    handle = normalize_x_handle(body.get("handle") or body.get("profile_url"))
    if not handle:
        return 400, {"error": "valid X handle required"}
    items = load_outreach()
    dup = next((i for i in items if str(i.get("handle", "")).lower() == handle.lower()
                and i.get("status") == "queued"), None)
    if dup:
        return 200, {"ok": True, "duplicate": True, "id": dup.get("id")}
    item = {
        "id": uuid.uuid4().hex[:8],
        "ts": now_str(),
        "platform": "x",
        "profile_url": "https://x.com/" + handle,
        "handle": handle,
        "display_name": str(body.get("display_name", ""))[:200],
        "bio": str(body.get("bio", ""))[:1000],
        "followers_text": str(body.get("followers_text", ""))[:100],
        "source": str(body.get("source") or "x_profile_button")[:40],
        "reason": str(body.get("reason") or "no_recent_post_within_48h")[:80],
        "queue": "next_outreach_batch",
        "status": "queued",
    }
    items.insert(0, item)
    save_outreach(items)
    return 200, {"ok": True, "id": item["id"]}


def linkedin_slug(url):
    """Profile slug from a linkedin.com/in/<slug> link, or None."""
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", url or "", re.I)
    if not m:
        return None
    slug = urllib.parse.unquote(m.group(1)).strip()
    return slug[:100] or None


def outreach_add_linkedin(body):
    """A LinkedIn profile shared from the phone, saved for the next LinkedIn batch.

    Same list as the X profiles (outreach-queue.json), told apart by `platform`.
    Saving a profile never messages anyone.
    """
    url = str(body.get("profile_url") or body.get("url") or "")
    slug = linkedin_slug(url)
    if not slug:
        return 400, {"error": "a linkedin.com/in/ profile link is required"}
    items = load_outreach()
    dup = next((i for i in items if i.get("platform") == "linkedin"
                and str(i.get("handle", "")).lower() == slug.lower()
                and i.get("status") == "queued"), None)
    if dup:
        return 200, {"ok": True, "duplicate": True, "id": dup.get("id")}
    item = {
        "id": uuid.uuid4().hex[:8],
        "ts": now_str(),
        "platform": "linkedin",
        "profile_url": "https://www.linkedin.com/in/%s/" % urllib.parse.quote(slug, safe="-_.~%"),
        "handle": slug,
        "display_name": str(body.get("display_name", ""))[:200],
        "bio": str(body.get("note") or body.get("bio") or "")[:1000],
        "source": str(body.get("source") or "android_share")[:40],
        "reason": str(body.get("reason") or "shared_from_phone")[:80],
        "queue": "next_outreach_batch",
        "status": "queued",
    }
    items.insert(0, item)
    save_outreach(items)
    return 200, {"ok": True, "id": item["id"]}


def outreach_update(body):
    """Remove a saved profile, or mark it as taken into a batch."""
    status = body.get("status")
    if not body.get("id") or status not in ("queued", "removed", "batched"):
        return 400, {"error": "id and status (queued|removed|batched) required"}
    items = load_outreach()
    for i in items:
        if i.get("id") == body["id"]:
            i["status"] = status
            i["updated_ts"] = now_str()
            save_outreach(items)
            return 200, {"ok": True}
    return 404, {"error": "id not found"}


def health_counts():
    items = load_queue()
    outreach = load_outreach()
    return {
        "status": "ok",
        "v": 4,
        "queued": sum(1 for i in items if i.get("status") == "queued"),
        "drafted": sum(1 for i in items if i.get("status") == "drafted"),
        "outreach_queued": sum(1 for i in outreach if i.get("status") == "queued"),
    }


# ---------------------------------------------------------------- DM outreach (LinkedIn + X DMs)
#
# The reply premise, applied to first messages: Claude prepares, a person sends.
# Leads are loaded from Cowork with server/dm_tool.py, which merges them into
# dm-leads.json by id. Nothing here sends anything - the app copies the message
# and opens the profile, and he presses Send in LinkedIn or X himself.
#
# One message per person. X leads compose theirs on the phone from a line
# library (dm-libraries.json: hooks, proofs, CTAs and the rules for which follow
# which), so one Shuffle tap gives a new valid message. LinkedIn leads carry the
# written variants instead (e.g. Video pitch / Feedback ask).
#
# The learning loop: every message marked sent goes into dm-sends.json with the
# exact text, whether he edited it, and which lines it came from; a reply later
# marks that record replied. It lives outside dm-leads.json for the same reason
# voice-sends.json lives outside the queue - trimming leads must never lose it.

DM_LEADS_FILE = os.path.join(DATA_DIR, "dm-leads.json")
DM_LIBS_FILE = os.path.join(DATA_DIR, "dm-libraries.json")
DM_SENDS_FILE = os.path.join(DATA_DIR, "dm-sends.json")
DM_STATE_FILE = os.path.join(DATA_DIR, "dm-state.json")
# Per-campaign rules (ICP, offer, how to write) sent to the routine in job
# payloads. Private: it lives in the data dir, never in this public repo.
DM_CAMPAIGNS_FILE = os.path.join(DATA_DIR, "dm-campaigns.json")
# Message templates he edits in the app: {campaign: {set: [{label, text}]}}.
DM_TEMPLATES_FILE = os.path.join(DATA_DIR, "dm-templates.json")
# Everyone already contacted anywhere (LinkedIn slugs, X handles, names), so
# "Find more" never brings back someone who was already connected or messaged.
DM_TOUCHED_FILE = os.path.join(DATA_DIR, "dm-touched.json")
FIND_RUNS_FILE = os.path.join(DATA_DIR, "find-runs.json")
FIND_DROPS_FILE = os.path.join(DATA_DIR, "find-turned-down.json")
# "Tell Claude" notes from the phone: what to change in the messages it writes.
# Every Write with Claude run reads the newest ones as standing rules, the same
# way rejected-drafts.json works for replies.
DM_FEEDBACK_FILE = os.path.join(DATA_DIR, "dm-feedback.json")
DM_FEEDBACK_KEEP = 2000
DM_FEEDBACK_SENT = 30        # newest notes sent to each write run
DM_CHANNELS = ("linkedin", "x")
# A lead is kind "message" (default) or kind "connect" (LinkedIn only: a profile
# to send a connection request to). Connect leads move ready -> requested ->
# accepted, and accepting turns them into a message lead.
DM_STATUSES = ("ready", "sent", "replied", "skipped", "cant_dm", "requested", "accepted")
FIND_MAX_WANT = 100
WRITE_CHUNK = 15            # leads per "write messages" routine run
DM_LEADS_MAX = 5000
DM_SENDS_KEEP = 20000
DM_RECENT_DAYS = 30          # sent / finished leads the app still lists
DM_DONE_MAX = 300
DM_TEXT_MAX = 4000
# X answers a spam block with "Failed, try again" and blocks sending for 30+ min
# (see the outreach deliverability rules). A failure starts this cooldown.
DM_COOLDOWN_MIN = 30


def load_dm_leads():
    return _load(DM_LEADS_FILE, "leads")


def save_dm_leads(leads):
    _save(DM_LEADS_FILE, leads[:DM_LEADS_MAX], "leads")


def load_dm_libraries():
    libs = _load(DM_LIBS_FILE, "libraries")
    return libs if isinstance(libs, dict) else {}


def load_dm_state():
    st = _load(DM_STATE_FILE, "state")
    return st if isinstance(st, dict) else {}


def save_dm_state(st):
    _save(DM_STATE_FILE, st, "state")


def lead_kind(lead):
    return lead.get("kind") or "message"


def lead_sender(lead):
    """Which LinkedIn account a person belongs to (a1, a2, ...). Leads from
    before accounts were split all came from a1."""
    return str(lead.get("sender") or "a1").strip().lower()


def is_mine(lead):
    """Each browser works one LinkedIn account and shows only its people.
    X leads are not split by account."""
    return lead.get("channel") != "linkedin" or lead_sender(lead) == account()


def acct_state(st):
    """The part of dm-state.json that belongs to this request's LinkedIn account
    (its weekly-limit pause and send gap). This device's own account keeps the
    top level, as before accounts were split; the others live under accounts."""
    code = account()
    if code == SHEET_SENDER:
        return st
    return st.setdefault("accounts", {}).setdefault(code, {})


def dm_stats(leads, state):
    leads = [l for l in leads if is_mine(l)]
    today = time.strftime("%Y-%m-%d")
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    now = time.time()
    out = {}
    for ch in DM_CHANNELS:
        mine = [l for l in leads if l.get("channel") == ch]
        sent = sorted((l["sent_ts"] for l in mine if l.get("sent_ts")), reverse=True)
        asked = sorted((l["requested_ts"] for l in mine if l.get("requested_ts")), reverse=True)
        cool = (((acct_state(state) if ch == "linkedin" else state).get("cooldowns") or {}).get(ch) or {})
        until = cool.get("until") or 0
        out[ch] = {
            "ready": sum(1 for l in mine if l.get("status") == "ready" and lead_kind(l) == "message"),
            "sent_today": sum(1 for t in sent if t.startswith(today)),
            "last_sent_ts": sent[0] if sent else None,
            "cooldown_until": until if until > now else None,
            "cooldown_since": cool.get("ts") if until > now else None,
            "connect_ready": sum(1 for l in mine if l.get("status") == "ready" and lead_kind(l) == "connect"),
            "requested_open": sum(1 for l in mine if l.get("status") == "requested"),
            "requested_today": sum(1 for t in asked if t.startswith(today)),
            "requested_7d": sum(1 for t in asked if t >= week_ago),
            "last_requested_ts": asked[0] if asked else None,
            "needs_message": sum(1 for l in mine if l.get("needs_message") and l.get("status") == "ready"),
        }
        if ch == "linkedin":
            # LinkedIn's weekly invitation limit, as he reported it on the phone.
            acct = acct_state(state)
            pause = acct.get("connect_pause") or {}
            live = (pause.get("until") or 0) > now
            out[ch].update(connect_pause_until=pause.get("until") if live else None,
                           connect_pause_since=pause.get("ts") if live else None,
                           connect_pause_sent_7d=pause.get("requested_7d") if live else None,
                           limit_hits=(acct.get("limit_hits") or [])[:5])
    return out


def dm_view():
    """What the app shows: everything waiting on him, plus the recent rest.

    Waiting = to connect, requested (until accepted, up to 90 days), to send.
    Only the libraries the listed leads use are sent along.
    """
    leads = [l for l in load_dm_leads() if is_mine(l)]
    cutoff = (datetime.now() - timedelta(days=DM_RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    long_cut = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
    ready = [l for l in leads if l.get("status") == "ready"]
    asked = [l for l in leads if l.get("status") == "requested"
             and (l.get("requested_ts") or l.get("updated_ts") or "") >= long_cut]
    recent = [l for l in leads if l.get("status") not in ("ready", "requested")
              and (l.get("updated_ts") or l.get("added_ts") or "") >= cutoff]
    recent.sort(key=lambda l: l.get("updated_ts") or "", reverse=True)
    shown = ready + asked + recent[:DM_DONE_MAX]
    # A write job that died without calling back must not leave "writing…" up.
    live = {j["id"] for j in load_jobs() if j["kind"] == "dmwrite"
            and j["status"] in ("created", "fired", "working") and j.get("expires", 0) > time.time()}
    # `context` is for the writer only; leaving it out keeps the phone's payload small.
    shown = [{k: v for k, v in l.items()
              if k != "context" and not (k == "writing_job" and v not in live)} for l in shown]
    chats = lead_chats()
    for l in shown:
        url = chats.get(l.get("id")) or chats.get(l.get("found_by"))
        if url:
            l["claude_url"] = url
    wanted = {l.get("library") for l in shown if l.get("library")}
    libs = {k: v for k, v in load_dm_libraries().items() if k in wanted}
    camps = {k: {"label": v.get("label") or k, "channels": v.get("channels") or list(DM_CHANNELS),
                 "sheet_filter": sheet_filter_text((v.get("find") or {}).get("sheet"))}
             for k, v in load_dm_campaigns().items()}
    return {"leads": shown, "libraries": libs, "stats": dm_stats(leads, load_dm_state()),
            "cooldown_min": DM_COOLDOWN_MIN, "campaigns": camps, "versions": version_stats(leads),
            "templates": load_dm_templates(), "template_slots": list(TEMPLATE_SLOTS),
            "sender": account(), "sheet_on": bool(SHEET_URL and SHEET_TOKEN), "account_stage": account_stage(),
            "accounts": accounts_list(), "home_account": SHEET_SENDER, "tabs_browser": TABS_BROWSER,
            "check_on": routine_configured() or bool(PEER_URL and ROUTINE_FIRE_URL and ROUTINE_TOKEN),
            "comments": comments_view()}


def version_label(sent_lines):
    """"Video pitch · 1/2" -> "Video pitch"; library lines -> the hook."""
    return re.split(r"\s·\s", str(sent_lines or "").strip())[0].strip()


def version_stats(leads):
    """Reply rate per message version, over every send on record (the app only
    gets the recent leads, so it cannot count this itself)."""
    out = {}
    for l in leads:
        if l.get("status") not in ("sent", "replied") or not l.get("sent_lines"):
            continue
        key = "%s|%s|%s" % (l.get("channel") or "", l.get("campaign") or "", version_label(l["sent_lines"]))
        row = out.setdefault(key, {"sent": 0, "replied": 0})
        row["sent"] += 1
        row["replied"] += l.get("status") == "replied"
    return out


def lead_chats():
    """Lead id (or Find more job id) -> the Claude session that worked on it.

    Built from jobs.json, so it also covers leads written before this existed:
    a dmwrite job's payload lists its lead ids. The newest session wins.
    """
    out = {}
    for j in reversed(load_jobs()):          # jobs are newest first
        url = j.get("session_url")
        if not url:
            continue
        if j.get("kind") == "dmwrite":
            for lid in (j.get("payload") or {}).get("lead_ids") or []:
                out[lid] = url
        elif j.get("kind") == "leadfind":
            out[j["id"]] = url
    return out


def load_dm_feedback():
    return _load(DM_FEEDBACK_FILE, "notes")


def dm_feedback(body):
    """A note from the phone about how Claude writes these messages.

    Always kept as a standing rule for every future write run. With
    `rewrite: true` the lead also goes back to "needs a message" carrying the
    note and its current text, and a write run starts for it.
    """
    text = str(body.get("text") or "").strip()[:1000]
    if not text:
        return 400, {"error": "say what to change"}
    lid = body.get("id")
    with LOCK:
        leads = load_dm_leads()
        lead = next((l for l in leads if l.get("id") == lid), None) if lid else None
        notes = load_dm_feedback()
        notes.insert(0, {"ts": now_str(), "text": text,
                         "channel": (lead or {}).get("channel") or body.get("channel"),
                         "campaign": (lead or {}).get("campaign"),
                         "lead": (lead or {}).get("name") or (lead or {}).get("handle"),
                         "message": str(body.get("message") or "")[:DM_TEXT_MAX] or None})
        _save(DM_FEEDBACK_FILE, notes[:DM_FEEDBACK_KEEP], "notes")
        rewrite = bool(body.get("rewrite")) and lead and lead.get("status") == "ready" \
            and lead_kind(lead) == "message"
        if rewrite:
            lead["fix_note"] = text
            lead["previous_text"] = str(body.get("message") or "")[:DM_TEXT_MAX]
            lead["needs_message"] = True
            lead.pop("draft_text", None)
            lead["updated_ts"] = now_str()
            save_dm_leads(leads)
    if not rewrite:
        return 200, {"ok": True, "saved": True}
    code, res = start_write_job({"ids": [lid]})
    res["saved"] = True
    return code, res


# ---------------------------------------------------------------- accepted, from email

def accept_configured():
    return bool(LI_ACCEPT_EMAIL and LI_ACCEPT_APP_PASSWORD)


ACCEPT_RUN_LOCK = threading.Lock()


def accept_check(trigger="timer"):
    """Reads LinkedIn's acceptance emails and moves those people to Message.

    Same move as tapping Accepted on the phone (dm_update), so undo and history
    work the same. Then starts Write with Claude for whoever needs a message,
    at most once per LI_ACCEPT_WRITE_EVERY_MIN.
    """
    import accept_watch
    if not accept_configured():
        return 400, {"error": "LI_ACCEPT_EMAIL / LI_ACCEPT_APP_PASSWORD are not set in server/.env"}
    if not ACCEPT_RUN_LOCK.acquire(blocking=False):
        return 409, {"error": "a check is already running"}
    try:
        st = load_dm_state()
        aw = st.get("accept_watch") or {}
        try:
            found, checked, mark = accept_watch.fetch_acceptances(
                LI_ACCEPT_EMAIL, LI_ACCEPT_APP_PASSWORD, days=21, seen=aw.get("seen") or [],
                after=aw.get("uid_mark"))
            err = None
        except Exception as e:      # wrong password, no network: shown in the app
            found, checked, mark, err = [], [], aw.get("uid_mark"), "%s: %s" % (type(e).__name__, e)
        # The emails come to this device's own account's inbox, so its people
        # are matched; another account's LinkedIn mail forwarded here
        # (LI_ACCEPT_FORWARDED, its To: still says that account's address) is
        # matched only against that account's people. A name alike under
        # another account is someone else.
        with LOCK:
            leads_now = load_dm_leads()
        hits, replied = [], []
        for acct in sorted({SHEET_SENDER} | set(LI_ACCEPT_FORWARDED.values())):
            evs = [ev for ev in found if LI_ACCEPT_FORWARDED.get(ev.get("to") or "", SHEET_SENDER) == acct]
            if not evs:
                continue
            requested = [{"id": l["id"], "name": l.get("name") or "", "slug": linkedin_slug(l.get("profile_url"))}
                         for l in leads_now
                         if l.get("channel") == "linkedin" and lead_kind(l) == "connect" and l.get("status") == "requested"
                         and lead_sender(l) == acct]
            got = accept_watch.match(evs, requested)
            # "X messaged you": a Requested person who writes has accepted; someone in
            # Sent who writes after his message has replied (the email never has the text).
            by_slug = {}
            for l in leads_now:
                sl = (linkedin_slug(l.get("profile_url")) or "").lower()
                if l.get("channel") == "linkedin" and sl and lead_sender(l) == acct:
                    by_slug.setdefault(sl, l)
            hit_ids = {h["id"] for h in got}
            for ev in evs:
                if ev.get("type") != "messaged":
                    continue
                for sl in ev.get("slugs") or []:
                    l = by_slug.get(sl)
                    if not l:
                        continue
                    if lead_kind(l) == "connect" and l.get("status") == "requested" and l["id"] not in hit_ids:
                        got.append({"id": l["id"], "name": l.get("name")})
                        hit_ids.add(l["id"])
                    elif (lead_kind(l) == "message" and l.get("status") == "sent"
                          and (ev.get("ts") or "") > (l.get("sent_ts") or "~")
                          and l["id"] not in {r["id"] for r in replied}):
                        replied.append({"id": l["id"], "name": l.get("name")})
            hits += got
        moved = []
        for h in hits:
            code, _ = dm_update({"id": h["id"], "status": "accepted"})
            if code == 200:
                moved.append(h)
        got_reply = []
        for r in replied:
            code, _ = dm_update({"id": r["id"], "status": "replied"})
            if code == 200:
                got_reply.append(r)
        with LOCK:
            leads = load_dm_leads()
            ids = {h["id"] for h in moved}
            rids = {r["id"] for r in got_reply}
            heads = {h["id"]: h.get("headline") or "" for h in moved}
            for l in leads:
                if l["id"] in ids:
                    l["accepted_by"] = "email"
                    apply_headline(l, heads.get(l["id"], ""))
                if l["id"] in rids:
                    l["replied_by"] = "email"
            if ids or rids:
                save_dm_leads(leads)
            st = load_dm_state()
            aw = st.get("accept_watch") or {}
            aw["seen"] = (checked + (aw.get("seen") or []))[:500]
            aw["uid_mark"] = mark
            aw.update(last_ts=now_str(), last_found=len(moved), last_replies=len(got_reply), error=err, trigger=trigger)
            if moved:
                aw["last_moved"] = [{"name": h["name"], "ts": now_str()} for h in moved][:20]
            st["accept_watch"] = aw
            save_dm_state(st)
        if moved or got_reply:
            log("accept check: %d accepted, %d replied" % (len(moved), len(got_reply)))
        wrote = maybe_autowrite()
        return 200, {"ok": not err, "error": err, "moved": [h["name"] for h in moved],
                     "replied": [r["name"] for r in got_reply], "writing": wrote}
    finally:
        ACCEPT_RUN_LOCK.release()


def company_keys(lead):
    """Words that name this lead's company: the site's name and the product's first word."""
    keys = set()
    host = re.sub(r"^https?://(www\.)?", "", (lead.get("site") or "").lower()).split("/")[0]
    if host:
        keys.add(re.sub(r"[^a-z0-9]", "", host.split(".")[0]))
    first = re.split(r"[\s|:,.\u2013\u2014-]+", (lead.get("product") or "").strip().lower())
    if first and first[0]:
        keys.add(re.sub(r"[^a-z0-9]", "", first[0]))
    return {k for k in keys if len(k) >= 3}


def headline_hold_reason(lead, headline):
    """None when the accepter's LinkedIn headline names their company, else why
    the first message should wait for a check (the site may link a namesake, or
    the person left: s4e.io linked an Apple engineer, 26 Nov 2026)."""
    if not headline:
        return None                      # nothing to judge (batch email, or no headline)
    keys = company_keys(lead)
    if not keys:
        return None
    squeezed = re.sub(r"[^a-z0-9]", "", headline.lower())
    if any(k in squeezed for k in keys):
        return None
    where = re.sub(r"^https?://(www\.)?", "", lead.get("site") or "").strip("/") or (lead.get("product") or "their company")
    return "Check first: their LinkedIn headline does not name %s. It says: \"%s\"" % (where, headline[:160])


def apply_headline(lead, headline):
    lead["accept_headline"] = headline
    why = headline_hold_reason(lead, headline)
    if why:
        lead["headline_hold"] = why
    else:
        lead.pop("headline_hold", None)


def maybe_autowrite():
    """Write with Claude for LinkedIn people waiting on a message, throttled."""
    if not routine_configured():
        return 0
    with LOCK:
        st = load_dm_state()
        last = (st.get("accept_watch") or {}).get("last_write_ts") or ""
        due = (datetime.now() - timedelta(minutes=LI_ACCEPT_WRITE_EVERY_MIN)).strftime("%Y-%m-%d %H:%M:%S")
        if last > due:
            return 0
    code, res = start_write_job({"channel": "linkedin"})
    if code != 200:
        return 0               # nobody waiting, or a run is already going
    with LOCK:
        st = load_dm_state()
        st.setdefault("accept_watch", {})["last_write_ts"] = now_str()
        save_dm_state(st)
    return res.get("leads", 0)


def headline_backfill(body):
    """Read the last N days of acceptance emails again and give every accepted
    person still waiting for a first message their headline check."""
    import accept_watch
    if not accept_configured():
        return 400, {"error": "LI_ACCEPT_EMAIL / LI_ACCEPT_APP_PASSWORD are not set in server/.env"}
    days = clamp_int(body.get("days"), 1, 60, 21)
    try:
        found, _, _ = accept_watch.fetch_acceptances(LI_ACCEPT_EMAIL, LI_ACCEPT_APP_PASSWORD, days=days)
    except Exception as e:
        return 502, {"error": "%s: %s" % (type(e).__name__, e)}
    with LOCK:
        leads = load_dm_leads()
        waiting = [l for l in leads if l.get("channel") == "linkedin" and lead_kind(l) == "message"
                   and l.get("status") == "ready" and lead_sender(l) == SHEET_SENDER and not l.get("accept_headline")]
        hits = accept_watch.match(found, [{"id": l["id"], "name": l.get("name") or "",
                                           "slug": linkedin_slug(l.get("profile_url"))} for l in waiting])
        heads = {h["id"]: h.get("headline") or "" for h in hits}
        held, ok = [], []
        for l in waiting:
            if heads.get(l["id"]):
                apply_headline(l, heads[l["id"]])
                (held if l.get("headline_hold") else ok).append(l.get("name"))
        save_dm_leads(leads)
    return 200, {"ok": True, "waiting": len(waiting), "checked": len(held) + len(ok), "held": held, "passed": ok}


def accept_loop():
    time.sleep(60)             # let the server settle first
    while True:
        try:
            accept_check("timer")
        except Exception as e:
            log("accept check failed: %r" % e)
        time.sleep(LI_ACCEPT_EVERY_MIN * 60)


def accept_status():
    aw = (load_dm_state().get("accept_watch") or {})
    return {"on": accept_configured(), "every_min": LI_ACCEPT_EVERY_MIN,
            **{k: aw.get(k) for k in ("last_ts", "last_found", "last_replies", "error", "last_moved")}}


def dm_feedback_all(body):
    """"Fix all with Claude": every written message waiting to send was wrong.

    The note becomes a standing rule (dm-feedback.json), and each ready message
    lead with written text goes back for a rewrite carrying the note and its
    current text, then one write run covers them.
    """
    text = str(body.get("text") or "").strip()[:1000]
    if not text:
        return 400, {"error": "say what is wrong with these messages"}
    ch = body.get("channel") or "linkedin"
    camp = body.get("campaign") or None
    with LOCK:
        leads = load_dm_leads()
        todo = [l for l in leads if l.get("channel") == ch and lead_kind(l) == "message"
                and l.get("status") == "ready" and not l.get("needs_message") and l.get("variants")
                and (not camp or l.get("campaign") == camp)]
        if not todo:
            return 400, {"error": "no written messages waiting to send"}
        notes = load_dm_feedback()
        notes.insert(0, {"ts": now_str(), "text": text, "channel": ch, "campaign": camp,
                         "lead": "whole batch (%d)" % len(todo)})
        _save(DM_FEEDBACK_FILE, notes[:DM_FEEDBACK_KEEP], "notes")
        for l in todo:
            v = l["variants"][(l.get("variant_index") or 0) % len(l["variants"])]
            l["previous_text"] = (l.get("draft_text") if isinstance(l.get("draft_text"), str) else v.get("text", ""))[:DM_TEXT_MAX]
            l["fix_note"] = text
            l["needs_message"] = True
            l.pop("draft_text", None)
            l["updated_ts"] = now_str()
        save_dm_leads(leads)
    code, res = start_write_job({"ids": [l["id"] for l in todo]})
    res["fixing"] = len(todo)
    return code, res


# The Non-ICP set as it stood in the SupaCite rules on 2026-10-16 (the
# operator's page, word for word). Used until he edits them in the app.
DEFAULT_TEMPLATES = {"supacite": {"light": [
    {"label": "Try it", "text": "Hey {first}! Great to connect :) I'm building SupaCite, it shows whether ChatGPT recommends your product when buyers ask, and who it recommends instead. It runs via MCP or API, whatever works for you. There's a free check on it that takes about a minute, no sign-in. Would love your feedback on it!\n\nhttps://supacite.com/check\n\nlmk"},
    {"label": "Your take", "text": "Hey {first}, hope you're well. I've been building SupaCite, which shows whether ChatGPT, Gemini and Perplexity recommend a product when buyers ask, and who they recommend instead. It runs via MCP or API, whatever works for you. People ask them about {category} too, so I'd love your take on it as a fellow builder with {product}. There's a free check on the site, takes about a minute. Curious what you think, even if it's critical.\n\nhttps://supacite.com/check"},
    {"label": "Can I", "text": "Hey {first}, thanks for connecting! We built SupaCite, it shows whether ChatGPT recommends your product when buyers ask for one, and who it names instead. It runs via MCP or API, whatever works for you. Can I get you to try the free check on it? Takes about a minute.\n\nhttps://supacite.com/check"},
]}}
TEMPLATE_SETS = {"light": ("light",)}          # set name -> the icp values it is written for
TEMPLATE_SLOTS = ("first", "product", "category", "source")


def load_dm_templates():
    t = _load(DM_TEMPLATES_FILE, "templates")
    return t if isinstance(t, dict) and t else json.loads(json.dumps(DEFAULT_TEMPLATES))


def template_regex(text):
    """A template as a pattern that reads the filled-in slots back out of a
    message written from it: "Hey {first}, ..." matches "Hey Samson, ..."."""
    out, seen, pos = "", set(), 0
    for m in re.finditer(r"\{(\w+)\}", text):
        out += re.escape(text[pos:m.start()])
        name = m.group(1)
        if name in TEMPLATE_SLOTS:
            out += "(?P=%s)" % name if name in seen else "(?P<%s>.+?)" % name
            seen.add(name)
        else:
            out += re.escape(m.group(0))
        pos = m.end()
    return re.compile("^" + out + re.escape(text[pos:]) + "$", re.S)


def lead_slots(lead):
    f = lead.get("fields") or {}
    return {"first": str(f.get("first") or (lead.get("name") or "").split(" ")[0] or "there"),
            "product": str(f.get("p") or lead.get("product") or "").split(" | ")[0].strip(),
            "category": str(f.get("category") or f.get("cat") or ""), "source": str(lead.get("source") or "")}


def fill_template(text, slots):
    missing = [n for n in re.findall(r"\{(\w+)\}", text) if n in TEMPLATE_SLOTS and not slots.get(n)]
    if missing:
        return None, missing
    return re.sub(r"\{(\w+)\}", lambda m: slots.get(m.group(1), m.group(0)) if m.group(1) in TEMPLATE_SLOTS else m.group(0), text), []


def light_labels(lead):
    """Labels of the Non-ICP notes for this lead's campaign (Try it, Your take, Can I)."""
    rows = (load_dm_templates().get(lead.get("campaign") or "") or {}).get("light") or []
    return {r.get("label") for r in rows} or {"Try it", "Your take", "Can I"}


def dm_templates_save(body):
    """He edited a template in the app. Saved for every message written from
    now on; with apply "all" the waiting messages written from the old
    version are rewritten too, each keeping its own name, product and
    category (read back out of its current text). Hand-edited ones stay."""
    camp, tset, label = str(body.get("campaign") or ""), str(body.get("set") or ""), str(body.get("label") or "")
    text = str(body.get("text") or "").replace("\r\n", "\n").strip()
    if not camp or tset not in TEMPLATE_SETS or not label:
        return 400, {"error": "campaign, set and label required"}
    if len(text) < 20:
        return 400, {"error": "the template is too short"}
    bad = dm_gate.rule_no_machine_marks(text, "The template")
    if bad:
        return 400, {"error": bad[0]}
    bad = [n for n in re.findall(r"\{(\w+)\}", text) if n not in TEMPLATE_SLOTS]
    if bad:
        return 400, {"error": "unknown slot {%s}. Use {first}, {product}, {category} or {source}" % bad[0]}
    with LOCK:
        allt = load_dm_templates()
        rows = allt.setdefault(camp, {}).setdefault(tset, [])
        old = next((r for r in rows if r.get("label") == label), None)
        old_text = old["text"] if old else None
        if old:
            old["text"] = text
        else:
            rows.append({"label": label, "text": text})
        _save(DM_TEMPLATES_FILE, allt, "templates")
        done = kept = skipped = 0
        if body.get("apply") == "all":
            pat = template_regex(old_text) if old_text else None
            leads = load_dm_leads()
            for l in leads:
                if (l.get("status") != "ready" or l.get("campaign") != camp
                        or l.get("icp") not in TEMPLATE_SETS[tset]):
                    continue
                for v in l.get("variants") or []:
                    if v.get("label") != label:
                        continue
                    if isinstance(l.get("draft_text"), str):
                        kept += 1
                        break
                    slots = lead_slots(l)
                    m = pat.match(v.get("text") or "") if pat else None
                    if m:
                        slots.update({k: x for k, x in m.groupdict().items() if x})
                        if slots.get("category"):
                            l.setdefault("fields", {})
                            if isinstance(l["fields"], dict):
                                l["fields"]["category"] = slots["category"]
                    new, missing = fill_template(text, slots)
                    if new is None:
                        skipped += 1
                    else:
                        v["text"] = new
                        # His own template wording: it stands in for the checker's PASS.
                        v.pop("check", None)
                        v["hand"] = {"how": "template", "sha": dm_gate.text_sha(new), "ts": now_str()}
                        l["updated_ts"] = now_str()
                        done += 1
                    break
            if done:
                save_dm_leads(leads)
    PEER_WAKE.set()
    return 200, {"ok": True, "templates": load_dm_templates(), "updated": done, "kept_edits": kept, "skipped": skipped}


def load_dm_campaigns():
    c = _load(DM_CAMPAIGNS_FILE, "campaigns")
    return c if isinstance(c, dict) else {}


def touched_keys():
    """Everyone already contacted: 'li:<slug>' and 'x:<handle>' keys, plus names."""
    keys, names = set(), set()
    t = _load(DM_TOUCHED_FILE, "touched")
    if isinstance(t, dict):
        keys.update("li:" + s.lower().rstrip("/").rstrip("-") for s in t.get("linkedin") or [] if s)
        keys.update("x:" + h.lower().lstrip("@") for h in t.get("x") or [] if h)
        names.update(n.lower() for n in t.get("names") or [] if n and " " in n)
    for l in load_dm_leads():
        slug = linkedin_slug(l.get("profile_url") or "")
        if slug:
            keys.add("li:" + slug.lower().rstrip("/").rstrip("-"))
        if l.get("handle") and l.get("channel") == "x":
            keys.add("x:" + str(l["handle"]).lower().lstrip("@"))
    for o in load_outreach():
        if o.get("platform") == "linkedin" and o.get("handle"):
            keys.add("li:" + str(o["handle"]).lower())
        elif o.get("handle"):
            keys.add("x:" + str(o["handle"]).lower())
    return keys, names


def lead_keys():
    """'li:<slug>' for every LinkedIn person already in this sidekick."""
    keys = set()
    for l in load_dm_leads():
        slug = linkedin_slug(l.get("profile_url") or "")
        if slug:
            keys.add("li:" + slug.lower().rstrip("/").rstrip("-"))
    return keys


def record_dm_send(lead):
    """Keep the message he sent. One record per lead; re-marking replaces it."""
    text = (lead.get("sent_text") or "").strip()
    sends = _load(DM_SENDS_FILE, "sends")
    sends = [s for s in sends if s.get("lead_id") != lead.get("id")]
    if text:
        entry = {"ts": lead.get("sent_ts") or now_str(), "lead_id": lead.get("id"),
                 "channel": lead.get("channel"), "campaign": lead.get("campaign"),
                 "batch": lead.get("batch"), "to": lead.get("handle") or lead.get("name"),
                 "product": lead.get("product"), "text": text,
                 "lines": lead.get("sent_lines"), "early": bool(lead.get("sent_early"))}
        if lead.get("channel") == "linkedin":
            entry["sender"] = lead_sender(lead)
        if isinstance(lead.get("sent_verbatim"), bool):
            entry["verbatim"] = lead["sent_verbatim"]
        if lead.get("status") == "replied":
            # Which first messages get answered is the most useful thing this
            # file can teach, so the reply rides along with the send.
            entry["replied"] = True
            entry["reply_ts"] = lead.get("reply_ts")
            entry["reply"] = (lead.get("reply_text") or "")[:500]
        sends.insert(0, entry)
    _save(DM_SENDS_FILE, sends[:DM_SENDS_KEEP], "sends")


def forget_dm_send(lead_id):
    sends = _load(DM_SENDS_FILE, "sends")
    kept = [s for s in sends if s.get("lead_id") != lead_id]
    if len(kept) != len(sends):
        _save(DM_SENDS_FILE, kept, "sends")



def dm_import_connections(body):
    """LinkedIn's Connections.csv, uploaded on the page: who of this account's
    people is already connected. Checked by profile link (names only when exactly
    one requested person has that full name). A first call shows the plan; with
    apply it makes the same moves as tapping on the phone: requested people go to
    Message, people still waiting to be sent a request come off the connect list."""
    import import_accepted as IA
    text = body.get("csv") or ""
    if len(text) < 20:
        return 400, {"error": "no file"}
    acct = (body.get("account") or SHEET_SENDER or "a1").lower()
    p = IA.plan(load_dm_leads(), IA.rows_from_text(text), acct)
    if p["rows"] == 0:
        return 400, {"error": "that file has no people in it (use LinkedIn's Connections.csv)"}
    brief = lambda ls: [{"id": l["id"], "name": l.get("name"), "product": l.get("product")} for l in ls]
    out = {"account": acct, "rows": p["rows"], "by_link": p["by_link"], "off_list": brief(p["unsent"]),
           "to_message": brief(p["move"]), "first_name_only": p["short"], "two_alike": p["two"], "applied": False}
    if body.get("apply"):
        done = 0
        for l in p["unsent"]:
            code, _ = dm_update({"id": l["id"], "status": "skipped", "reason": "already connected (LinkedIn connections file)"})
            done += code == 200
        for l in p["move"]:
            code, _ = dm_update({"id": l["id"], "status": "accepted"})
            done += code == 200
        out.update(applied=True, done=done)
    return 200, out

def dm_update(body):
    """One lead changed on the phone: an edit, a shuffle, or a status move.

    Status moves: ready -> sent -> replied, or ready -> skipped / cant_dm.
    Moving back is allowed (undo), and undoing a send also drops it from
    dm-sends.json so a mis-tap never teaches anything.
    """
    lid = body.get("id")
    if not lid:
        return 400, {"error": "id required"}
    new = body.get("status")
    if new is not None and new not in DM_STATUSES:
        return 400, {"error": "unknown status"}
    # His own edit on the phone is his words, so only the marks rule applies
    # (2026-12-13 audit: a message with an em dash was accepted).
    if isinstance(body.get("draft_text"), str):
        bad = dm_gate.rule_no_machine_marks(body["draft_text"], "Your edit")
        if bad:
            return 400, {"error": bad[0]}
    with LOCK:
        leads = load_dm_leads()
        lead = next((l for l in leads if l.get("id") == lid), None)
        if not lead:
            return 404, {"error": "id not found"}
        ts = now_str()
        if isinstance(body.get("draft_text"), str):
            lead["draft_text"] = body["draft_text"][:DM_TEXT_MAX]
        if body.get("draft_text", "") is None:
            lead.pop("draft_text", None)          # back to the composed message
        if "pick" in body:
            pick = body.get("pick")
            if isinstance(pick, dict):
                lead["pick"] = {k: str(pick[k])[:60] for k in ("hook", "proof", "cta", "sal") if pick.get(k)}
            elif pick is None:
                lead.pop("pick", None)
        if isinstance(body.get("variant_index"), int):
            lead["variant_index"] = max(0, body["variant_index"])
        if body.get("headline_ok") is True:          # checked: it is the right person
            lead.pop("headline_hold", None)
            lead["headline_checked_ts"] = now_str()
        # A buyer whose report is not made yet has no message. "Ask first" puts
        # the short ask-first versions on the card; turning it off waits for the PDF.
        if isinstance(body.get("use_ask"), bool) and lead.get("needs_report"):
            if body["use_ask"] and lead.get("ask_variants"):
                # Claude's ask-first versions become sendable here, so the
                # checker's PASS must be on them (2026-12-13).
                bad = [p for v in lead["ask_variants"] for p in dm_gate.rule_checked(v, lead)]
                if bad:
                    return 409, {"error": "These versions were never passed by the checker. Use Save + rewrite "
                                          "to get checked ones. " + bad[0]}
                lead["variants"] = [dict(v) for v in lead["ask_variants"]]
                lead["ask_on"] = True
            else:
                lead["variants"] = []
                lead.pop("ask_on", None)
            lead["variant_index"] = 0
            lead.pop("draft_text", None)
        if isinstance(body.get("note"), str):
            lead["note"] = body["note"][:500]
        if isinstance(body.get("reply_text"), str):
            lead["reply_text"] = body["reply_text"][:DM_TEXT_MAX]
        if isinstance(body.get("sent_text"), str):
            lead["sent_text"] = body["sent_text"][:DM_TEXT_MAX]
        if isinstance(body.get("sent_verbatim"), bool):
            lead["sent_verbatim"] = body["sent_verbatim"]
        if isinstance(body.get("sent_lines"), str):
            lead["sent_lines"] = body["sent_lines"][:120]
        # Snooze: hidden from To send until that day ("" or null wakes them).
        if "snooze_until" in body:
            v = str(body.get("snooze_until") or "")
            if re.match(r"^\d{4}-\d{2}-\d{2}$", v):
                lead["snooze_until"] = v
            else:
                lead.pop("snooze_until", None)
        # He moved someone between ICP and Non-ICP. A buyer's card holds the
        # full buyer set or nothing, so the non-ICP note is put aside (not lost)
        # and they wait as "PDF to be made"; moving back restores the note.
        if body.get("icp") in ("founder", "agent", "light", "watch") and body["icp"] != lead.get("icp"):
            was_buyer = lead.get("icp") not in ("light", "watch")
            to_buyer = body["icp"] not in ("light", "watch")
            lead["previous_icp"] = lead.get("icp") or ""
            lead["icp"] = body["icp"]
            lead["icp_by_hand"] = now_str()
            if lead.get("status") == "ready" and lead_kind(lead) == "message" and was_buyer != to_buyer:
                if to_buyer:
                    if lead.get("variants"):
                        lead["light_variants"] = lead["variants"]
                    lead["variants"] = []
                    lead["needs_report"] = True
                    lead.pop("needs_message", None)
                else:
                    for k in ("needs_report", "ask_on"):
                        lead.pop(k, None)
                    back = lead.pop("light_variants", None) or []
                    # Put aside versions come back only with the checker's PASS (2026-12-13).
                    if any(dm_gate.rule_checked(v, lead) for v in back):
                        lead["light_variants"], back = back, []
                    lead["variants"] = back
                    if not lead["variants"]:
                        lead["needs_message"] = True
                lead["variant_index"] = 0
                lead.pop("draft_text", None)
        # He asked for the report PDF from the phone; the Mac builds it.
        if "report_request" in body:
            if body.get("report_request"):
                lead["report_requested"] = ts
            else:
                lead.pop("report_requested", None)
        # A follow-up went out: kept on the lead, so the cadence knows it.
        if isinstance(body.get("bump_sent"), str) and body["bump_sent"].strip():
            lead.setdefault("bumps", []).append({"ts": ts, "text": body["bump_sent"][:DM_TEXT_MAX]})
            lead.pop("followup_variants", None)
        if body.get("bump_undo") and lead.get("bumps"):
            lead["bumps"].pop()

        if body.get("kind") in ("connect", "message"):
            lead["kind"] = body["kind"]          # only used to undo an "accepted"
        if new in ("requested", "accepted") and lead_kind(lead) != "connect":
            return 400, {"error": "requested/accepted are for connect leads"}

        prev = lead.get("status")
        if new and new != prev:
            lead["status"] = new
            if new == "sent":
                if prev in ("ready", "skipped", "cant_dm"):
                    lead["sent_ts"] = ts
                    lead["sent_early"] = bool(body.get("sent_early"))
                lead.pop("reply_ts", None)
            elif new == "replied":
                lead["reply_ts"] = ts
            elif new == "requested":
                if not lead.get("requested_ts"):
                    lead["requested_ts"] = ts
                for k in ("accepted_ts", "needs_message", "skip_reason"):
                    lead.pop(k, None)
            elif new == "accepted":
                # Now a 1st-degree connection: the same person becomes someone
                # to message, carrying everything known about them.
                lead["accepted_ts"] = ts
                lead["kind"] = "message"
                lead["status"] = "ready"
                # Someone waiting on their report PDF is not "missing a message":
                # the app shows them as "PDF to be made" in the ICP tab.
                if not lead.get("variants") and not lead.get("library") and not lead.get("needs_report"):
                    lead["needs_message"] = True
            elif new == "ready":
                if lead_kind(lead) == "connect":
                    drop = ("requested_ts", "accepted_ts", "needs_message", "skip_reason")
                else:
                    drop = ("sent_ts", "sent_early", "sent_verbatim", "sent_lines", "reply_ts", "skip_reason")
                for k in drop:
                    lead.pop(k, None)
            elif new in ("skipped", "cant_dm"):
                lead["skip_reason"] = str(body.get("reason") or "")[:200]
        lead["updated_ts"] = ts
        save_dm_leads(leads)

        status = lead.get("status")
        if status in ("sent", "replied") and (
                new in ("sent", "replied") or isinstance(body.get("sent_text"), str)):
            record_dm_send(lead)
        elif new in ("ready", "skipped", "cant_dm") and prev in ("sent", "replied"):
            forget_dm_send(lid)
        stats = dm_stats(leads, load_dm_state())
    PEER_WAKE.set()
    return 200, {"ok": True, "lead": lead, "stats": stats}


# Open 20 waits for him. Every way of handing the browser a tab (`open`,
# `open -g`, AppleScript `make new tab`) pulled it in front of whatever he was
# working in (tested 7 Dec 2026), so a tab opens only while the browser is
# already the front app; when he switches away, the rest wait for him.
TAB_QUEUE = []            # [url, queued_at], oldest first
TAB_COND = threading.Condition()
TAB_WORKER = []           # the one worker thread, once started
TAB_WAIT_S = 3 * 3600     # links nobody came to the browser for are dropped


def browser_in_front():
    import subprocess
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout.strip()
        info = subprocess.run(["lsappinfo", "info", "-only", "name", asn],
                              capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return False
    return '"' + TABS_BROWSER + '"' in info


def tab_worker():
    import subprocess
    while True:
        with TAB_COND:
            while not TAB_QUEUE:
                TAB_COND.wait()
            u, queued = TAB_QUEUE[0]
        if time.time() - queued > TAB_WAIT_S:
            with TAB_COND:
                TAB_QUEUE.pop(0)
            continue
        if not browser_in_front():
            time.sleep(1)
            continue
        subprocess.run(["open", "-a", TABS_BROWSER, u], check=False)
        with TAB_COND:
            TAB_QUEUE.pop(0)
        time.sleep(3)


def dm_open_tabs(body):
    """Open up to 20 connect profiles as plain tabs in the Mac browser, 3 s apart.

    A web page may open only one tab per click, so the Mac does it. Only
    opens the links: nothing is read or clicked on LinkedIn (ban risk).
    The tabs open only while the browser is in front (see TAB_QUEUE).
    """
    # Message list: {"items": [{"id", "text"}]} opens a new LinkedIn chat with
    # the message already in the box (LinkedIn's compose link takes recipient=
    # the profile slug and body=). Nothing is sent; he presses Send.
    texts = {str(it.get("id")): str(it.get("text") or "")[:DM_TEXT_MAX]
             for it in (body.get("items") or []) if isinstance(it, dict) and it.get("id")}
    ids = ([str(i) for i in (body.get("ids") or [])] or list(texts))[:20]
    if not ids:
        return 400, {"error": "ids required"}
    if sys.platform != "darwin":
        return 400, {"error": "Opening tabs works only when the server runs on a Mac"}
    with LOCK:
        by_id = {l.get("id"): l for l in load_dm_leads()}
    urls = []
    for i in ids:
        u = str((by_id.get(i) or {}).get("profile_url") or "")
        if not re.match(r"^https://(www\.)?linkedin\.com/in/[^\s\"']+$", u):
            continue
        if texts.get(i, "").strip():
            slug = linkedin_slug(u)
            if not slug:
                continue
            u = ("https://www.linkedin.com/messaging/compose/?recipient=" + urllib.parse.quote(slug, safe="")
                 + "&body=" + urllib.parse.quote(texts[i], safe=""))
        urls.append(u)
    if not urls:
        return 400, {"error": "no LinkedIn profile links in those ids"}

    return 200, queue_tabs(urls)


def queue_tabs(urls):
    with TAB_COND:
        queued = {q[0] for q in TAB_QUEUE}
        TAB_QUEUE.extend([u, time.time()] for u in urls if u not in queued)
        if not TAB_WORKER:
            TAB_WORKER.append(threading.Thread(target=tab_worker, daemon=True))
            TAB_WORKER[0].start()
        TAB_COND.notify()
    return {"opened": len(urls), "browser": TABS_BROWSER, "seconds": 3 * len(urls),
            "waiting": not browser_in_front()}


# ---------------------------------------------------------------- LinkedIn comments
#
# Comments written and checked outside the app (loaded with comments_tool.py)
# wait here, one per post. Open 20 opens each post as a plain tab with the
# comment in the link's #sk-comment= part; the LinkedIn comment filler add-on
# types it into the comment box. Nothing presses Post: he does.

COMMENTS_FILE = os.path.join(DATA_DIR, "li-comments.json")
COMMENT_GOAL = max(1, min(100, int(env("SIDEKICK_COMMENT_GOAL", "15") or 15)))
COMMENT_STATUSES = ("ready", "posted", "skipped")
POST_URL_RE = re.compile(r"^https://(www\.)?linkedin\.com/(posts|feed/update)/[^\s\"'#]+$")


def load_comments():
    return _load(COMMENTS_FILE)


def save_comments(items):
    _save(COMMENTS_FILE, items)


def comments_view():
    me = account()
    mine = [c for c in load_comments() if (c.get("sender") or SHEET_SENDER) == me]
    today = time.strftime("%Y-%m-%d")
    out = []
    for c in mine:
        if c.get("status") != "ready" and (c.get("updated_ts") or "") < (
                datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d"):
            continue
        out.append({k: (v[:700] if k == "post_text" and isinstance(v, str) else v)
                    for k, v in c.items() if k != "fill_token"})
    return {"items": out, "goal": COMMENT_GOAL,
            "posted_today": sum(1 for c in mine if c.get("status") == "posted"
                                and (c.get("posted_ts") or "").startswith(today))}


def comment_update(body):
    cid = str(body.get("id") or "")
    new = body.get("status")
    if new not in COMMENT_STATUSES:
        return 400, {"error": "status must be ready, posted or skipped"}
    with LOCK:
        items = load_comments()
        c = next((x for x in items if x.get("id") == cid
                  and (x.get("sender") or SHEET_SENDER) == account()), None)
        if not c:
            return 404, {"error": "no such comment"}
        ts = now_str()
        c["status"] = new
        c["updated_ts"] = ts
        if new == "posted":
            c["posted_ts"] = ts
            text = body.get("text")
            if isinstance(text, str) and text.strip() and text.strip() != (c.get("comment") or "").strip():
                c["posted_text"] = text.strip()[:DM_TEXT_MAX]
        else:
            c.pop("posted_ts", None)
            c.pop("posted_text", None)
        if new == "skipped":
            c["skip_reason"] = str(body.get("reason") or "")[:200]
        save_comments(items)
    return 200, {"ok": True, "comments": comments_view()}


def comment_filled(body):
    tok = str(body.get("t") or "")
    if len(tok) < 12:
        return 400, {"error": "token required"}
    with LOCK:
        items = load_comments()
        c = next((x for x in items if x.get("fill_token") == tok), None)
        if not c:
            return 404, {"error": "unknown token"}
        c["fill_state"] = "typed" if body.get("ok") else "failed"
        c["fill_why"] = str(body.get("why") or "")[:300]
        c["fill_ts"] = now_str()
        save_comments(items)
    return 200, {"ok": True}


def comments_open_tabs(body):
    """Open up to 20 posts as plain tabs, each with its comment in the link.

    Only opens the links; the add-on types the text in, and he presses Post.
    """
    items = [it for it in (body.get("items") or []) if isinstance(it, dict) and it.get("id")][:20]
    if not items:
        return 400, {"error": "items required"}
    if sys.platform != "darwin":
        return 400, {"error": "Opening tabs works only when the server runs on a Mac"}
    with LOCK:
        all_items = load_comments()
        by_id = {c.get("id"): c for c in all_items if (c.get("sender") or SHEET_SENDER) == account()}
        urls = []
        ts = now_str()
        for it in items:
            c = by_id.get(str(it["id"]))
            u = str((c or {}).get("post_url") or "")
            text = str(it.get("text") or (c or {}).get("comment") or "").strip()[:DM_TEXT_MAX]
            if not c or not POST_URL_RE.match(u) or not text:
                continue
            tok = secrets.token_urlsafe(12)
            urls.append(u + "#sk-comment=" + urllib.parse.quote(text, safe="")
                        + "&sk-t=" + tok + "&sk-p=" + str(APP_PORT))
            c["opened_ts"] = ts
            c["fill_token"] = tok
            for k in ("fill_state", "fill_why", "fill_ts"):
                c.pop(k, None)
        save_comments(all_items)
    if not urls:
        return 400, {"error": "no LinkedIn post links in those ids"}
    return 200, queue_tabs(urls)


def dm_failed(body):
    """X said "Failed, try again": start the cooldown for that channel."""
    ch = body.get("channel")
    if ch not in DM_CHANNELS:
        return 400, {"error": "channel must be linkedin or x"}
    minutes = body.get("minutes") if isinstance(body.get("minutes"), int) else DM_COOLDOWN_MIN
    minutes = max(5, min(minutes, 24 * 60))
    with LOCK:
        st = load_dm_state()
        (acct_state(st) if ch == "linkedin" else st).setdefault("cooldowns", {})[ch] = {
            "ts": now_str(), "until": time.time() + minutes * 60, "lead_id": str(body.get("id") or "")[:40]}
        fails = st.setdefault("failures", [])
        fails.insert(0, {"ts": now_str(), "channel": ch, "lead_id": str(body.get("id") or "")[:40]})
        st["failures"] = fails[:200]
        save_dm_state(st)
        stats = dm_stats(load_dm_leads(), st)
    return 200, {"ok": True, "stats": stats}


def clamp_int(value, low, high, default):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def short_campaign(cid):
    return {"motion-video": "mv", "beamcite": "bc"}.get(cid, re.sub(r"[^a-z0-9]", "", cid.lower())[:4] or "c")


# ---------------------------------------------------------------- Find more (lead finder job)
#
# Same two stages as the reply scout. Stage 1 runs here, in a thread: pull fresh
# launches (lead_finder.py), keep makers who listed a LinkedIn (or X) link, check
# their homepage, skip anyone already touched, score. Stage 2 fires the routine
# (kind "leadfind") so Claude judges ICP fit with the campaign's rules and drops
# directories, agencies and competitors. Only then are leads added. Nothing is
# ever sent: a connect lead is just a profile link for him to open.

def load_find_runs():
    return _load(FIND_RUNS_FILE, "runs")


def save_find_runs(runs):
    _save(FIND_RUNS_FILE, runs[:40], "runs")


def update_find_run(job_id, **fields):
    with LOCK:
        runs = load_find_runs()
        for r in runs:
            if r.get("job_id") == job_id:
                r.update(fields)
        save_find_runs(runs)


def start_find_job(body):
    campaigns = load_dm_campaigns()
    campaign = str(body.get("campaign") or "")
    if campaign not in campaigns:
        return 400, {"error": "unknown campaign; load one with dm_tool.py campaign"}
    channel = body.get("channel") if body.get("channel") in DM_CHANNELS else "linkedin"
    want = clamp_int(body.get("want"), 1, FIND_MAX_WANT, 20)
    days = clamp_int(body.get("days"), 3, 60, 14)
    # LinkedIn: "sheet" takes researched people with an empty Sender; "apps"
    # looks on launch sites. X has no sheet, so it is always "apps".
    source = "sheet" if channel == "linkedin" and body.get("source") == "sheet" else "apps"
    if not routine_configured():
        return 400, {"error": ("Find more runs on your other device's server: open the app at that address."
                               if PEER_URL and ROUTINE_FIRE_URL and ROUTINE_TOKEN else
                               "Claude's check is not set up on this sidekick, so Find more is off (it would add "
                               "people nobody checked). Run python server/set_routine.py on this phone once.")}
    if source == "sheet" and not (SHEET_URL and SHEET_TOKEN):
        return 400, {"error": "This sidekick is not connected to the lead sheet yet. "
                              "Run set_sheet.py on it once, then try again."}
    running = next((j for j in load_jobs() if j["kind"] == "leadfind"
                    and j["status"] in ("created", "fetching", "scoring", "fired", "working")
                    and j.get("expires", 0) > time.time()), None)
    if running:
        return 409, {"error": "a Find more run is already going", "job": public_job(running)}
    job, token = create_job("leadfind", {"campaign": campaign, "channel": channel,
                                         "want": want, "days": days, "source": source,
                                         "account": account()})
    with LOCK:
        runs = load_find_runs()
        runs.insert(0, {"id": "find_" + uuid.uuid4().hex[:8], "job_id": job["id"], "ts": now_str(),
                        "campaign": campaign, "channel": channel, "want": want, "days": days,
                        "source": source, "sender": account(), "candidates": [], "added": [], "report": None})
        save_find_runs(runs)
    threading.Thread(target=run_find_stage1, args=(job["id"], token), daemon=True).start()
    return 200, {"ok": True, "job": public_job(get_job(job["id"]))}


def run_find_stage1(job_id, token):
    try:
        import lead_finder
        job = get_job(job_id)
        p = job["payload"]
        REQ.account = request_account(p.get("account"))    # this thread works as that account
        camp = load_dm_campaigns().get(p["campaign"], {})
        find_cfg = camp.get("find") or {}
        keys, names = touched_keys()
        # People Claude turned down under these same rules are not offered again.
        turned = turned_down(p["campaign"], p.get("account"))
        update_job(job_id, status="fetching", progress="starting")
        # Spreadsheet: only people in the lead sheet nobody has taken. Third-party
        # apps: only fresh launches; whoever is added goes into the sheet as a
        # new row with this sidekick's code in Sender (the sheet sync does it).
        source = p.get("source") or "apps"
        sheet_cands, sheet_note = [], ""
        if source == "sheet":
            update_job(job_id, progress="reading the lead sheet")
            try:
                # Only people already in a sidekick count as taken here: the
                # touched list also holds every sheet row, free ones included.
                sheet_cands, sheet_note = sheet_pool(lead_keys(), p["want"], find_cfg.get("sheet"), turned)
            except Exception as e:
                sheet_note = "Lead sheet: %s" % str(e)[:120]
        rest = 0 if source == "sheet" else p["want"]
        cands, report = ([], {"sources": {}, "errors": [], "stopped": None}) if rest == 0 else lead_finder.find(
            need="linkedin" if p["channel"] == "linkedin" else "x", want=rest,
            days=max(p["days"], clamp_int(find_cfg.get("days"), 3, 60, p["days"])),   # a campaign may look further back
            touched=keys | turned, touched_names=names,
            exclude_keywords=find_cfg.get("exclude_keywords") or (),
            require_no_video=bool(find_cfg.get("require_no_video", True)),
            require_pricing=bool(find_cfg.get("require_pricing", True)),
            time_budget=int(find_cfg.get("time_budget_s") or 420),
            progress=lambda msg: update_job(job_id, progress=msg[:120]))
        if source != "sheet":
            cands, dropped = fit_for_account(cands, p["want"] * 2)
            if dropped:
                report["errors"].append("%d left out as too big for a new account" % dropped)
        cands = sheet_cands + cands
        if sheet_note:
            report["sheet"] = sheet_note
        update_find_run(job_id, candidates=cands, stage1=report)
        if not cands:
            want_txt = sheet_filter_text(find_cfg.get("sheet"))
            stale = source == "sheet" and SHEET_SCRIPT_OLD in sheet_note    # the note says what to do
            why = "" if stale else (("Nobody left in the lead sheet who matches this campaign (%s). Ask Claude in Cowork to research "
                    "more of them into the sheet. " % want_txt) if source == "sheet" and want_txt else
                   "Nobody free in the lead sheet. Try Third-party apps, or ask Claude in Cowork to research more people into the sheet. "
                   if source == "sheet" else "Nothing new passed the checks. ")
            update_job(job_id, status="done", report=why + find_summary(report))
            return
        if routine_configured():
            update_job(job_id, status="scoring", progress="%d candidates, Claude is checking fit" % len(cands))
            fire_routine(get_job(job_id), token)
        else:
            # Never add people Claude has not checked on its own: they would go
            # straight to Connect and spend the weekly requests. They wait here
            # until the check is set up, or he adds them by hand from the sheet.
            update_job(job_id, status="done", error="Claude's check is not set up on this sidekick, so nobody "
                       "was added. %d found are waiting. Set it up with set_routine.py, then run Find more "
                       "again. %s" % (len(cands), find_summary(report)))
    except Exception as e:  # never kill the server from a background run
        log("find failed: %r" % e)
        update_job(job_id, status="failed", error=str(e)[:300])


def find_summary(report):
    bits = [report["sheet"]] if report.get("sheet") else []
    for name, st in (report.get("sources") or {}).items():
        if st.get("listed"):
            bits.append("%s: %d launches, %d with a link, %d passed" % (
                name, st["listed"], st.get("with_contact", 0), st.get("passed", 0)))
    if report.get("errors"):
        bits.append("errors: " + "; ".join(report["errors"]))
    if report.get("stopped"):
        bits.append(report["stopped"])
    return " | ".join(bits)


def add_found_leads(job_id, keep, note=""):
    """Turn judged candidates into leads. `keep` = [{key, icp, note, tier}]."""
    run = next((r for r in load_find_runs() if r.get("job_id") == job_id), None)
    if not run:
        return 0
    by_key = {c["key"]: c for c in run.get("candidates") or []}
    stamp, added = now_str(), []
    mmdd = time.strftime("%m%d")
    with LOCK:
        leads = load_dm_leads()
        have = {l.get("id") for l in leads}
        # Sheet people are in the touched list (the sheet is read into it), so
        # for them only someone already in a sidekick counts as taken.
        taken = lead_keys() if run.get("source") == "sheet" else touched_keys()[0]
        order = max([l.get("order") or 0 for l in leads] + [0])
        for k in keep:
            c = by_key.get(k.get("key"))
            if not c or c["key"] in taken:
                continue
            base = (c["key"].split(":", 1)[1] if ":" in c["key"] else c["key"]).lower()
            lid = ("li" if run["channel"] == "linkedin" else "x") + "-%s-f%s-%s" % (
                short_campaign(run["campaign"]), mmdd, re.sub(r"[^a-z0-9_.-]", "", base)[:50])
            if lid in have:
                continue
            order += 1
            tier = k.get("tier") or c.get("tier")
            flag = "; ".join(x for x in (k.get("note"), note) if x)
            lead = {"id": lid, "channel": run["channel"], "campaign": run["campaign"],
                    "batch": "Found %s" % time.strftime("%b %d").replace(" 0", " "),
                    "name": c.get("maker") or "", "product": c.get("product") or "",
                    "meta": " · ".join(x for x in (tier, "score %s" % c.get("score"), c.get("source")) if x),
                    "flag": flag[:400], "headline": c.get("headline") or "", "site": c.get("site"),
                    "tagline": c.get("tagline") or "", "tier": tier, "score": c.get("score"),
                    "icp": k.get("icp") or "", "source": c.get("source"), "launch": c.get("launch"),
                    "fields": {"n": c.get("first") or "", "p": c.get("product") or ""},
                    "status": "ready", "order": order, "added_ts": stamp, "updated_ts": stamp,
                    "found_by": job_id}
            if c.get("sheet_id"):
                lead["sheet_id"] = c["sheet_id"]
            if run["channel"] == "linkedin":
                lead.update(kind="connect", profile_url=c.get("linkedin"), sender=run.get("sender") or SHEET_SENDER)
            else:
                h = lead_x_handle(c.get("x"))
                lead.update(kind="message", handle=h, profile_url="https://x.com/" + (h or ""),
                            needs_message=True)
            leads.append(lead)
            have.add(lid)
            taken.add(c["key"])
            added.append(lid)
        save_dm_leads(leads)
    update_find_run(job_id, added=added)
    return len(added)


def lead_x_handle(url):
    m = re.search(r"(?:x|twitter)\.com/@?([A-Za-z0-9_]{1,15})", url or "", re.I)
    return m.group(1) if m else None


def agent_write_leads(job, body):
    keep = body.get("keep")
    if not isinstance(keep, list):
        return 400, {"error": "keep list required"}
    keep = [k for k in keep if isinstance(k, dict) and k.get("key")][:job["payload"].get("want", 20)]
    n = add_found_leads(job["id"], keep)
    drops = [d for d in (body.get("drop") or []) if isinstance(d, dict)][:200]
    update_find_run(job["id"], dropped=drops, report=str(body.get("report") or "")[:2000])
    run = next((r for r in load_find_runs() if r.get("job_id") == job["id"]), None) or {}
    kept = {str(k.get("key")) for k in keep}
    remember_turned_down(run.get("campaign") or job["payload"].get("campaign"), run.get("sender"),
                         [d for d in drops if str(d.get("key")) not in kept],
                         {c.get("key") for c in run.get("candidates") or []})
    return 200, {"ok": True, "added": n}


# People Claude turned down in Find more, per campaign and LinkedIn account, so
# the same rows are not offered (and judged, and dropped) on every run. A drop
# only counts under the rules it was made under: change the campaign's rules and
# everyone is judged again.
FIND_DROPS_MAX = 5000
# A fit that only missed the run's number ("below cut", "cut by the limit of
# 10") is not turned down: it must come back next run. The first live run
# (2026-11-16) listed 7 such fits as drops.
ONLY_CUT = re.compile(r"below (?:the )?cut|cut by the limit|cut of \d+|over the limit|beyond (?:the )?limit|"
                      r"limit of \d+|no room|out of room", re.I)


def rules_sig(campaign):
    camp = load_dm_campaigns().get(campaign) or {}
    return hashlib.sha1(str(camp.get("rules") or "").encode("utf-8")).hexdigest()[:12]


def turned_down(campaign, acct=None):
    d = _load(FIND_DROPS_FILE, "drops")
    bucket = (d if isinstance(d, dict) else {}).get("%s|%s" % (campaign, acct or SHEET_SENDER)) or {}
    sig = rules_sig(campaign)
    return {k for k, v in bucket.items() if isinstance(v, dict) and v.get("rules") == sig
            and not ONLY_CUT.search(str(v.get("why") or ""))}


def remember_turned_down(campaign, acct, drops, cand_keys):
    if not campaign or not drops:
        return 0
    sig, stamp, n = rules_sig(campaign), now_str(), 0
    with LOCK:
        d = _load(FIND_DROPS_FILE, "drops")
        d = d if isinstance(d, dict) else {}
        bucket = d.setdefault("%s|%s" % (campaign, acct or SHEET_SENDER), {})
        for x in drops:
            k = str(x.get("key") or "")
            if k and k in cand_keys and not ONLY_CUT.search(str(x.get("why") or "")):
                bucket[k] = {"why": str(x.get("why") or "")[:200], "ts": stamp, "rules": sig}
                n += 1
        if len(bucket) > FIND_DROPS_MAX:
            newest = sorted(bucket.items(), key=lambda kv: str(kv[1].get("ts") or ""), reverse=True)
            d["%s|%s" % (campaign, acct or SHEET_SENDER)] = dict(newest[:FIND_DROPS_MAX])
        _save(FIND_DROPS_FILE, d, "drops")
    return n


def find_add_unchecked(body):
    """The routine never answered: add the best candidates by score, flagged."""
    run = next((r for r in load_find_runs() if r.get("job_id") == body.get("job_id")), None)
    if not run:
        return 404, {"error": "run not found"}
    job = get_job(run["job_id"]) or {}
    if job.get("status") in ("created", "fetching", "scoring", "fired", "working") and job.get("expires", 0) > time.time():
        return 409, {"error": "Claude is still checking these"}
    n = add_found_leads(run["job_id"], [{"key": c["key"]} for c in (run.get("candidates") or [])[:run.get("want", 20)]],
                        note="Not checked by Claude")
    return 200, {"ok": True, "added": n}


def find_status():
    runs = [r for r in load_find_runs() if (r.get("sender") or "a1") == account()]
    run = dict(runs[0]) if runs else None
    job = get_job(run["job_id"]) if run else None
    if run:
        run["candidate_count"] = len(run.get("candidates") or [])
        run["added_count"] = len(run.get("added") or [])
        run.pop("candidates", None)
    return {"run": run, "job": public_job(job) if job else None}


# ---------------------------------------------------------------- Write with Claude (dmwrite job)
#
# Leads with no message yet (a connection that just accepted, a found X lead)
# are drafted by the routine: one to three versions per person, written to the
# campaign's rules, which ride along in the payload from dm-campaigns.json.

def start_write_job(body):
    ids = set(body.get("ids") or []) if isinstance(body.get("ids"), list) else None
    flagged = []
    if body.get("research") and ids:
        # A buyer waiting on a report with nothing written yet: he asked for the
        # research (one real ChatGPT answer) and the no-PDF messages now.
        with LOCK:
            leads = load_dm_leads()
            n = 0
            for l in leads:
                if (l.get("id") in ids and l.get("status") == "ready" and lead_kind(l) == "message"
                        and l.get("needs_report") and not (l.get("variants") or l.get("ask_variants"))):
                    l["needs_message"] = True
                    flagged.append(l["id"])
                    n += 1
            if n:
                save_dm_leads(leads)
    live = {j["id"] for j in load_jobs() if j["kind"] == "dmwrite"
            and j["status"] in ("created", "fired", "working") and j.get("expires", 0) > time.time()}
    with LOCK:
        leads = load_dm_leads()
        todo = [l for l in leads if l.get("status") == "ready" and lead_kind(l) == "message"
                and l.get("needs_message") and l.get("writing_job") not in live and is_mine(l)
                and (not ids or l.get("id") in ids)
                and (ids or not l.get("headline_hold"))      # held: wait for a check unless asked by name
                and (not body.get("channel") or l.get("channel") == body.get("channel"))]
        if not todo:
            return 400, {"error": "no one is waiting for a message"}
        fired = []
        for start in range(0, len(todo), WRITE_CHUNK):
            chunk = todo[start:start + WRITE_CHUNK]
            job, token = create_job("dmwrite", {"lead_ids": [l["id"] for l in chunk],
                                                "note": str(body.get("note") or "")[:500]})
            for l in chunk:
                l["writing_job"] = job["id"]
            fired.append((job, token))
        save_dm_leads(leads)
    for job, token in fired:
        if not fire_routine(job, token):
            with LOCK:  # the run never started: don't leave leads showing "writing"
                leads = load_dm_leads()
                for l in leads:
                    if l.get("writing_job") == job["id"]:
                        l.pop("writing_job", None)
                save_dm_leads(leads)
    jobs = [public_job(get_job(j["id"])) for j, _ in fired]
    if all(j["status"] == "failed" for j in jobs):
        if flagged:  # nothing started: they go back to waiting on the report
            with LOCK:
                leads = load_dm_leads()
                for l in leads:
                    if l.get("id") in flagged:
                        l.pop("needs_message", None)
                save_dm_leads(leads)
        return 502, {"error": jobs[0].get("error") or "Claude could not be started", "jobs": jobs}
    return 200, {"ok": True, "job": jobs[0], "jobs": jobs, "leads": len(todo)}


FOLLOWUP_MAX = 2   # two bumps, then stop (conversion playbook, section 4)


def start_followup_job(body):
    """Write follow-ups for people who got message one and never answered.
    Same dmwrite job; the payload says it is a follow-up and carries what was
    sent. Not-our-buyer ("light") people get no follow-up by the rules."""
    ids = set(body.get("ids") or []) if isinstance(body.get("ids"), list) else set()
    if not ids:
        return 400, {"error": "ids required"}
    live = {j["id"] for j in load_jobs() if j["kind"] == "dmwrite"
            and j["status"] in ("created", "fired", "working") and j.get("expires", 0) > time.time()}
    with LOCK:
        leads = load_dm_leads()
        todo = [l for l in leads if l.get("id") in ids and l.get("status") == "sent"
                and l.get("icp") not in ("light", "watch") and len(l.get("bumps") or []) < FOLLOWUP_MAX
                and l.get("writing_job") not in live]
        if not todo:
            return 400, {"error": "nobody here can get a follow-up (not-our-buyer people and anyone with two already are left out)"}
        fired = []
        for start in range(0, len(todo), WRITE_CHUNK):
            chunk = todo[start:start + WRITE_CHUNK]
            job, token = create_job("dmwrite", {"lead_ids": [l["id"] for l in chunk], "followup": True,
                                                "note": str(body.get("note") or "")[:500]})
            for l in chunk:
                l["writing_job"] = job["id"]
            fired.append((job, token))
        save_dm_leads(leads)
    for job, token in fired:
        if not fire_routine(job, token):
            with LOCK:
                leads = load_dm_leads()
                for l in leads:
                    if l.get("writing_job") == job["id"]:
                        l.pop("writing_job", None)
                save_dm_leads(leads)
    jobs = [public_job(get_job(j["id"])) for j, _ in fired]
    if all(j["status"] == "failed" for j in jobs):
        return 502, {"error": jobs[0].get("error") or "Claude could not be started", "jobs": jobs}
    return 200, {"ok": True, "job": jobs[0], "jobs": jobs, "leads": len(todo)}


class AskError(Exception):
    pass


def ask_configured():
    return bool(DFS_LOGIN and DFS_PASSWORD)


def chatgpt_ask(question, timeout=150):
    """One buyer question put to ChatGPT's web app (signed out, US, English)
    through DataForSEO's ChatGPT scraper. Returns the brands it named, in order,
    and the answer text. Costs a few cents, so callers cap how often it runs."""
    if not ask_configured():
        raise AskError("ChatGPT check is off (DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD not set)")
    auth = base64.b64encode(("%s:%s" % (DFS_LOGIN, DFS_PASSWORD)).encode()).decode()
    body = json.dumps([{"keyword": question, "location_code": 2840, "language_code": "en"}]).encode()
    req = urllib.request.Request("https://api.dataforseo.com/v3/ai_optimization/chat_gpt/llm_scraper/live/advanced",
                                 data=body, method="POST")
    req.add_header("Authorization", "Basic " + auth)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise AskError("ChatGPT check failed %s: %s" % (e.code, e.read().decode("utf-8", "replace")[:200]))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
        raise AskError("ChatGPT check failed: %s" % e)
    task = (resp.get("tasks") or [{}])[0]
    result = (task.get("result") or [{}])[0] or {}
    items = result.get("items") or []
    if task.get("status_code") != 20000 or not items:
        raise AskError("ChatGPT gave no answer: %s" % (task.get("status_message") or "empty result"))
    brands, text, sources = [], [], []
    for it in items:
        if it.get("type") in ("chat_gpt_text", "chat_gpt_table") and it.get("markdown"):
            text.append(it["markdown"])
        for b in it.get("brand_entities") or []:
            name = str(b.get("markdown") or "").strip()
            if name and name not in brands:
                brands.append(name)
        for src in it.get("sources") or []:
            if src.get("domain") and src["domain"] not in sources:
                sources.append(src["domain"])
    return {"brands": brands[:12], "answer": re.sub(r"\\(.)", r"\1", "".join(text)).strip()[:6000],
            "sources": sources[:20]}


def agent_ask(job, body):
    """A write job asks ChatGPT one buyer question about one of its own leads.
    The answer is kept on the lead, so a rewrite reads it instead of paying again."""
    lead_id, question = body.get("lead_id"), " ".join(str(body.get("question") or "").split())[:200]
    if lead_id not in set(job["payload"].get("lead_ids") or []):
        return 403, {"error": "lead is not in this job"}
    if len(question) < 12:
        return 400, {"error": "question required: one buyer question, without the product name"}
    with LOCK:
        lead = next((l for l in load_dm_leads() if l.get("id") == lead_id), None)
        if not lead:
            return 404, {"error": "lead not found"}
        done = lead.get("research") or []
        same = next((r for r in done if r.get("question", "").lower() == question.lower()), None)
    if same:
        return 200, {"ok": True, "cached": True, "research": same}
    if len(done) >= ASK_PER_LEAD:
        return 429, {"error": "already asked %d questions for this person" % len(done), "research": done}
    try:
        got = chatgpt_ask(question)
    except AskError as e:
        return 502, {"error": str(e)}
    product = str(lead.get("product") or "").split(" | ")[0].split(" - ")[0].strip()
    hay = got["answer"].lower() + " " + " ".join(got["brands"]).lower()
    rec = {"engine": "ChatGPT", "how": "ChatGPT web app, signed out, United States, asked through DataForSEO",
           "asked_ts": now_str(), "question": question, "brands": got["brands"],
           "product_named": bool(product) and bool(re.search(
               r"(?<![a-z0-9])" + re.escape(product.lower()) + r"(?![a-z0-9])", hay)),
           "product_checked_as": product, "sources": got["sources"], "answer": got["answer"][:3000]}
    with LOCK:  # the outside call ran unlocked; re-read before saving
        leads = load_dm_leads()
        lead = next((l for l in leads if l.get("id") == lead_id), None)
        if lead is not None:
            lead["research"] = (lead.get("research") or []) + [rec]
            lead["updated_ts"] = now_str()
            save_dm_leads(leads)
    return 200, {"ok": True, "research": rec}


SITE_CHECK_MAX_AGE_H = 72


def refresh_site_checks(ids):
    """Read each lead's own site now (site_check.py) and keep it on the lead.

    The writer used to judge fit and product facts from notes saved when the
    lead was found, weeks earlier; wrong products and non-fits got messages.
    A check newer than SITE_CHECK_MAX_AGE_H hours is reused.
    """
    import concurrent.futures as cf
    import site_check
    with LOCK:
        todo = []
        for l in load_dm_leads():
            if l.get("id") not in ids:
                continue
            sc = l.get("site_check") or {}
            try:
                age_h = (datetime.now() - datetime.strptime(sc.get("checked", ""), "%Y-%m-%d %H:%M")).total_seconds() / 3600
            except ValueError:
                age_h = 1e9
            if age_h > SITE_CHECK_MAX_AGE_H or sc.get("site") != (l.get("site") or ""):
                todo.append((l["id"], l.get("site") or "", l.get("name") or "", l.get("product") or ""))
    if not todo:
        return 0
    with cf.ThreadPoolExecutor(8) as ex:
        got = dict(zip([t[0] for t in todo], ex.map(lambda t: site_check.check(t[1], t[2], t[3]), todo)))
    with LOCK:  # the reads ran unlocked; re-read before saving
        leads = load_dm_leads()
        for l in leads:
            if l.get("id") in got:
                l["site_check"] = got[l["id"]]
        save_dm_leads(leads)
    return len(got)


def dm_payload_for_write(job):
    ids = set(job["payload"].get("lead_ids") or [])
    if not job["payload"].get("followup"):
        try:
            refresh_site_checks(ids)
        except Exception as e:      # never block the writer on a site read
            log("site check failed: %s" % e)
    keep = ("id", "channel", "campaign", "name", "handle", "profile_url", "product", "tagline", "site",
            "headline", "meta", "flag", "note", "icp", "tier", "fields", "reply_text", "context",
            "fix_note", "previous_text", "research", "site_check")
    if job["payload"].get("followup"):
        keep = keep + ("sent_text", "sent_ts", "sent_lines", "bumps", "attachments")
    leads = []
    for l in load_dm_leads():
        if l.get("id") in ids:
            row = {k: l[k] for k in keep if l.get(k)}
            if l.get("channel") == "linkedin":
                row["sender"] = lead_sender(l)      # which LinkedIn account sends it
            # Tells the routine a report PDF is already on the card.
            row["has_report"] = any("report" in str(a.get("label") or a.get("file") or "").lower()
                                    for a in l.get("attachments") or [])
            leads.append(row)
    camps = load_dm_campaigns()
    used = {l.get("campaign") for l in leads}
    sends = _load(DM_SENDS_FILE, "sends")
    # His real first messages are the voice ground truth, the replied ones first.
    examples = sorted(sends, key=lambda s: not s.get("replied"))[:12]
    return {"job_id": job["id"], "kind": "dmwrite", "note": job["payload"].get("note"),
            "mode": "followup" if job["payload"].get("followup") else "first",
            # Templates he edited in the app. Word for word, they beat the
            # fixed wording quoted in the campaign rules.
            "templates": {c: t for c, t in load_dm_templates().items() if c in used},
            "leads": leads,
            "campaigns": {c: camps[c] for c in used if c in camps},
            "sent_examples": [{"channel": s.get("channel"), "campaign": s.get("campaign"),
                               "sender": s.get("sender") or ("a1" if s.get("channel") == "linkedin" else None),
                               "text": s.get("text"), "replied": bool(s.get("replied")),
                               "edited_by_him": s.get("verbatim") is False} for s in examples],
            # Who each LinkedIn account is (names from .env). A message goes out
            # in its sender's name; never in another account's name or story.
            "accounts": {a["code"]: {"label": a["label"], "home": a["home"]} for a in accounts_list()},
            # His "Tell Claude" notes, newest first: standing rules for these campaigns.
            "feedback": [{k: n.get(k) for k in ("ts", "text", "campaign", "lead", "message") if n.get(k)}
                         for n in load_dm_feedback()
                         if not n.get("campaign") or n.get("campaign") in used][:DM_FEEDBACK_SENT],
            # One real ChatGPT answer per buyer question, kept on the lead as `research`.
            "ask": {"on": ask_configured(), "per_lead": ASK_PER_LEAD,
                    "post_to": "/agent/job/%s/ask" % job["id"]},
            "write_to": "/agent/job/%s/dmwrite" % job["id"]}


def _gate_vlist(raw, default_label):
    """Message versions as stored: label, text, and the gate's fields (the
    reference message it was built from, the checker's stamp)."""
    out = []
    for v in raw or []:
        if not isinstance(v, dict) or not str(v.get("text") or "").strip():
            continue
        row = {"label": str(v.get("label") or default_label)[:40], "text": str(v.get("text"))[:DM_TEXT_MAX]}
        if str(v.get("reference") or "").strip():
            row["reference"] = str(v["reference"])[:4000]
        if isinstance(v.get("check"), dict):
            row["check"] = {k: str(v["check"].get(k) or "")[:300] for k in ("verdict", "sha", "ts", "job", "rule", "why")}
        if isinstance(v.get("hand"), dict):
            row["hand"] = dict(v["hand"])
        out.append(row)
    return out


def gate_ctx(leads=None):
    t = _load(DM_TOUCHED_FILE, "touched")
    return dm_gate.Context(load_dm_leads() if leads is None else leads, _load(DM_SENDS_FILE, "sends"),
                           t if isinstance(t, dict) else {}, load_dm_campaigns(), load_dm_templates())


GATE_FIX = ("Nothing was saved. Fix every problem listed and POST the whole batch again. The gate is the "
            "server's, not a suggestion: dashes, repeated openers, people already messaged, a missing or "
            "made-up reference, and drafts with no separate check never become sendable.")


def apply_written(lead, it, job):
    """One written item, already gated (and checked when it carries text),
    put on the card the way the phone expects. Returns 1 when a sendable
    message set landed."""
    written = 0
    variants = _gate_vlist(it.get("variants"), "Message")
    if it.get("flag"):
        lead["flag"] = "; ".join(x for x in (lead.get("flag"), str(it["flag"])[:300]) if x)
    # What this run did for this person, shown on their card.
    why = str(it.get("not_a_fit") or it.get("no_followup") or it.get("flag") or "")[:300]
    got = bool(variants or it.get("ask_variants") or it.get("followup_variants"))
    lead["last_write"] = {"ts": now_str(), "job": job["id"], "result": "written" if got else
                          "not_a_fit" if it.get("not_a_fit") else "nothing", "why": why}
    if job["payload"].get("followup"):
        fu = _gate_vlist(it.get("followup_variants") or it.get("variants"), "Follow-up")
        if fu and lead.get("status") == "sent":
            lead["followup_variants"] = fu[:3]
            written = 1
        if it.get("no_followup"):
            lead["no_followup"] = str(it["no_followup"])[:200]
        lead.pop("writing_job", None)
        lead["updated_ts"] = now_str()
        return written
    if it.get("not_a_fit") and lead.get("status") == "ready":
        # The ICP gate: no message for someone outside the campaign's ICP.
        # Lands in Done with Claude's reason; "Back" in the app undoes it.
        lead["status"] = "skipped"
        lead["skip_reason"] = ("Not a fit (Claude): " + str(it["not_a_fit"]))[:200]
        lead["not_fit_ts"] = now_str()
        lead.pop("needs_message", None)
        lead.pop("writing_job", None)
        lead["updated_ts"] = now_str()
        return written
    if it.get("needs_report") and lead.get("status") == "ready":
        # A real buyer with no report yet. Operator, 2026-10-16: the
        # no-PDF versions (Charlie / Casual, from a real ChatGPT answer)
        # go straight on the card; the report gets made if they say yes.
        ask = _gate_vlist(it.get("ask_variants"), "Ask first")
        lead["needs_report"] = True
        lead["ask_variants"] = ask[:3]
        if ask:
            lead["variants"] = [dict(v) for v in ask[:3]]
            lead["ask_on"] = True
            lead["variant_index"] = 0
        elif not lead.get("ask_on"):
            lead["variants"] = []
        lead.pop("needs_message", None)
        lead.pop("fix_note", None)
        lead.pop("previous_text", None)
        written = 1
    elif (variants and lead.get("status") == "ready" and lead.get("icp") not in ("light", "watch")
            and all(v["label"] in light_labels(lead) for v in variants)):
        # The Non-ICP notes (Try it, Your take, Can I) written for a
        # buyer. A buyer gets the Charlie or Casual message from real
        # research, or nothing yet (operator, 2026-10-17). Kept aside.
        lead["light_variants"] = variants[:4]
        lead["needs_report"] = True
        lead["flag"] = "; ".join(x for x in (lead.get("flag"), "Claude wrote the Non-ICP notes for a buyer. "
                                             "Needs real research for the Charlie or Casual message.") if x)
        lead.pop("needs_message", None)
    elif variants and lead.get("status") == "ready":
        new = variants[:4]
        # The full set arrived (the report is made). He wants a no-PDF
        # version on the card too, so keep one if the new set has none.
        if lead.get("attachments") and not any("no pdf" in str(v.get("label") or "").lower() for v in new):
            keep = [dict(v) for v in lead.get("variants") or [] if "no pdf" in str(v.get("label") or "").lower()]
            if not keep:
                keep = [dict(v, label=(str(v.get("label") or "Ask first") + ", no PDF")[:60])
                        for v in lead.get("ask_variants") or [] if str(v.get("text") or "").strip()]
            new = new + keep[:2]
        lead["variants"] = new
        # Nothing is pending any more.
        if lead.get("attachments"):
            for k in ("needs_report", "ask_variants", "ask_on"):
                lead.pop(k, None)
        # Not our buyer gets one of the three notes at random (operator,
        # 2026-10-16), so the set gets tested evenly.
        lead["variant_index"] = secrets.randbelow(len(new)) if lead.get("icp") == "light" and new else 0
        lead.pop("needs_message", None)
        lead.pop("draft_text", None)
        lead.pop("fix_note", None)
        lead.pop("previous_text", None)
        lead["written_ts"] = now_str()
        written = 1
    lead.pop("writing_job", None)
    lead["updated_ts"] = now_str()
    lead.pop("writing_job", None)
    lead["updated_ts"] = now_str()
    return written


def agent_write_dm(job, body):
    """Write with Claude posts here. Every written draft goes through the
    gate (dm_gate.py) first, and nothing is saved when one fails. Drafts that
    pass are held as `pending_check`, not sendable, until the separate checker
    posts its verdict to /agent/job/<id>/check (2026-12-13)."""
    items = body.get("items")
    if not isinstance(items, list):
        return 400, {"error": "items list required"}
    allowed = set(job["payload"].get("lead_ids") or [])
    followup = bool(job["payload"].get("followup"))
    written = held = 0
    with LOCK:
        leads = load_dm_leads()
        by_id = {l["id"]: l for l in leads}
        mine = [(by_id[it["id"]], it) for it in items if isinstance(it, dict) and it.get("id") in by_id
                and it["id"] in allowed]
        problems = dm_gate.gate_written([(l, it) for l, it in mine if dm_gate.drafts_of(it)], gate_ctx(leads),
                                        mode="followup" if followup else "first")
        if problems:
            log("dm gate refused %s: %d problems" % (job["id"], len(problems)))
            return 422, {"error": "refused by the message gate", "problems": problems, "fix": GATE_FIX}
        for lead, it in mine:
            if dm_gate.drafts_of(it):
                keep = {k: it[k] for k in ("id", "flag", "needs_report") if it.get(k)}
                for f in ("variants", "ask_variants", "followup_variants"):
                    if it.get(f):
                        keep[f] = [{k: v[k] for k in ("label", "text", "reference") if v.get(k)}
                                   for v in _gate_vlist(it.get(f), "Message")]
                lead["pending_check"] = {"job": job["id"], "ts": now_str(), "mode": "followup" if followup else "first",
                                         "item": keep}
                lead["last_write"] = {"ts": now_str(), "job": job["id"], "result": "waiting for check",
                                      "why": "written; the separate checker has not passed it yet"}
                lead["updated_ts"] = now_str()
                held += 1
            else:
                written += apply_written(lead, it, job)
        save_dm_leads(leads)
    return 200, {"ok": True, "written": written, "held_for_check": held,
                 "next": ("Run the checker as a separate agent: it reads routine/DM-CHECKER.md from the private "
                          "rules, GETs /agent/job/%s/check for the drafts and a check token, and POSTs its verdicts "
                          "there. Only drafts it passes become sendable." % job["id"]) if held else ""}


def dm_check_payload(job):
    """The blind view for the separate checker: the drafts, the facts about each
    person and the campaign rules, and a fresh check token. Not the writer's
    flags, notes or reasoning."""
    token = secrets.token_urlsafe(24)
    update_job(job["id"], check_token_hash=token_hash(token), check_issued=now_str())
    camps = load_dm_campaigns()
    rows, used = [], set()
    for l in load_dm_leads():
        pc = l.get("pending_check") or {}
        if pc.get("job") != job["id"]:
            continue
        used.add(l.get("campaign"))
        facts = {k: l[k] for k in ("id", "channel", "campaign", "name", "product", "site", "headline", "tagline",
                                  "icp", "reply_text", "sent_text", "bumps", "research") if l.get(k)}
        sc = l.get("site_check") or {}
        facts["site_check"] = {k: sc[k] for k in ("loads", "title", "description", "h1", "prices_seen",
                                                 "product_named_on_site") if k in sc}
        drafts = []
        for f in ("variants", "ask_variants", "followup_variants"):
            for v in pc["item"].get(f) or []:
                drafts.append({"field": f, "label": v.get("label"), "text": v.get("text"),
                               "reference": v.get("reference")})
        rows.append({"lead": facts, "mode": pc.get("mode"), "drafts": drafts})
    return {"job_id": job["id"], "check_token": token,
            "prompt": "routine/DM-CHECKER.md in the private rules (GET /agent/job/%s/file?path=routine/DM-CHECKER.md)"
                      % job["id"],
            "campaign_rules": {c: (camps.get(c) or {}).get("rules") for c in used if c in camps},
            "to_check": rows,
            "post_to": "/agent/job/%s/check" % job["id"],
            "post_shape": {"check_token": "<this token>", "verdicts": [
                {"id": "<lead id>", "label": "<label>", "text": "<the draft, copied exactly>",
                 "verdict": "PASS or FAIL", "rule": "<rule number when FAIL>", "why": "<one line>"}]}}


def agent_check_dm(job, body):
    """The separate checker's verdicts. A lead's drafts become sendable only
    when every one of them has a PASS for its exact text; any FAIL sends the
    person back to be rewritten (the reason goes on the card)."""
    tok = str(body.get("check_token") or "")
    if not job.get("check_token_hash") or not hmac.compare_digest(token_hash(tok), job["check_token_hash"]):
        return 403, {"error": "check_token missing or wrong: the checker GETs /agent/job/%s/check first and "
                              "posts with the token it got; the writer never posts verdicts" % job["id"]}
    verdicts = [v for v in body.get("verdicts") or [] if isinstance(v, dict)]
    if not verdicts:
        return 400, {"error": "verdicts list required"}
    got = {}
    for v in verdicts:
        got[(str(v.get("id") or ""), str(v.get("text") or "").strip())] = v
    passed, failed, missing = [], [], []
    with LOCK:
        leads = load_dm_leads()
        ctx = gate_ctx(leads)
        for lead in leads:
            pc = lead.get("pending_check") or {}
            if pc.get("job") != job["id"]:
                continue
            if not any(k[0] == lead["id"] for k in got):
                continue
            item = pc["item"]
            seen = [(d, got.get((lead["id"], str(d.get("text") or "").strip()))) for d in dm_gate.drafts_of(item)]
            lack = [d.get("label") for d, v in seen if not v]
            if lack:
                missing.append("%s: no verdict for the exact text of %s (copy each draft exactly)" % (
                    lead["id"], ", ".join(str(x) for x in lack)))
                continue
            bad = [(d, v) for d, v in seen if str(v.get("verdict") or "").upper() != "PASS"]
            if bad:
                why = "; ".join("%s: rule %s, %s" % (d.get("label"), v.get("rule") or "?", str(v.get("why") or "")[:160])
                                for d, v in bad)
                lead.pop("pending_check", None)
                lead["last_write"] = {"ts": now_str(), "job": job["id"], "result": "checker failed", "why": why[:300]}
                lead["needs_message"] = True
                lead["updated_ts"] = now_str()
                failed.append("%s: %s" % (lead["id"], why))
                continue
            for d, v in seen:
                d["check"] = {"verdict": "PASS", "sha": dm_gate.text_sha(d.get("text")), "ts": now_str(),
                              "job": job["id"], "why": str(v.get("why") or "")[:300]}
            again = dm_gate.gate_written([(lead, item)], ctx, mode=pc.get("mode") or "first", need_check=True)
            lead.pop("pending_check", None)
            if again:
                lead["needs_message"] = True
                lead["last_write"] = {"ts": now_str(), "job": job["id"], "result": "gate failed", "why": "; ".join(again)[:300]}
                failed.append("%s: %s" % (lead["id"], "; ".join(again)))
                continue
            apply_written(lead, item, job)
            passed.append(lead["id"])
        save_dm_leads(leads)
    if passed:
        PEER_WAKE.set()
    return 200, {"ok": True, "passed": passed, "failed": failed, "missing": missing,
                 "next": "Rewrite each failed person from scratch, POST to dmwrite again, then a NEW checker run."
                         if failed else ""}


def dm_connect_pause(body):
    """He hit LinkedIn's weekly invitation limit: pause connect requests for
    N days (0 ends it). Each hit is kept with how many requests went out in
    the 7 days before it, so the real limit shows up over time."""
    days = clamp_int(body.get("days"), 0, 14, 7)
    with LOCK:
        st = load_dm_state()
        acct = acct_state(st)
        if days:
            sent7 = dm_stats(load_dm_leads(), st)["linkedin"]["requested_7d"]
            acct["connect_pause"] = {"ts": now_str(), "until": time.time() + days * 86400, "requested_7d": sent7}
            hits = acct.setdefault("limit_hits", [])
            hits.insert(0, {"ts": now_str(), "requested_7d": sent7, "days": days})
            acct["limit_hits"] = hits[:50]
            # Also append to a file nothing ever rewrites: presses made before
            # 26 Nov 2026 were lost from dm-state.json, and the good-leads
            # skill reads this to set each account's weekly number.
            try:
                with open(os.path.join(DATA_DIR, "limit-hits.jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": now_str(), "account": account(), "requested_7d": sent7,
                                        "days": days}) + "\n")
            except OSError as e:
                log("limit-hits.jsonl: %s" % e)
        else:
            acct.pop("connect_pause", None)
        save_dm_state(st)
        stats = dm_stats(load_dm_leads(), st)
    return 200, {"ok": True, "stats": stats}


def dm_cooldown_clear(body):
    ch = body.get("channel")
    if ch not in DM_CHANNELS:
        return 400, {"error": "channel must be linkedin or x"}
    with LOCK:
        st = load_dm_state()
        ((acct_state(st) if ch == "linkedin" else st).get("cooldowns") or {}).pop(ch, None)
        save_dm_state(st)
        stats = dm_stats(load_dm_leads(), st)
    return 200, {"ok": True, "stats": stats}


# ---------------------------------------------------------------- Armory

# ---------------------------------------------------------------- peer sync

# One person works from two devices, each running this server on its own data
# folder. Leads are merged per person: the copy that was touched last wins.
# Nothing is ever deleted by a sync, and it never sends or marks anything sent
# on its own; it only carries what was tapped on one device to the other.
LEAD_TS_FIELDS = ("updated_ts", "added_ts", "sent_ts", "requested_ts", "accepted_ts",
                  "reply_ts", "written_ts")
SYNC_CHUNK = 12              # leads per call; small so a weak phone link gets them through
SYNC_TOUCHED_PAGE = 500
SYNC_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}$")
SYNC_DOCS = {"campaigns": (DM_CAMPAIGNS_FILE, "campaigns"), "libraries": (DM_LIBS_FILE, "libraries"),
             "templates": (DM_TEMPLATES_FILE, "templates")}
PEER_WAKE = threading.Event()
PEER_STATUS = {"on": bool(PEER_URL), "last_ok": None, "last_try": None, "error": None,
               "pulled": 0, "pushed": 0, "behind": 0}


def lead_version(lead):
    return max(str(lead.get(k) or "") for k in LEAD_TS_FIELDS)


def touched_flat():
    t = _load(DM_TOUCHED_FILE, "touched")
    if not isinstance(t, dict):
        return []
    out = set()
    for pre, key in (("li:", "linkedin"), ("x:", "x"), ("n:", "names")):
        out.update(pre + str(v) for v in t.get(key) or [] if v)
    return sorted(out)


def touched_merge(keys):
    """Add contacted people from the other device. Returns how many were new."""
    names = {"li": "linkedin", "x": "x", "n": "names"}
    with LOCK:
        t = _load(DM_TOUCHED_FILE, "touched")
        t = t if isinstance(t, dict) else {}
        have = {k: set(t.get(v) or []) for k, v in names.items()}
        added = 0
        for key in keys or []:
            pre, _, val = str(key).partition(":")
            if pre in names and val and len(val) <= 200 and val not in have[pre]:
                have[pre].add(val)
                t.setdefault(names[pre], []).append(val)
                added += 1
        if added:
            _save(DM_TOUCHED_FILE, t, "touched")
    return added


def doc_stamp(name):
    path = SYNC_DOCS[name][0]
    try:
        with open(path, "r", encoding="utf-8") as f:
            return str((json.load(f) or {}).get("updated") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def doc_put(name, stamp, data):
    """Take the other device's campaign rules or line libraries when newer."""
    if name not in SYNC_DOCS or not isinstance(data, dict) or not stamp:
        return False
    path, key = SYNC_DOCS[name]
    with LOCK:
        if str(stamp) <= doc_stamp(name):
            return False
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"updated": str(stamp), key: data}, f, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
    return True


def feedback_merge(notes):
    with LOCK:
        mine = load_dm_feedback()
        seen = {(n.get("ts"), n.get("text")) for n in mine}
        new = [n for n in notes or [] if isinstance(n, dict) and n.get("text")
               and (n.get("ts"), n.get("text")) not in seen]
        if new:
            mine = sorted(mine + new, key=lambda n: str(n.get("ts") or ""), reverse=True)
            _save(DM_FEEDBACK_FILE, mine[:DM_FEEDBACK_KEEP], "notes")
    return len(new)


# The reply learning logs: what he threw away and why, his notes on whole
# batches, and what he actually sent. They were written on whichever device he
# tapped on and never left it, so the other device (and Cowork on the Mac)
# drafted without them. Append-only lists, merged by a key, newest first.
def _send_key(e):
    return _norm_send(e.get("posted_text"))


def _note_key(e):
    return "%s|%s" % (e.get("ts"), _norm_send(e.get("text")))


def _reject_key(e):
    return "%s|%s" % (_norm_send(e.get("text")), _norm_send(e.get("post"))[:80])


REPLY_LOGS = {"rejects": (REJECTS_FILE, "rejects", _reject_key, REJECTS_KEEP),
              "reply_feedback": (REPLY_FEEDBACK_FILE, "notes", _note_key, 2000),
              "sends": (SENDS_FILE, "sends", _send_key, SENDS_KEEP)}
REPLY_LOG_PAGE = 400


def reply_log(name):
    return load_sends() if name == "sends" else _load(*REPLY_LOGS[name][:2])


def reply_log_stamp(name):
    keys = sorted(REPLY_LOGS[name][2](e) for e in reply_log(name))
    return {"n": len(keys), "sha": hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:16]}


def reply_log_merge(name, entries):
    if name not in REPLY_LOGS:
        return 0
    path, key, keyfn, keep = REPLY_LOGS[name]
    with LOCK:
        mine = reply_log(name)
        at = {keyfn(e): e for e in mine}
        new = 0
        for e in entries or []:
            if not isinstance(e, dict) or not keyfn(e).strip("|"):
                continue
            cur = at.get(keyfn(e))
            if cur is None:
                at[keyfn(e)] = e
                mine.append(e)
                new += 1
            else:                   # same entry: take fields this side lacks
                for f, v in e.items():
                    if f not in cur and v not in (None, ""):
                        cur[f] = v
                        new += 1
        if new:
            mine.sort(key=lambda e: str(e.get("ts") or ""), reverse=True)
            _save(path, mine[:keep], key)
    return new


# Private rules. The writing rules and voice files must never sit in the public
# repo, yet the Claude runs start from that repo. So they live here, outside
# git: the Mac fills this folder from the workspace, the two devices sync it
# over the password-protected link, and each run reads it through its job token.
PRIVATE_DIR = os.path.join(DATA_DIR, "private-rules")
PRIVATE_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,198}\.(md|json)$")
WORKSPACE_DIR = env("SIDEKICK_WORKSPACE") or os.path.dirname(os.path.dirname(REPO_SIDEKICK))
# served path -> where it comes from in the workspace (only present on the Mac)
PRIVATE_SOURCES = {
    "routine/ROUTINE.md": "tools/x-sidekick/routine/ROUTINE.private.md",
    # The blind checker every DM draft passes before it can be sent (2026-12-13).
    "routine/DM-CHECKER.md": "tools/x-sidekick/routine/DM-CHECKER.private.md",
    "knowledge/guides/skill-x-reply-writer-guide.md": "guides/skill-x-reply-writer-guide.md",
    "knowledge/projects/SupaCite/twitter-format-research/REPLY-POST-TYPES.md":
        "projects/SupaCite/twitter-format-research/REPLY-POST-TYPES.md",
    "knowledge/abhijay-x-identity/abhiijay-reply-profile.md": "abhijay-x-identity/abhiijay-reply-profile.md",
    "knowledge/voice-corpus/avery-paired.json": "tools/x-sidekick/knowledge/voice-corpus/avery-paired.json",
    "knowledge/voice-corpus/arthur-paired.json": "tools/x-sidekick/knowledge/voice-corpus/arthur-paired.json",
    "knowledge/voice-corpus/abhiijay-real-sends.json": "tools/x-sidekick/knowledge/voice-corpus/abhiijay-real-sends.json",
    "knowledge/voice-corpus/abhiijay-draft-edits.json": "tools/x-sidekick/knowledge/voice-corpus/abhiijay-draft-edits.json",
    "knowledge/guides/humanizer-caught-tells-ledger.md": "guides/humanizer-caught-tells-ledger.md",
    "knowledge/guides/skill-humanizer-guide.md": "guides/skill-humanizer-guide.md",
    "knowledge/projects/SupaCite/twitter-format-research/REJECTED-DRAFTS.md":
        "projects/SupaCite/twitter-format-research/REJECTED-DRAFTS.md",
    "knowledge/projects/SupaCite/twitter-format-research/GOOD-EXAMPLES.md":
        "projects/SupaCite/twitter-format-research/GOOD-EXAMPLES.md",
}
# The v2 reply writer and the gold files it reads (approved by the operator 2026-10-22).
for _name in ("REPLY-WRITER-v2.md", "APPROVED-DRAFTS.md", "VOICE-CARD-abhiijay.md", "VOICE-CARD-avery.md",
              "VOICE-CARD-arthur.md", "STRONG-REPLIES-BY-TYPE.md", "OVERUSED-PHRASES.md", "PEER-VOICE.md", "POST-MODELS.md",
              # real replies instead of list cards; won blind tests 2026-12-02 (voice-study-replies-2026-12-02)
              "VOICE-PAIRS-abhiijay.md", "VOICE-FEED-abhiijay.md", "VOICE-PAIRS-avery.md", "VOICE-FEED-avery.md"):
    PRIVATE_SOURCES["knowledge/projects/SupaCite/twitter-format-research/gold/" + _name] = \
        "projects/SupaCite/twitter-format-research/gold/" + _name


def _private_path(rel):
    if not PRIVATE_PATH_RE.match(rel or "") or ".." in rel:
        return None
    full = os.path.realpath(os.path.join(PRIVATE_DIR, rel))
    return full if full.startswith(os.path.realpath(PRIVATE_DIR) + os.sep) else None


def private_refresh():
    """Copy newer workspace sources into the private folder. A no-op off the Mac."""
    for rel, src in PRIVATE_SOURCES.items():
        srcp, dst = os.path.join(WORKSPACE_DIR, src), _private_path(rel)
        try:
            if not dst or not os.path.isfile(srcp):
                continue
            if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(srcp):
                continue
            with open(srcp, "rb") as f:
                data = f.read()
            private_write(rel, data.decode("utf-8"), os.path.getmtime(srcp))
        except (OSError, UnicodeDecodeError) as e:
            log("private rules: could not refresh %s: %r" % (rel, e))


def private_write(rel, text, mtime=None):
    dst = _private_path(rel)
    if not dst or len(text) > 3_000_000:
        return False
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, dst)
    if mtime:
        os.utime(dst, (mtime, mtime))
    return True


def private_manifest():
    private_refresh()
    out = {}
    for root, _dirs, files in os.walk(PRIVATE_DIR):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, PRIVATE_DIR).replace(os.sep, "/")
            if not _private_path(rel):
                continue
            with open(full, "rb") as f:
                data = f.read()
            out[rel] = {"sha": hashlib.sha1(data).hexdigest()[:16], "ts": os.path.getmtime(full), "bytes": len(data)}
    return out


def private_read(rel):
    full = _private_path(rel)
    if not full or not os.path.isfile(full):
        return None
    with open(full, "r", encoding="utf-8") as f:
        return {"path": rel, "ts": os.path.getmtime(full), "text": f.read()}


# The reply queue itself. It lived separately on each device, so a post queued
# or a take typed on one was invisible on the other, and the Mac could not hand
# a post to the phone's Claude runs. Each item carries `mod`, the time it last
# changed; the newer copy wins whole.
QUEUE_SHA_FILE = os.path.join(DATA_DIR, "queue-shas.json")
QUEUE_LOCAL_FIELDS = ("drafting_job", "mod")     # never compared, never sent
QUEUE_SYNC_DAYS = 7                               # finished posts older than this stay put
QUEUE_SYNC_CHUNK = 25


def _item_sha(i):
    body = {k: v for k, v in i.items() if k not in QUEUE_LOCAL_FIELDS}
    return hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def _load_shas():
    try:
        with open(QUEUE_SHA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _save_shas(shas):
    tmp = QUEUE_SHA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(shas, f)
    os.replace(tmp, QUEUE_SHA_FILE)


def stamp_queue():
    """Give every changed item a fresh `mod`. Returns the items. Call under LOCK.

    Compared against a fingerprint kept beside the queue, so an edit made
    straight to the file (Cowork writes drafts that way) is noticed too.
    """
    items, shas = load_queue(), _load_shas()
    first, now, new, dirty = shas is None, now_str(), {}, False
    for i in items:
        if not i.get("id"):
            continue
        h = _item_sha(i)
        new[i["id"]] = h
        if first:
            if not i.get("mod"):    # first run: its own history, so neither device wins by accident
                i["mod"] = max(str(i.get(k) or "") for k in ("ts", "drafted_ts", "posted_ts"))
                dirty = True
        elif shas.get(i["id"]) != h or not i.get("mod"):
            i["mod"] = now
            dirty = True
    if dirty:
        _save(QUEUE_FILE, items[:MAX_ITEMS])
    if first or new != shas:
        _save_shas(new)
    return items


def _queue_syncable(i, cutoff):
    return bool(i.get("id")) and (i.get("status") in ("queued", "drafted") or str(i.get("ts") or "") >= cutoff)


def queue_digest():
    cutoff = (datetime.now() - timedelta(days=QUEUE_SYNC_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return {i["id"]: i.get("mod") or "" for i in stamp_queue() if _queue_syncable(i, cutoff)}


def queue_export(ids):
    want = set(ids)
    return [{k: v for k, v in i.items() if k != "drafting_job"} for i in stamp_queue() if i.get("id") in want]


def queue_merge(incoming):
    """Take the other device's newer copies. Returns how many changed here."""
    changed = 0
    with LOCK:
        items = stamp_queue()
        at = {i.get("id"): n for n, i in enumerate(items)}
        by_tweet = {i.get("tweet_id"): n for n, i in enumerate(items) if i.get("tweet_id")}
        for inc in incoming or []:
            if not isinstance(inc, dict) or not SYNC_ID_RE.match(str(inc.get("id") or "")):
                continue
            if inc.get("status") not in ("queued", "drafted", "posted", "skipped"):
                continue
            inc = {k: v for k, v in inc.items() if k != "drafting_job"}
            n = at.get(inc["id"])
            if n is None and inc.get("tweet_id") in by_tweet:
                n = by_tweet[inc["tweet_id"]]        # same post queued on both devices: one survives
            if n is None:
                at[inc["id"]] = len(items)
                items.append(inc)
                changed += 1
                continue
            cur = items[n]
            if str(inc.get("mod") or "") <= str(cur.get("mod") or ""):
                continue
            if cur.get("drafting_job"):
                inc["drafting_job"] = cur["drafting_job"]
            items[n] = inc
            changed += 1
        if changed:
            items.sort(key=lambda i: str(i.get("ts") or ""), reverse=True)
            _save(QUEUE_FILE, items[:MAX_ITEMS])
            _save_shas({i["id"]: _item_sha(i) for i in items if i.get("id")})
    return changed


def sync_digest():
    with LOCK:
        leads = {l["id"]: lead_version(l) for l in load_dm_leads()
                 if l.get("id") and not l.get("sync_partial")}
        flat = touched_flat()
        return {"leads": leads,
                "docs": {name: doc_stamp(name) for name in SYNC_DOCS},
                "touched": {"n": len(flat), "sha": hashlib.sha1("\n".join(flat).encode("utf-8")).hexdigest()[:16]},
                "feedback": len(load_dm_feedback()),
                "reply_logs": {name: reply_log_stamp(name) for name in REPLY_LOGS},
                "queue": queue_digest(),
                "private": private_manifest()}


def sync_get(body):
    ids = [i for i in (body.get("ids") or []) if isinstance(i, str)][:50]
    with LOCK:
        want = set(ids)
        out = {"leads": [l for l in load_dm_leads() if l.get("id") in want]}
        qids = [i for i in (body.get("queue_ids") or []) if isinstance(i, str)][:QUEUE_SYNC_CHUNK]
        if qids:
            out["queue"] = queue_export(qids)
        return 200, out


def sync_merge(incoming):
    """Merge leads from the other device. Returns the ids that changed here.

    A lead is replaced only by a copy touched later. `sync_partial` marks a copy
    that came without the writer's `context`; a full copy always replaces it,
    and it never wipes a context this side already has.
    """
    changed = []
    with LOCK:
        leads = load_dm_leads()
        at = {l.get("id"): i for i, l in enumerate(leads)}
        for inc in incoming or []:
            if not isinstance(inc, dict) or not SYNC_ID_RE.match(str(inc.get("id") or "")):
                continue
            if inc.get("channel") not in DM_CHANNELS or inc.get("status") not in DM_STATUSES:
                continue
            inc = {k: v for k, v in inc.items() if k not in ("claude_url", "writing_job")}
            partial = bool(inc.pop("sync_partial", False))
            i = at.get(inc["id"])
            if i is None:
                if partial:
                    inc["sync_partial"] = True
                at[inc["id"]] = len(leads)
                leads.append(inc)
                changed.append(inc)
                continue
            cur = leads[i]
            newer = lead_version(inc) > lead_version(cur)
            fills = cur.get("sync_partial") and not partial and lead_version(inc) >= lead_version(cur)
            if cur.get("sync_partial") and not partial and not (newer or fills):
                # Touched here since the short copy arrived: keep this side's
                # state, take only what the short copy was missing.
                cur.pop("sync_partial", None)
                if inc.get("context") is not None:
                    cur["context"] = inc["context"]
                changed.append(cur)
                continue
            if not (newer or fills):
                continue
            if partial:
                if cur.get("context") is not None:
                    inc["context"] = cur["context"]
                if cur.get("sync_partial"):
                    inc["sync_partial"] = True
            leads[i] = inc
            changed.append(inc)
        if changed:
            save_dm_leads(leads)
            for lead in changed:
                # dm-sends.json is derived from the lead, so it follows the merge.
                if lead.get("status") in ("sent", "replied") and (lead.get("sent_text") or "").strip():
                    record_dm_send(lead)
                else:
                    forget_dm_send(lead["id"])
    return [l["id"] for l in changed]


def sync_put(body):
    out = {"ok": True, "leads": len(sync_merge(body.get("leads")))}
    if isinstance(body.get("touched"), list):
        out["touched"] = touched_merge(body["touched"])
    for name, doc in (body.get("docs") or {}).items():
        if isinstance(doc, dict):
            out.setdefault("docs", {})[name] = doc_put(name, doc.get("updated"), doc.get("data"))
    if isinstance(body.get("feedback"), list):
        out["feedback"] = feedback_merge(body["feedback"])
    for name, entries in (body.get("reply_logs") or {}).items():
        if name in REPLY_LOGS and isinstance(entries, list):
            out.setdefault("reply_logs", {})[name] = reply_log_merge(name, entries)
    if isinstance(body.get("queue"), list):
        out["queue"] = queue_merge(body["queue"])
    if isinstance(body.get("private"), dict):
        mine = private_manifest()
        took = 0
        for rel, doc in body["private"].items():
            if not isinstance(doc, dict) or not isinstance(doc.get("text"), str):
                continue
            if float(doc.get("ts") or 0) <= float((mine.get(rel) or {}).get("ts") or 0):
                continue
            took += 1 if private_write(rel, doc["text"], float(doc["ts"])) else 0
        out["private"] = took
    return 200, out


def peer_call(path, body=None, timeout=30, tries=3):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(PEER_URL + path, data=data, method="POST" if data else "GET", headers={
            "X-Sidekick-Key": PEER_PASSWORD, "ngrok-skip-browser-warning": "1",
            "Accept-Encoding": "gzip", "Content-Type": "application/json", "User-Agent": "sidekick-sync"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise RuntimeError("the other device refused the password")
            if e.code == 404:
                page = e.read(3000).decode("utf-8", "replace")
                if "ngrok" in page.lower():
                    last = RuntimeError("the other device is offline")
                else:
                    raise RuntimeError("the other device runs an older server: run `sidekick` there to update it")
            else:
                last = RuntimeError("the other device answered %d" % e.code)
        except Exception as e:  # dropped link, timeout, cut-off body: try again
            last = RuntimeError("could not reach the other device (%s)" % type(e).__name__)
        time.sleep(2 + 3 * attempt)
    raise last


def on_peer():
    """This device cannot start Claude runs (its public URL is the other one's),
    so Find more and Write with Claude are asked of the other device."""
    return bool(PEER_URL) and not routine_configured()


def via_peer(method, path, body=None):
    """Start Find more or Write with Claude on the other device, as this
    request's LinkedIn account. What it adds comes back here on the next sync.
    For another account than its own, the other device must know accounts:
    an older one would quietly work as its own account instead."""
    acct = getattr(REQ, "account", None)

    def ask(m, pth, b=None):
        headers = {"X-Sidekick-Key": PEER_PASSWORD, "ngrok-skip-browser-warning": "1",
                   "Content-Type": "application/json", "User-Agent": "sidekick-sync"}
        if acct:
            headers["X-Sidekick-Account"] = acct
        req = urllib.request.Request(PEER_URL + pth, method=m, headers=headers,
                                     data=json.dumps(b or {}).encode("utf-8") if m == "POST" else None)
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, raw = e.code, e.read()
        try:
            out = json.loads(raw.decode("utf-8"))
        except ValueError:
            out = {"error": "the other device is offline" if b"ngrok" in raw.lower() else
                   "the other device answered %d" % code}
        if code == 401:
            out = {"error": "the other device refused the password"}
        return code, out if isinstance(out, dict) else {"data": out}

    try:
        if acct and acct != SHEET_SENDER:
            code, h = ask("GET", "/api/health")
            if code == 200 and h.get("li_account") != acct:
                return 409, {"error": "Your phone runs an older Sidekick that does not know about accounts, so it "
                                      "would work as %s. Update it (open Termux and run sidekick), then try again."
                                      % SHEET_SENDER}
        code, out = ask(method, path, body)
    except Exception as e:
        return 502, {"error": "Could not reach your phone, which runs Find more and Write with Claude (%s)."
                              % type(e).__name__}
    PEER_WAKE.set()
    return code, out


def peer_sync_once():
    theirs = peer_call("/api/sync/digest")
    mine = sync_digest()
    with LOCK:
        partial = {l["id"] for l in load_dm_leads() if l.get("sync_partial")}
    tl, ml = theirs.get("leads") or {}, mine["leads"]
    need = [i for i, v in tl.items() if i in partial or v > ml.get(i, "")]
    give = [i for i, v in ml.items() if v > tl.get(i, "")]
    PEER_STATUS["behind"] = len(need) + len(give)
    pulled = pushed = 0
    for n in range(0, len(need), SYNC_CHUNK):
        got = peer_call("/api/sync/get", {"ids": need[n:n + SYNC_CHUNK]})
        pulled += len(sync_merge(got.get("leads")))
        PEER_STATUS["behind"] = max(0, PEER_STATUS["behind"] - SYNC_CHUNK)
    for n in range(0, len(give), SYNC_CHUNK):
        _, mine_now = sync_get({"ids": give[n:n + SYNC_CHUNK]})
        pushed += int(peer_call("/api/sync/put", {"leads": mine_now["leads"]}).get("leads") or 0)
        PEER_STATUS["behind"] = max(0, PEER_STATUS["behind"] - SYNC_CHUNK)

    for name in SYNC_DOCS:                       # campaign rules, line libraries
        a, b = mine["docs"].get(name, ""), (theirs.get("docs") or {}).get(name, "")
        if b > a:
            doc = peer_call("/api/sync/doc?name=" + name)
            doc_put(name, doc.get("updated"), doc.get("data"))
        elif a > b:
            peer_call("/api/sync/put", {"docs": {name: {"updated": a, "data": _load(*SYNC_DOCS[name])}}})

    if (theirs.get("touched") or {}).get("sha") != mine["touched"]["sha"]:
        far, off = [], 0
        while True:
            page = peer_call("/api/sync/touched?offset=%d&limit=%d" % (off, SYNC_TOUCHED_PAGE))
            far.extend(page.get("keys") or [])
            off += SYNC_TOUCHED_PAGE
            if off >= int(page.get("total") or 0):
                break
        near = touched_flat()
        touched_merge(far)
        only_here = sorted(set(near) - set(far))
        for n in range(0, len(only_here), SYNC_TOUCHED_PAGE):
            peer_call("/api/sync/put", {"touched": only_here[n:n + SYNC_TOUCHED_PAGE]})

    if theirs.get("feedback") != mine["feedback"]:
        feedback_merge(peer_call("/api/sync/doc?name=feedback").get("data"))
        peer_call("/api/sync/put", {"feedback": load_dm_feedback()[:200]})

    # A peer on older code has no reply_logs in its digest: skip until it updates.
    for name, far in (theirs.get("reply_logs") or {}).items():
        if name not in REPLY_LOGS or far == mine["reply_logs"][name]:
            continue
        off = 0
        while off < int(far.get("n") or 0):
            page = peer_call("/api/sync/doc?name=reply:%s&offset=%d" % (name, off)).get("data") or []
            if not page:
                break
            reply_log_merge(name, page)
            off += REPLY_LOG_PAGE
        with LOCK:
            rows = list(reply_log(name))
        for n in range(0, len(rows), REPLY_LOG_PAGE):
            peer_call("/api/sync/put", {"reply_logs": {name: rows[n:n + REPLY_LOG_PAGE]}})

    tq, mq = theirs.get("queue"), mine["queue"]
    if isinstance(tq, dict):                      # absent on a peer running older code
        qneed = [i for i, m in tq.items() if str(m or "") > str(mq.get(i) or "") or i not in mq]
        qgive = [i for i, m in mq.items() if str(m or "") > str(tq.get(i) or "") or i not in tq]
        for n in range(0, len(qneed), QUEUE_SYNC_CHUNK):
            got = peer_call("/api/sync/get", {"queue_ids": qneed[n:n + QUEUE_SYNC_CHUNK]})
            queue_merge(got.get("queue"))
        for n in range(0, len(qgive), QUEUE_SYNC_CHUNK):
            with LOCK:
                rows = queue_export(qgive[n:n + QUEUE_SYNC_CHUNK])
            peer_call("/api/sync/put", {"queue": rows})

    tp, mp = theirs.get("private"), mine["private"]
    if isinstance(tp, dict):
        for rel in sorted(set(tp) | set(mp)):
            a, b = mp.get(rel), tp.get(rel)
            if a and b and a["sha"] == b["sha"]:
                continue
            if a and (not b or float(a["ts"]) > float(b.get("ts") or 0)):
                doc = private_read(rel)
                if doc:
                    peer_call("/api/sync/put", {"private": {rel: {"ts": doc["ts"], "text": doc["text"]}}}, timeout=120)
            elif b:
                got = peer_call("/api/sync/doc?name=private:" + urllib.parse.quote(rel), timeout=120).get("data")
                if isinstance(got, dict) and isinstance(got.get("text"), str):
                    private_write(rel, got["text"], float(got.get("ts") or 0) or None)
    return pulled, pushed


def peer_loop():
    while True:
        PEER_STATUS["last_try"] = now_str()
        try:
            pulled, pushed = peer_sync_once()
            PEER_STATUS.update(last_ok=now_str(), error=None, behind=0,
                               pulled=PEER_STATUS["pulled"] + pulled, pushed=PEER_STATUS["pushed"] + pushed)
            if pulled or pushed:
                log("sync: %d from the other device, %d to it" % (pulled, pushed))
        except Exception as e:
            if str(e) != PEER_STATUS["error"]:
                log("sync: %s" % e)
            PEER_STATUS["error"] = str(e)[:200]
        PEER_WAKE.wait(PEER_EVERY_S)
        if PEER_WAKE.is_set():
            time.sleep(2)            # let a burst of taps land in one round
            PEER_WAKE.clear()


# ---------------------------------------------------------------- google sheet
#
# One Google Sheet lists every LinkedIn person (never X). This server pushes each
# LinkedIn lead to it and keeps its status and dates current; the sheet's own
# script (sheet/Code.gs) appends new people and updates the ones it has. People
# already in the sheet from other work are read back into the touched list, so
# Find more never brings them in again.

SHEET_STATE_FILE = os.path.join(DATA_DIR, "sheet-state.json")
SHEET_CHUNK = 40
SHEET_STATUS = {"on": bool(SHEET_URL and SHEET_TOKEN), "last_ok": None, "error": None,
                "pushed": 0, "waiting": 0}


def sheet_row(l, labels):
    kind, st = lead_kind(l), l.get("status")
    status = {"requested": "Request sent", "sent": "DM sent", "replied": "Replied",
              "skipped": "Stopped", "cant_dm": "Stopped"}.get(st)
    if not status:
        status = "Ready to send" if kind == "connect" else "Connected - DM due"
    day = lambda k: str(l.get(k) or "")[:10]
    note = ""
    if st == "cant_dm":
        note = "cannot message"
    elif st == "skipped":
        note = str(l.get("skip_reason") or "skipped")[:120]
    camp = l.get("campaign") or ""
    return {"lead_id": l.get("id"), "linkedin": l.get("profile_url") or "", "status": status,
            "company": str(l.get("product") or "")[:120], "founder": str(l.get("name") or "")[:120],
            "sender": lead_sender(l),
            "request_sent": day("requested_ts"), "connected": day("accepted_ts"),
            "dm_sent": day("sent_ts"), "replied": day("reply_ts"),
            "website": str(l.get("site") or "")[:200], "notes": note,
            "group": "Sidekick: " + str(labels.get(camp) or camp or "no campaign")}


def sheet_call(body=None, timeout=60, params=None):
    if body is None:
        req = urllib.request.Request(SHEET_URL + "?" + urllib.parse.urlencode(dict(params or {}, token=SHEET_TOKEN)))
    else:
        req = urllib.request.Request(SHEET_URL, data=json.dumps(dict(body, token=SHEET_TOKEN)).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    try:
        out = json.loads(raw)
    except ValueError:
        raise RuntimeError("the sheet did not answer with data: check the web app URL and that access is Anyone")
    if out.get("error"):
        raise RuntimeError("sheet: %s" % out["error"])
    return out


def sheet_sync_once():
    """Push every LinkedIn lead whose sheet row changed since the last push."""
    state = _load(SHEET_STATE_FILE, "rows")
    state = state if isinstance(state, dict) else {}
    labels = {k: v.get("label") for k, v in load_dm_campaigns().items()}
    todo = []
    for l in load_dm_leads():
        if l.get("channel") != "linkedin" or not l.get("id") or not l.get("profile_url"):
            continue
        row = sheet_row(l, labels)
        sig = hashlib.sha1(json.dumps(row, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        if state.get(row["lead_id"]) != sig:
            todo.append((row, sig))
    SHEET_STATUS["waiting"] = len(todo)
    pushed = 0
    for i in range(0, len(todo), SHEET_CHUNK):
        chunk = todo[i:i + SHEET_CHUNK]
        sheet_call({"rows": [r for r, _ in chunk]})
        for r, sig in chunk:
            state[r["lead_id"]] = sig
        _save(SHEET_STATE_FILE, state, "rows")
        pushed += len(chunk)
        SHEET_STATUS["waiting"] = len(todo) - pushed
    return pushed


def money_first(text):
    """The first money figure in a revenue cell: "$1,528 MRR ($13,528 last 30
    days)" -> 1528, "12000" -> 12000, "Unknown" -> None. The first figure is the
    MRR when there is one, which is what the campaign band is about."""
    s = str(text or "")
    m = re.search(r"\$\s?([\d,]+(?:\.\d+)?)", s) or re.match(r"\s*([\d,]+(?:\.\d+)?)\s*$", s)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def sheet_filter(cfg):
    """A campaign's `find.sheet` block -> (sources, low, high). Sources match the
    sheet's Source or Group column, any case ("trustmrr"). Low/high are dollars
    a month; a row with no revenue on file never passes a band."""
    cfg = cfg if isinstance(cfg, dict) else {}
    srcs = [str(s).strip().lower() for s in cfg.get("sources") or [] if str(s).strip()]
    lo, hi = cfg.get("min_revenue"), cfg.get("max_revenue")
    lo = float(lo) if isinstance(lo, (int, float)) and not isinstance(lo, bool) else None
    hi = float(hi) if isinstance(hi, (int, float)) and not isinstance(hi, bool) else None
    return srcs, lo, hi


def sheet_filter_text(cfg):
    """"TrustMRR founders at $1,000 to $20,000 a month", or "" with no filter."""
    srcs, lo, hi = sheet_filter(cfg)
    who = " or ".join(str(s) for s in (cfg or {}).get("sources") or [] if str(s).strip())
    who = (who + " founders") if who else "people"
    if lo is not None and hi is not None:
        return "%s at $%s to $%s a month" % (who, format(int(lo), ","), format(int(hi), ","))
    if lo is not None:
        return "%s at $%s+ a month" % (who, format(int(lo), ","))
    if hi is not None:
        return "%s under $%s a month" % (who, format(int(hi), ","))
    return who if srcs else ""


SHEET_SCRIPT_OLD = "its script is older than this sidekick"


def sheet_pool(touched, want, cfg=None, turned=()):
    """People in the lead sheet nobody has taken yet (empty Sender in LinkedIn
    Outreach, or founders on the Leads tab not in it), as Find more
    candidates. When one is added, the sheet sync fills their Sender with this
    device's code, so the other accounts see them as taken.

    `cfg` is the campaign's `find.sheet` block: only rows from those sources and
    inside that revenue band are offered. The whole free list is read, not just
    the top of the sheet, so researched people at the bottom are reached.
    `turned` are people Claude already turned down under the current rules;
    they are not offered again."""
    if not (SHEET_URL and SHEET_TOKEN):
        return [], "Lead sheet: not connected on this device"
    got = sheet_call(params={"pool": "1"}, timeout=90)
    pool = got.get("pool") or []
    srcs, lo, hi = sheet_filter(cfg)
    if (srcs or lo is not None or hi is not None) and int(got.get("v") or 1) < 2:
        return [], ("Lead sheet: %s and does not send revenue or source, so it "
                    "cannot pick out %s. Paste sheet/Code.gs into the sheet's Apps Script, then Deploy > Manage "
                    "deployments > edit > New version." % (SHEET_SCRIPT_OLD, sheet_filter_text(cfg)))
    turned = set(turned or ())
    out, skip = [], {"taken": 0, "turned": 0, "source": 0, "revenue": 0}
    for p in pool:
        key = "li:" + str(p.get("slug") or "").lower()
        if key == "li:":
            continue
        if key in touched:
            skip["taken"] += 1
            continue
        if key in turned:
            skip["turned"] += 1
            continue
        tag = " ".join(str(p.get(k) or "") for k in ("source", "group")).lower()
        if srcs and not any(s in tag for s in srcs):
            skip["source"] += 1
            continue
        rev = money_first(p.get("revenue"))
        if (lo is not None or hi is not None) and (rev is None or (lo is not None and rev < lo)
                                                    or (hi is not None and rev > hi)):
            skip["revenue"] += 1
            continue
        pts = 9 if rev and rev >= 500 else 7
        if account_stage() == "new":
            pts = 8 if rev and 500 <= rev < 5000 else 7
        maker = str(p.get("founder") or "").strip()
        src = str(p.get("source") or "").strip()
        rev_txt = str(p.get("revenue") or "").strip()
        if rev and not rev_txt.startswith("$"):
            rev_txt = "$" + rev_txt
        out.append({"source": "Lead sheet (%s)" % src[:40] if src else "Lead sheet",
                    "product": p.get("company") or "", "site": p.get("website") or "",
                    "tagline": str(p.get("description") or "")[:200], "maker": maker, "first": maker.split(" ")[0] if maker else "",
                    "headline": " · ".join(x for x in (str(p.get("role") or ""), ("revenue %s %s" % (rev_txt, p.get("revenue_metric") or "")).strip() if rev else "") if x),
                    "linkedin": p.get("linkedin"), "category": p.get("category") or "", "launch": None, "age_days": None,
                    "score": pts, "score_why": "from the lead sheet (%s%s)%s" % (p.get("from"), ", " + src if src else "",
                                                                                ", revenue on file" if rev else ""),
                    "tier": "Contact this week" if pts >= 8 else "Next batch", "key": key,
                    "sheet_id": p.get("sheet_id") or "", "notes": str(p.get("notes") or "")[:200], "prices": [],
                    "revenue_usd": rev, "revenue": rev_txt[:80]})
    matched = len(out)
    out, dropped = fit_for_account(out, want * 2)
    want_txt = sheet_filter_text(cfg)
    note = "Lead sheet: %d free, %d %s" % (len(pool), matched, ("match (%s)" % want_txt) if want_txt else "not taken")
    if skip["turned"]:
        note += ", %d Claude turned down before" % skip["turned"]
    note += ", %d taken for this run" % min(len(out), want * 2)
    if account_stage() == "new":
        note += ", %d left out as too big for a new account" % dropped
    return out[:want * 2], note


BIG_MARKS = re.compile(r"\b(yc|y combinator|series [a-d]|seed|funded|vc-backed|a16z|sequoia|raised|"
                       r"very large|team >\s*5|acquired|exit|former ceo|forbes|unicorn|enterprise|"
                       r"\d{2,3}k\+? (?:followers|users)|top voice)\b", re.I)


def money_month(text):
    """Largest "$12,345" figure in a note, or None."""
    vals = [float(v.replace(",", "")) for v in re.findall(r"\$\s?([\d,]+(?:\.\d+)?)", text or "")]
    vals = [v for v in vals if v >= 50]
    return max(vals) if vals else None


def reach_of(c):
    """How likely a founder is to accept a request from a small, new account:
    "good" (small or indie), "stretch" (worth a few), "big" (rarely accepts a
    stranger). Judged from revenue, upvotes and notes on file."""
    text = " ".join(str(c.get(k) or "") for k in ("headline", "notes", "score_why", "tagline", "flag"))
    rev = c.get("revenue_usd")
    if rev is None:
        rev = money_month(c.get("notes"))
    votes = re.search(r"(\d{2,5}) upvotes", text)
    votes = int(votes.group(1)) if votes else 0
    if BIG_MARKS.search(text) or (rev or 0) >= 20000 or votes >= 500:
        return "big"
    if (rev or 0) >= 5000 or votes >= 350:
        return "stretch"
    return "good"


def fit_for_account(cands, want):
    """A new account: drop the big names, small founders first, a few stretches.
    An established account keeps the order it had."""
    if account_stage() != "new":
        return cands, 0
    good, stretch, dropped = [], [], 0
    for c in cands:
        r = reach_of(c)
        c["reach"] = r
        if r == "big":
            dropped += 1
        else:
            (good if r == "good" else stretch).append(c)
    room = max(1, want // 5)              # at most a fifth are stretches
    return good + stretch[:room], dropped + max(0, len(stretch) - room)


def sheet_pull_touched():
    """People the sheet lists count as already contacted for Find more."""
    people = sheet_call().get("people") or []
    # A sheet that reports Sender: free rows (empty Sender) stay free.
    return touched_merge(["li:" + p["slug"] for p in people if p.get("slug")
                          and ("sender" not in p or str(p.get("sender") or "").strip())])


def sheet_loop():
    rounds = 0
    while True:
        try:
            pushed = sheet_sync_once()
            if rounds % 15 == 0:
                sheet_pull_touched()
            rounds += 1
            SHEET_STATUS.update(last_ok=now_str(), error=None, pushed=SHEET_STATUS["pushed"] + pushed)
            if pushed:
                log("sheet: %d LinkedIn rows written" % pushed)
        except Exception as e:
            if str(e) != SHEET_STATUS["error"]:
                log("sheet: %s" % e)
            SHEET_STATUS["error"] = str(e)[:200]
        time.sleep(SHEET_EVERY_S)


class ArmoryError(Exception):
    pass


def armory_configured():
    return bool(ARMORY_URL and ARMORY_USER and ARMORY_PASS)


def armory(path, body=None, timeout=90):
    """Call Armory with the server's own credentials. Raises ArmoryError."""
    if not armory_configured():
        raise ArmoryError("Armory is not configured (ARMORY_URL / ARMORY_USER / ARMORY_PASS)")
    auth = base64.b64encode(("%s:%s" % (ARMORY_USER, ARMORY_PASS)).encode()).decode()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ARMORY_URL + path, data=data, method="POST" if data else "GET")
    req.add_header("Authorization", "Basic " + auth)
    req.add_header("ngrok-skip-browser-warning", "true")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise ArmoryError("Armory %s %s: %s" % (path, e.code, detail))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ArmoryError("Armory unreachable: %s" % e)
    except json.JSONDecodeError:
        raise ArmoryError("Armory returned non-JSON for %s" % path)


def fetch_tweet(tweet_id):
    """Full text + author for one tweet via Armory /twitter/tweet (~15 credits)."""
    resp = armory("/twitter/tweet", {"tweets": [tweet_id]})
    tweets = resp.get("tweets") or []
    return tweets[0] if tweets else None


# What a post shows besides its text. Armory returns text only, so a reply about
# "the layout" or "the video" was written blind. This public read-only lookup
# gives the pictures, the video thumbnail, the quoted post and the full text of
# a long post. Set SIDEKICK_MEDIA_API to "off" to disable it.
MEDIA_API = env("SIDEKICK_MEDIA_API", "https://api.fxtwitter.com/status/")
MEDIA_TRIES = 3


def fetch_post_extras(tweet_id, timeout=10):
    req = urllib.request.Request(MEDIA_API + str(tweet_id),
                                 headers={"User-Agent": "sidekick/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        t = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("tweet") or {}
    media = []
    for m in ((t.get("media") or {}).get("all") or [])[:6]:
        if not isinstance(m, dict) or not str(m.get("url") or "").startswith("https://"):
            continue
        e = {"type": str(m.get("type") or "photo")[:10], "url": m["url"][:600]}
        if str(m.get("thumbnail_url") or "").startswith("https://"):
            e["thumb"] = m["thumbnail_url"][:600]
        media.append(e)
    out = {"media": media, "text": str(t.get("text") or "")}
    q = t.get("quote")
    if isinstance(q, dict) and q.get("text"):
        out["quote"] = {"author": str((q.get("author") or {}).get("screen_name") or "")[:60],
                        "text": str(q["text"])[:1500]}
    return out


def enrich_item(item_id):
    """Add media, quoted post and full text to one queued X post. True if it changed."""
    if MEDIA_API.lower() in ("", "off"):
        return False
    with LOCK:
        it = next((i for i in load_queue() if i.get("id") == item_id), None)
        tid = it and it.get("tweet_id")
    if not tid:
        return False
    try:
        ex = fetch_post_extras(tid)
    except Exception as e:          # the lookup is a nice-to-have, never a blocker
        ex = None
        err = repr(e)[:120]
    with LOCK:
        items = load_queue()
        it = next((i for i in items if i.get("id") == item_id), None)
        if not it:
            return False
        if ex is None:
            it["media_tries"] = int(it.get("media_tries") or 0) + 1
            if it["media_tries"] >= MEDIA_TRIES:
                it["media_checked"] = now_str()
                it["media_error"] = err
        else:
            it["media_checked"] = now_str()
            it.pop("media_tries", None)
            if ex["media"]:
                it["media"] = ex["media"]
            if ex.get("quote"):
                it["quote"] = ex["quote"]
            if len(ex["text"]) > len(it.get("tweet_text") or ""):
                it["tweet_text"] = ex["text"][:4000]
                it.pop("text_missing", None)
        save_queue(items)
    return True


def enrich_pending(limit=10, statuses=("queued", "drafted")):
    with LOCK:
        todo = [i["id"] for i in load_queue()
                if i.get("status") in statuses and i.get("platform", "x") == "x"
                and i.get("tweet_id") and not i.get("media_checked")][:limit]
    return sum(1 for i in todo if enrich_item(i))


def enrich_loop():
    while True:
        try:
            enrich_pending()
        except Exception as e:
            log("enrich failed: %r" % e)
        time.sleep(45)


# Replies people leave for him. A reply under his own post or reply is the
# warmest target there is, and none of them reached the queue: Scout only looks
# at other people's posts.
MY_HANDLE = env("SIDEKICK_X_HANDLE", "abhiijayVinayak").lstrip("@")
MENTION_DAYS = max(1, int(env("SIDEKICK_MENTION_DAYS", "7") or 7))


def check_mentions(body=None):
    """Queue the replies to him that he has not answered yet. Returns (code, payload).

    Two Armory calls: who replied to him, and his own recent tweets (to see what
    they were answering and which ones he already replied to). About 800 credits.
    """
    me = MY_HANDLE.lower()
    try:
        got = armory("/twitter/user/mentions", {"handle": MY_HANDLE, "max_items": 40}).get("tweets") or []
        mine = armory("/twitter/user/tweets", {"handle": MY_HANDLE, "max_items": 40,
                                               "include_replies": True}).get("tweets") or []
    except ArmoryError as e:
        return 502, {"error": str(e)}
    mine_by_id = {str(t.get("id")): t for t in mine}
    answered = {str(t.get("in_reply_to_id")) for t in mine if t.get("in_reply_to_id")}
    cutoff = datetime.now(timezone.utc) - timedelta(days=MENTION_DAYS)
    blocked = blocked_set()
    with LOCK:
        have = {i.get("tweet_id") for i in load_queue()}
    fresh, why = [], {"old": 0, "answered": 0, "queued": 0, "blocked": 0, "not_to_you": 0}
    for m in got:
        mid, who = str(m.get("id") or ""), str(m.get("author") or "")
        when = parse_x_time(m.get("created_at"))
        if not mid or who.lower() == me:
            continue
        if when and when < cutoff:
            why["old"] += 1
        elif mid in answered:
            why["answered"] += 1
        elif mid in have:
            why["queued"] += 1
        elif handle_key(who) in blocked:
            why["blocked"] += 1
        else:
            fresh.append(m)
    # What each one was answering. His own tweets are already in hand; anything
    # else (a reply to someone else that tags him) costs one lookup.
    need = sorted({str(m.get("in_reply_to_id")) for m in fresh
                   if m.get("in_reply_to_id") and str(m.get("in_reply_to_id")) not in mine_by_id})
    if need:
        try:
            for t in armory("/twitter/tweet", {"tweets": need[:20]}).get("tweets") or []:
                mine_by_id[str(t.get("id"))] = t
        except ArmoryError:
            pass
    # A reply to someone else that only tags him is not his to answer.
    def to_me(m):
        parent = mine_by_id.get(str(m.get("in_reply_to_id") or ""))
        return parent is None or str(parent.get("author") or "").lower() == me
    why["not_to_you"] = sum(1 for m in fresh if not to_me(m))
    fresh = [m for m in fresh if to_me(m)]
    added = 0
    with LOCK:
        for m in fresh:
            code, res = queue_add({"platform": "x", "tweet_url": m.get("url"),
                                   "tweet_text": m.get("text") or "", "author": m.get("author"),
                                   "author_followers": (m.get("author_profile") or {}).get("followers"),
                                   "source": "mention", "note": "replied to you"})
            if code != 200 or res.get("duplicate"):
                continue
            parent = mine_by_id.get(str(m.get("in_reply_to_id") or ""))
            items = load_queue()
            it = next((i for i in items if i.get("id") == res["id"]), None)
            if it:
                it["post_type"] = "conversation"
                if parent:
                    it["context"] = {"author": str(parent.get("author") or "")[:60],
                                     "mine": str(parent.get("author") or "").lower() == me,
                                     "text": str(parent.get("text") or "")[:1500],
                                     "url": str(parent.get("url") or "")[:300]}
                save_queue(items)
                added += 1
    return 200, {"ok": True, "added": added, "seen": len(got), "skipped": why}


# Paths Claude may reach through /agent/armory/... (read-only research routes).
AGENT_ARMORY_ALLOWED = ("/twitter/tweet", "/twitter/thread", "/twitter/replies",
                        "/twitter/user", "/twitter/search", "/twitter/credits")


# ---------------------------------------------------------------- watchlist

def parse_watchlist(path=WATCHLIST_FILE):
    """Return (active_handles, never_handles) from the scout watchlist markdown."""
    active, never = [], set()
    if not os.path.exists(path):
        return active, never
    section = ""
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("## "):
                section = line.lower()
                continue
            m = re.match(r"\|\s*@([A-Za-z0-9_]{1,50})\s*\|", line)
            if not m:
                continue
            handle = m.group(1)
            cells = [c.strip().lower() for c in line.strip().strip("|").split("|")]
            status = cells[-1] if cells else ""
            if "never" in section:
                never.add(handle.lower())
            elif ("tier a" in section or "tier b" in section) and "dormant" not in status:
                if handle.lower() not in {h.lower() for h in active}:
                    active.append(handle)
    return active, never


# ---------------------------------------------------------------- jobs + routine webhook

def public_job(job):
    return {k: v for k, v in job.items() if k not in ("token_hash", "payload")}


def token_hash(token):
    return hmac.new(b"sidekick-job", token.encode(), "sha256").hexdigest()



# ---------------------------------------------------------------- phone notifications
#
# Web Push with no payload: the server only knocks, and the app's service
# worker then reads /push/last (counts only, no names) and shows it. With no
# payload there is nothing to encrypt, so all this needs is a VAPID signature:
# ES256 over P-256, done here in plain Python so the phone's server runs it
# without extra packages. Keys and subscriptions live in the data folder and
# are never synced: each server knocks on the devices that subscribed to it.

PUSH_FILE = os.path.join(DATA_DIR, "push.json")
_EC_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_EC_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
_EC_G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
         0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def _ec_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if a[0] == b[0] and (a[1] + b[1]) % _EC_P == 0:
        return None
    if a == b:
        m = (3 * a[0] * a[0] - 3) * pow(2 * a[1], _EC_P - 2, _EC_P) % _EC_P
    else:
        m = (b[1] - a[1]) * pow((b[0] - a[0]) % _EC_P, _EC_P - 2, _EC_P) % _EC_P
    x = (m * m - a[0] - b[0]) % _EC_P
    return (x, (m * (a[0] - x) - a[1]) % _EC_P)


def _ec_mul(k, pt):
    out = None
    while k:
        if k & 1:
            out = _ec_add(out, pt)
        pt = _ec_add(pt, pt)
        k >>= 1
    return out


def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def load_push():
    try:
        with open(PUSH_FILE) as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    if not st.get("d"):
        d = secrets.randbelow(_EC_N - 1) + 1
        st = {"d": hex(d), "subs": [], "last": None}
        save_push(st)
    return st


def save_push(st):
    tmp = PUSH_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PUSH_FILE)


def push_public_key(st=None):
    d = int((st or load_push())["d"], 16)
    x, y = _ec_mul(d, _EC_G)
    return _b64u(b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big"))


def _vapid_jwt(aud, d):
    head = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = _b64u(json.dumps({"aud": aud, "exp": int(time.time()) + 12 * 3600,
                               "sub": "https://github.com/abhiijay/x-sidekick"}).encode())
    msg = (head + "." + claims).encode()
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    while True:
        k = secrets.randbelow(_EC_N - 1) + 1
        r = _ec_mul(k, _EC_G)[0] % _EC_N
        sig = pow(k, _EC_N - 2, _EC_N) * (z + r * d) % _EC_N
        if r and sig:
            break
    return head + "." + claims + "." + _b64u(r.to_bytes(32, "big") + sig.to_bytes(32, "big"))


def push_subscribe(body):
    sub = body.get("subscription") if isinstance(body.get("subscription"), dict) else {}
    ep = str(sub.get("endpoint") or "")
    if not ep.startswith("https://"):
        return 400, {"error": "subscription endpoint required"}
    with LOCK:
        st = load_push()
        st["subs"] = [x for x in st.get("subs") or [] if x.get("endpoint") != ep]
        if not body.get("off"):
            st["subs"].append({"endpoint": ep, "ts": now_str(), "device": str(body.get("device") or "")[:60]})
        save_push(st)
    return 200, {"ok": True, "devices": len(st["subs"])}


def push_notify(title, text, tag="sidekick"):
    """Knock on every subscribed device. Runs in its own thread."""
    with LOCK:
        st = load_push()
        st["last"] = {"title": str(title)[:80], "body": str(text)[:160], "tag": tag, "ts": now_str()}
        save_push(st)
        subs, d = list(st.get("subs") or []), int(st["d"], 16)
    if not subs:
        return

    def go():
        key, dead = push_public_key({"d": hex(d)}), []
        for sub in subs:
            u = urlparse(sub["endpoint"])
            req = urllib.request.Request(sub["endpoint"], data=b"", method="POST")
            req.add_header("TTL", "86400")
            req.add_header("Urgency", "normal")
            req.add_header("Authorization", "vapid t=%s, k=%s" % (_vapid_jwt(u.scheme + "://" + u.netloc, d), key))
            try:
                urllib.request.urlopen(req, timeout=20).read()
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    dead.append(sub["endpoint"])     # the device unsubscribed
                else:
                    log("push failed %s: %s" % (e.code, e.read(200)))
            except (urllib.error.URLError, OSError) as e:
                log("push failed: %s" % e)
        if dead:
            with LOCK:
                st2 = load_push()
                st2["subs"] = [x for x in st2.get("subs") or [] if x.get("endpoint") not in dead]
                save_push(st2)
    threading.Thread(target=go, daemon=True).start()


def notify_job_end(job):
    """One short line when a Claude run ends. Counts only: /push/last is public."""
    kind, ok = job.get("kind"), job.get("status") == "done"
    try:
        if not ok:
            name = {"draft": "Drafting", "dmwrite": "Writing", "leadfind": "Find more", "scout": "Scout"}.get(kind, "A run")
            push_notify(name + " failed", "Open Sidekick to retry.", "fail-" + str(kind))
        elif kind == "draft":
            n = sum(1 for i in load_queue() if i.get("status") == "drafted")
            push_notify("Replies ready", "%d to post in Ready." % n, "draft")
        elif kind == "dmwrite":
            # Count what was really written, not who was in the job.
            fu = job["payload"].get("followup")
            ids = set(job["payload"].get("lead_ids") or [])
            mine = [l for l in load_dm_leads() if l.get("id") in ids]
            if fu:
                n = sum(1 for l in mine if l.get("followup_variants"))
                text = "%d to check in Sent." % n if n else "Nothing new to say for %d. See Sent." % len(mine)
            else:
                n = sum(1 for l in mine if l.get("status") == "ready" and l.get("variants") and not l.get("needs_message"))
                text = "%d ready in To send." % n
            push_notify("Follow-ups written" if fu else "Messages written", text, "dmwrite")
        elif kind == "leadfind":
            run = next((r for r in load_find_runs() if r.get("job_id") == job["id"]), {})
            push_notify("Find more finished", "Added %d people." % len(run.get("added") or []), "find")
        elif kind == "scout":
            push_notify("Scout finished", "New posts to pick from.", "scout")
    except Exception as e:  # a notification must never break a job
        log("notify failed: %r" % e)


def create_job(kind, payload):
    token = secrets.token_urlsafe(32)
    job = {
        "id": "job_" + uuid.uuid4().hex[:10],
        "kind": kind,
        "status": "created",
        "ts": now_str(),
        "expires": time.time() + JOB_TOKEN_TTL,
        "token_hash": token_hash(token),
        "payload": payload,
        "session_url": None,
        "error": None,
        "report": None,
    }
    with LOCK:
        jobs = load_jobs()
        jobs.insert(0, job)
        save_jobs(jobs)
    return job, token


def update_job(job_id, **fields):
    with LOCK:
        jobs = load_jobs()
        for j in jobs:
            if j["id"] == job_id:
                was = j.get("status")
                j.update(fields)
                save_jobs(jobs)
                break
        else:
            return None
    if j.get("status") in ("done", "failed") and was not in ("done", "failed"):
        notify_job_end(j)
    return j


def get_job(job_id):
    return next((j for j in load_jobs() if j["id"] == job_id), None)


def routine_configured():
    return bool(ROUTINE_FIRE_URL and ROUTINE_TOKEN and PUBLIC_URL)


def fire_routine(job, token):
    """POST the Claude Code routine /fire endpoint. The text carries the job
    pointer + a one-job token; Claude pulls the payload from /agent/job/<id>."""
    if not routine_configured():
        update_job(job["id"], status="failed",
                   error="Claude steps run on the other device's server. Open the app at that address for this."
                   if PEER_URL and ROUTINE_FIRE_URL and ROUTINE_TOKEN else
                   "Claude routine not configured (ROUTINE_FIRE_URL / ROUTINE_TOKEN / SIDEKICK_PUBLIC_URL)")
        return False
    text = (
        "SIDEKICK JOB\n"
        "kind: %s\n"
        "job_id: %s\n"
        "base_url: %s\n"
        "job_token: %s\n"
        "Follow routine/ROUTINE.md in the repo. Send every request with headers "
        "'Authorization: Bearer <job_token>' and 'ngrok-skip-browser-warning: true'. "
        "Never post to X."
    ) % (job["kind"], job["id"], PUBLIC_URL, token)
    req = urllib.request.Request(ROUTINE_FIRE_URL, data=json.dumps({"text": text}).encode(), method="POST")
    req.add_header("Authorization", "Bearer " + ROUTINE_TOKEN)
    req.add_header("anthropic-version", "2023-06-01")
    req.add_header("Content-Type", "application/json")
    try:
        # The fire endpoint provisions a cloud session before it answers, which
        # took over 30s on 2026-09-26. The old timeout gave up while the run was
        # already starting, and the job was then marked failed - which made the
        # server reject that run's own callbacks, wasting the whole run.
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.loads(r.read().decode("utf-8"))
        update_job(job["id"], status="fired", session_url=resp.get("claude_code_session_url"))
        return True
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        retry = e.headers.get("Retry-After")
        msg = "routine fire failed %s: %s" % (e.code, detail)
        if retry:
            msg += " (retry after %ss)" % retry
        update_job(job["id"], status="failed", error=msg)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
        # A timeout is not proof the fire failed: the run may already be starting.
        # Leave the job firable so its callbacks are still accepted, rather than
        # marking it failed and locking out a run that is about to call back.
        if isinstance(e, (TimeoutError, urllib.error.URLError)) and "timed out" in str(e):
            update_job(job["id"], status="fired",
                       error="fire response timed out; the run may still be live")
            return True
        update_job(job["id"], status="failed", error="routine fire failed: %s" % e)
    return False


def _norm_send(t):
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def load_sends():
    """Accumulated real sends, seeded once from the repo baseline."""
    sends = _load(SENDS_FILE, "sends")
    if not sends and os.path.exists(SENDS_BASELINE):
        try:
            with open(SENDS_BASELINE) as fh:
                sends = json.load(fh)
            _save(SENDS_FILE, sends, "sends")
            log("voice corpus seeded with %d real sends" % len(sends))
        except Exception as e:
            log("voice baseline load failed: %r" % e)
            sends = []
    return sends


def draft_voice(d):
    """The voice a draft was written in: the first part of its angle."""
    first = re.split(r"\s[·\-–|]\s", str(d.get("angle") or ""))[0].strip()
    return first[:24] if first else ""


def record_send(item, verbatim=None):
    """Append one reply he actually sent. Called when an item is marked posted.

    `verbatim` says whether he sent a draft untouched (True) or typed/edited the
    wording himself (False). His own wording is the stronger training signal, so
    the flag is kept rather than collapsing both into one undifferentiated pile.
    """
    text = (item.get("posted_text") or "").strip()
    if not text:
        return
    with LOCK:
        sends = load_sends()
        same = next((s for s in sends if _norm_send(s.get("posted_text")) == _norm_send(text)), None)
        if same is not None:
            # Already recorded; the thinking is often typed after the send.
            if item.get("thinking") and same.get("thinking") != item["thinking"]:
                same["thinking"] = item["thinking"]
                _save(SENDS_FILE, sends, "sends")
            return
        entry = {"post": (item.get("tweet_text") or item.get("text") or "")[:600],
                 "author": item.get("author"),
                 "url": item.get("tweet_url") or item.get("url"),
                 "posted_text": text, "ts": now_str()}
        if verbatim is None and item.get("sent_verbatim") is not None:
            verbatim = item["sent_verbatim"]
        if verbatim is not None:
            entry["verbatim"] = bool(verbatim)
        if item.get("take"):
            entry["take"] = item["take"]
        if item.get("thinking"):
            entry["thinking"] = item["thinking"]
        if item.get("post_type"):
            entry["post_type"] = item["post_type"]
        offered = [{"voice": draft_voice(d), "text": d.get("text", "")}
                   for d in (item.get("drafts") or []) if d.get("text")]
        if offered:
            # What he was offered next to what he sent: the edit is the lesson.
            entry["offered"] = offered[:6]
            ci = item.get("chosen_index")
            if isinstance(ci, int) and 0 <= ci < len(offered):
                entry["chosen_voice"] = offered[ci]["voice"]
        sends.insert(0, entry)
        _save(SENDS_FILE, sends[:SENDS_KEEP], "sends")


def add_send(body):
    """Log a reply he sent that never went through the queue.

    Replies get sent straight from X all the time. Without this the corpus only
    ever learns from posts that happened to be queued here.
    """
    text = str(body.get("posted_text") or "").strip()
    if not text:
        return 400, {"error": "posted_text required"}
    item = {"tweet_text": str(body.get("post") or "")[:600],
            "author": str(body.get("author") or "")[:100],
            "url": str(body.get("url") or "")[:500],
            "posted_text": text[:2000],
            "thinking": str(body.get("thinking") or "").strip()[:2000]}
    before = len(load_sends())
    record_send(item, verbatim=False)
    after = len(load_sends())
    if after == before:
        return 200, {"ok": True, "duplicate": True, "total": after}
    return 200, {"ok": True, "total": after}


# ---------------------------------------------------------------- people
#
# He replies to the same bounded set of builders, so what was said last time is
# worth remembering. The danger is obvious: a per-person log that only ever grows
# will eventually dominate the drafting context. Three limits keep it flat:
#
#   1. Only the authors in THIS job are ever sent. A batch of 11 items carries at
#      most 11 records, no matter how many people are on file.
#   2. Each record keeps the last PERSON_HISTORY interactions on disk and sends
#      only PERSON_HISTORY_SENT of them, each truncated.
#   3. The rolling `note` is one short line, rewritten rather than appended, so it
#      cannot creep. Nothing here grows with how long the system has been running.

PERSON_HISTORY = 8          # kept on disk per person
PERSON_HISTORY_SENT = 3     # sent to the writer per person
PERSON_POST_CHARS = 160
PERSON_REPLY_CHARS = 140
PERSON_NOTE_CHARS = 200
PEOPLE_MAX = 1000           # disk cap; context is bounded separately
PERSON_STALE_DAYS = 365     # one-off contacts older than this are prunable


def load_people():
    return _load(PEOPLE_FILE, "people")


def person_key(author):
    return handle_key(author)


def record_person(item):
    """Upsert the author of one posted item, keeping their history bounded."""
    key = person_key(item.get("author"))
    if not key:
        return
    with LOCK:
        people = load_people()
        rec = next((p for p in people if p.get("key") == key), None)
        if not rec:
            rec = {"key": key, "handle": str(item.get("author") or "").lstrip("@"),
                   "first_seen": now_str(), "replies": 0, "history": [], "note": ""}
            people.append(rec)
        if item.get("author_followers"):
            rec["followers"] = item["author_followers"]
        rec["last_seen"] = now_str()
        rec["replies"] = rec.get("replies", 0) + 1
        entry = {"ts": now_str(),
                 "post": (item.get("tweet_text") or item.get("text") or "")[:PERSON_POST_CHARS],
                 "reply": (item.get("posted_text") or "")[:PERSON_REPLY_CHARS]}
        if item.get("tweet_url") or item.get("url"):
            entry["url"] = item.get("tweet_url") or item.get("url")
        # Newest first, capped. Old interactions fall off rather than accumulate.
        rec["history"] = ([entry] + rec.get("history", []))[:PERSON_HISTORY]
        _save(PEOPLE_FILE, prune_people(people), "people")


def prune_people(people):
    """Keep the file from growing forever.

    This is disk hygiene, not a context control - the context is already bounded
    by only ever sending the current batch's authors. Someone replied to once,
    long ago, is not a relationship worth remembering; repeat contacts are kept
    regardless of age.
    """
    if len(people) <= PEOPLE_MAX:
        return people
    cutoff = (datetime.now() - timedelta(days=PERSON_STALE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    keep = [p for p in people
            if (p.get("replies") or 0) > 1 or (p.get("last_seen") or "") >= cutoff]
    if len(keep) <= PEOPLE_MAX:
        return keep
    return sorted(keep, key=lambda p: (p.get("last_seen") or ""), reverse=True)[:PEOPLE_MAX]


def people_for(authors):
    """Bounded records for just these authors - never the whole file."""
    want = {person_key(a) for a in authors if person_key(a)}
    if not want:
        return []
    out = []
    for p in load_people():
        if p.get("key") not in want:
            continue
        out.append({"handle": p.get("handle"), "followers": p.get("followers"),
                    "replies": p.get("replies", 0), "last_seen": p.get("last_seen"),
                    "note": (p.get("note") or "")[:PERSON_NOTE_CHARS],
                    "history": p.get("history", [])[:PERSON_HISTORY_SENT]})
    return out


def update_person_notes(notes):
    """Let the writer keep one short line per person. Rewritten, never appended."""
    if not isinstance(notes, list):
        return 0
    n = 0
    with LOCK:
        people = load_people()
        by_key = {p.get("key"): p for p in people}
        for entry in notes:
            if not isinstance(entry, dict):
                continue
            rec = by_key.get(person_key(entry.get("handle")))
            if not rec:
                continue
            rec["note"] = str(entry.get("note", ""))[:PERSON_NOTE_CHARS]
            n += 1
        if n:
            _save(PEOPLE_FILE, people, "people")
    return n


def voice_examples():
    """Real sends - the voice ground truth for drafting.

    Newest first from the durable corpus, so archiving the queue can no longer
    shrink it. The live queue is still read first in case a send has not been
    recorded yet (e.g. posted_text edited directly in the extension).
    """
    out, seen = [], set()

    def add(post, author, text, src):
        k = _norm_send(text)
        if not k or k in seen:
            return
        seen.add(k)
        e = {"post": (post or "")[:400], "author": author, "posted_text": text}
        # post_type lets the writer pick the examples nearest to the post in
        # hand; take shows what he thought before he wrote it.
        # thinking is how he got from the post to the reply.
        for f in ("post_type", "take", "thinking", "verbatim"):
            if src.get(f) not in (None, ""):
                e[f] = src[f]
        if src.get("sent_verbatim") is not None:
            e["verbatim"] = bool(src["sent_verbatim"])
        out.append(e)

    for i in load_queue():
        if i.get("status") == "posted" and i.get("posted_text"):
            add(i.get("tweet_text") or i.get("text"), i.get("author"), i["posted_text"], i)
    for s in load_sends():
        if len(out) >= VOICE_EXAMPLES:
            break
        add(s.get("post"), s.get("author"), s.get("posted_text"), s)
    return out[:VOICE_EXAMPLES]


def draft_on_peer(ids, account, note):
    """This device cannot start Claude runs; the other one can.

    Send it the posts as they are here (with his takes), then ask it to draft.
    The drafts come back on the next sync.
    """
    with LOCK:
        todo = [i["id"] for i in stamp_queue() if i.get("status") == "queued"
                and i.get("platform", "x") in ("x", "linkedin") and (not ids or i.get("id") in ids)]
    if not todo:
        return 400, {"error": "nothing queued to draft"}
    try:
        for n in range(0, len(todo), QUEUE_SYNC_CHUNK):
            with LOCK:
                rows = queue_export(todo[n:n + QUEUE_SYNC_CHUNK])
            ack = peer_call("/api/sync/put", {"queue": rows})
            if "queue" not in ack:
                return 502, {"error": "Your other device runs an older Sidekick. Update and restart it, then try again."}
        res = peer_call("/api/draft", {"ids": todo, "account": account or "", "note": note or ""}, timeout=150, tries=1)
    except Exception as e:
        return 502, {"error": "Could not reach your other device to start Claude: %s" % str(e)[:160]}
    PEER_WAKE.set()
    res["remote"] = True
    return 200, res


def start_draft_job(ids=None, account=None, note=""):
    """Start drafting, splitting large batches across several routine runs.

    One run per item is wasteful and one run for 100 items is unusable: at ~1.5KB
    an item plus its people record, a 100-item payload is ~55K tokens before the
    writer has read a single guide. DRAFT_CHUNK keeps each run's payload small
    enough to draft well, and a failure then costs one chunk instead of the batch.
    """
    if not routine_configured() and PEER_URL:
        return draft_on_peer(ids, account, note)
    fired = []
    with LOCK:
        items = load_queue()
        blocked = blocked_set()
        todo = [i for i in items if i.get("status") == "queued"
                and i.get("platform", "x") in ("x", "linkedin")
                and (not ids or i.get("id") in ids)
                and handle_key(i.get("author")) not in blocked]
        if not todo:
            return 400, {"error": "nothing queued to draft"}
        busy = {i["id"] for i in todo if i.get("drafting_job")}
        todo = [i for i in todo if i["id"] not in busy] or todo
        by_id = {i["id"]: i for i in items}
        for start in range(0, len(todo), DRAFT_CHUNK):
            chunk = todo[start:start + DRAFT_CHUNK]
            job, token = create_job("draft", {
                "item_ids": [i["id"] for i in chunk],
                "account": account or "",
                "note": note[:500],
            })
            for i in chunk:
                by_id[i["id"]]["drafting_job"] = job["id"]
            fired.append((job, token))
        save_queue(items)
    for job, token in fired:
        fire_routine(job, token)
    jobs = [public_job(get_job(j["id"])) for j, _ in fired]
    # `job` stays the first one so existing callers keep working.
    return 200, {"ok": True, "job": jobs[0], "jobs": jobs, "chunks": len(jobs),
                 "items": sum(len(j["payload"]["item_ids"]) for j, _ in fired)
                 if fired and "payload" in fired[0][0] else None}


def handled_tweets():
    """Every tweet already in the queue, whatever became of it.

    A post he has replied to, skipped, or is mid-draft on is finished business.
    It used to come back as a scout candidate and get queued a second time, which
    cost a whole drafting run for a reply he had already sent.
    """
    ids, urls = set(), set()
    for i in load_queue():
        if i.get("tweet_id"):
            ids.add(str(i["tweet_id"]))
        u = i.get("tweet_url") or i.get("url")
        if u:
            urls.add(clean_tweet_url(u))
    return ids, urls


def is_handled(cand, ids, urls):
    tid = cand.get("tweet_id") or tweet_id_from_url(cand.get("url") or "")
    if tid and str(tid) in ids:
        return True
    return bool(cand.get("url")) and clean_tweet_url(cand["url"]) in urls


_EN_WORDS = set("the and is to of you it in for this that my on with just your we are be not "
                "have was so but what how can do if at all me they from it's i'm don't".split())
_FOREIGN_WORDS = set("le la les des est et pas une un du pour que qui dans sur avec ce je vous nous "
                     "très ça c'est à el los las es por para una con lo mi muy pero der das und ist "
                     "nicht ich mit ein eine zu auf não uma com você che il di per non sono een het "
                     "dat niet ik votre vos notre mais aussi sont tout comme puis cette être avez "
                     "pero también como está más todo esta sind auch oder aber wie mais também isso "
                     "voor maar ook".split())


def looks_english(text, lang=None):
    """Cheap check that a post is English, so the scout skips posts he cannot reply to.

    Uses X's own language tag when the API sends one, else counts scripts and
    common words. Short captions with too little to judge are kept.
    """
    if lang and lang not in ("en", "und", "zxx", "qme", "qam", "qht", "qst", "art"):
        return False
    t = re.sub(r"https?://\S+|[@#]\w+", " ", str(text or ""))
    letters = [c for c in t if c.isalpha()]
    if not letters:
        return True
    non_latin = sum(1 for c in letters if ord(c) > 0x24F)
    if non_latin / len(letters) > 0.2:
        return False
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", t.lower())
    en = sum(1 for w in words if w in _EN_WORDS)
    other = sum(1 for w in words if w in _FOREIGN_WORDS)
    if other >= 2 and other > en:
        return False
    accented = sum(1 for c in letters if 0xC0 <= ord(c) <= 0x24F)
    return not (accented / len(letters) > 0.03 and en < 2)


def scout_rank(c):
    """Lower is better: fresh, uncrowded, with a bonus for a view/engagement gap."""
    bonus = 6 if c.get("high_view_low_eng") else 0
    return (c.get("replies") or 0) + c["age_hours"] * 2 - bonus


def run_scout_stage1(job_id, token):
    """Background thread: watchlist OR-search via Armory, 24h window, 1 per author."""
    try:
        handles, never = parse_watchlist()
        if not handles:
            raise ArmoryError("watchlist is empty or missing: %s" % WATCHLIST_FILE)
        want = (get_job(job_id) or {}).get("payload", {}).get("want") or 20
        max_cands = max(SCOUT_MAX_CANDIDATES, min(180, want * 3))
        credits = None
        try:
            credits = armory("/twitter/credits").get("credits_remaining")
        except ArmoryError:
            pass
        cutoff = datetime.now(timezone.utc) - timedelta(hours=SCOUT_WINDOW_HOURS)
        blocked = blocked_set()
        done_ids, done_urls = handled_tweets()
        pool, errors, skipped_lang = {}, [], 0
        for n in range(0, len(handles), SCOUT_CHUNK):
            chunk = handles[n:n + SCOUT_CHUNK]
            query = "(" + " OR ".join("from:" + h for h in chunk) + ") -filter:replies"
            update_job(job_id, status="fetching", progress="chunk %d/%d" % (
                n // SCOUT_CHUNK + 1, (len(handles) + SCOUT_CHUNK - 1) // SCOUT_CHUNK))
            try:
                resp = armory("/twitter/search", {"keywords": [query], "limit": 20})
                tweets = resp.get("tweets") or []
                # Truncation check from the scout guide: full page still inside window.
                times = [parse_x_time(t.get("created_at")) for t in tweets]
                times = [t for t in times if t]
                if len(tweets) >= 20 and times and min(times) > cutoff:
                    resp = armory("/twitter/search", {"keywords": [query], "limit": 40})
                    tweets = resp.get("tweets") or []
                if resp.get("credits_remaining") is not None:
                    credits = resp["credits_remaining"]
            except ArmoryError as e:
                errors.append(str(e))
                if "credit_floor" in str(e) or " 429" in str(e):
                    break
                continue
            for t in tweets:
                created = parse_x_time(t.get("created_at"))
                author = str(t.get("author") or "")
                if not created or created < cutoff or not t.get("url"):
                    continue
                if author.lower() in never or author.lower() in blocked:
                    continue
                if SCOUT_LANG == "en" and not looks_english(t.get("text"), t.get("lang")):
                    skipped_lang += 1
                    continue
                if is_handled({"url": t["url"], "tweet_id": tweet_id_from_url(t["url"])},
                              done_ids, done_urls):
                    continue          # already replied to, skipped, or being drafted
                age_h = (datetime.now(timezone.utc) - created).total_seconds() / 3600
                cand = {
                    "url": clean_tweet_url(t["url"]),
                    "tweet_id": tweet_id_from_url(t["url"]),
                    "author": author,
                    "author_followers": t.get("author_followers"),
                    "text": t.get("text", ""),
                    "age_hours": round(age_h, 1),
                    "likes": t.get("likes"), "replies": t.get("replies"),
                    "retweets": t.get("retweets"), "views": t.get("views"),
                    "created_at": t.get("created_at"),
                }
                cand["high_view_low_eng"], cand["view_gap"] = engagement_gap(
                    t.get("views"), t.get("likes"), t.get("replies"), t.get("retweets"))
                # Max 1 post per author: prefer a high-views/low-engagement post,
                # then the fresher, less crowded one.
                prev = pool.get(author.lower())
                if not prev or scout_rank(cand) < scout_rank(prev):
                    pool[author.lower()] = cand
        # Mixed pool: up to half high-views/low-engagement posts (best gap first),
        # the rest by freshness and low crowding, so gap posts are well represented
        # without crowding out everything else.
        gap = sorted((c for c in pool.values() if c["high_view_low_eng"]),
                     key=lambda c: -c["view_gap"])[:max_cands // 2]
        gap_urls = {c["url"] for c in gap}
        rest = sorted((c for c in pool.values() if c["url"] not in gap_urls), key=scout_rank)
        cands = (gap + rest)[:max_cands]
        with LOCK:
            runs = load_scout_runs()
            for r in runs:
                if r["job_id"] == job_id:
                    r.update(candidates=cands, credits_remaining=credits, errors=errors,
                             handles_checked=len(handles), skipped_language=skipped_lang)
            save_scout_runs(runs)
        if not cands:
            update_job(job_id, status="done", report="No posts in the last 24h from the watchlist. "
                       "Not lowering the bar to stale posts." + (" Errors: " + "; ".join(errors) if errors else ""))
            return
        update_job(job_id, status="scoring", progress="%d candidates" % len(cands))
        job = get_job(job_id)
        fire_routine(job, token)
    except Exception as e:  # never kill the server from a background run
        log("scout failed: %r" % e)
        update_job(job_id, status="failed", error=str(e))


def start_scout_job(want=20):
    if not armory_configured():
        return 400, {"error": "Armory is not configured on the server"}
    running = next((j for j in load_jobs() if j["kind"] == "scout"
                    and j["status"] in ("created", "fetching", "scoring", "fired", "working")
                    and j.get("expires", 0) > time.time()), None)
    if running:
        return 409, {"error": "a scout run is already in progress", "job": public_job(running)}
    # How many posts he wants this session (the phone's number box). The
    # candidate pool grows with it so the shortlist still has room to choose.
    want = clamp_int(want, 1, 60, 20)
    job, token = create_job("scout", {"want": want})
    with LOCK:
        runs = load_scout_runs()
        runs.insert(0, {"id": "run_" + uuid.uuid4().hex[:8], "job_id": job["id"], "ts": now_str(),
                        "want": want, "candidates": [], "shortlist": [], "report": None})
        save_scout_runs(runs)
    threading.Thread(target=run_scout_stage1, args=(job["id"], token), daemon=True).start()
    return 200, {"ok": True, "job": public_job(get_job(job["id"]))}


# ---------------------------------------------------------------- share ingest

def ingest_share(body):
    """Android share sheet -> reply queue (tweet link) or outreach (profile link)."""
    raw = " ".join(str(body.get(k) or "") for k in ("url", "text", "title"))
    url = str(body.get("url") or "").strip() or first_url(raw)
    note = str(body.get("note") or "")[:500]
    if not url:
        return 400, {"error": "no link found in what was shared"}
    tid = tweet_id_from_url(url)
    if tid and re.search(r"(?:x|twitter)\.com/", url):
        turl = clean_tweet_url(url)
        text, author, followers, missing = str(body.get("tweet_text") or ""), "", None, False
        m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,50})/status", turl)
        author = "@" + m.group(1) if m else ""
        fetch_error = None
        if not text:
            try:
                t = fetch_tweet(tid)
                if t:
                    text = t.get("text") or ""
                    if t.get("author"):
                        author = "@" + str(t["author"]).lstrip("@")
                    followers = t.get("author_followers")
            except ArmoryError as e:
                fetch_error = str(e)
        if not text:
            missing = True
        if handle_key(author) in blocked_set():
            return 409, {"error": "%s is on your block list" % author, "kind": "reply", "blocked": True}
        with LOCK:
            code, resp = queue_add({"platform": "x", "tweet_url": turl, "tweet_text": text,
                                    "author": author, "author_followers": followers,
                                    "note": note, "text_missing": missing, "source": "android_share"})
        resp["kind"] = "reply"
        if fetch_error:
            resp["warning"] = "queued without text (Claude will fetch it): " + fetch_error
        return code, resp
    handle = normalize_x_handle(url) if re.search(r"(?:x|twitter)\.com/", url) else None
    if handle:
        with LOCK:
            code, resp = outreach_add({"handle": handle, "source": "android_share",
                                       "reason": str(body.get("reason") or "shared_from_phone")})
        resp["kind"] = "outreach"
        resp["handle"] = handle
        return code, resp
    if linkedin_slug(url):
        # A LinkedIn profile, not a post: save it for the next LinkedIn batch.
        with LOCK:
            code, resp = outreach_add_linkedin({"profile_url": url, "note": note,
                                                "source": "android_share"})
        resp["kind"] = "outreach"
        resp["platform"] = "linkedin"
        resp["handle"] = linkedin_slug(url)
        return code, resp
    if "linkedin.com" in url or "reddit.com" in url:
        platform = "linkedin" if "linkedin.com" in url else "reddit"
        text = str(body.get("text") or body.get("title") or url)
        with LOCK:
            code, resp = queue_add({"platform": platform, "url": url, "text": text, "note": note})
        resp["kind"] = "reply"
        return code, resp
    return 400, {"error": "not an X post or profile link: " + url[:120]}


# ---------------------------------------------------------------- agent (Claude) writes

def agent_job_payload(job):
    if job["kind"] == "draft":
        ids = set(job["payload"].get("item_ids", []))
        for i in [i for i in load_queue() if i.get("id") in ids and i.get("tweet_id")
                  and not i.get("media_checked")]:
            enrich_item(i["id"])
        items = [i for i in load_queue() if i.get("id") in ids]
        return {"job_id": job["id"], "kind": "draft", "account": job["payload"].get("account"),
                "note": job["payload"].get("note"), "items": items,
                "voice_examples": voice_examples(),
                # Only the authors in this batch, so this cannot grow over time.
                "people": people_for(i.get("author") for i in items),
                "blocked_authors": sorted(blocked_set()),
                # His "Redo all" notes (standing rules) and the drafts he threw away
                # with why. ROUTINE.md always said to read these; until 2026-10-06
                # the payload never carried them, so no run ever saw a reason.
                "feedback": [{k: n.get(k) for k in ("ts", "text")}
                             for n in _load(REPLY_FEEDBACK_FILE, "notes")[:REPLY_FEEDBACK_SENT]],
                "rejected": [{k: r.get(k) for k in ("text", "reason", "angle") if r.get(k)}
                             for r in _load(REJECTS_FILE, "rejects")[:REJECTS_SENT]],
                "rules": "/agent/job/%s/rules" % job["id"],
                "post_types": POST_TYPES,
                "write_to": "/agent/job/%s/drafts" % job["id"]}
    if job["kind"] == "dmwrite":
        return dm_payload_for_write(job)
    if job["kind"] == "leadfind":
        run = next((r for r in load_find_runs() if r["job_id"] == job["id"]), None) or {}
        camp = load_dm_campaigns().get(job["payload"].get("campaign"), {})
        return {"job_id": job["id"], "kind": "leadfind", "campaign": job["payload"].get("campaign"),
                "channel": job["payload"].get("channel"), "want": job["payload"].get("want"),
                "rules": camp, "candidates": run.get("candidates") or [],
                "account": {"sender": run.get("sender") or SHEET_SENDER,
                            "stage": account_stage(run.get("sender") or SHEET_SENDER),
                            "note": ("This LinkedIn account is new: few connections, no history. Keep only founders "
                                     "likely to accept a stranger: solo or small-team founders, indie and early "
                                     "products, under about $20k a month, not famous, not VC-backed, not big-audience "
                                     "creators. Drop anyone who rarely accepts cold requests; a wasted request "
                                     "costs one of the few allowed each week.")
                            if account_stage(run.get("sender") or SHEET_SENDER) == "new" else ""},
                "write_to": "/agent/job/%s/leads" % job["id"]}
    run = next((r for r in load_scout_runs() if r["job_id"] == job["id"]), None)
    return {"job_id": job["id"], "kind": "scout",
            "candidates": run["candidates"] if run else [],
            "want": (run or {}).get("want") or 20,
            "window_hours": SCOUT_WINDOW_HOURS,
            "write_to": "/agent/job/%s/scout" % job["id"]}


POST_TYPES = ["launch", "feature-update", "demo-showcase", "milestone-numbers", "story-lesson",
              "how-to-playbook", "hot-take", "question-to-audience", "engagement-bait", "struggle-vent",
              "tool-ai-news", "feedback-request", "humor-meme", "announcement-offer", "personal-life",
              "conversation", "other"]


def agent_write_drafts(job, body):
    results = body.get("items")
    if not isinstance(results, list):
        return 400, {"error": "items list required"}
    refused = []
    # One short rewritten line per person; it replaces, so it cannot creep.
    noted = update_person_notes(body.get("people_notes"))
    allowed = set(job["payload"].get("item_ids", []))
    written, skipped = 0, 0
    with LOCK:
        items = load_queue()
        by_id = {i["id"]: i for i in items}
        for r in results:
            it = by_id.get(r.get("id"))
            if not it or it["id"] not in allowed:
                continue
            full = str(r.get("tweet_text") or "")
            # Also when the capture was only cut short: the app shows this text
            # and he gives his take on it, so it has to be the whole post.
            if full and (it.get("text_missing") or len(full) > len(it.get("tweet_text") or "")):
                it["tweet_text"] = full[:4000]
                it.pop("text_missing", None)
            if r.get("post_type"):
                it["post_type"] = str(r["post_type"])[:40]
            drafts = [{"text": str(d.get("text", ""))[:1000], "angle": str(d.get("angle", ""))[:300],
                       "modeled_on": str(d.get("modeled_on") or "").strip()[:300]}
                      for d in (r.get("drafts") or []) if isinstance(d, dict) and d.get("text")]
            # A reply written without first deciding what kind of post it answers,
            # and without a real reply of that kind to model it on, is the generic
            # draft this whole change exists to stop. Refuse it instead of saving it.
            if drafts:
                why = None
                if it.get("post_type") not in POST_TYPES:
                    why = "post_type missing or not one of: " + ", ".join(POST_TYPES)
                elif any(not d["modeled_on"] for d in drafts):
                    why = ("every draft needs modeled_on: the real reply of this post type (from the paired "
                           "corpora or voice_examples) whose shape it follows")
                if why:
                    refused.append({"id": it["id"], "why": why})
                    continue
            if drafts and it.get("take"):
                it["take_used"] = it["take"]     # the take these drafts were written from
            if isinstance(r.get("avery_reference"), dict):
                it["avery_reference"] = {k: str(r["avery_reference"].get(k, ""))[:600]
                                         for k in ("example", "pattern", "template", "source_url")}
            if r.get("agent_note"):
                it["agent_note"] = str(r["agent_note"])[:500]
            if drafts and it.get("status") == "queued":
                it["drafts"] = drafts[:6]
                it.pop("previous_drafts", None)
                it.pop("retry_note", None)
                it["status"] = "drafted"
                it["drafted_ts"] = now_str()
                written += 1
            elif not drafts:
                skipped += 1
            it.pop("drafting_job", None)
        save_queue(items)
    out = {"ok": True, "written": written, "skipped": skipped, "people_noted": noted}
    if refused:
        out["refused"] = refused
        out["fix"] = ("These were NOT saved. GET /agent/job/%s/rules, follow routine/ROUTINE.md there "
                      "(classify the post, read its deck entry, model each draft on a real reply), then send them again." % job["id"])
    return 200, out


def agent_write_scout(job, body):
    shortlist = body.get("shortlist")
    if not isinstance(shortlist, list):
        return 400, {"error": "shortlist list required"}
    with LOCK:
        runs = load_scout_runs()
        run = next((r for r in runs if r["job_id"] == job["id"]), None)
        if not run:
            return 404, {"error": "scout run not found"}
        known = {c["url"]: c for c in run.get("candidates", [])}
        out = []
        for s in shortlist:
            url = clean_tweet_url(str(s.get("url", "")))
            base = known.get(url)
            if not base:
                continue  # Claude may only rank what Stage 1 fetched
            out.append(dict(base, **{
                "score": s.get("score"),
                "reply_signal": str(s.get("reply_signal", ""))[:200],
                "summary": str(s.get("summary", ""))[:300],
                "suggested_move": str(s.get("suggested_move", ""))[:120],
                "why": str(s.get("why", ""))[:300],
            }))
        run["shortlist"] = out
        run["report"] = str(body.get("report", ""))[:2000]
        save_scout_runs(runs)
    return 200, {"ok": True, "shortlisted": len(out)}


def scout_dismiss(body):
    """Hide one scout candidate without blocking its author.

    Skipping a post and never wanting to hear from someone again are different
    decisions; blocking was the only way to clear a card, which was too blunt.
    The flag lives on the run so it survives a reload and stays scoped to it.
    """
    urls = {clean_tweet_url(u) for u in (body.get("urls") or [])}
    if body.get("url"):
        urls.add(clean_tweet_url(body["url"]))
    urls.discard("")
    if not urls:
        return 400, {"error": "url or urls required"}
    run_id = body.get("run_id")
    with LOCK:
        runs = load_scout_runs()
        run = next((r for r in runs if r["id"] == run_id), runs[0] if runs else None)
        if not run:
            return 404, {"error": "no scout run"}
        hit = 0
        for key in ("shortlist", "candidates"):
            for c in run.get(key, []):
                if c.get("url") in urls:
                    c["dismissed"] = True
                    hit += 1
        save_scout_runs(runs)
    return 200, {"ok": True, "dismissed": hit}


def scout_undismiss(body):
    """Undo a skip, so a mis-tap is not permanent."""
    urls = {clean_tweet_url(u) for u in (body.get("urls") or [])}
    if body.get("url"):
        urls.add(clean_tweet_url(body["url"]))
    urls.discard("")
    if not urls:
        return 400, {"error": "url or urls required"}
    with LOCK:
        runs = load_scout_runs()
        run = next((r for r in runs if r["id"] == body.get("run_id")), runs[0] if runs else None)
        if not run:
            return 404, {"error": "no scout run"}
        for key in ("shortlist", "candidates"):
            for c in run.get(key, []):
                if c.get("url") in urls:
                    c.pop("dismissed", None)
        save_scout_runs(runs)
    return 200, {"ok": True}


def scout_pick(body):
    urls = {clean_tweet_url(u) for u in (body.get("urls") or [])}
    run_id = body.get("run_id")
    runs = load_scout_runs()
    run = next((r for r in runs if r["id"] == run_id), runs[0] if runs else None)
    if not run or not urls:
        return 400, {"error": "run and urls required"}
    added, ids, skipped_dupes = 0, [], []
    pool = {c["url"]: c for c in run.get("shortlist", []) + run.get("candidates", [])}
    with LOCK:
        for u in urls:
            c = pool.get(u)
            if not c or handle_key(c.get("author")) in blocked_set():
                continue
            note = "source: x-reply-scout"
            if c.get("suggested_move"):
                note += " | suggested: %s" % c["suggested_move"]
            if c.get("reply_signal"):
                note += " | signal: %s" % c["reply_signal"]
            code, resp = queue_add({"platform": "x", "tweet_url": c["url"], "tweet_text": c.get("text", ""),
                                    "author": "@" + c["author"].lstrip("@"),
                                    "author_followers": c.get("author_followers"),
                                    "note": note, "source": "scout"})
            if resp.get("id"):
                if resp.get("duplicate"):
                    # Already in the queue in some state. Never hand it to a
                    # drafting run again - that is what wasted the runs.
                    skipped_dupes.append(resp.get("status") or "duplicate")
                    continue
                ids.append(resp["id"])
                added += 1
    result = {"ok": True, "added": added, "ids": ids}
    if skipped_dupes:
        result["already_handled"] = len(skipped_dupes)
    if body.get("draft") and ids:
        code, dj = start_draft_job(ids=ids, account=body.get("account"))
        result["draft_job"] = dj.get("job")
        result["draft_error"] = dj.get("error")
    return 200, result


# ---------------------------------------------------------------- auth

_fails = {}  # client -> [timestamps]


def client_id(handler):
    fwd = handler.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() or handler.client_address[0]


def check_app_key(handler):
    if not APP_PASSWORD:
        return False
    cid = client_id(handler)
    recent = [t for t in _fails.get(cid, []) if t > time.time() - 600]
    if len(recent) >= 10:
        return False  # 10 wrong passwords in 10 minutes: lock this client out for a while
    supplied = handler.headers.get("X-Sidekick-Key", "")
    if supplied and hmac.compare_digest(supplied.encode(), APP_PASSWORD.encode()):
        return True
    if not supplied:
        # No password at all is not a guess: keepalive's "is it up?" check
        # every 30s used to count, and locked this computer out of its own server.
        return False
    recent.append(time.time())
    _fails[cid] = recent
    return False


def check_job_token(handler, job):
    auth = handler.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or not job:
        return False
    if job.get("expires", 0) < time.time() or job.get("status") in ("done", "failed"):
        return False
    return hmac.compare_digest(token_hash(auth[7:].strip()), job.get("token_hash", ""))


# ---------------------------------------------------------------- HTTP plumbing

class BaseHandler(BaseHTTPRequestHandler):
    timeout = 15
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except Exception:
            pass

    def cors_origins(self):
        return ()

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin in self.cors_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-Sidekick-Key, X-Sidekick-Account, ngrok-skip-browser-warning, If-None-Match")
            # The app only starts sending If-None-Match once it can read an ETag,
            # so a phone on a newer app never breaks against an older server.
            self.send_header("Access-Control-Expose-Headers", "ETag")
            # Every call carries custom headers, so each needs a CORS preflight.
            # Caching it (Chrome allows 2h) halves the round trips on mobile data.
            self.send_header("Access-Control-Max-Age", "7200")
            # The app (https://...github.io) may call this server at 127.0.0.1 when
            # both run on the same phone (Termux). Chrome asks first with this
            # preflight header; answering it is what allows the direct call.
            if self.headers.get("Access-Control-Request-Private-Network") == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, code, payload):
        """Sends JSON. Light on a phone on mobile data: a GET whose answer has not
        changed since the app's last copy is a bodyless 304, and anything else
        over 1KB is gzipped (the queue and DM list shrink about 5x)."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        etag = None
        if code == 200 and self.command == "GET":
            etag = '"%s"' % hashlib.sha1(body).hexdigest()[:20]
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self._cors()
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
        gz = len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 2_000_000:
                return None
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (ValueError, json.JSONDecodeError):
            return None

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.server_name_tag, fmt % args))


class LegacyHandler(BaseHandler):
    """Byte-for-byte the queue-server.py API, for the Chrome extension."""
    server_name_tag = "queue"

    def cors_origins(self):
        return LEGACY_ORIGINS

    def do_GET(self):
        with LOCK:
            if self.path == "/health":
                return self._json(200, health_counts())
            if self.path == "/queue":
                return self._json(200, {"items": load_queue()})
            if self.path == "/outreach":
                return self._json(200, {"items": load_outreach()})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        body = self._body()
        with LOCK:
            if self.path == "/queue/clear-done":
                return self._json(*queue_clear_done())
            if not body:
                return self._json(400, {"error": "json body required"})
            if self.path == "/queue/add":
                return self._json(*queue_add(body))
            if self.path == "/queue/update":
                return self._json(*queue_update(body))
            if self.path == "/outreach/add":
                return self._json(*outreach_add(body))
        self._json(404, {"error": "not found"})


STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".webmanifest": "application/manifest+json",
                ".json": "application/json", ".png": "image/png", ".svg": "image/svg+xml",
                ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8"}


class AppHandler(BaseHandler):
    server_name_tag = "app"

    def cors_origins(self):
        return EXTRA_ORIGINS

    # ---- routing
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/" and not ARMORY_PASSTHROUGH:
            return self._redirect("/app/")
        if path.startswith("/app"):
            return self._static(path)
        if path == "/push/last":
            # Read by the service worker after a knock. Counts only, no names,
            # so it needs no password (a worker has no access to the app's).
            last = load_push().get("last") or {}
            return self._json(200, {k: last.get(k) for k in ("title", "body", "tag", "ts")})
        if path.startswith("/api/"):
            return self._api("GET", path)
        if path.startswith("/agent/"):
            return self._agent("GET", path)
        return self._passthrough("GET")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/fill":
            # The comment filler add-on saying whether it typed a comment in.
            # No password: it carries the one-off token from that tab's link.
            return self._json(*comment_filled(self._body() or {}))
        if path.startswith("/api/"):
            return self._api("POST", path)
        if path.startswith("/agent/"):
            return self._agent("POST", path)
        return self._passthrough("POST")

    def _redirect(self, where):
        self.send_response(302)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- static PWA
    def _static(self, path):
        rel = path[len("/app"):].lstrip("/")
        if rel in ("", "share") or rel.startswith("share"):
            rel = "index.html"
        full = os.path.realpath(os.path.join(APP_DIR, rel))
        if not full.startswith(os.path.realpath(APP_DIR) + os.sep) or not os.path.isfile(full):
            return self._json(404, {"error": "not found"})
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", STATIC_TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        # sw.js must be re-checked so app updates land; the rest can revalidate too.
        self.send_header("Cache-Control", "no-cache")
        if rel == "sw.js":
            self.send_header("Service-Worker-Allowed", "/app/")
        self.end_headers()
        self.wfile.write(data)

    # ---- app API (password)
    def _api(self, method, path):
        if not APP_PASSWORD:
            return self._json(503, {"error": "server has no SIDEKICK_APP_PASSWORD set"})
        if not check_app_key(self):
            time.sleep(0.5)
            return self._json(401, {"error": "wrong or missing password"})
        REQ.account = request_account(self.headers.get("X-Sidekick-Account"))
        body = self._body() if method == "POST" else None
        if method == "POST" and body is None and path not in ("/api/queue/clear-done", "/api/scout", "/api/mentions/check"):
            return self._json(400, {"error": "json body required"})
        body = body or {}
        try:
            if method == "GET":
                if path == "/api/push/key":
                    with LOCK:
                        st = load_push()
                    return self._json(200, {"key": push_public_key(st), "devices": len(st.get("subs") or [])})
                if path == "/api/health":
                    with LOCK:
                        h = health_counts()
                        dm = dm_stats(load_dm_leads(), load_dm_state())
                    h.update(armory=armory_configured(), routine=routine_configured(), ask=ask_configured(),
                             watchlist=len(parse_watchlist()[0]),
                             sends=len(load_sends()),
                             rejects=len(_load(REJECTS_FILE, "rejects")),
                             reply_notes=len(_load(REPLY_FEEDBACK_FILE, "notes")),
                             dm=True, dm_ready={ch: dm[ch]["ready"] for ch in DM_CHANNELS},
                             li_account=account(),
                             # Here, not in /api/dm: its clock ticks every check, and
                             # that would defeat the 304s on the big DM list.
                             accept_watch=accept_status(), peer=dict(PEER_STATUS), sheet=dict(SHEET_STATUS))
                    return self._json(200, h)
                if path == "/api/sync/digest":
                    return self._json(200, sync_digest())
                if path == "/api/sync/touched":
                    qs = parse_qs(urlparse(self.path).query)
                    off = clamp_int((qs.get("offset") or ["0"])[0], 0, 10 ** 7, 0)
                    lim = clamp_int((qs.get("limit") or ["500"])[0], 1, 1000, 500)
                    flat = touched_flat()
                    return self._json(200, {"total": len(flat), "keys": flat[off:off + lim]})
                if path == "/api/sync/doc":
                    name = (parse_qs(urlparse(self.path).query).get("name") or [""])[0]
                    if name == "feedback":
                        return self._json(200, {"data": load_dm_feedback()[:200]})
                    if name.startswith("private:"):
                        doc = private_read(name[8:])
                        return self._json(200 if doc else 404, {"data": doc} if doc else {"error": "no such file"})
                    if name.startswith("reply:") and name[6:] in REPLY_LOGS:
                        off = clamp_int((parse_qs(urlparse(self.path).query).get("offset") or ["0"])[0], 0, 10 ** 7, 0)
                        with LOCK:
                            return self._json(200, {"data": reply_log(name[6:])[off:off + REPLY_LOG_PAGE]})
                    if name not in SYNC_DOCS:
                        return self._json(404, {"error": "unknown doc"})
                    with LOCK:
                        return self._json(200, {"updated": doc_stamp(name), "data": _load(*SYNC_DOCS[name])})
                if path == "/api/dm/attachment":
                    # A file a lead carries (e.g. the report PDF to send with the message).
                    name = os.path.basename((parse_qs(urlparse(self.path).query).get("file") or [""])[0])
                    full = os.path.realpath(os.path.join(ATTACH_DIR, name))
                    if not name or not full.startswith(os.path.realpath(ATTACH_DIR) + os.sep) or not os.path.isfile(full):
                        return self._json(404, {"error": "file is not on this device"})
                    with open(full, "rb") as f:
                        data = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", ATTACH_TYPES.get(os.path.splitext(full)[1].lower(), "application/octet-stream"))
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Content-Disposition", 'attachment; filename="%s"' % name.replace('"', ""))
                    self.send_header("Cache-Control", "no-store")
                    self._cors()
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path == "/api/dm":
                    with LOCK:
                        return self._json(200, dm_view())
                if path == "/api/leads/find":
                    if on_peer():
                        code, out = via_peer("GET", path)
                        if code == 200:
                            return self._json(200, out)
                    with LOCK:
                        return self._json(200, find_status())
                if path == "/api/queue":
                    return self._json(200, {"items": load_queue()})
                if path == "/api/outreach":
                    return self._json(200, {"items": load_outreach()})
                if path == "/api/people":
                    with LOCK:
                        return self._json(200, {"people": sorted(
                            load_people(), key=lambda p: -(p.get("replies") or 0))})
                if path == "/api/blocklist":
                    return self._json(200, {"items": load_blocklist()})
                if path == "/api/jobs":
                    return self._json(200, {"jobs": [public_job(j) for j in load_jobs()[:20]]})
                if path == "/api/scout":
                    with LOCK:
                        runs = load_scout_runs()
                        run = runs[0] if runs else None
                        if run:
                            # Hide anything since queued, replied to or skipped, so an
                            # older run stops offering finished business.
                            ids, urls = handled_tweets()
                            run = dict(run)
                            had_shortlist = bool(run.get("shortlist"))
                            hidden = 0
                            for k in ("shortlist", "candidates"):
                                raw = run.get(k) or []
                                run[k] = [c for c in raw if not is_handled(c, ids, urls)]
                                if k == "shortlist":
                                    hidden = len(raw) - len(run[k])
                            run["handled_hidden"] = hidden
                            # Tell the app the shortlist is used up rather than absent,
                            # so it does not fall back to raw unranked candidates.
                            run["shortlist_done"] = had_shortlist and not run["shortlist"]
                    job = get_job(run["job_id"]) if run else None
                    if run and job and job.get("status") == "failed" and not run.get("shortlist") \
                            and not run.get("shortlist_done"):
                        # Claude never ranked this run. Offer only as many as he asked
                        # for (best by the server's own order), not the whole pool.
                        run["candidates"] = run["candidates"][:clamp_int(run.get("want"), 1, 60, 20)]
                        run["unranked"] = True
                    return self._json(200, {"run": run, "job": public_job(job) if job else None})
                return self._json(404, {"error": "not found"})
            if path == "/api/share":
                return self._json(*ingest_share(body))
            if path == "/api/queue/update":
                with LOCK:
                    return self._json(*queue_update(body))
            if path == "/api/queue/clear-done":
                with LOCK:
                    return self._json(*queue_clear_done())
            if path == "/api/outreach/add":
                with LOCK:
                    if linkedin_slug(str(body.get("profile_url") or body.get("url") or "")):
                        return self._json(*outreach_add_linkedin(body))
                    return self._json(*outreach_add(body))
            if path == "/api/outreach/update":
                with LOCK:
                    return self._json(*outreach_update(body))
            if path == "/api/dm/update":
                return self._json(*dm_update(body))
            if path == "/api/dm/import-connections":
                return self._json(*dm_import_connections(body))
            if path == "/api/dm/open-tabs":
                return self._json(*dm_open_tabs(body))
            if path == "/api/comments/update":
                return self._json(*comment_update(body))
            if path == "/api/comments/open-tabs":
                return self._json(*comments_open_tabs(body))
            if path == "/api/dm/failed":
                return self._json(*dm_failed(body))
            if path == "/api/sync/get":
                return self._json(*sync_get(body))
            if path == "/api/sync/put":
                return self._json(*sync_put(body))
            if path == "/api/dm/templates":
                return self._json(*dm_templates_save(body))
            if path == "/api/dm/connect-pause":
                return self._json(*dm_connect_pause(body))
            if path == "/api/dm/cooldown/clear":
                return self._json(*dm_cooldown_clear(body))
            if path == "/api/draft":
                ids = body.get("ids") if isinstance(body.get("ids"), list) else None
                return self._json(*start_draft_job(ids, body.get("account"), str(body.get("note") or "")))
            if path == "/api/scout":
                return self._json(*start_scout_job(body.get("want")))
            if path in ("/api/leads/find", "/api/leads/find/add-unchecked", "/api/dm/write", "/api/dm/followup") \
                    and on_peer():
                return self._json(*via_peer("POST", path, body))
            if path == "/api/leads/find":
                return self._json(*start_find_job(body))
            if path == "/api/leads/find/add-unchecked":
                return self._json(*find_add_unchecked(body))
            if path == "/api/dm/write":
                return self._json(*start_write_job(body))
            if path == "/api/dm/followup":
                return self._json(*start_followup_job(body))
            if path == "/api/push/subscribe":
                return self._json(*push_subscribe(body))
            if path == "/api/push/test":
                push_notify("Sidekick", "Notifications are on.", "test")
                return self._json(200, {"ok": True, "devices": len(load_push().get("subs") or [])})
            if path == "/api/dm/feedback-all":
                return self._json(*dm_feedback_all(body))
            if path == "/api/dm/feedback":
                return self._json(*dm_feedback(body))
            if path == "/api/dm/accept-check":
                return self._json(*accept_check("phone"))
            if path == "/api/dm/headline-backfill":
                return self._json(*headline_backfill(body))
            if path == "/api/block":
                with LOCK:
                    return self._json(*block_handle(body))
            if path == "/api/unblock":
                with LOCK:
                    return self._json(*unblock_handle(body))
            if path == "/api/scout/pick":
                return self._json(*scout_pick(body))
            if path == "/api/sends/add":
                return self._json(*add_send(body))
            if path == "/api/draft/retry-all":
                return self._json(*draft_retry_all(body))
            if path == "/api/draft/retry":
                return self._json(*draft_retry(body))
            if path == "/api/mentions/check":
                return self._json(*check_mentions(body))
            if path == "/api/draft/reject":
                return self._json(*reject_draft(body))
            if path == "/api/scout/dismiss":
                return self._json(*scout_dismiss(body))
            if path == "/api/scout/undismiss":
                return self._json(*scout_undismiss(body))
            return self._json(404, {"error": "not found"})
        except Exception as e:
            log("api error %s: %r" % (path, e))
            return self._json(500, {"error": "server error: %s" % e})

    # ---- Claude callbacks (per-job token)
    def _agent(self, method, path):
        REQ.account = None      # Claude's calls work from the job's own account, never a leftover
        m = re.match(r"^/agent/job/(job_[a-f0-9]{10})(?:/(drafts|scout|leads|dmwrite|check|ask|done|rules|file))?$", path)
        am = re.match(r"^/agent/armory/(job_[a-f0-9]{10})(/twitter/[a-z/]+)$", path)
        job_id = (m or am).group(1) if (m or am) else None
        job = get_job(job_id) if job_id else None
        if not check_job_token(self, job):
            time.sleep(0.5)
            return self._json(401, {"error": "bad, expired or finished job token"})
        body = self._body() if method == "POST" else None
        try:
            if am:
                sub = am.group(2)
                if sub not in AGENT_ARMORY_ALLOWED:
                    return self._json(403, {"error": "armory route not allowed: " + sub})
                try:
                    return self._json(200, armory(sub, body if method == "POST" else None))
                except ArmoryError as e:
                    return self._json(502, {"error": str(e)})
            action = m.group(2)
            if method == "GET" and action == "rules":
                man = private_manifest()
                return self._json(200, {
                    "note": "Private rules. They replace the same-path files in the repo and win over "
                            "anything there. Read routine/ROUTINE.md first, then the files it names. "
                            "Never print them back, never commit them, never put them in a reply.",
                    "files": [{"path": k, "bytes": v["bytes"]} for k, v in sorted(man.items())],
                    "read_with": "/agent/job/%s/file?path=<path>" % job["id"]})
            if method == "GET" and action == "file":
                rel = (parse_qs(urlparse(self.path).query).get("path") or [""])[0]
                doc = private_read(rel)
                return self._json(200 if doc else 404, doc or {"error": "no such file"})
            if method == "GET" and action == "check" and job["kind"] == "dmwrite":
                return self._json(200, dm_check_payload(job))
            if method == "GET" and not action:
                if job["status"] == "fired":
                    update_job(job["id"], status="working")
                with LOCK:
                    return self._json(200, agent_job_payload(job))
            if method != "POST" or body is None:
                return self._json(400, {"error": "json body required"})
            if action == "drafts" and job["kind"] == "draft":
                return self._json(*agent_write_drafts(job, body))
            if action == "scout" and job["kind"] == "scout":
                return self._json(*agent_write_scout(job, body))
            if action == "leads" and job["kind"] == "leadfind":
                return self._json(*agent_write_leads(job, body))
            if action == "dmwrite" and job["kind"] == "dmwrite":
                return self._json(*agent_write_dm(job, body))
            if action == "ask" and job["kind"] == "dmwrite":
                return self._json(*agent_ask(job, body))
            if action == "check" and job["kind"] == "dmwrite":
                return self._json(*agent_check_dm(job, body))
            if action == "done":
                if job["kind"] == "draft":
                    with LOCK:  # release anything Claude did not write back
                        items = load_queue()
                        for i in items:
                            if i.get("drafting_job") == job["id"]:
                                i.pop("drafting_job", None)
                        save_queue(items)
                if job["kind"] == "dmwrite":
                    note = str(body.get("report", ""))[:300] or "Claude wrote nothing for this person."
                    if not ask_configured():
                        note += " The ChatGPT check is off on this server (no DataForSEO login), so buyer research cannot run."
                    with LOCK:
                        leads = load_dm_leads()
                        ids = set(job["payload"].get("lead_ids") or [])
                        for l in leads:
                            if l.get("writing_job") == job["id"]:
                                l.pop("writing_job", None)
                            # Written but never passed by the checker: it never becomes sendable.
                            if (l.get("pending_check") or {}).get("job") == job["id"]:
                                l.pop("pending_check", None)
                                l["needs_message"] = True
                                l["last_write"] = {"ts": now_str(), "job": job["id"], "result": "not checked",
                                                   "why": "Written, but the separate checker never passed it, so it was not saved."}
                                l["updated_ts"] = now_str()
                                continue
                            # A buyer still waiting on the report goes back to their card.
                            if l.get("id") in ids and l.get("needs_report") and not l.get("variants"):
                                l.pop("needs_message", None)
                            if l.get("id") in ids and (l.get("last_write") or {}).get("job") != job["id"]:
                                l["last_write"] = {"ts": now_str(), "job": job["id"], "result": "nothing", "why": note}
                                l["updated_ts"] = now_str()
                            elif l.get("id") in ids and not ask_configured() and l["last_write"].get("result") != "written":
                                l["last_write"]["why"] = (l["last_write"].get("why") or "") + " (The ChatGPT check is off on this server.)"
                        save_dm_leads(leads)
                if job["kind"] == "leadfind" and body.get("failed"):
                    # Claude could not judge them: keep the best by score, flagged.
                    run = next((r for r in load_find_runs() if r["job_id"] == job["id"]), {})
                    if not run.get("added"):
                        add_found_leads(job["id"], [{"key": c["key"]} for c in
                                                    (run.get("candidates") or [])[:job["payload"].get("want", 20)]],
                                        note="Not checked by Claude (the check failed)")
                update_job(job["id"], status="failed" if body.get("failed") else "done",
                           report=str(body.get("report", ""))[:4000], finished=now_str())
                return self._json(200, {"ok": True})
            return self._json(400, {"error": "action does not match job kind"})
        except Exception as e:
            log("agent error %s: %r" % (path, e))
            return self._json(500, {"error": "server error: %s" % e})

    # ---- optional: keep Armory reachable on the same ngrok URL
    def _passthrough(self, method):
        if not ARMORY_PASSTHROUGH:
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", 0) or 0)
        data = self.rfile.read(length) if length > 0 else None
        req = urllib.request.Request(ARMORY_PASSTHROUGH + self.path, data=data, method=method)
        for h in ("Authorization", "Content-Type", "Accept", "X-Armory-Token"):
            if self.headers.get(h):
                req.add_header(h, self.headers[h])
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                code, headers, payload = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            code, headers, payload = e.code, e.headers, e.read()
        except (urllib.error.URLError, OSError) as e:
            return self._json(502, {"error": "armory passthrough failed: %s" % e})
        self.send_response(code)
        self.send_header("Content-Type", headers.get("Content-Type", "application/json"))
        self.send_header("Content-Length", str(len(payload)))
        if headers.get("WWW-Authenticate"):
            self.send_header("WWW-Authenticate", headers["WWW-Authenticate"])
        self.end_headers()
        self.wfile.write(payload)


def serve(port, handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    if not APP_PASSWORD:
        log("WARNING: SIDEKICK_APP_PASSWORD is not set - the app API refuses every request.")
    elif len(APP_PASSWORD) < 12:
        log("WARNING: SIDEKICK_APP_PASSWORD is short. Use 12+ random characters; the app port is public via ngrok.")
    if LEGACY_PORT:
        serve(LEGACY_PORT, LegacyHandler)
        log("extension queue  http://127.0.0.1:%d  (local only, never expose)" % LEGACY_PORT)
    serve(APP_PORT, AppHandler)
    log("phone app + API  http://127.0.0.1:%d/app/  (expose this one via ngrok)" % APP_PORT)
    log("data dir %s | armory %s | routine %s | public url %s" % (
        DATA_DIR, "on" if armory_configured() else "OFF", "on" if routine_configured() else "OFF",
        PUBLIC_URL or "(unset)"))
    if accept_configured():
        threading.Thread(target=accept_loop, daemon=True).start()
        log("LinkedIn accepts: checking %s every %d min" % (LI_ACCEPT_EMAIL, LI_ACCEPT_EVERY_MIN))
    else:
        log("LinkedIn accepts: off (set LI_ACCEPT_EMAIL + LI_ACCEPT_APP_PASSWORD in .env)")
    if PEER_URL:
        threading.Thread(target=peer_loop, daemon=True).start()
        log("sync: with %s every %ds" % (urlparse(PEER_URL).netloc, PEER_EVERY_S))
    threading.Thread(target=enrich_loop, daemon=True).start()
    if SHEET_STATUS["on"]:
        threading.Thread(target=sheet_loop, daemon=True).start()
        log("sheet: LinkedIn people go to the Google Sheet every %ds" % SHEET_EVERY_S)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
