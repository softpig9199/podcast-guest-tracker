# Podcast Guest Tracker

Track people across podcasts, not shows. Queries the [Podcast Index API](https://podcastindex.org) to find episodes featuring tracked guests, stores results in SQLite, and delivers alerts.

## How It Works

1. **Guest list** lives in wiki entity files with a `podcast-guest` tag
2. **Daily check** queries Podcast Index `/search/byperson` for each guest
3. **Alert logic** filters by publish date, proximity heuristics, and optional LLM verification
4. **Output** dumps structured JSON for Obsidian/Dataview querying

## Files

| File | Purpose |
|------|---------|
| `podguest.py` | Main CLI — add/remove guests, check for appearances |
| `podguest-dump.py` | Export DB to structured JSON for external tooling |
| `podguest-check.sh` | Cron wrapper — runs check + dump in sequence |

## Setup

### 1. Get a Podcast Index API key

Free at [podcastindex.org](https://podcastindex.org). You'll get an API key and secret.

### 2. Configure credentials

```bash
python3 podguest.py config --api-key YOUR_KEY --api-secret YOUR_SECRET
```

This stores credentials in `~/.podguest.json` (chmod 600).

### 3. Add guests to track

```bash
python3 podguest.py add "Jane Doe"
```

This creates wiki entity files with a `podcast-guest` tag. If the entity already exists, it adds the tag.

### 4. Run a check

```bash
# Human-readable output
python3 podguest.py check

# Cron-friendly (silent when no new appearances)
python3 podguest.py check --format cron

# Full wrapper (check + dump)
bash podguest-check.sh
```

## Cron Setup (Hermes Agent)

The cron job runs daily at 09:00 UTC as a `no_agent` script job:

- **Script:** `podguest-check.sh`
- **Schedule:** `0 9 * * *`
- **Delivery:** `discord:#podcasts`

The script is silent when no new appearances are found (empty stdout = no Discord message).

## Database Schema

```sql
CREATE TABLE episodes (
    id INTEGER PRIMARY KEY,      -- Podcast Index episode ID
    title TEXT NOT NULL,
    feed_title TEXT NOT NULL,
    guest_name TEXT NOT NULL,
    date_published TEXT,
    link TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    notified_at TEXT              -- NULL = seeded, not alerted
);
```

## Alert Logic

1. Query Podcast Index for each tracked guest
2. Skip episodes already in the DB
3. Filter by publish date (only alert if published after guest was added)
4. Proximity check: guest name must appear in title or first 400 chars of description
5. Optional LLM verification (OpenRouter) for edge cases
6. Feed exclusion via entity frontmatter `podcast-exclude-feeds`

## Resilience

- **Vault-filesystem → DB fallback:** If the Obsidian vault isn't mounted (Docker volume timing), guest list falls back to SQLite `guests` table
- **API rate limiting:** 0.6s delay between calls, exponential backoff on HTTP 429
- **Excluded feeds:** Guests can exclude specific podcasts in their entity frontmatter

## Requirements

- Python 3.8+ (stdlib only — no pip installs)
- Podcast Index API key (free)

## License

MIT
