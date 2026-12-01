import datetime
import json
import logging
import os
import secrets
import time
import uuid
from collections import defaultdict, deque
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

import requests as http_requests
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

INGEST_API_KEY = os.getenv("INGEST_API_KEY", "")


def _require_ingest_key(authorization: str = Header(...)):
    """Validate Bearer token for ingest endpoints."""
    if not INGEST_API_KEY:
        raise HTTPException(status_code=503, detail="INGEST_API_KEY not configured")
    if not secrets.compare_digest(authorization, f"Bearer {INGEST_API_KEY}"):
        raise HTTPException(status_code=401, detail="Invalid API key")


# ── Per-IP rate limiting (in-process; this API runs as a single instance) ──

_RATE_BUCKETS: dict[str, deque] = defaultdict(deque)
_RATE_WINDOW_SECONDS = 60.0
SUBMIT_RATE_LIMIT = int(os.getenv("SUBMIT_RATE_LIMIT_PER_MIN", "5"))
VOTE_RATE_LIMIT = int(os.getenv("VOTE_RATE_LIMIT_PER_MIN", "30"))


def _client_ip(request: Request) -> str:
    # Deliberately ignores X-Forwarded-For, which any client can set. Behind a
    # reverse proxy, run uvicorn with --proxy-headers --forwarded-allow-ips=<proxy>
    # so request.client is the real client address.
    return request.client.host if request.client else "unknown"


def _rate_limit(request: Request, limit: int, scope: str) -> None:
    now = time.monotonic()
    key = f"{scope}:{_client_ip(request)}"
    bucket = _RATE_BUCKETS[key]
    while bucket and now - bucket[0] > _RATE_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="Too many requests — please slow down")
    bucket.append(now)
    if len(_RATE_BUCKETS) > 10_000:
        for k in [k for k, b in _RATE_BUCKETS.items() if not b]:
            del _RATE_BUCKETS[k]


def submit_rate_limit(request: Request) -> None:
    _rate_limit(request, SUBMIT_RATE_LIMIT, "submit")


def vote_rate_limit(request: Request) -> None:
    _rate_limit(request, VOTE_RATE_LIMIT, "vote")


# ── Input size caps for Instagram ingest, enforced before any Gemini call ──

MAX_TEXT_CHARS = 4_000
MAX_IMAGE_B64_CHARS = 8_000_000  # ~6 MB decoded
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}


def _check_submission_limits(text: Optional[str], image_base64: Optional[str], image_mime: Optional[str]) -> None:
    if text and len(text) > MAX_TEXT_CHARS:
        raise HTTPException(status_code=413, detail=f"Text too long (max {MAX_TEXT_CHARS} characters)")
    if image_base64 and len(image_base64) > MAX_IMAGE_B64_CHARS:
        raise HTTPException(status_code=413, detail="Image too large")
    if image_base64 and image_mime and image_mime not in ALLOWED_IMAGE_MIMES:
        raise HTTPException(status_code=422, detail=f"Unsupported image type: {image_mime}")



from database import init_db, get_active_events, get_campus_buildings, get_buildings_for_events, increment_going, increment_gone, insert_event, insert_message, building_at_point, load_buildings_from_db, get_conn, get_event_activity, toggle_dining_vote, get_dining_rankings
from boilerlink_poller import fetch_boilerlink_events
from backend import _init_shared_resources, EXTRACTION_PROMPT, _parse_gemini_response, send_groupme_message, APP_MESSAGE_MARKER

app = FastAPI(title="Food at Purdue API")

# Comma-separated list of browser origins allowed to call the API. Defaults to
# "*" for local development; set it to your site's origin(s) in production.
CORS_ALLOW_ORIGINS = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "*").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
    allow_credentials=False,
)
init_db()
_init_shared_resources()

# Map building abbreviation → HFS dining location name
DINING_COURTS = {
    "ERHT": "Earhart",
    "FORD": "Ford",
    "HILL": "Hillenbrand",
    "WDCT": "Wiley",
    "WDC":  "Windsor",
}

ON_THE_GO = {
    "EOTG": "Earhart On-the-GO!",
    "FOTG": "Ford On-the-GO!",
    "LWSN": "Lawson On-the-GO!",
    "WOTG": "Windsor On-the-GO!",
}

