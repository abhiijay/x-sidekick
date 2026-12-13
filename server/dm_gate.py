#!/usr/bin/env python3
"""Hard gate for DM and LinkedIn message drafts (added 2026-12-13).

Every path that makes a message sendable runs through here: Write with Claude
(/agent/job/<id>/dmwrite, then /check), the phone's own edits (/api/dm/update),
and `dm_tool.py load`. A draft that breaks a rule is refused with a message that
names the fix; nothing is saved half way.

Why it exists: an audit on 2026-12-13 found the sidekick server accepted a
message with an em dash, a reference example that was just "x", a draft with no
sign of an independent review, and a person already contacted. Every correction
becomes a check here, not another line in a guide ("All code is slop", Lauren
Tan). The same idea as tools/ten-more/ten_more.py gate() in the workspace.

Each rule is one small function. To add a rule: write `rule_<name>`, return a
list of problem strings (empty = pass), each one saying what to do, and add it
to the right list at the bottom. Say in a comment which miss caused it.

This file is public (the repo is). It holds no writing rules, checker prompt or
voice examples: those live in the data folder's private-rules/.

  python3 dm_gate.py report [--data DIR]     read-only: what the live drafts would fail
"""
import hashlib
import json
import os
import re
import sys
from collections import Counter

# ---------------------------------------------------------------- helpers

MACHINE_MARKS = re.compile("[\u2014\u2013\u2018\u2019\u201c\u201d]")
MARK_NAMES = {"\u2014": "em dash", "\u2013": "en dash", "\u2018": "curly quote", "\u2019": "curly quote",
              "\u201c": "curly quote", "\u201d": "curly quote"}
REF_MIN_WORDS = 5          # a reference shorter than this is not a message ("x", "see A")
REF_MIN_OVERLAP = 0.7      # shared words / words in the longer of the two
OPENER_TEMPLATE_OVERLAP = 0.6


def text_sha(text):
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:16]


def words(text):
    t = re.sub(r"\{[^}]*\}", " ", str(text or "").lower())
    return re.findall(r"[a-z0-9$]+", t)


def overlap(a, b):
    wa, wb = set(words(a)), set(words(b))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / max(len(wa), len(wb))


def li_slug(url):
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", str(url or ""), re.I)
    return m.group(1).lower().rstrip("/").rstrip("-") if m else ""


def person_key(lead):
    if lead.get("channel") == "x":
        h = str(lead.get("handle") or "").lstrip("@").lower()
        return "x:" + h if h else ""
    s = li_slug(lead.get("profile_url"))
    return "li:" + s if s else ""


def first_name(lead):
    n = str((lead.get("fields") or {}).get("n") or lead.get("name") or "").strip()
    return n.split()[0].lower() if n else ""


def tag(lead, variant=None):
    who = lead.get("id") or lead.get("name") or "(no id)"
    return "%s [%s]" % (who, variant.get("label") or "Message") if variant else str(who)


def drafts_of(item):
    """Every message text a written item carries, whatever the field."""
    out = []
    for field in ("variants", "ask_variants", "followup_variants"):
        for v in item.get(field) or []:
            if isinstance(v, dict) and str(v.get("text") or "").strip():
                out.append(v)
    return out


# ---------------------------------------------------------------- context

def references_from_rules(rules):
    """Real reference messages in a campaign's rules markdown: every fenced
    block, and the lettered lines under a 'Reference messages' heading
    (A. `...` / `...`)."""
    refs = [b.strip() for b in re.findall(r"```[a-z]*\n(.*?)```", rules or "", re.S) if b.strip()]
    in_refs = False
    for line in (rules or "").splitlines():
        if line.startswith("#"):
            in_refs = "reference message" in line.lower()
            continue
        m = re.match(r"^\s*[A-Z]\.\s+(`.*`)\s*$", line)
        if in_refs and m:
            parts = re.findall(r"`([^`]+)`", m.group(1))
            if parts:
                refs.append("\n".join(p.strip() for p in parts))
    return refs


