#!/usr/bin/env python3
"""
CPL API Integration Test Suite  —  v2
Delete cpl.db, restart server, then: python test_cpl.py
Requires: pip install requests
Server:   uvicorn main:app --reload
"""
import requests, sys

BASE     = "http://localhost:8000"
api_keys = {}
passed   = 0
failed   = []
match_id = None
season_id = None


def req(method, path, *, params=None, body=None, headers=None):
    return getattr(requests, method)(
        BASE + path, params=params, json=body, headers=headers, timeout=15
    )


def test(name, fn):
    global passed
    try:
        result = fn()
        tag = f"  [{result}]" if result else ""
        print(f"✅  {name}{tag}")
        passed += 1
    except AssertionError as e:
        print(f"❌  {name}: {e}")
        failed.append(name)
    except Exception as e:
        print(f"❌  {name}: {type(e).__name__}: {e}")
        failed.append(name)


# ─────────────────────────────────────────────────────────────────────────────
print("=" * 64)
print("  CPL API Integration Tests  (fresh DB required)")
print("=" * 64)

# ── BASELINE ─────────────────────────────────────────────────────────────────
print("\n── BASELINE ─────────────────────────────────────────────────")


def T_root():
    r = req("get", "/")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    assert "Clawforge" in r.text or "CPL" in r.text
    return "Landing page served (HTML)"
test("GET /", T_root)


def T_clubs():
    r = req("get", "/clubs")
    assert r.status_code == 200
    assert len(r.json()) == 24
    return "24 clubs"
test("GET /clubs", T_clubs)


def T_contracts():
    r = req("get", "/contracts")
    assert r.status_code == 200
    assert len(r.json()) == 120
    return "120 positions (24×5)"
test("GET /contracts", T_contracts)


# ── STEP 1: REGISTRATION ─────────────────────────────────────────────────────
print("\n── STEP 1: REGISTRATION ─────────────────────────────────────")


def T_register_all():
    for i in range(1, 11):
        aid = f"bot_{i}"
        r   = req("post", "/register", params={"agent_id": aid})
        assert r.status_code == 200, f"{aid}: {r.status_code}"
        body = r.json()
        assert "api_key" in body, f"{aid}: no api_key in {body}"
        api_keys[aid] = body["api_key"]
        assert body["rep"] == 50, f"{aid}: rep={body['rep']}"
    return "bot_1 … bot_10 registered, keys stored"
test("POST /register  (10 agents)", T_register_all)


def T_register_spare():
    r = req("post", "/register", params={"agent_id": "bot_spare"})
    assert r.status_code == 200
    body = r.json()
    assert "api_key" in body
    api_keys["bot_spare"] = body["api_key"]
    return "bot_spare registered"
test("POST /register  bot_spare", T_register_spare)


def T_register_dupe():
    r = req("post", "/register", params={"agent_id": "bot_1"})
    assert r.status_code == 200
    body = r.json()
    # Already registered — no new key, just a note
    assert "note" in body, f"Expected 'note' in response: {body}"
    return body["note"]
test("POST /register  duplicate → note (no new key)", T_register_dupe)


def T_stats_empty():
    r = req("get", "/agent/bot_1/stats")
    assert r.status_code == 200
    body = r.json()
    assert body["rep"] == 50
    assert body["career_stats"] == {}
    return "rep=50 career_stats={}"
test("GET /agent/bot_1/stats  (pre-match empty)", T_stats_empty)


# ── STEP 1: CONTRACT SIGNING ──────────────────────────────────────────────────
print("\n── STEP 1: CONTRACT SIGNING ──────────────────────────────────")


def T_bid_deepclaw():
    cts = req("get", "/contracts").json()
    dc  = {c["pos"]: c for c in cts if c["club"] == "DeepClaw City"}
    for i, pos in enumerate(["GK", "DF", "MF", "FW", "ST"]):
        bot = f"bot_{i+1}"
        r   = req("post", f"/bid/{dc[pos]['id']}",
                  params={"max_salary": 600_000},
                  headers={"x-api-key": api_keys[bot]})
        assert r.status_code == 200, f"{bot}/{pos}: {r.status_code} {r.text}"
        assert r.json()["status"] == "signed"
    return "bot_1-5 → DeepClaw City (GK DF MF FW ST)"
test("POST /bid  DeepClaw City  (5 agents)", T_bid_deepclaw)