# Map OTG abbreviation to HFS API location name
OTG_HFS_NAMES = {
    "EOTG": "Earhart%20On-the-GO!",
    "FOTG": "Ford%20On-the-GO!",
    "LWSN": "Lawson%20On-the-GO!",
    "WOTG": "Windsor%20On-the-GO!",
}

# Simple in-memory cache keyed by "location:date"
_dining_cache: dict = {}


def _dining_cache_put(cache_key: str, result: dict, today: str) -> None:
    """Cache today's menu, evicting entries from previous days so the cache stays bounded."""
    for k in [k for k in _dining_cache if not k.endswith(f":{today}")]:
        del _dining_cache[k]
    _dining_cache[cache_key] = result


@app.get("/health")
def health():
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"db unhealthy: {e}")
    return {"status": "ok"}


@app.get("/food_events")
def food_events(include_expired: bool = Query(default=False), include_testing: bool = Query(default=False)):
    all_events = get_active_events()
    # Parse JSON string columns into objects
    for e in all_events:
        for col in ("dietary_info", "event_categories"):
            raw = e.get(col)
            if isinstance(raw, str):
                try:
                    e[col] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    pass
    if not include_testing:
        all_events = [e for e in all_events if not e.get("is_testing")]
    if include_expired:
        return all_events
    return [e for e in all_events if e["is_active"]]


@app.get("/buildings")
def buildings(
    key_only: bool = Query(default=False),
    map_only: bool = Query(default=False, description="Only return buildings with show_on_map=1 (ArcGIS campus footprints; excludes Google Places)"),
    q: Optional[str] = Query(default=None, description="Filter by abbreviation, name, or any alias (case-insensitive)"),
):
    return get_campus_buildings(key_only=key_only, map_only=map_only, q=q)


@app.get("/buildings/with_events")
def buildings_with_events():
    return get_buildings_for_events()


@app.get("/buildings/at_point")
def buildings_at_point(
    lat: float = Query(...),
    lng: float = Query(...),
    max_distance: float = Query(default=50.0, ge=0, le=500, description="Max distance in metres for 'outside' detection"),
):
    """Return the building at the given lat/lng, or the nearest one within max_distance."""
    result = building_at_point(lat, lng, max_distance_m=max_distance)
    if not result:
        return {"building": None}
    return {
        "building": result["full_name"],
        "abbr": result["abbr"],
        "lat": result["lat"],
        "lng": result["lng"],
        "inside": result["inside"],
    }


# Times without an offset are read as campus-local time.
LOCAL_TZ = ZoneInfo("America/Indiana/Indianapolis")

# Matches the active-window rule for events with no end time (database.get_active_events).
DEFAULT_EVENT_HOURS = 3
MAX_SUBMIT_LEAD_DAYS = 14


class SpotSubmission(BaseModel):
    """A sighting from the report form. Every field is taken as entered; nothing is inferred."""
    model_config = ConfigDict(str_strip_whitespace=True)

    name:             str                         = Field(min_length=1, max_length=120)
    food_type:        str                         = Field(min_length=1, max_length=80)
    building_abbr:    Optional[str]               = Field(default=None, max_length=16)
    room:             Optional[str]               = Field(default=None, max_length=60)
    lat:              Optional[float]             = Field(default=None, ge=-90, le=90)
    lng:              Optional[float]             = Field(default=None, ge=-180, le=180)
    outside_building: bool                        = False
    starts_at:        Optional[datetime.datetime] = None  # defaults to now
    expires_at:       Optional[datetime.datetime] = None  # defaults to starts_at + DEFAULT_EVENT_HOURS
    description:      Optional[str]               = Field(default=None, max_length=1000)
    is_testing:       bool                        = False  # true when submitted from frontend dev mode


def _to_local(dt: datetime.datetime) -> datetime.datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(LOCAL_TZ).replace(microsecond=0)


def _fmt_local(dt: datetime.datetime) -> str:
    return f"{dt:%a %b} {dt.day}, {dt.hour % 12 or 12}:{dt:%M %p}"