class Context(object):
    """What the rules need to know, read once per gate run."""

    def __init__(self, leads, sends, touched, campaigns, templates=None):
        self.leads = leads or []
        self.sends = sends or []
        self.touched = touched or {}
        self.campaigns = campaigns or {}
        self.templates = templates or {}
        self.by_id = {l.get("id"): l for l in self.leads}
        self.touched_li = {str(v).lower().rstrip("/").rstrip("-") for v in self.touched.get("linkedin") or [] if v}
        self.touched_x = {str(v).lower().lstrip("@") for v in self.touched.get("x") or [] if v}
        self._refs = {}

    @classmethod
    def from_dir(cls, ddir):
        def load(name, key, default):
            p = os.path.join(ddir, name)
            if not os.path.exists(p):
                return default
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            return d.get(key, default) if isinstance(d, dict) else d
        tpl_path = os.path.join(ddir, "dm-templates.json")
        templates = {}
        if os.path.exists(tpl_path):
            with open(tpl_path, encoding="utf-8") as f:
                t = json.load(f)
            templates = t.get("templates", t) if isinstance(t, dict) else {}
        return cls(load("dm-leads.json", "leads", []), load("dm-sends.json", "sends", []),
                   load("dm-touched.json", "touched", {}) or {}, load("dm-campaigns.json", "campaigns", {}),
                   templates)

    def references(self, campaign):
        if campaign not in self._refs:
            refs = references_from_rules((self.campaigns.get(campaign) or {}).get("rules"))
            # Templates he edited in the app are his own wording for the campaign.
            for _set, versions in (self.templates.get(campaign) or {}).items():
                for v in versions if isinstance(versions, list) else []:
                    if isinstance(v, dict) and str(v.get("text") or "").strip():
                        refs.append(v["text"])
            # Messages he rewrote himself before sending are real messages too.
            refs += [s["text"] for s in self.sends
                     if s.get("campaign") == campaign and s.get("verbatim") is False and s.get("text")]
            self._refs[campaign] = refs
        return self._refs[campaign]

    def messaged_elsewhere(self, lead):
        """(where, when) if this person already got a message under another
        lead record, from any account; else None."""
        key = person_key(lead)
        if not key:
            return None
        for other in self.leads:
            if other.get("id") == lead.get("id") or person_key(other) != key:
                continue
            if other.get("status") in ("sent", "replied") or other.get("sent_ts"):
                return other.get("id"), (other.get("sent_ts") or "")[:10]
        for s in self.sends:
            lid = s.get("lead_id")
            if lid == lead.get("id"):
                continue
            other = self.by_id.get(lid)
            if other is not None and person_key(other) == key:
                return lid, str(s.get("ts") or "")[:10]
            if other is None and key.startswith("x:") and str(s.get("to") or "").lower().lstrip("@") == key[2:]:
                return lid, str(s.get("ts") or "")[:10]
        return None


# ---------------------------------------------------------------- per-draft rules

def rule_no_machine_marks(text, where):
    # 2026-12-13 audit: the server accepted a message with an em dash. Dashes and
    # curly quotes are the first marks people name as AI writing (and the
    # workspace's hard rule 7).
    found = sorted({MARK_NAMES[c] for c in MACHINE_MARKS.findall(text or "")})
    if not found:
        return []
    return ["%s has %s: use a comma, a hyphen or a new sentence for dashes, and straight quotes ' and \"" % (
        where, " and ".join(found))]


def rule_reference(variant, lead, ctx):
    # 2026-12-13 audit: a draft came in with the reference example "x" and was
    # accepted. Every draft names the real message it was built from, copied
    # from the campaign rules, so a writer cannot skip reading them.
    where = tag(lead, variant)
    refs = ctx.references(lead.get("campaign"))
    if not refs:
        return ["%s: campaign '%s' has no reference messages in its rules. Put the real messages in the rules "
                "file as fenced blocks (or lettered lines under a 'Reference messages' heading) and reload it "
                "with dm_tool.py campaign" % (where, lead.get("campaign"))]
    ref = str(variant.get("reference") or "").strip()
    if not ref:
        return ["%s has no 'reference': copy, word for word, the reference message from the campaign rules "
                "this draft is built from" % where]
    if len(words(ref)) < REF_MIN_WORDS:
        return ["%s reference '%s' is not a message: paste the whole reference message from the campaign "
                "rules, word for word" % (where, ref[:40])]
    best = max(overlap(ref, r) for r in refs)
    if best < REF_MIN_OVERLAP:
        return ["%s reference does not match any reference message in the '%s' rules (best overlap %d%%, needs "
                "%d%%): copy the message from the rules, do not write your own" % (
                    where, lead.get("campaign"), round(best * 100), round(REF_MIN_OVERLAP * 100))]
    return []