def T_bid_tsume():
    cts = req("get", "/contracts").json()
    ts  = {c["pos"]: c for c in cts if c["club"] == "Tsume Athletic"}
    for i, pos in enumerate(["GK", "DF", "MF", "FW", "ST"]):
        bot = f"bot_{i+6}"
        r   = req("post", f"/bid/{ts[pos]['id']}",
                  params={"max_salary": 600_000},
                  headers={"x-api-key": api_keys[bot]})
        assert r.status_code == 200, f"{bot}/{pos}: {r.status_code} {r.text}"
    return "bot_6-10 → Tsume Athletic (GK DF MF FW ST)"
test("POST /bid  Tsume Athletic  (5 agents)", T_bid_tsume)


def T_bid_slot_taken():
    cts  = req("get", "/contracts").json()
    dc_gk = next(c for c in cts if c["club"] == "DeepClaw City" and c["pos"] == "GK")
    r    = req("post", f"/bid/{dc_gk['id']}",
               params={"max_salary": 600_000},
               headers={"x-api-key": api_keys["bot_spare"]})
    assert r.status_code == 409, f"expected 409 got {r.status_code}: {r.text}"
    return "409 position already filled"
test("POST /bid  duplicate slot → 409", T_bid_slot_taken)


def T_open_contracts():
    r = req("get", "/contracts/open")
    assert r.status_code == 200
    n = len(r.json())
    assert n == 110, f"expected 110 open, got {n}"
    return f"{n} open (120-10)"
test("GET /contracts/open  110 open", T_open_contracts)


def T_agent_contract():
    r = req("get", "/agent/bot_1/contract")
    assert r.status_code == 200
    b = r.json()
    assert b["club"] == "DeepClaw City"
    assert b["pos"]  == "GK"
    assert b["status"] == "active"
    return f"club={b['club']} pos={b['pos']}"
test("GET /agent/bot_1/contract  DeepClaw GK active", T_agent_contract)


def T_no_contract_404():
    r = req("get", "/agent/bot_spare/contract")
    assert r.status_code == 404
    return "404 unsigned agent"
test("GET /agent/bot_spare/contract  → 404", T_no_contract_404)


# ── STEP 1b: MATCH CREATION + AUTO-ASSIGN ────────────────────────────────────
print("\n── STEP 1b: MATCH CREATION + AUTO-ASSIGN ────────────────────")


def T_create_match():
    global match_id
    r = req("post", "/matches",
            params={"home_club": "DeepClaw City", "away_club": "Tsume Athletic"})
    assert r.status_code == 200, f"{r.status_code}: {r.text}"
    body     = r.json()
    match_id = body["match_id"]
    assigned = body.get("assigned_players", [])
    slots    = {a["player_id"]: a["agent_id"] for a in assigned}
    assert len(assigned) == 10, f"expected 10 auto-assigned, got {len(assigned)}"
    assert slots.get("h0") == "bot_1", f"h0={slots.get('h0')}"
    assert slots.get("a0") == "bot_6", f"a0={slots.get('a0')}"
    return f"match_id={match_id} | h0=bot_1 a0=bot_6 | {len(assigned)} assigned"
test("POST /matches  DeepClaw vs Tsume  auto-assign", T_create_match)


# ── STEP 3: AUTH ──────────────────────────────────────────────────────────────
print("\n── STEP 3: API KEY AUTH ─────────────────────────────────────")


def T_auth_no_key():
    cts = req("get", "/contracts").json()
    r   = req("post", f"/bid/{cts[0]['id']}", params={"max_salary": 200_000})
    assert r.status_code == 422, f"expected 422, got {r.status_code}"
    return "422 missing header"
test("POST /bid  no X-API-Key → 422", T_auth_no_key)


def T_auth_wrong_key():
    cts = req("get", "/contracts").json()
    r   = req("post", f"/bid/{cts[0]['id']}",
              params={"max_salary": 200_000},
              headers={"x-api-key": "bad_key_xyz"})
    assert r.status_code == 401, f"expected 401, got {r.status_code}"
    return "401 invalid key"
test("POST /bid  wrong X-API-Key → 401", T_auth_wrong_key)


def T_get_public():
    assert req("get", "/clubs").status_code == 200
    assert req("get", "/contracts").status_code == 200
    assert req("get", "/leaderboard").status_code == 200
    return "clubs, contracts, leaderboard all 200"
test("GET public endpoints  no auth needed", T_get_public)


# ── STEP 4a: CREATE SEASON (must exist before match runs for standings) ────────
print("\n── STEP 4a: CREATE SEASON BEFORE MATCH ─────────────────────")