def _resolve_submission_location(body: SpotSubmission):
    """Return (full_name, abbr, lat, lng, name_confidence) for a submission.

    A picked building wins; otherwise the dropped pin is looked up against
    building footprints. Without either, the submission is rejected.
    """
    has_pin = body.lat is not None and body.lng is not None
    if body.building_abbr:
        abbr = body.building_abbr.upper()
        bldg = load_buildings_from_db().get(abbr)
        if not bldg:
            raise HTTPException(status_code=422, detail=f"Unknown building: {body.building_abbr}")
        if body.outside_building and has_pin:
            # Use the actual drop point, not the building centroid
            return f"Outside {bldg['full_name']}", abbr, body.lat, body.lng, 1.0
        return bldg["full_name"], abbr, bldg["lat"], bldg["lng"], 1.0

    if has_pin:
        geo = building_at_point(body.lat, body.lng)
        if not geo:
            return None, None, body.lat, body.lng, 0.0
        if geo["inside"]:
            return geo["full_name"], geo["abbr"], geo["lat"], geo["lng"], 0.9
        return f"Outside {geo['full_name']}", geo["abbr"], body.lat, body.lng, 0.9

    raise HTTPException(status_code=422, detail="Pick a building or drop a pin on the map")


@app.post("/events/submit")
def submit_event(body: SpotSubmission, _rl: None = Depends(submit_rate_limit)):
    now = datetime.datetime.now(LOCAL_TZ).replace(microsecond=0)
    starts = _to_local(body.starts_at) if body.starts_at else now
    expires = (_to_local(body.expires_at) if body.expires_at
               else starts + datetime.timedelta(hours=DEFAULT_EVENT_HOURS))
    if expires <= starts:
        raise HTTPException(status_code=422, detail="End time must be after the start time")
    if expires <= now:
        raise HTTPException(status_code=422, detail="That end time has already passed")
    if starts > now + datetime.timedelta(days=MAX_SUBMIT_LEAD_DAYS):
        raise HTTPException(status_code=422, detail=f"Start time must be within {MAX_SUBMIT_LEAD_DAYS} days")

    full_name, abbr, lat, lng, name_conf = _resolve_submission_location(body)
    room = body.room or None
    description = body.description or None

    message_id = f"user_{uuid.uuid4().hex}"
    insert_event(
        message_id       = message_id,
        building         = full_name,
        building_abbr    = abbr,
        room             = room,
        food_type        = body.food_type,
        name             = body.name,
        description      = description,
        starts_at        = starts.isoformat(),
        expires_at       = expires.isoformat(),
        confidence       = 1.0,
        lat              = lat,
        lng              = lng,
        is_free          = True,
        is_testing       = body.is_testing,
        source           = "user",
        name_confidence  = name_conf,
    )

    # Notify the test GroupMe group
    test_group_id = os.getenv("TEST_GROUP_ID", "").strip()
    groupme_token = os.getenv("GROUPME_TOKEN", "").strip()
    if test_group_id and groupme_token:
        lines = [APP_MESSAGE_MARKER, f"📌 {body.name}"]
        if full_name:
            lines.append(f"🏛 {full_name}, Room {room}" if room else f"🏛 {full_name}")
        lines.append(f"🍽 {body.food_type}")
        if description:
            lines.append(f"📝 {description}")
        lines.append(f"🕐 Starts: {_fmt_local(starts)}")
        lines.append(f"⏰ Until: {_fmt_local(expires)}")
        try:
            msg_text = "\n".join(lines)
            send_groupme_message(groupme_token, test_group_id, msg_text)
            insert_message(
                message_id=f"app_{message_id}",
                group_id=test_group_id,
                sender_id="app",
                sender_name="Food at Purdue App",
                text=msg_text,
                image_url=None,
                sent_at=datetime.datetime.utcnow().isoformat(),
            )
        except Exception as e:
            log.warning("Failed to send GroupMe notification: %s", e)

    return {
        "status":          "ok",
        "building":        full_name,
        "abbr":            abbr,
        "lat":             lat,
        "lng":             lng,
        "name":            body.name,
        "description":     description,
        "foodType":        body.food_type,
        "startsAt":        starts.isoformat(),
        "expiresAt":       expires.isoformat(),
        "isFree":          True,
        "name_confidence": name_conf,
    }


class VoteBody(BaseModel):
    user_id: Optional[str] = None


@app.post("/events/{event_id}/going")
def event_going(event_id: int, body: VoteBody = VoteBody(), _rl: None = Depends(vote_rate_limit)):
    new_count, is_active = increment_going(event_id, body.user_id)
    return {"going_count": new_count, "active": is_active}