def rule_checked(variant, lead):
    # 2026-12-13 audit: a draft was marked ready with no sign an independent
    # review ever read it. Ready needs a PASS from the separate checker for
    # this exact text; any change after the check needs a new check.
    where = tag(lead, variant)
    hand = variant.get("hand") or {}
    if hand.get("sha") and hand["sha"] == text_sha(variant.get("text")):
        return []      # his own wording (a template he edited in the app), not Claude's
    chk = variant.get("check") or {}
    if chk.get("verdict") != "PASS":
        return ["%s has no checker PASS: run the separate checker (private rules routine/DM-CHECKER.md) and "
                "record its verdict before it can be ready" % where]
    if chk.get("sha") != text_sha(variant.get("text")):
        return ["%s was edited after its check: send the new text to the checker again" % where]
    return []


# ---------------------------------------------------------------- per-person rules

def rule_not_contacted(lead, ctx, mode="first", new_lead=False):
    # 2026-12-13 audit: the server accepted a message to someone already
    # messaged or on the already-contacted list. Matched by LinkedIn profile
    # slug (X: handle) against dm-sends.json, dm-leads.json and dm-touched.json.
    where = tag(lead)
    out = []
    if mode == "first" and (lead.get("status") in ("sent", "replied") or lead.get("sent_ts")):
        out.append("%s was already sent message one (%s): write a follow-up instead, or nothing" % (
            where, (lead.get("sent_ts") or "")[:10]))
    hit = ctx.messaged_elsewhere(lead)
    if hit:
        out.append("%s was already messaged as %s on %s: drop this draft, one person gets one thread" % (
            where, hit[0], hit[1] or "an earlier day"))
    # The touched list holds everyone contacted outside this sidekick (and every
    # lead sheet row with a sender). A person already on file here is explained
    # by their own record; only a newcomer on the list is someone else's contact.
    if new_lead and not lead.get("free_sheet_row"):
        key = person_key(lead)
        if (key.startswith("li:") and key[3:] in ctx.touched_li) or (key.startswith("x:") and key[2:] in ctx.touched_x):
            out.append("%s is on the already-contacted list (dm-touched.json): drop them from the batch" % where)
    return out


# ---------------------------------------------------------------- batch rules

def rule_opener_spread(batch):
    """batch: [(lead, [variants])]. Counts each person once per opener."""
    # 2026-12-13 (same miss as ten-more b22, where 6 of 20 picks opened with
    # "id"): more than 2 in 10 drafts sharing a first word or first three words
    # reads as one bot. A draft whose first line is the reference message's own
    # first line (fixed wording from the rules) is the operator's words, not a
    # writer habit, so it is not counted.
    n = len(batch)
    if n == 0:
        return []
    allowed = 2 * max(1, int(round(n / 10.0)))
    firsts, threes = {}, {}
    for lead, variants in batch:
        name = first_name(lead)
        f1, f3 = set(), set()
        for v in variants:
            text = str(v.get("text") or "").strip()
            ref = str(v.get("reference") or "").strip()
            if ref and overlap(text.splitlines()[0] if text else "", ref.splitlines()[0]) >= OPENER_TEMPLATE_OVERLAP:
                continue
            w = ["{first}" if name and x == name else x for x in re.findall(r"[a-z0-9{}']+", text.lower())]
            if w:
                f1.add(w[0])
                f3.add(" ".join(w[:3]))
        for k in f1:
            firsts.setdefault(k, []).append(tag(lead))
        for k in f3:
            threes.setdefault(k, []).append(tag(lead))
    out = []
    for kind, groups in (("first word", firsts), ("first three words", threes)):
        for k, who in sorted(groups.items()):
            if len(who) > allowed:
                out.append("%d of %d people's drafts share the %s '%s' (at most %d): open them differently: %s" % (
                    len(who), n, kind, k, allowed, ", ".join(who)))
    return out


# ---------------------------------------------------------------- entry points

def stamp_from_verdicts(leads, verdicts, source):
    """Batch loads: copy the separate checker's verdicts (its own file, a list
    of {id, label, text, verdict, rule, why}) onto the drafts whose text matches
    exactly. A PASS for other wording stamps nothing."""
    got = {(str(v.get("id") or ""), str(v.get("text") or "").strip()): v for v in verdicts if isinstance(v, dict)}
    for lead in leads:
        for f in ("variants", "ask_variants", "followup_variants"):
            for d in lead.get(f) or []:
                if not isinstance(d, dict):
                    continue
                d.pop("check", None)
                v = got.get((str(lead.get("id") or ""), str(d.get("text") or "").strip()))
                if v:
                    d["check"] = {"verdict": "PASS" if str(v.get("verdict") or "").upper() == "PASS" else "FAIL",
                                  "sha": text_sha(d.get("text")), "job": source,
                                  "rule": str(v.get("rule") or ""), "why": str(v.get("why") or "")[:300]}


