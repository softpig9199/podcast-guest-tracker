#!/usr/bin/env python3
"""Dump podcast-guest-tracker data as a structured JSON file for Obsidian sync.

Distinguishes between LLM-confirmed appearances and silently-seeded back-catalog.
"""

import json
import os
import sqlite3
from datetime import datetime, timezone

# ── Paths (same resolution as podguest.py) ──────────────────────────────
def _get_home():
    candidates = [
        os.environ.get("HOME"),
        os.environ.get("HERMES_HOME"),
    ]
    try:
        import pwd
        candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        pass
    candidates.append("/opt/data/home")
    candidates.append(os.path.expanduser("~"))
    for home in candidates:
        if not home:
            continue
        cfg = os.path.join(home, ".podguest.json")
        if os.path.exists(cfg):
            return home
    return "/opt/data/home"

HOME = _get_home()
DB_PATH = os.path.join(HOME, ".podguest.db")
VAULT_PATH = os.environ.get("VAULT_PATH", "/home/hermes/vaults/Mnemosyne")
OUTPUT_PATH = os.path.join(VAULT_PATH, "sources", "podcast-guest-data.json")

# ── Query ───────────────────────────────────────────────────────────────
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

# Guests with stats
guests = []
for row in db.execute("""
    SELECT g.name, g.added_at, g.notes,
           COUNT(e.id) as total_episodes,
           SUM(CASE WHEN e.notified_at IS NOT NULL THEN 1 ELSE 0 END) as confirmed_episodes,
           MAX(e.date_published) as latest_ep_date,
           MAX(e.first_seen_at) as last_seen
    FROM guests g
    LEFT JOIN episodes e ON e.guest_name = g.name
    GROUP BY g.name
    ORDER BY g.name
"""):
    d = dict(row)
    # Find the most recent CONFIRMED episode
    recent = db.execute("""
        SELECT title, feed_title, date_published, link
        FROM episodes
        WHERE guest_name = ? AND notified_at IS NOT NULL
        ORDER BY first_seen_at DESC LIMIT 1
    """, (d['name'],)).fetchone()
    guests.append({
        "name": d["name"],
        "added_at": d["added_at"],
        "total_episodes": d["total_episodes"],
        "confirmed_episodes": d["confirmed_episodes"],
        "latest_episode_date": d["latest_ep_date"],
        "most_recent_confirmed": {
            "title": recent["title"] if recent else None,
            "podcast": recent["feed_title"] if recent else None,
            "date": recent["date_published"] if recent else None,
            "link": recent["link"] if recent else None,
        } if recent else None,
    })

# Recent episodes (last 50) with confirmed flag
recent_episodes = []
for row in db.execute("""
    SELECT guest_name, title, feed_title, date_published, link, first_seen_at,
           CASE WHEN notified_at IS NOT NULL THEN 1 ELSE 0 END as confirmed
    FROM episodes
    ORDER BY first_seen_at DESC
    LIMIT 50
"""):
    recent_episodes.append(dict(row))

# All confirmed episodes (for a filtered feed)
confirmed_episodes = []
for row in db.execute("""
    SELECT guest_name, title, feed_title, date_published, link, first_seen_at, notified_at
    FROM episodes
    WHERE notified_at IS NOT NULL
    ORDER BY first_seen_at DESC
"""):
    confirmed_episodes.append(dict(row))

db.close()

# ── Output ──────────────────────────────────────────────────────────────
total_confirmed = sum(g["confirmed_episodes"] for g in guests)
total_all = sum(g["total_episodes"] for g in guests)

output = {
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "total_guests": len(guests),
    "total_episodes": total_all,
    "confirmed_episodes": total_confirmed,
    "guests": guests,
    "recent_episodes": recent_episodes,
    "confirmed_episodes_list": confirmed_episodes,
}

try:
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f"✅ Dumped {len(guests)} guests, {total_confirmed}/{total_all} confirmed → {OUTPUT_PATH}")
except (FileNotFoundError, PermissionError) as e:
    print(f"⚠️  Skipping vault dump — {VAULT_PATH} not accessible: {e}")
