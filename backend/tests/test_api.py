"""Tests for api.py: endpoints, rate limiting, input caps, auth, and caches."""

import pytest
from fastapi import HTTPException


def test_read_endpoints_respond(client):
    assert client.get("/food_events").status_code == 200
    assert client.get("/buildings").status_code == 200
    assert client.get("/buildings/with_events").status_code == 200


def test_buildings_query_filter(client):
    names = [b["full_name"] for b in client.get("/buildings", params={"q": "wilmeth"}).json()]
    assert names == ["Wilmeth Active Learning Center"]


def test_at_point_clamps_max_distance(client):
    r = client.get("/buildings/at_point", params={"lat": 40.4275, "lng": -86.9132, "max_distance": 99999})
    assert r.status_code == 422

    r = client.get("/buildings/at_point", params={"lat": 40.4275, "lng": -86.9132})
    assert r.status_code == 200
    assert r.json()["abbr"] == "WALC"


# No building and no pin, so it is rejected before anything is stored.
NO_LOCATION_SPOT = {"name": "Free pizza", "food_type": "pizza"}


def test_submit_rate_limit(client, api_module):
    codes = [
        client.post("/events/submit", json=NO_LOCATION_SPOT).status_code
        for _ in range(api_module.SUBMIT_RATE_LIMIT + 2)
    ]
    assert codes.count(429) >= 2
    # Everything before the limit was let through to validation.
    assert codes[0] == 422


def test_vote_rate_limit(client, api_module, fresh_events_db):
    event_id = fresh_events_db.insert_event(
        message_id="rate-vote", building=None, building_abbr=None, room=None,
        food_type=None, expires_at=None, confidence=0.9, lat=None, lng=None,
    )
    codes = [
        client.post(f"/events/{event_id}/gone", json={}).status_code
        for _ in range(api_module.VOTE_RATE_LIMIT + 2)
    ]
    assert codes[0] == 200
    assert 429 in codes


def test_submission_size_caps(api_module):
    with pytest.raises(HTTPException) as e:
        api_module._check_submission_limits("x" * (api_module.MAX_TEXT_CHARS + 1), None, None)
    assert e.value.status_code == 413

    with pytest.raises(HTTPException) as e:
        api_module._check_submission_limits(None, "A" * (api_module.MAX_IMAGE_B64_CHARS + 1), "image/jpeg")
    assert e.value.status_code == 413

    with pytest.raises(HTTPException) as e:
        api_module._check_submission_limits(None, "AAAA", "application/pdf")
    assert e.value.status_code == 422

    # Within limits passes silently.
    api_module._check_submission_limits("short", "AAAA", "image/png")


def test_ingest_requires_valid_key(client):
    r = client.post(
        "/events/ingest_instagram",
        json={"posts": []},
        headers={"Authorization": "Bearer wrong-key"},
    )
    assert r.status_code == 401


def test_ingest_batch_cap(client, api_module):
    posts = [{"shortcode": f"s{i}", "account": "acct"} for i in range(api_module.MAX_INGEST_POSTS + 1)]
    r = client.post(
        "/events/ingest_instagram",
        json={"posts": posts},
        headers={"Authorization": "Bearer test-ingest-key"},
    )
    assert r.status_code == 422


def test_dining_cache_evicts_previous_days(api_module):
    api_module._dining_cache.clear()
    api_module._dining_cache["Earhart:2026-01-01"] = {"stale": True}
    api_module._dining_cache_put("Earhart:2026-01-02", {"fresh": True}, "2026-01-02")
    assert list(api_module._dining_cache) == ["Earhart:2026-01-02"]


