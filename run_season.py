#!/usr/bin/env python3
"""
CPL Season Runner
=================
Orchestrates a full 552-fixture season, matchday by matchday.
Prints a live results table as matches complete.

Usage
-----
    python run_season.py                        # run full season
    python run_season.py --matchdays 3          # first 3 matchdays only
    python run_season.py --workers 4            # 4 parallel matches
    python run_season.py --delay 0              # no delay between ticks
    python run_season.py --url http://host:8000 # remote server
"""

import os
import sys
import time
import argparse
import requests
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional

BASE = os.getenv("CPL_URL", "http://localhost:8000")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def _admin_headers() -> dict:
    """Return admin auth header dict (empty if no key configured)."""
    return {"X-Admin-Key": ADMIN_KEY} if ADMIN_KEY else {}


def api(method: str, path: str, retries: int = 3, admin: bool = False, **kwargs) -> dict | list:
    if admin:
        hdrs = kwargs.pop("headers", {})
        hdrs.update(_admin_headers())
        kwargs["headers"] = hdrs
    for attempt in range(retries):
        try:
            r = getattr(requests, method)(BASE + path, timeout=120, **kwargs)
            r.raise_for_status()
            return r.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout) as e:
            if attempt < retries - 1:
                time.sleep(1 + attempt)
            else:
                raise


def get_or_create_season() -> int:
    try:
        body = api("post", "/season/new", admin=True)
        sid  = body["season_id"]
        print(f"  ✦ Season {sid} created — {body['fixture_count']} fixtures")
        return sid
    except requests.HTTPError as e:
        if e.response.status_code == 409:
            # Already active — discover via /season/active
            try:
                active = api("get", "/season/active")
                sid = active["id"]
                print(f"  ✦ Active season found (id={sid}, number={active.get('number', '?')})")
                return sid
            except Exception:
                print("  ✦ Could not detect active season — falling back to id=1")
                return 1
        raise


def get_next_matchday(season_id: int) -> Optional[dict]:
    try:
        return api("get", f"/season/{season_id}/fixtures/next")
    except requests.HTTPError as e:
        if e.response.status_code == 404:
            return None
        raise


def play_fixture(season_id: int, fixture_id: int) -> int:
    """Create a match for a fixture, return match_id."""
    body = api("post", f"/season/{season_id}/fixtures/{fixture_id}/play", admin=True)
    return body["match_id"]


def run_match_to_completion(match_id: int, tick_delay: float = 0.0) -> dict:
    """Advance match tick-by-tick via POST /tick until done. Returns final state."""
    for _ in range(200):
        try:
            state = api("post", f"/match/{match_id}/tick", admin=True)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (404, 409):
                # Match already completed (race condition with another thread)
                return api("get", f"/match/{match_id}")
            raise
        if state.get("match_over"):
            return state
        if tick_delay > 0:
            time.sleep(tick_delay)
    raise RuntimeError(f"Match {match_id} did not finish in 200 ticks")


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

BOLD  = "\033[1m"
DIM   = "\033[2m"
CYAN  = "\033[96m"
GREEN = "\033[92m"
RED   = "\033[91m"
YELLOW= "\033[93m"
RESET = "\033[0m"
CLEAR_LINE = "\033[2K\r"

_print_lock = threading.Lock()


def safe_print(*args, **kwargs):
    with _print_lock:
        print(*args, **kwargs)


def print_header(text: str):
    width = 68
    safe_print(f"\n{BOLD}{CYAN}{'─' * width}{RESET}")
    safe_print(f"{BOLD}{CYAN}  {text}{RESET}")
    safe_print(f"{BOLD}{CYAN}{'─' * width}{RESET}")


def print_matchday_header(matchday: int, total_fixtures: int):
    safe_print(f"\n{BOLD}  Matchday {matchday}{RESET}  {DIM}({total_fixtures} fixtures){RESET}")
    safe_print(f"  {'Home':<22} {'Score':^7} {'Away':<22}")
    safe_print(f"  {'─'*22} {'─'*7} {'─'*22}")