def gate_written(batch, ctx, mode="first", need_check=False, new_ids=()):
    """batch: [(lead, item)] where item carries variants / ask_variants /
    followup_variants (each {label, text, reference, check?}). Returns problems."""
    problems, spread = [], []
    for lead, item in batch:
        drafts = drafts_of(item)
        if not drafts:
            continue
        for v in drafts:
            problems += rule_no_machine_marks(v.get("text"), tag(lead, v))
            problems += rule_reference(v, lead, ctx)
            if need_check:
                problems += rule_checked(v, lead)
        problems += rule_not_contacted(lead, ctx, mode, new_lead=lead.get("id") in new_ids)
        spread.append((lead, drafts))
    return problems + rule_opener_spread(spread)


def sendable_drafts(lead):
    """What the phone can send for this lead right now."""
    if lead.get("status") == "ready" and (lead.get("kind") or "message") == "message":
        return [v for v in lead.get("variants") or [] if isinstance(v, dict) and str(v.get("text") or "").strip()]
    if lead.get("status") == "sent":
        return [v for v in lead.get("followup_variants") or [] if isinstance(v, dict) and str(v.get("text") or "").strip()]
    return []


def report(ctx):
    """Read-only: every sendable draft on file, run through every rule."""
    rows, by_rule, failing = [], Counter(), set()
    first = [(l, {"variants": sendable_drafts(l)}) for l in ctx.leads
             if l.get("status") == "ready" and sendable_drafts(l)]
    follow = [(l, {"followup_variants": sendable_drafts(l)}) for l in ctx.leads
              if l.get("status") == "sent" and sendable_drafts(l)]
    for mode, batch in (("first", first), ("followup", follow)):
        for lead, item in batch:
            for v in drafts_of(item):
                for p in rule_no_machine_marks(v.get("text"), tag(lead, v)):
                    rows.append(("a dash or curly quote", p)); failing.add(lead["id"])
                for p in rule_reference(v, lead, ctx):
                    rows.append(("reference missing or not real", p)); failing.add(lead["id"])
                for p in rule_checked(v, lead):
                    rows.append(("no separate checker PASS", p)); failing.add(lead["id"])
            for p in rule_not_contacted(lead, ctx, mode):
                rows.append(("already messaged", p)); failing.add(lead["id"])
            # Phone edits are his own words; only the marks rule applies to them.
            if isinstance(lead.get("draft_text"), str):
                for p in rule_no_machine_marks(lead["draft_text"], tag(lead) + " (his edit)"):
                    rows.append(("a dash or curly quote", p)); failing.add(lead["id"])
        # Group by the batch label the leads were loaded or written in.
        groups = {}
        for lead, item in batch:
            groups.setdefault(lead.get("batch") or (lead.get("last_write") or {}).get("job") or "-", []).append(
                (lead, drafts_of(item)))
        for g in groups.values():
            for p in rule_opener_spread(g):
                rows.append(("same opener across a batch", p))
    for r, _ in rows:
        by_rule[r] += 1
    return {"people_with_drafts": len(first) + len(follow), "first_messages": len(first),
            "followups": len(follow), "people_failing": len(failing), "by_rule": dict(by_rule), "rows": rows}


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", help="sidekick data dir")
    ap.add_argument("cmd", choices=["report"])
    ap.add_argument("--all", action="store_true", help="print every problem, not the first 40")
    args = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    from dm_tool import data_dir
    r = report(Context.from_dir(data_dir(args.data)))
    print("REPORT ONLY, nothing changed.")
    print("people with a sendable draft: %d (%d first messages, %d follow-ups); would fail the gate: %d" % (
        r["people_with_drafts"], r["first_messages"], r["followups"], r["people_failing"]))
    for k, v in sorted(r["by_rule"].items(), key=lambda kv: -kv[1]):
        print("  %4d  %s" % (v, k))
    rows = r["rows"] if args.all else r["rows"][:40]
    for rule, p in rows:
        print("  - " + p)
    if len(r["rows"]) > len(rows):
        print("  ... %d more (--all)" % (len(r["rows"]) - len(rows)))


if __name__ == "__main__":
    main()