def test_dining_unknown_abbr_404(client):
    assert client.get("/dining/NOPE").status_code == 404
    assert client.get("/otg/NOPE").status_code == 404


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_rate_limit_ignores_spoofed_forwarded_for(client, api_module):
    codes = [
        client.post("/events/submit", json=NO_LOCATION_SPOT,
                    headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code
        for i in range(api_module.SUBMIT_RATE_LIMIT + 2)
    ]
    assert codes.count(429) >= 2


def test_event_activity_endpoint(client, fresh_events_db):
    event_id = fresh_events_db.insert_event(
        message_id="act-api", building=None, building_abbr=None, room=None,
        food_type=None, expires_at=None, confidence=0.9, lat=None, lng=None,
    )
    assert client.get(f"/events/{event_id}/activity").json() == []
    client.post(f"/events/{event_id}/going", json={"user_id": "user-a"})
    assert [a["kind"] for a in client.get(f"/events/{event_id}/activity").json()] == ["going"]


def test_dining_vote_endpoints(client, fresh_events_db):
    r = client.post("/dining/ford/vote", json={"user_id": "user-a"})
    assert r.status_code == 200
    assert r.json()["abbr"] == "FORD" and r.json()["voted"] is True and r.json()["votes"] == 1

    rankings = client.get("/dining/rankings", params={"user_id": "user-a"}).json()["rankings"]
    assert rankings[0]["abbr"] == "FORD" and rankings[0]["voted"] is True

    assert client.post("/dining/LWSN/vote", json={"user_id": "user-a"}).status_code == 404
    assert client.post("/dining/FORD/vote", json={}).status_code == 400


def _local(**delta):
    import datetime
    from zoneinfo import ZoneInfo
    now = datetime.datetime.now(ZoneInfo("America/Indiana/Indianapolis")).replace(microsecond=0)
    return now + datetime.timedelta(**delta)


def test_submit_stores_fields_as_entered(client, fresh_events_db):
    starts = _local(minutes=-10)
    expires = _local(hours=1)
    r = client.post("/events/submit", json={
        "name": "  ACM Pizza Night ", "food_type": "pizza", "building_abbr": "walc",
        "room": "1055", "description": "Leftovers by the door",
        # Naive times are read as campus-local.
        "starts_at": starts.replace(tzinfo=None).isoformat(),
        "expires_at": expires.isoformat(),
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["abbr"] == "WALC" and data["building"] == "Wilmeth Active Learning Center"
    assert (data["lat"], data["lng"]) == (40.4275, -86.9132)

    with fresh_events_db.get_conn() as conn:
        row = dict(conn.execute("SELECT * FROM events WHERE source = 'user'").fetchone())
    assert row["name"] == "ACM Pizza Night"
    assert row["food_type"] == "pizza"
    assert row["room"] == "1055"
    assert row["description"] == "Leftovers by the door"
    assert row["starts_at"] == starts.isoformat()
    assert row["expires_at"] == expires.isoformat()
    assert row["name_confidence"] == 1.0


def test_submit_defaults_times(client, fresh_events_db):
    r = client.post("/events/submit", json={"name": "Donuts", "food_type": "donuts", "building_abbr": "LWSN"})
    assert r.status_code == 200, r.text
    import datetime
    starts = datetime.datetime.fromisoformat(r.json()["startsAt"])
    expires = datetime.datetime.fromisoformat(r.json()["expiresAt"])
    assert abs((starts - _local()).total_seconds()) < 60
    assert expires - starts == datetime.timedelta(hours=3)


def test_submit_pin_resolves_building(client, fresh_events_db):
    inside = client.post("/events/submit", json={
        "name": "Cookies", "food_type": "cookies", "lat": 40.4275, "lng": -86.9132,
    }).json()
    assert inside["abbr"] == "WALC" and inside["building"] == "Wilmeth Active Learning Center"

    outside = client.post("/events/submit", json={
        "name": "Cookies", "food_type": "cookies", "building_abbr": "WALC",
        "outside_building": True, "lat": 40.4281, "lng": -86.9141,
    }).json()
    assert outside["building"] == "Outside Wilmeth Active Learning Center"
    assert (outside["lat"], outside["lng"]) == (40.4281, -86.9141)


@pytest.mark.parametrize("payload, detail", [
    ({"food_type": "pizza", "building_abbr": "WALC"}, None),                      # name missing
    ({"name": "   ", "food_type": "pizza", "building_abbr": "WALC"}, None),      # blank after strip
    ({"name": "x", "food_type": "pizza"}, "Pick a building"),
    ({"name": "x", "food_type": "pizza", "building_abbr": "NOPE"}, "Unknown building"),
])
def test_submit_rejects_incomplete(client, fresh_events_db, payload, detail):
    r = client.post("/events/submit", json=payload)
    assert r.status_code == 422
    if detail:
        assert detail in r.json()["detail"]


def test_submit_rejects_bad_times(client, fresh_events_db):
    base = {"name": "x", "food_type": "pizza", "building_abbr": "WALC"}
    cases = [
        ({"starts_at": _local(hours=1).isoformat(), "expires_at": _local(minutes=30).isoformat()}, "after the start"),
        ({"starts_at": _local(hours=-5).isoformat(), "expires_at": _local(hours=-1).isoformat()}, "already passed"),
        ({"starts_at": _local(days=30).isoformat()}, "within"),
    ]
    for times, detail in cases:
        r = client.post("/events/submit", json={**base, **times})
        assert r.status_code == 422 and detail in r.json()["detail"], r.text
    with fresh_events_db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_validate_endpoint_removed(client):
    assert client.post("/events/validate", json={"text": "pizza"}).status_code in (404, 405)