def result_line(home: str, hs: int, as_: int, away: str, extra: str = "") -> str:
    score_color = GREEN if hs > as_ else (RED if hs < as_ else YELLOW)
    score_str   = f"{hs} - {as_}"
    return (
        f"  {home:<22} "
        f"{score_color}{score_str:^7}{RESET} "
        f"{away:<22}  {DIM}{extra}{RESET}"
    )


def print_standings(standings: list, limit: int = 10):
    print_header(f"Standings (top {limit})")
    safe_print(f"  {BOLD}{'#':>2}  {'Club':<22} {'P':>3} {'W':>3} {'D':>3} {'L':>3} {'GF':>4} {'GA':>4} {'GD':>4} {'Pts':>4}{RESET}")
    safe_print(f"  {'─'*2}  {'─'*22} {'─'*3} {'─'*3} {'─'*3} {'─'*3} {'─'*4} {'─'*4} {'─'*4} {'─'*4}")
    for row in standings[:limit]:
        gd_str = f"+{row['goal_diff']}" if row['goal_diff'] > 0 else str(row['goal_diff'])
        pts_color = BOLD + GREEN if row["rank"] == 1 else ""
        safe_print(
            f"  {row['rank']:>2}  {row['club']:<22} "
            f"{row['played']:>3} {row['won']:>3} {row['drawn']:>3} {row['lost']:>3} "
            f"{row['goals_for']:>4} {row['goals_against']:>4} {gd_str:>4} "
            f"{pts_color}{row['points']:>4}{RESET}"
        )


def print_leaderboard(board: list, limit: int = 10):
    print_header(f"Agent Leaderboard (top {limit})")
    safe_print(f"  {BOLD}{'#':>2}  {'Agent':<18} {'Rep':>6} {'Goals':>6} {'Assists':>7} {'Passes':>7} {'MOTM':>5}{RESET}")
    safe_print(f"  {'─'*2}  {'─'*18} {'─'*6} {'─'*6} {'─'*7} {'─'*7} {'─'*5}")
    for row in board[:limit]:
        rank_color = BOLD + CYAN if row["rank"] == 1 else ""
        safe_print(
            f"  {rank_color}{row['rank']:>2}  {row['id']:<18} "
            f"{row['rep']:>6.1f} {row['goals']:>6} {row['assists']:>7} "
            f"{row['passes']:>7} {row['motm']:>5}{RESET}"
        )


# ---------------------------------------------------------------------------
# Core runner
# ---------------------------------------------------------------------------

def run_matchday(
    season_id:   int,
    matchday:    int,
    fixtures:    List[dict],
    workers:     int   = 4,
    tick_delay:  float = 0.0,
) -> List[dict]:
    """
    Play all fixtures in a matchday in parallel.
    Returns list of result dicts: {home, away, home_score, away_score, match_id}
    """
    results = []

    def play_one(fixture: dict) -> dict:
        fid      = fixture["id"]
        home     = fixture["home_club"]
        away     = fixture["away_club"]
        match_id = play_fixture(season_id, fid)
        state    = run_match_to_completion(match_id, tick_delay)
        scores   = state.get("scores", {})
        hs       = scores.get("home", state.get("home_score", 0))
        as_      = scores.get("away", state.get("away_score", 0))
        return {"home": home, "away": away, "home_score": hs,
                "away_score": as_, "match_id": match_id}

    print_matchday_header(matchday, len(fixtures))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(play_one, f): f for f in fixtures}
        for future in as_completed(futures):
            try:
                result = future.result()
                results.append(result)
                motm_str = ""
                safe_print(result_line(
                    result["home"], result["home_score"],
                    result["away_score"], result["away"],
                    motm_str,
                ))
            except Exception as e:
                fixture = futures[future]
                safe_print(f"  {RED}✗ {fixture['home_club']} vs {fixture['away_club']}: {e}{RESET}")

    return results


