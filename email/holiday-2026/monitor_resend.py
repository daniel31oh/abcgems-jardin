#!/usr/bin/env python3
"""Monitor the Holiday 2026 broadcast in Resend and keep the "active" list clean.

Rules (agreed with the list owner):
  * Hard bounce (address does not exist)  -> remove the contact from the "active" segment.
  * Spam complaint ("Report spam")         -> set the contact to unsubscribed AND remove it
                                              from the "active" segment.
  * Soft bounce / delivery delayed         -> report only; the contact stays on the list.

Usage:
  python3 monitor_resend.py            # dry run: report only, change nothing
  python3 monitor_resend.py --apply    # apply the rules above

The Resend API key is never read from this file or the environment: in the
Claude Code environment the network proxy adds it to requests to api.resend.com.
Elsewhere, set RESEND_API_KEY and it is sent as a Bearer token.
Output masks email addresses so the log can be shared safely.
"""
import json
import os
import subprocess
import sys
import time

API = "https://api.resend.com"
SEGMENT_ID = "299bc67d-4825-4a57-a706-4eda479b3127"      # "active"
BROADCAST_ID = "57e59f76-889a-4bf0-a07e-19337aed568c"
SUBJECT = "Season's Greetings from ABC Gems"
SENT_AFTER = "2026-12-16 17:00"                            # UTC, just before the send
KEY = os.environ.get("RESEND_API_KEY", "proxy-injected")


def call(method, path, body=None):
    for attempt in range(8):
        args = ["curl", "-s", "-w", "\n%{http_code}", "-X", method, API + path,
                "-H", f"Authorization: Bearer {KEY}", "-H", "Content-Type: application/json"]
        if body is not None:
            args += ["-d", json.dumps(body)]
        out = subprocess.run(args, capture_output=True, text=True).stdout
        text, _, code = out.rpartition("\n")
        if code == "429":
            time.sleep(2 * (attempt + 1))
            continue
        time.sleep(0.55)  # stay under Resend's request-rate limit
        try:
            return code, json.loads(text) if text else {}
        except json.JSONDecodeError:
            return code, {"raw": text}
    return "429", {}


def paged(path):
    items, after = [], None
    sep = "&" if "?" in path else "?"
    while True:
        code, d = call("GET", path + sep + "limit=100" + (f"&after={after}" if after else ""))
        if "data" not in d:
            print("  ! could not read", path, code, str(d)[:200])
            return items
        items += d["data"]
        if not d.get("has_more") or not d["data"]:
            return items
        after = d["data"][-1]["id"]


def mask(email):
    local, _, domain = email.partition("@")
    return (local[:2] + "***@" + domain) if domain else "***"


def main(apply):
    code, bc = call("GET", f"/broadcasts/{BROADCAST_ID}")
    print(f"Broadcast: {bc.get('status')}  scheduled {bc.get('scheduled_at')}  sent {bc.get('sent_at')}")

    contacts = paged(f"/contacts?segment_id={SEGMENT_ID}")
    by_email = {c["email"].lower(): c for c in contacts}
    print(f"'active' list: {len(contacts)} contacts")

    emails = [e for e in paged("/emails")
              if e.get("subject") == SUBJECT and (e.get("created_at") or "") >= SENT_AFTER]
    counts = {}
    for e in emails:
        counts[e.get("last_event")] = counts.get(e.get("last_event"), 0) + 1
    print(f"Broadcast emails found: {len(emails)}  by status: {counts}")

    # Resend adds hard bounces and complaints to the account suppression list.
    suppressed = {}
    for s in paged("/suppressions"):
        addr = (s.get("email") or s.get("address") or "").lower()
        reason = (s.get("reason") or s.get("type") or s.get("origin") or "").lower()
        if addr:
            suppressed[addr] = reason

    def recipients(e):
        to = e.get("to") or []
        return [to] if isinstance(to, str) else to

    hard, complaints, soft = set(), set(), set()
    for e in emails:
        ev = e.get("last_event")
        for addr in map(str.lower, recipients(e)):
            if ev == "complained":
                complaints.add(addr)
            elif ev == "bounced":  # Resend reports temporary failures as delivery_delayed
                hard.add(addr)
            elif ev in ("delivery_delayed", "failed"):
                soft.add(addr)
    for addr, reason in suppressed.items():
        if addr in by_email:
            (complaints if "complain" in reason or "spam" in reason else hard).add(addr)
    hard -= complaints

    sent = max(len(emails), 1)
    print(f"Hard bounces: {len(hard)} ({100*len(hard)/sent:.1f}%)   "
          f"Complaints: {len(complaints)} ({100*len(complaints)/sent:.2f}%)   "
          f"Soft/delayed: {len(soft)}")
    for addr in sorted(soft):
        print("  soft/delayed (kept):", mask(addr))

    actions = 0
    for addr in sorted(hard | complaints):
        c = by_email.get(addr)
        if not c:
            continue  # already removed on an earlier run
        why = "complaint" if addr in complaints else "hard bounce"
        print(f"  {'REMOVE' if apply else 'would remove'} ({why}):", mask(addr))
        if apply:
            if addr in complaints:
                call("PATCH", f"/contacts/{c['id']}", {"unsubscribed": True})
            call("DELETE", f"/contacts/{c['id']}/segments/{SEGMENT_ID}")
        actions += 1
    print(f"{'Applied' if apply else 'Pending'} list changes: {actions}")


if __name__ == "__main__":
    main("--apply" in sys.argv)