@app.post("/events/{event_id}/gone")
def event_gone(event_id: int, body: VoteBody = VoteBody(), _rl: None = Depends(vote_rate_limit)):
    new_count, is_active = increment_gone(event_id, body.user_id)
    return {"gone_count": new_count, "active": is_active}


@app.get("/events/{event_id}/activity")
def event_activity(event_id: int):
    """Activity log for an event — field-level edits and source merges,
    oldest first. Returns [] when no activity has been recorded yet."""
    return get_event_activity(event_id)


# ── Dining-court daily rankings ────────────────────────────────────────────
# Per-day, anonymous, multi-vote (one per user per court per day, toggleable).
# `today` is computed in Indianapolis-local time so an 11:59 PM vote can't
# leak into the next day's bucket.

def _today_local() -> str:
    return datetime.datetime.now(LOCAL_TZ).date().isoformat()


@app.get("/dining/rankings")
def dining_rankings(user_id: Optional[str] = Query(default=None)):
    today = _today_local()
    return {
        "date": today,
        "rankings": get_dining_rankings(DINING_COURTS, today, user_id),
    }


@app.post("/dining/{abbr}/vote")
def dining_vote(abbr: str, body: VoteBody = VoteBody(), _rl: None = Depends(vote_rate_limit)):
    abbr_u = abbr.upper()
    if abbr_u not in DINING_COURTS:
        raise HTTPException(status_code=404, detail="Not a dining court")
    if not body.user_id:
        raise HTTPException(status_code=400, detail="user_id required")
    today = _today_local()
    voted, count = toggle_dining_vote(body.user_id, abbr_u, today)
    return {"abbr": abbr_u, "voted": voted, "votes": count, "date": today}


@app.get("/boilerlink/events")
def boilerlink_events(food_only: bool = Query(default=False)):
    """Return Boilerlink-sourced events from the database."""
    all_events = get_active_events()
    bl_events = [e for e in all_events if e.get("source") == "boilerlink"]
    if food_only:
        bl_events = [
            e for e in bl_events
            if e.get("event_categories") and "food" in (e["event_categories"] if isinstance(e["event_categories"], list) else json.loads(e.get("event_categories") or "[]"))
        ]
    return bl_events


class InstagramPost(BaseModel):
    shortcode:   str
    caption:     Optional[str] = None
    image_base64: Optional[str] = None
    image_mime:  Optional[str] = None
    account:     str
    posted_at:   Optional[str] = None


class InstagramIngest(BaseModel):
    posts: list[InstagramPost]


MAX_INGEST_POSTS = 25


@app.post("/events/ingest_instagram")
def ingest_instagram(body: InstagramIngest, authorization: str = Header(...)):
    _require_ingest_key(authorization)

    if len(body.posts) > MAX_INGEST_POSTS:
        raise HTTPException(status_code=422, detail=f"Too many posts (max {MAX_INGEST_POSTS} per request)")
    for post in body.posts:
        _check_submission_limits(post.caption, post.image_base64, post.image_mime)

    import backend as _backend_module
    model = _backend_module._gemini_model
    matcher = _backend_module._matcher
    if not model or not matcher:
        raise HTTPException(status_code=503, detail="Gemini/matcher not ready")

    from database import get_conn

    # Get already-seen post IDs
    with get_conn() as conn:
        seen = {r[0] for r in conn.execute(
            "SELECT message_id FROM events WHERE source = 'instagram'"
        ).fetchall()}

    results = []
    for post in body.posts:
        post_id = f"instagram_{post.shortcode}"
        if post_id in seen:
            results.append({"shortcode": post.shortcode, "status": "skipped", "reason": "already exists"})
            continue

        # Build Gemini prompt
        prompt = (
            f"{EXTRACTION_PROMPT}\n\n"
            f"[Instagram post from @{post.account}]\n"
            f"{post.caption or '(no caption)'}"
        )
        try:
            if post.image_base64:
                mime = post.image_mime or "image/jpeg"
                contents = [prompt, {"mime_type": mime, "data": post.image_base64}]
                raw = model.generate_content(contents).text.strip()
            else:
                raw = model.generate_content(prompt).text.strip()
        except Exception as e:
            results.append({"shortcode": post.shortcode, "status": "error", "reason": str(e)})
            continue

        if not raw or raw == "null":
            results.append({"shortcode": post.shortcode, "status": "skipped", "reason": "not a food event"})
            continue

        event = _parse_gemini_response(raw)
        if not event:
            results.append({"shortcode": post.shortcode, "status": "skipped", "reason": "low confidence"})
            continue

        full_name, abbr, lat, lng, name_conf = matcher.match(event.get("building"))

        insert_event(
            message_id=post_id,
            building=full_name,
            building_abbr=abbr,
            room=event.get("room"),
            food_type=event.get("foodType"),
            name=event.get("name"),
            description=event.get("description"),
            starts_at=event.get("startsAt"),
            expires_at=event.get("expiresAt"),
            confidence=event.get("confidence", 0),
            lat=lat,
            lng=lng,
            is_free=bool(event.get("isFree", False)),
            is_testing=False,
            source="instagram",
            name_confidence=name_conf,
            dietary_info=event.get("dietary"),
        )

        results.append({"shortcode": post.shortcode, "status": "created", "name": event.get("name")})
        seen.add(post_id)

    return {"processed": len(body.posts), "results": results}