def run_season(
    season_id:    int,
    max_matchdays: int  = 0,
    workers:      int   = 4,
    tick_delay:   float = 0.0,
    show_table_every: int = 5,
):
    matchday_num = 0
    total_matches = 0

    while True:
        nxt = get_next_matchday(season_id)
        if not nxt:
            safe_print(f"\n{GREEN}{BOLD}  Season complete!{RESET}")
            break

        matchday   = nxt["matchday"]
        fixtures   = nxt["fixtures"]
        matchday_num += 1

        results = run_matchday(season_id, matchday, fixtures, workers, tick_delay)
        total_matches += len(results)

        # Print standings every N matchdays
        if matchday_num % show_table_every == 0:
            try:
                standings = api("get", f"/season/{season_id}/standings")
                print_standings(standings)
            except Exception:
                pass

        if max_matchdays and matchday_num >= max_matchdays:
            safe_print(f"\n{YELLOW}  Stopped after {matchday_num} matchday(s) (--matchdays limit).{RESET}")
            break

    return matchday_num, total_matches


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    global BASE, ADMIN_KEY

    parser = argparse.ArgumentParser(
        description="CPL Season Runner — plays an entire season matchday by matchday",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python run_season.py
  python run_season.py --matchdays 3 --workers 6
  python run_season.py --url http://192.168.1.10:8000 --delay 0.02
        """,
    )
    parser.add_argument("--url",       default=BASE, help="API base URL (or set CPL_URL env var)")
    parser.add_argument("--matchdays", type=int, default=0,
                        help="Max matchdays to play (0 = full season)")
    parser.add_argument("--workers",   type=int, default=1,
                        help="Parallel matches per matchday (default 1, increase carefully)")
    parser.add_argument("--delay",     type=float, default=0.0,
                        help="Seconds between ticks per match (default 0 = fast)")
    parser.add_argument("--table-every", type=int, default=5, dest="table_every",
                        help="Print standings table every N matchdays (default 5)")
    parser.add_argument("--admin-key", default=ADMIN_KEY,
                        help="Admin key for protected endpoints (or set ADMIN_KEY env var)")

    args = parser.parse_args()
    BASE = args.url.rstrip("/")
    ADMIN_KEY = args.admin_key

    print_header("CPL Season Runner")
    safe_print(f"  Server  : {BASE}")
    safe_print(f"  Admin   : {'✔ key set' if ADMIN_KEY else '✗ no key (local-only mode)'}")
    safe_print(f"  Workers : {args.workers} parallel matches")
    safe_print(f"  Delay   : {args.delay}s per tick")

    # Wake up the server (Render free tier sleeps after 15 min idle)
    safe_print(f"\n  ⏳ Pinging server…")
    for i in range(60):
        try:
            r = requests.get(BASE + "/health", timeout=10)
            if r.status_code == 200:
                safe_print(f"  ✔ Server is awake")
                break
        except (requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout):
            pass
        if i == 0:
            safe_print(f"  … server waking up (Render free tier, ~30s)")
        time.sleep(2)
    else:
        safe_print(f"  {RED}✗ Server did not respond after 120s — aborting{RESET}")
        sys.exit(1)

    t0 = time.time()

    season_id = get_or_create_season()

    matchdays_played, matches_played = run_season(
        season_id,
        max_matchdays=args.matchdays,
        workers=args.workers,
        tick_delay=args.delay,
        show_table_every=args.table_every,
    )

    elapsed = time.time() - t0

    # Final standings and leaderboard
    try:
        standings = api("get", f"/season/{season_id}/standings")
        print_standings(standings, limit=24)
    except Exception as e:
        safe_print(f"{RED}Could not fetch final standings: {e}{RESET}")

    try:
        board = api("get", "/leaderboard")
        print_leaderboard(board, limit=20)
    except Exception as e:
        safe_print(f"{RED}Could not fetch leaderboard: {e}{RESET}")

    print_header("Season Summary")
    safe_print(f"  Matchdays played : {matchdays_played}")
    safe_print(f"  Matches played   : {matches_played}")
    safe_print(f"  Time elapsed     : {elapsed:.1f}s")
    safe_print(f"  Avg per match    : {elapsed/max(matches_played,1):.2f}s\n")


if __name__ == "__main__":
    main()