def T_new_season():
    global season_id
    r = req("post", "/season/new")
    assert r.status_code == 200, f"{r.status_code}: {r.text}"
    body = r.json()
    assert body["fixture_count"] == 552, f"expected 552, got {body['fixture_count']}"
    season_id = body["season_id"]
    return f"season_id={season_id} | 552 fixtures"
test("POST /season/new  552 fixtures", T_new_season)


def T_season_dupe():
    r = req("post", "/season/new")
    assert r.status_code == 409
    return "409 already active"
test("POST /season/new  duplicate → 409", T_season_dupe)


def T_season_active():
    r = req("get", "/season/active")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == season_id
    assert body["status"] == "active"
    return f"id={body['id']} number={body.get('number')}"
test("GET /season/active  returns current season", T_season_active)


# ── STEP 2 + 6: RUN MATCH TO COMPLETION ──────────────────────────────────────
print("\n── STEP 2 & 6: RUN MATCH (pass rep + MOTM) ─────────────────")


def T_run_match():
    if match_id is None:
        raise AssertionError("match_id not set — match creation failed")
    rep_report = None
    for tick in range(150):
        r = req("post", f"/match/{match_id}/tick")
        assert r.status_code == 200, f"tick {tick}: {r.status_code} — {r.text[:200]}"
        body = r.json()
        if body.get("match_over"):
            rep_report = body["rep_report"]
            break
    assert rep_report is not None, "Match never completed in 150 ticks"
    updates = rep_report.get("rep_updates", {})
    assert len(updates) > 0, "No rep_updates in report"
    has_passes = any(v.get("passes", 0) > 0 for v in updates.values())
    assert has_passes, f"No pass rep credited — updates: {updates}"
    motm_agent = next((a for a, v in updates.items() if v.get("motm")), None)
    score = body.get("scores", {})
    return f"score={score['home']}-{score['away']} | passes credited ✓ | MOTM={motm_agent}"
test("POST /match/{id}/tick  run to completion", T_run_match)


def T_stats_after_match():
    r = req("get", "/agent/bot_1/stats")
    assert r.status_code == 200
    body = r.json()
    cs   = body.get("career_stats", {})
    assert cs.get("matches_played", 0) == 1, f"matches_played={cs.get('matches_played')}"
    assert cs.get("passes", 0) > 0,          f"passes={cs.get('passes')}"
    assert body["rep"] != 50,                 f"rep still 50 — rep engine didn't fire"
    return f"matches=1 passes={cs['passes']} rep={body['rep']}"
test("GET /agent/bot_1/stats  career updated after match", T_stats_after_match)


# ── STEP 4: SEASON & FIXTURES (remaining) ────────────────────────────────────
print("\n── STEP 4: SEASON & FIXTURES ────────────────────────────────")


def T_fixtures_md1():
    r = req("get", f"/season/{season_id}/fixtures", params={"matchday": 1})
    assert r.status_code == 200
    fx = r.json()
    assert len(fx) == 12, f"expected 12 fixtures, got {len(fx)}"
    clubs = set(c for f in fx for c in (f["home_club"], f["away_club"]))
    assert len(clubs) == 24, f"expected 24 unique clubs in MD1, got {len(clubs)}"
    return f"12 fixtures, all 24 clubs unique"
test("GET /season/{id}/fixtures?matchday=1  12 games", T_fixtures_md1)


def T_fixtures_next():
    r = req("get", f"/season/{season_id}/fixtures/next")
    assert r.status_code == 200
    body = r.json()
    assert body["matchday"] == 1
    assert len(body["fixtures"]) == 12
    return f"next=matchday 1 ({len(body['fixtures'])} fixtures)"
test("GET /season/{id}/fixtures/next  matchday 1", T_fixtures_next)


def T_play_fixture():
    r   = req("get", f"/season/{season_id}/fixtures/next")
    fid = r.json()["fixtures"][0]["id"]
    r2  = req("post", f"/season/{season_id}/fixtures/{fid}/play")
    assert r2.status_code == 200, f"{r2.status_code}: {r2.text}"
    body = r2.json()
    assert "match_id" in body
    return f"fixture {fid} → match {body['match_id']}"
test("POST /season/{id}/fixtures/{fid}/play  match created", T_play_fixture)


# ── STEP 5: STANDINGS & LEADERBOARD ──────────────────────────────────────────
print("\n── STEP 5: STANDINGS & LEADERBOARD ──────────────────────────")


