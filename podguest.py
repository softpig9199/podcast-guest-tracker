#!/usr/bin/env python3
"""
Podcast Guest Tracker — track people across podcasts, not shows.

Commands:
  podguest add "Elon Musk"       Start tracking a guest
  podguest remove "Elon Musk"    Stop tracking
  podguest list                  Show all tracked guests
  podguest check                 Find new guest appearances
  podguest check --format cron   Cron-friendly output
  podguest config --api-key KEY --api-secret SECRET   Set API credentials
  podguest test                  Verify API connectivity

Data source: Podcast Index API (free key at https://podcastindex.org)
Guest storage: Mnemosyne wiki entities (tags: person + podcast-guest)
Episode tracking: SQLite at ~/.podguest.db
Config: JSON at ~/.podguest.json
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ── Paths ──────────────────────────────────────────────────────────────────
def _get_home():
    """Resolve HOME robustly — cron may strip it, and pwd may be wrong."""
    candidates = [
        os.environ.get("HOME"),
        os.environ.get("HERMES_HOME"),
    ]
    # Try pwd entry (system home dir for this uid)
    try:
        import pwd
        candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        pass
    # Known fallback for this deployment
    candidates.append("/opt/data/home")
    candidates.append(os.path.expanduser("~"))

    # Pick the first candidate that has our config file
    # Config is mandatory for API calls; DB can be empty/recreated
    for home in candidates:
        if not home:
            continue
        cfg = os.path.join(home, ".podguest.json")
        if os.path.exists(cfg):
            return home

    # No config found anywhere — fall back to any candidate with a DB
    for home in candidates:
        if not home:
            continue
        db = os.path.join(home, ".podguest.db")
        if os.path.exists(db):
            return home

    # Nothing found — use the first non-empty candidate
    for home in candidates:
        if home:
            return home
    return os.path.expanduser("~")

_HOME = _get_home()
CONFIG_PATH = os.path.join(_HOME, ".podguest.json")
DB_PATH = os.path.join(_HOME, ".podguest.db")
VAULT_PATH = "/home/hermes/vaults/Mnemosyne"
ENTITIES_DIR = os.path.join(VAULT_PATH, "wiki/entities")
API_BASE = "https://api.podcastindex.org/api/1.0"
USER_AGENT = "PodGuest/1.0"
API_DELAY = 0.6  # seconds between API calls — polite to the free API

# ── Config ─────────────────────────────────────────────────────────────────

def load_config():
    """Load API credentials from config file."""
    if not os.path.exists(CONFIG_PATH):
        return {}
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        print(f"⚠️  Config file corrupt: {e}", file=sys.stderr)
        return {}

def save_config(config):
    """Save API credentials to config file."""
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)
    os.chmod(CONFIG_PATH, 0o600)  # secrets file — owner only

# ── Database (episode tracking only) ──────────────────────────────────────

def get_db():
    """Get a database connection with row factory."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Create episode tracking table if it doesn't exist."""
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS episodes (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            feed_title TEXT NOT NULL,
            guest_name TEXT NOT NULL,
            date_published TEXT,
            link TEXT,
            first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
            notified_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_episodes_guest ON episodes(guest_name);
    """)
    conn.commit()
    conn.close()

# ── Vault-based Guest CRUD ─────────────────────────────────────────────────

def _parse_frontmatter(text):
    """Extract YAML frontmatter as dict."""
    m = re.match(r'^---\s*\n(.*?)\n---', text, re.DOTALL)
    if not m:
        return {}
    fm = {}
    for line in m.group(1).split('\n'):
        kv = re.match(r'^([\w-]+):\s*(.*)', line)
        if kv:
            key = kv.group(1)
            val = kv.group(2).strip()
            if val.startswith('[') and val.endswith(']'):
                # Parse list items — support bare words and "quoted strings"
                inner = val[1:-1]
                items = re.findall(r'"([^"]+)"|([\w.#@/+-]+)', inner)
                fm[key] = [q or b for q, b in items]
            else:
                fm[key] = val
    return fm

def _entity_exists(name):
    """Check if entity file exists for a person."""
    # Try exact match first, then case-insensitive
    path = os.path.join(ENTITIES_DIR, f"{name}.md")
    if os.path.exists(path):
        return path
    # Case-insensitive fallback
    low = name.lower()
    for fname in os.listdir(ENTITIES_DIR):
        if fname.lower() == f"{low}.md":
            return os.path.join(ENTITIES_DIR, fname)
    return None

def _get_entity_tags(name):
    """Get tags from an entity file, or empty list."""
    path = _entity_exists(name)
    if not path:
        return []
    with open(path) as fh:
        fm = _parse_frontmatter(fh.read())
    return fm.get('tags', [])

def _get_excluded_feeds(name):
    """Get list of podcast feed titles to exclude for a guest.
    Reads podcast-exclude-feeds from entity frontmatter."""
    path = _entity_exists(name)
    if not path:
        return set()
    with open(path) as fh:
        fm = _parse_frontmatter(fh.read())
    return set(fm.get('podcast-exclude-feeds', []))

def _add_tag_to_entity(path, tag):
    """Add a tag to entity frontmatter."""
    with open(path) as fh:
        content = fh.read()
    
    fm = _parse_frontmatter(content)
    tags = fm.get('tags', [])
    if tag in tags:
        return False  # already present
    
    # Find the tags line and add the tag
    first_delim = content.index('---')
    end_fm = content.index('\n---', first_delim + 3)
    fm_text = content[first_delim:end_fm]
    
    # Find tags line
    for line in fm_text.split('\n'):
        if line.strip().startswith('tags:'):
            old_line = line
            if old_line.endswith(']'):
                new_line = old_line[:-1] + f', {tag}]'
            else:
                new_line = old_line + f' [{tag}]'
            new_content = content.replace(old_line, new_line, 1)
            with open(path, 'w') as fh:
                fh.write(new_content)
            return True
    
    # No tags line found — add one before closing ---
    new_fm = fm_text + f'\ntags: [{tag}]'
    new_content = new_fm + content[end_fm:]
    with open(path, 'w') as fh:
        fh.write(new_content)
    return True

def _remove_tag_from_entity(path, tag):
    """Remove a tag from entity frontmatter."""
    with open(path) as fh:
        content = fh.read()
    
    fm = _parse_frontmatter(content)
    tags = fm.get('tags', [])
    if tag not in tags:
        return False
    
    # Find the tags line
    first_delim = content.index('---')
    end_fm = content.index('\n---', first_delim + 3)
    fm_text = content[first_delim:end_fm]
    
    for line in fm_text.split('\n'):
        if line.strip().startswith('tags:'):
            old_line = line
            # Remove the tag — handle various bracket formats
            new_line = old_line.replace(f'{tag}, ', '').replace(f', {tag}', '').replace(f'[{tag}]', '[]')
            # Clean up: if empty bracket, just remove the line
            if new_line.strip().endswith('[]'):
                new_content = content.replace('\n' + old_line, '', 1)
            else:
                # Clean up double spaces and trailing commas
                new_line = re.sub(r',\s*,', ',', new_line)
                new_line = re.sub(r'\[,\s+\]', ']', new_line)
                new_content = content.replace(old_line, new_line, 1)
            with open(path, 'w') as fh:
                fh.write(new_content)
            return True
    return False

def add_guest(name):
    """Add a guest by creating/updating a wiki entity with podcast-guest tag."""
    path = _entity_exists(name)
    if path:
        # Entity exists — add podcast-guest tag if missing
        tags = _get_entity_tags(name)
        if 'podcast-guest' in tags:
            print(f"⚠️  Already tracking: {name}")
            return
        _add_tag_to_entity(path, 'podcast-guest')
        print(f"✅ Now tracking (existing entity): {name}")
    else:
        # Create new entity stub
        now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        stub = f"""---
title: {name}
created: {now}
updated: {now}
type: entity
tags: [person, podcast-guest]
sources: [podcast-guest-tracker]
confidence: medium
---

# {name}

## Source
Tracked via [[Podcast Guest Pipeline]].
"""
        path = os.path.join(ENTITIES_DIR, f"{name}.md")
        with open(path, 'w') as fh:
            fh.write(stub)
        print(f"✅ Now tracking (new entity): {name}")

def remove_guest(name):
    """Stop tracking a guest by removing podcast-guest tag."""
    path = _entity_exists(name)
    if not path:
        print(f"⚠️  Not tracking: {name} (no entity found)")
        return

    tags = _get_entity_tags(name)
    if 'podcast-guest' not in tags:
        print(f"⚠️  Not tracking: {name} (no podcast-guest tag)")
        return

    _remove_tag_from_entity(path, 'podcast-guest')
    print(f"❌ Stopped tracking: {name}")

def list_guests():
    """Print all tracked guests from vault."""
    guests = []
    for fname in sorted(os.listdir(ENTITIES_DIR)):
        if not fname.endswith('.md'):
            continue
        path = os.path.join(ENTITIES_DIR, fname)
        with open(path) as fh:
            fm = _parse_frontmatter(fh.read())
        tags = fm.get('tags', [])
        if 'podcast-guest' in tags:
            name = fname.replace('.md', '')
            added = fm.get('created', 'unknown')
            guests.append((name, added[:10]))

    if not guests:
        print("No guests tracked. Use 'podguest add <name>' to start.")
    else:
        for name, added in guests:
            print(f"  👤 {name} (since {added})")

def list_guests_raw():
    """Return list of guest names from vault (falls back to DB if vault unavailable)."""
    try:
        guests = []
        for fname in sorted(os.listdir(ENTITIES_DIR)):
            if not fname.endswith('.md'):
                continue
            path = os.path.join(ENTITIES_DIR, fname)
            with open(path) as fh:
                fm = _parse_frontmatter(fh.read())
            if 'podcast-guest' in fm.get('tags', []):
                guests.append(fname.replace('.md', ''))
        return guests
    except (FileNotFoundError, PermissionError):
        # Vault not accessible (e.g., Docker volume not mounted yet) — fall back to DB
        conn = get_db()
        rows = conn.execute("SELECT name FROM guests ORDER BY name").fetchall()
        conn.close()
        return [r[0] for r in rows]

def has_any_episodes(guest_name):
    """Return True if the guest already has at least one episode in the DB."""
    conn = get_db()
    row = conn.execute(
        "SELECT 1 FROM episodes WHERE guest_name = ? LIMIT 1", (guest_name,)
    ).fetchone()
    conn.close()
    return row is not None

def get_guest_added_at(name):
    """Return the created date from entity frontmatter."""
    path = _entity_exists(name)
    if not path:
        return None
    with open(path) as fh:
        fm = _parse_frontmatter(fh.read())
    created = fm.get('created', '')
    if created:
        return created.replace(' UTC', '').replace('Z', '+00:00')
    return None

def format_episode_date(epoch_ts, date_pretty):
    """Format episode date: prefer datePublishedPretty, fall back to timestamp."""
    if date_pretty:
        return date_pretty
    if epoch_ts and epoch_ts != 0:
        from datetime import datetime
        return datetime.fromtimestamp(int(epoch_ts)).strftime("%b %d, %Y")
    return "?"

def episode_is_after(epoch_ts, added_at_str):
    """
    Return True if the episode was published after the guest was added.
    If we can't determine either date, returns None — caller should decide.
    """
    # Podcast Index uses 0 as "no date" sentinel alongside None
    if epoch_ts is None or epoch_ts == 0 or not added_at_str:
        return None  # indeterminate
    try:
        ep_dt = datetime.fromtimestamp(int(epoch_ts), tz=timezone.utc)
        # Parse added_at which may or may not have timezone
        added_clean = added_at_str.replace("Z", "+00:00")
        added_dt = datetime.fromisoformat(added_clean)
        if added_dt.tzinfo is None:
            added_dt = added_dt.replace(tzinfo=timezone.utc)
        return ep_dt > added_dt
    except (ValueError, OSError):
        return None  # parse error — indeterminate

def appears_as_guest(guest_name, title, description):
    """
    Heuristic: is the person actually a guest, or just mentioned in show notes?

    True if the name appears in the episode title or in the first 400 chars
    of the description (where guests are typically listed). Mentions buried
    deep in show notes (like news roundups) are treated as false positives.
    """
    if not guest_name:
        return False
    # Split on common delimiters — check each part of the name
    name_parts = [guest_name.lower()]
    first_last = guest_name.lower().split()
    if len(first_last) >= 2:
        name_parts.append(first_last[-1].lower())  # last name only

    # Title match is a strong signal
    if title:
        title_lower = title.lower()
        for part in name_parts:
            if part in title_lower:
                return True

    # Early description match
    if description:
        desc_lower = description.lower()[:400]
        for part in name_parts:
            if part in desc_lower:
                return True

    return False

def llm_verify_guest(guest_name, title, description, config):
    """
    Use a cheap LLM to verify whether {guest_name} is actually a guest on
    this episode. Returns True/False/None (None = API call failed).

    Requires ``openrouter_key`` in config. Uses a lightweight model for
    negligible cost (~$0.0001 per check).
    """
    api_key = config.get("openrouter_key", "")
    model = config.get("openrouter_model", "google/gemini-2.5-flash-lite")
    if not api_key:
        return None  # not configured — skip

    prompt = (
        f'Is "{guest_name}" a guest on this podcast episode? '
        f"Answer ONLY YES or NO.\n\n"
        f"Title: {title}\n"
        f"Description: {(description or '')[:800]}"
    )

    body = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": "Answer only YES or NO."},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 5,
        "temperature": 0,
    }).encode()

    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        answer = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        return answer.strip().upper().startswith("YES")
    except Exception as e:
        print(f"  ⚠️  LLM verify failed: {e}", file=sys.stderr)
        return None  # fall back to heuristic

# ── Episode tracking ──────────────────────────────────────────────────────

def is_known_episode(episode_id):
    """Check if we've already seen this episode."""
    conn = get_db()
    row = conn.execute(
        "SELECT 1 FROM episodes WHERE id = ?", (episode_id,)
    ).fetchone()
    conn.close()
    return row is not None

def mark_episode_seen(episode_id, title, feed_title, guest_name,
                      date_published, link, feed_id=None):
    """Record an episode so we don't alert on it again."""
    conn = get_db()
    conn.execute(
        """INSERT OR IGNORE INTO episodes
           (id, title, feed_title, guest_name, date_published, link, feed_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (episode_id, title, feed_title, guest_name, date_published, link, feed_id),
    )
    conn.commit()
    conn.close()

def mark_episode_notified(episode_id):
    """Record that we alerted on this episode."""
    conn = get_db()
    conn.execute(
        "UPDATE episodes SET notified_at = datetime('now') WHERE id = ?",
        (episode_id,),
    )
    conn.commit()
    conn.close()

# ── Podcast Index API ─────────────────────────────────────────────────────

def _api_auth_headers(config):
    """Build the three auth headers for Podcast Index API."""
    api_key = config.get("api_key", "")
    api_secret = config.get("api_secret", "")
    auth_date = str(int(time.time()))
    auth_string = api_key + api_secret + auth_date
    auth_hash = hashlib.sha1(auth_string.encode()).hexdigest()
    return {
        "User-Agent": USER_AGENT,
        "X-Auth-Date": auth_date,
        "X-Auth-Key": api_key,
        "Authorization": auth_hash,
    }

def search_by_person(name, config, max_results=20, retries=3):
    """
    Search Podcast Index for episodes featuring a person.

    Returns parsed JSON dict, or None on failure.
    Retries on 429 (rate limit) with exponential backoff.
    """
    url = f"{API_BASE}/search/byperson?q={urllib.parse.quote(name)}&max={max_results}"

    for attempt in range(retries):
        req = urllib.request.Request(url)
        for key, val in _api_auth_headers(config).items():
            req.add_header(key, val)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = 2 ** attempt  # 1s, 2s, 4s
                print(f"  ⏳ Rate limited, waiting {wait}s...", file=sys.stderr)
                time.sleep(wait)
            elif e.code == 401:
                print(f"  🔒 Auth failed — check your API key/secret",
                      file=sys.stderr)
                return None
            else:
                print(f"  ⚠️  API error {e.code}: {e.reason}", file=sys.stderr)
                return None
        except (urllib.error.URLError, OSError) as e:
            if attempt < retries - 1:
                wait = 2 ** attempt
                print(f"  🔄 Network error, retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
            else:
                print(f"  ❌ Request failed: {e}", file=sys.stderr)
                return None
    return None

# ── Commands ───────────────────────────────────────────────────────────────

def cmd_config(args):
    """Set API credentials."""
    config = load_config()
    config["api_key"] = args.api_key
    config["api_secret"] = args.api_secret
    save_config(config)
    print("✅ API credentials saved to", CONFIG_PATH)

def cmd_test(args):
    """Test API connectivity."""
    config = load_config()
    if not config.get("api_key"):
        print("❌ No API key. Run: podguest config --api-key KEY --api-secret SECRET")
        print("   Get one free at: https://podcastindex.org")
        sys.exit(1)

    # Test with a well-known name
    result = search_by_person("Adam Curry", config, max_results=2)
    if result and result.get("status") == "true":
        items = result.get("items", [])
        print(f"✅ API works! Found {len(items)} episode(s) for 'Adam Curry':")
        for ep in items:
            feed = ep.get("feedTitle", "Unknown")
            title = ep.get("title", "Untitled")
            print(f"  📻 {feed} — {title}")
    else:
        error_detail = ""
        if result:
            error_detail = json.dumps(result, indent=2)
        print(f"❌ API call failed.\n{error_detail}")
        sys.exit(1)

def cmd_check(args):
    """Check all tracked guests for new episode appearances."""
    config = load_config()
    if not config.get("api_key"):
        print("❌ No API key. Run: podguest config --api-key KEY --api-secret SECRET")
        print("   Get one free at: https://podcastindex.org")
        sys.exit(1)

    guests = list_guests_raw()
    if not guests:
        print("No guests tracked. Use 'podguest add <name>' to start.")
        return

    new_episodes = []
    errors = 0

    for i, guest_name in enumerate(guests):
        # Polite delay between API calls (skip first)
        if i > 0:
            time.sleep(API_DELAY)

        if args.format == "human":
            print(f"  🔍 Checking: {guest_name}...", file=sys.stderr)

        guest_added_at = get_guest_added_at(guest_name)
        is_first_check = not has_any_episodes(guest_name)
        result = search_by_person(guest_name, config, max_results=1000)
        if not result or result.get("status") != "true":
            errors += 1
            continue

        # Sort by datePublished descending (newest first), items with no
        # date fall to the bottom so they don't crowd out dated episodes.
        items = result.get("items", [])
        items.sort(
            key=lambda it: it.get("datePublished") or 0,
            reverse=True,
        )

        for item in items:
            ep_id = item.get("id")
            if not ep_id:
                continue

            # Skip excluded podcast feeds for this guest
            # (set podcast-exclude-feeds in entity frontmatter)
            feed_title = item.get("feedTitle", "")
            if feed_title and feed_title in _get_excluded_feeds(guest_name):
                continue

            if not is_known_episode(ep_id):
                ep_date_ts = item.get("datePublished")
                ep_date_pretty = item.get("datePublishedPretty")
                ep_date_formatted = format_episode_date(ep_date_ts, ep_date_pretty)

                ep = {
                    "id": ep_id,
                    "title": item.get("title", "Untitled"),
                    "feed_title": item.get("feedTitle", "Unknown Podcast"),
                    "guest_name": guest_name,
                    "date_published": ep_date_formatted,
                    "link": item.get("link", ""),
                    "feed_id": item.get("feedId"),
                }

                # Always mark as seen so we never re-fetch
                mark_episode_seen(
                    ep_id, ep["title"], ep["feed_title"],
                    guest_name, ep["date_published"], ep["link"],
                    feed_id=ep.get("feed_id"),
                )

                # Only alert if published after guest was added
                after = episode_is_after(ep_date_ts, guest_added_at)
                should_alert = False
                if after is True:
                    should_alert = True
                elif after is None:
                    # Indeterminate date — alert on daily checks (probably
                    # new), silently seed on first-time backfill (probably
                    # old back-catalog the API never dated).
                    if not is_first_check:
                        should_alert = True

                # Proximity is a strong signal but NOT a hard gate.
                # Some shows have generic descriptions that never name
                # guests (e.g. "4 Guys Talking About AI"). LLM verification
                # runs on ALL date-passing episodes to catch those.
                if should_alert:
                    prox_ok = appears_as_guest(
                        guest_name, ep["title"], item.get("description", "")
                    )
                    llm_result = llm_verify_guest(
                        guest_name, ep["title"],
                        item.get("description", ""), config,
                    )
                    if prox_ok:
                        # Proximity passed — LLM can still reject
                        if llm_result is False:
                            should_alert = False
                    else:
                        # Proximity failed — require at least the last name
                        # to appear somewhere before letting LLM rescue.
                        # First-name-only matches (e.g. "Steph" → "Steph Ango")
                        # are too weak and produce false positives.
                        if llm_result is True:
                            first_last = guest_name.lower().split()
                            if len(first_last) >= 2:
                                last_name = first_last[-1]
                                desc_text = (item.get("description", "") or "").lower()
                                title_text = (ep["title"] or "").lower()
                                if last_name in title_text or last_name in desc_text[:800]:
                                    pass  # LLM + last name match → keep alert
                                else:
                                    should_alert = False  # first-name-only, reject
                            else:
                                pass  # single-name guest, trust LLM
                        else:
                            should_alert = False  # LLM agrees or N/A

                if should_alert:
                    new_episodes.append(ep)
                    # Mark as notified so the dump can distinguish confirmed
                    # appearances from silently-seeded back-catalog.
                    mark_episode_notified(ep_id)

    # ── Output results ─────────────────────────────────────────────────

    if new_episodes:
        if args.format == "cron":
            # Cron-friendly compact format
            print(f"🔔 {len(new_episodes)} new podcast appearance(s):")
            for ep in new_episodes:
                date_str = ep['date_published'] or "?"
                print(
                    f"• **{ep['guest_name']}** on "
                    f"**{ep['feed_title']}** — "
                    f"_{ep['title']}_ "
                    f"({date_str})"
                )
                link = ep.get("link") or (
                    f"https://podcastindex.org/podcast/{ep['feed_id']}"
                    if ep.get("feed_id") else ""
                )
                if link:
                    print(f"  {link}")
        else:
            # Human-friendly detailed format
            print(f"\n🔔 {len(new_episodes)} new guest appearance(s):\n")
            for ep in new_episodes:
                print(f"  👤 {ep['guest_name']}")
                print(f"  📻 {ep['feed_title']}")
                print(f"  🎙️  {ep['title']}")
                print(f"  📅 {ep['date_published']}")
                link = ep.get("link") or (
                    f"https://podcastindex.org/podcast/{ep['feed_id']}"
                    if ep.get("feed_id") else ""
                )
                if link:
                    print(f"  🔗 {link}")
                print()
    else:
        if args.format == "cron":
            status = f" ({errors} errors)" if errors else ""
            print(f"📭 No new appearances today (checked {len(guests)} guests{status}).")
        else:
            status = f" ({errors} errors)" if errors else ""
            print(f"✅ No new appearances found for {len(guests)} guest(s){status}.")

# ── Main ───────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Podcast Guest Tracker — track people across podcasts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  podguest add "John Carmack"
  podguest list
  podguest check
  podguest check --format cron
  podguest config --api-key YOUR_KEY --api-secret YOUR_SECRET
""",
    )
    sub = parser.add_subparsers(dest="command")

    # config
    p = sub.add_parser("config", help="Set Podcast Index API credentials")
    p.add_argument("--api-key", required=True, help="Your Podcast Index API key")
    p.add_argument("--api-secret", required=True, help="Your Podcast Index API secret")
    p.set_defaults(func=cmd_config)

    # add
    p = sub.add_parser("add", help="Add a guest to track")
    p.add_argument("name", help="Guest name to track")
    p.set_defaults(func=lambda a: add_guest(a.name))

    # remove
    p = sub.add_parser("remove", help="Remove a tracked guest")
    p.add_argument("name", help="Guest name to stop tracking")
    p.set_defaults(func=lambda a: remove_guest(a.name))

    # list
    p = sub.add_parser("list", help="List all tracked guests")
    p.set_defaults(func=lambda a: list_guests())

    # check
    p = sub.add_parser("check", help="Check for new guest appearances")
    p.add_argument(
        "--format", choices=["human", "cron"], default="human",
        help="Output format: human (detailed) or cron (compact, silent when empty)",
    )
    p.set_defaults(func=cmd_check)

    # test
    p = sub.add_parser("test", help="Test API connectivity")
    p.set_defaults(func=cmd_test)

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Ensure DB exists before any command
    init_db()

    args.func(args)


if __name__ == "__main__":
    main()