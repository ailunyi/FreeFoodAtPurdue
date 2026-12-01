# Backend

FastAPI server and source pollers. This is where events get collected, parsed, stored, and served.

## Requirements

- Python 3.12 or newer
- An OpenAI API key (used for event extraction, classification, and building-name embeddings)
- A GroupMe access token, if you want to run the GroupMe poller

## Setup

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

| Variable | Required | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | yes | OpenAI API key for extraction and embeddings |
| `OPENAI_MODEL` | no | Model for extraction and classification, default `gpt-5.4-mini` |
| `OPENAI_EMBED_MODEL` | no | Model for building-name embeddings, default `text-embedding-3-small`. Changing it requires `python build_embeddings.py` |
| `GROUPME_TOKEN` | for the poller | GroupMe user API token |
| `GROUPME_GROUP_ID` | for the poller | The group to watch |
| `TEST_GROUP_ID` | no | Optional second group treated as test data |
| `INGEST_API_KEY` | for ingest | Shared secret for `POST /events/ingest_instagram` |
| `POLL_SECONDS` | no | GroupMe poll interval, default 5 |
| `BOILERLINK_POLL_SECONDS` | no | BoilerLink poll interval, default 300 |
| `LLM_QUOTA_COOLDOWN_SECONDS` | no | Pause after a rate-limit or quota error, default 600 |
| `SUBMIT_RATE_LIMIT_PER_MIN` | no | Per-IP limit on `POST /events/submit`, default 5 |
| `VOTE_RATE_LIMIT_PER_MIN` | no | Per-IP limit on vote endpoints, default 30 |
| `CORS_ALLOW_ORIGINS` | no | Comma-separated browser origins allowed to call the API, default `*` |
| `FOOD_EVENTS_DB_PATH` | no | Override the events database location |
| `MESSAGES_DB_PATH` | no | Override the messages database location |

## One-time data bootstrap

The server needs a catalog of campus buildings before it will start.

```bash
python "building locations/import_buildings.py"   # builds buildings.db from the JSON data
python build_embeddings.py                        # embeds building names for fuzzy matching
```

The embeddings file (`building_embeddings.npz`) is generated locally and not checked in. If you change the building catalog, run `build_embeddings.py` again; it only re-embeds what changed.

## Running

The API on its own:

```bash
uvicorn api:app --host 0.0.0.0 --port 8000
```

Behind a reverse proxy, add `--proxy-headers --forwarded-allow-ips=<proxy address>` so rate limiting sees the real client IP. The API ignores `X-Forwarded-For` on its own, since clients can set it to anything.

The GroupMe poller (also starts the BoilerLink poller in a background thread):

```bash
python backend.py
```

The Instagram poller is separate and optional: `python instagram_poller.py`.

## API overview

| Endpoint | Method | Description |
|---|---|---|
| `/food_events` | GET | Active events; `include_expired` and `include_testing` flags |
| `/buildings` | GET | Campus building catalog; supports `q`, `key_only`, `map_only` |
| `/buildings/with_events` | GET | Only buildings that currently have events |
| `/buildings/at_point` | GET | Which building a coordinate falls in or near |
| `/events/submit` | POST | User-submitted sighting from the report form; stored as entered, no AI (see below) |
| `/events/{id}/going` | POST | Toggle an "I'm going" vote |
| `/events/{id}/gone` | POST | Toggle a "food's gone" flag |
| `/events/{id}/activity` | GET | Edit and merge history for an event, oldest first |
| `/events/ingest_instagram` | POST | Bulk ingest, requires the `INGEST_API_KEY` bearer token |
| `/dining/{abbr}` | GET | Dining court menu for today, proxied from Purdue's menu API |
| `/otg/{abbr}` | GET | On-the-GO location menu for today |
| `/dining/rankings` | GET | Today's dining court upvote leaderboard; pass `user_id` to see your own votes |
| `/dining/{abbr}/vote` | POST | Toggle today's upvote for a dining court |
| `/health` | GET | Liveness check that also touches the database |

### Submitting a sighting

`POST /events/submit` takes the report form's fields and stores them as entered. No model is called, so the same input always produces the same event.

| Field | Required | Notes |
|---|---|---|
| `name` | yes | Up to 120 characters |
| `food_type` | yes | Up to 80 characters |
| `building_abbr` | one of these | Must match a building in the catalog (case-insensitive) |
| `lat`, `lng` | one of these | A dropped pin; resolved to the building footprint it falls in or is near |
| `outside_building` | no | With `building_abbr` and a pin, stores "Outside <building>" at the pin's coordinates |
| `room` | no | Up to 60 characters |
| `starts_at` | no | ISO 8601; defaults to now. Times without an offset are read as campus time (America/Indiana/Indianapolis) |
| `expires_at` | no | ISO 8601; defaults to 3 hours after `starts_at`. Must be after `starts_at` and in the future |
| `description` | no | Up to 1000 characters |

Submissions are rate limited per IP. The Instagram ingest endpoint still calls the model and enforces size limits on text and images, so a public deployment does not turn into an open model proxy.

## Tests

```bash
pip install -r requirements-dev.txt
pytest tests
```

The tests create their own throwaway SQLite databases and stub out the model, so they run without any keys or network access.