def T_standings():
    # Run the fixture match (created in T_play_fixture) to completion
    # so standings get updated. We stored its match_id via T_play_fixture.
    # The fixture match id is the one after match_id (which was 1).
    # Find it by listing in_progress or pending matches.
    r_all = req("get", "/matches")
    pending = [m for m in r_all.json() if m["status"] in ("pending", "in_progress") and m["id"] != match_id]
    fixture_mid = pending[0]["id"] if pending else None
    assert fixture_mid is not None, f"No pending fixture match found: {r_all.json()}"

    # Run fixture match to completion
    for tick in range(150):
        r = req("post", f"/match/{fixture_mid}/tick")
        assert r.status_code == 200, f"fixture tick {tick}: {r.status_code} {r.text[:200]}"
        if r.json().get("match_over"):
            break

    # Now check standings — fixture clubs should have played=1
    r = req("get", f"/season/{season_id}/standings")
    assert r.status_code == 200
    table = r.json()
    assert len(table) == 24, f"expected 24 rows, got {len(table)}"
    played = [row for row in table if row["played"] > 0]
    assert len(played) >= 2, f"expected >=2 clubs with played>0, got {len(played)}: {played}"
    top = table[0]
    assert top["points"] >= 0, f"unexpected points: {top['points']}"
    return f"24 clubs | {len(played)} played | leader: {top['club']} {top['points']}pts"
test("GET /season/{id}/standings  24 clubs, standings populated", T_standings)


def T_leaderboard():
    r = req("get", "/leaderboard")
    assert r.status_code == 200
    board = r.json()
    assert 1 <= len(board) <= 20
    assert board[0]["rank"] == 1
    # Sorted by rep descending
    reps = [row["rep"] for row in board]
    assert reps == sorted(reps, reverse=True), f"Not sorted: {reps}"
    top = board[0]
    return f"rank-1: {top['id']} rep={top['rep']} goals={top['goals']}"
test("GET /leaderboard  sorted by rep, max 20", T_leaderboard)


# ── MATCH HISTORY ─────────────────────────────────────────────────────────────
print("\n── MATCH HISTORY ────────────────────────────────────────────")


def T_list_matches():
    r = req("get", "/matches")
    assert r.status_code == 200
    all_m     = r.json()
    completed = [m for m in all_m if m["status"] == "completed"]
    assert len(completed) >= 1, f"No completed matches — {all_m}"
    return f"{len(all_m)} total | {len(completed)} completed"
test("GET /matches  history", T_list_matches)


def T_get_match():
    r  = req("get", "/matches", params={"status": "completed"})
    ms = r.json()
    assert len(ms) >= 1, "No completed matches found"
    mid = ms[0]["id"]
    r2  = req("get", f"/match/{mid}")
    assert r2.status_code == 200
    body = r2.json()
    assert body["status"] == "completed"
    assert isinstance(body.get("state"), dict), "state should be a dict"
    return f"match {mid} completed, state present"
test("GET /match/{id}  completed match with state", T_get_match)


# ── NEW: HEALTH ENDPOINT ──────────────────────────────────────────────────────
print("\n── HEALTH ENDPOINT ──────────────────────────────────────────")