@app.get("/dining/{abbr}")
def dining_menu(abbr: str):
    location = DINING_COURTS.get(abbr.upper())
    if not location:
        raise HTTPException(status_code=404, detail="Not a dining court")

    today = datetime.date.today().isoformat()
    cache_key = f"{location}:{today}"
    if cache_key in _dining_cache:
        return _dining_cache[cache_key]

    url = f"https://api.hfs.purdue.edu/menus/v2/locations/{location}/{today}"
    try:
        resp = http_requests.get(url, headers={"Accept": "application/json"}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Dining API unavailable: {e}")

    result = {
        "location": location,
        "date": data.get("Date"),
        "meals": [],
    }
    for meal in (data.get("Meals") or []):
        hours = meal.get("Hours") or {}
        meal_data = {
            "name": meal.get("Name"),
            "start": hours.get("StartTime"),
            "end": hours.get("EndTime"),
            "stations": [],
        }
        for station in (meal.get("Stations") or []):
            meal_data["stations"].append({
                "name": station.get("Name"),
                "items": [
                    {
                        "name": item.get("Name"),
                        "is_vegetarian": item.get("IsVegetarian", False),
                        "allergens": [
                            a["Name"] for a in (item.get("Allergens") or []) if a.get("Value")
                        ],
                    }
                    for item in (station.get("Items") or [])
                ],
            })
        result["meals"].append(meal_data)

    _dining_cache_put(cache_key, result, today)
    return result


@app.get("/otg/{abbr}")
def otg_menu(abbr: str):
    """Fetch On-the-GO! menu for a given location abbreviation."""
    hfs_name = OTG_HFS_NAMES.get(abbr.upper())
    if not hfs_name:
        raise HTTPException(status_code=404, detail="Not an On-the-GO! location")

    today = datetime.date.today().isoformat()
    cache_key = f"otg_{abbr}:{today}"
    if cache_key in _dining_cache:
        return _dining_cache[cache_key]

    url = f"https://api.hfs.purdue.edu/menus/v2/locations/{hfs_name}/{today}"
    try:
        resp = http_requests.get(url, headers={"Accept": "application/json"}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Dining API unavailable: {e}")

    result = {
        "location": ON_THE_GO.get(abbr.upper(), abbr),
        "date": data.get("Date"),
        "meals": [],
    }
    for meal in (data.get("Meals") or []):
        hours = meal.get("Hours") or {}
        meal_data = {
            "name": meal.get("Name"),
            "start": hours.get("StartTime"),
            "end": hours.get("EndTime"),
            "stations": [],
        }
        for station in (meal.get("Stations") or []):
            meal_data["stations"].append({
                "name": station.get("Name"),
                "items": [
                    {
                        "name": item.get("Name"),
                        "is_vegetarian": item.get("IsVegetarian", False),
                        "allergens": [
                            a["Name"] for a in (item.get("Allergens") or []) if a.get("Value")
                        ],
                    }
                    for item in (station.get("Items") or [])
                ],
            })
        result["meals"].append(meal_data)

    _dining_cache_put(cache_key, result, today)
    return result