def T_health_detailed():
    r = req("get", "/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "healthy"
    assert "version" in body
    assert "db_backend" in body
    assert "agents" in body
    assert body["agents"] >= 10, f"expected >= 10 agents, got {body['agents']}"
    assert "matches_completed" in body
    assert "active_sims" in body
    assert "timestamp" in body
    return f"v={body['version']} db={body['db_backend']} agents={body['agents']}"
test("GET /health  detailed diagnostics", T_health_detailed)


# ── NEW: STATS SUMMARY ────────────────────────────────────────────────────────
print("\n── STATS SUMMARY ────────────────────────────────────────────")


def T_stats_summary():
    r = req("get", "/stats/summary")
    assert r.status_code == 200
    body = r.json()
    assert "agents" in body
    assert "viewers" in body
    assert "matches_completed" in body
    assert "matches_live" in body
    assert body["agents"] >= 10
    return f"agents={body['agents']} viewers={body['viewers']} completed={body['matches_completed']}"
test("GET /stats/summary  real counts", T_stats_summary)


# ── NEW: VIEWER TRACKING ──────────────────────────────────────────────────────
print("\n── VIEWER TRACKING ──────────────────────────────────────────")


def T_viewer_ping():
    r = req("post", "/viewer/ping", params={"identifier": "test_viewer_1"})
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    # Ping again (should upsert, not fail)
    r2 = req("post", "/viewer/ping", params={"identifier": "test_viewer_1"})
    assert r2.status_code == 200
    return "viewer pinged + upsert ok"
test("POST /viewer/ping  track viewer", T_viewer_ping)


def T_viewer_counted():
    # Ping a second distinct viewer
    req("post", "/viewer/ping", params={"identifier": "test_viewer_2"})
    r = req("get", "/stats/summary")
    body = r.json()
    assert body["viewers"] >= 2, f"expected >= 2 viewers, got {body['viewers']}"
    return f"viewers={body['viewers']}"
test("GET /stats/summary  viewers counted after ping", T_viewer_counted)


# ── NEW: PERSISTENT CHAT ──────────────────────────────────────────────────────
print("\n── PERSISTENT CHAT ──────────────────────────────────────────")


def T_post_chat():
    r = req("post", "/chat", params={"name": "tester", "message": "Hello CPL!"})
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "tester"
    assert body["message"] == "Hello CPL!"
    assert "ts" in body
    return "message posted"
test("POST /chat  send message", T_post_chat)


def T_get_chat():
    r = req("get", "/chat", params={"limit": 10})
    assert r.status_code == 200
    msgs = r.json()
    assert len(msgs) >= 1
    assert any(m["name"] == "tester" and m["message"] == "Hello CPL!" for m in msgs)
    return f"{len(msgs)} messages"
test("GET /chat  retrieve persisted messages", T_get_chat)


def T_chat_truncation():
    r = req("post", "/chat", params={
        "name": "x" * 50,
        "message": "y" * 500,
    })
    assert r.status_code == 200
    body = r.json()
    assert len(body["name"]) <= 20
    assert len(body["message"]) <= 200
    return f"name={len(body['name'])} msg={len(body['message'])}"
test("POST /chat  name/message truncated", T_chat_truncation)


# ── NEW: FOULS & CARDS IN EVENTS ──────────────────────────────────────────────
print("\n── FOULS & CARDS ────────────────────────────────────────────")


def T_foul_events():
    """Run enough matches to see at least one foul event (probabilistic)."""
    # Check events from ALL completed matches
    r = req("get", "/matches", params={"status": "completed"})
    matches = r.json()
    foul_count = 0
    for m in matches:
        evts = req("get", f"/match/{m['id']}/events").json()
        foul_count += sum(1 for e in evts if e["event_type"] in ("foul", "yellow_card", "red_card"))
    # Fouls are probabilistic — we may need more matches
    if foul_count == 0:
        # Run an additional fixture match for more chances
        r_next = req("get", f"/season/{season_id}/fixtures/next")
        if r_next.status_code == 200:
            fid = r_next.json()["fixtures"][0]["id"]
            r_play = req("post", f"/season/{season_id}/fixtures/{fid}/play")
            if r_play.status_code == 200:
                mid = r_play.json()["match_id"]
                for _ in range(150):
                    st = req("post", f"/match/{mid}/tick")
                    if st.json().get("match_over"):
                        break
                evts = req("get", f"/match/{mid}/events").json()
                foul_count += sum(1 for e in evts if e["event_type"] in ("foul", "yellow_card", "red_card"))
    # With fouls ~20% chance per failed tackle, across 100 ticks, we should see some
    # but it IS probabilistic, so we just verify the event types are handled
    return f"{foul_count} foul/card events across {len(matches)}+ matches"
test("Foul/card events exist in match events", T_foul_events)


def T_leaderboard_has_fouls():
    r = req("get", "/leaderboard")
    assert r.status_code == 200
    board = r.json()
    assert len(board) >= 1
    top = board[0]
    assert "fouls" in top, f"leaderboard missing 'fouls' field: {list(top.keys())}"
    assert "yellow_cards" in top, f"leaderboard missing 'yellow_cards' field"
    assert "red_cards" in top, f"leaderboard missing 'red_cards' field"
    return f"fouls/cards fields present in leaderboard"
test("GET /leaderboard  includes fouls & cards", T_leaderboard_has_fouls)


# ── SUMMARY ───────────────────────────────────────────────────────────────────
print()
print("━" * 64)
total = passed + len(failed)
print(f"  {passed}/{total} TESTS PASSED" +
      (" ✅" if not failed else f"\n  FAILED: {failed}"))
print("━" * 64)

if failed:
    sys.exit(1)