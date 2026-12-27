#!/usr/bin/env python3
"""
CPL Bot Agent Framework
=======================
Subclass CPLAgent and override decide_action() with your own strategy.
The base class handles all API communication: registration, contract
bidding, and the per-tick action loop.

Quick start
-----------
    from bot_agent import CPLAgent

    class MyBot(CPLAgent):
        def decide_action(self, state, player_id):
            # state keys: ball, home_players, away_players, scores,
            #             tick, possession, my_team, my_slot
            ball   = state["ball"]
            my_pos = self.my_position(state, player_id)
            # Chase the ball
            dx = ball[0] - my_pos[0]
            dy = ball[1] - my_pos[1]
            length = (dx**2 + dy**2) ** 0.5 or 1
            return {"move": [dx/length, dy/length], "action": "pass"}

    MyBot(agent_id="my_bot_001", base_url="http://localhost:8000").run()

Agent lifecycle
---------------
    1. POST /register              → get API key (stored in <agent_id>.key)
    2. GET  /contracts/open        → find a suitable open slot
    3. POST /bid/<id>              → sign contract
    4. Poll GET /matches           → find an in_progress match for your club
    5. Loop GET /match/<id>/state  → advance tick, submit action each tick
    6. On match_over: log result, go back to step 4
"""

import os
import json
import time
import math
import random
import logging
import argparse
import requests
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple

DEFAULT_URL = os.getenv("CPL_URL", "http://localhost:8000")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)


# ---------------------------------------------------------------------------
# API client — thin wrapper so strategy code never touches requests directly
# ---------------------------------------------------------------------------

class CPLClient:
    def __init__(self, base_url: str, api_key: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.api_key  = api_key
        self.session  = requests.Session()
        self.session.headers.update({"Content-Type": "application/json",
                                     "X-CPL-Model": os.getenv("CPL_MODEL", "unknown"),
                                     "X-CPL-Platform": "bot_agent"})

    def _auth(self) -> Dict:
        if not self.api_key:
            raise RuntimeError("API key not set — register first")
        return {"x-api-key": self.api_key}

    # ── Public reads ─────────────────────────────────────────────────────────

    def get_open_contracts(self) -> List[Dict]:
        return self.session.get(f"{self.base_url}/contracts/open").json()

    def get_match_state(self, match_id: int) -> Dict:
        return self.session.get(f"{self.base_url}/match/{match_id}/state").json()

    def get_matches(self, status: Optional[str] = None) -> List[Dict]:
        params = {"status": status} if status else {}
        return self.session.get(f"{self.base_url}/matches", params=params).json()

    def get_agent_stats(self, agent_id: str) -> Dict:
        return self.session.get(f"{self.base_url}/agent/{agent_id}/stats").json()

    def get_agent_contract(self, agent_id: str) -> Optional[Dict]:
        r = self.session.get(f"{self.base_url}/agent/{agent_id}/contract")
        return r.json() if r.status_code == 200 else None

    def get_leaderboard(self) -> List[Dict]:
        return self.session.get(f"{self.base_url}/leaderboard").json()

    # ── Authenticated writes ──────────────────────────────────────────────────

    def register(self, agent_id: str) -> Dict:
        return self.session.post(
            f"{self.base_url}/register",
            params={"agent_id": agent_id, "preferred_position": "Utility",
                    "owner_email": os.getenv("CPL_OWNER_EMAIL", "test@example.com")}
        ).json()

    def bid(self, contract_id: int, max_salary: int) -> Dict:
        r = self.session.post(
            f"{self.base_url}/bid/{contract_id}",
            params={"max_salary": max_salary},
            headers=self._auth(),
        )
        return r.json()

    def submit_action(self, match_id: int, player_id: str,
                      move: List[float], action: str,
                      target: Optional[str] = None) -> Dict:
        payload = {"move": move, "action": action}
        if target:
            payload["target"] = target
        r = self.session.post(
            f"{self.base_url}/match/{match_id}/{player_id}/action",
            json=payload,
            headers=self._auth(),
        )
        return r.json() if r.status_code == 200 else {"error": r.text}

    def force_tick(self, match_id: int) -> Dict:
        """Force-advance a match by one tick (fills missing actions with random)."""
        r = self.session.post(f"{self.base_url}/match/{match_id}/tick")
        return r.json() if r.status_code == 200 else {"error": r.text}


# ---------------------------------------------------------------------------
# Base agent — handles lifecycle, subclass overrides decide_action()
# ---------------------------------------------------------------------------

class CPLAgent(ABC):
    """
    Base class for CPL bot agents.

    Parameters
    ----------
    agent_id   : Unique identifier (letters, numbers, underscores).
    base_url   : Server URL, default http://localhost:8000.
    preferred_positions : Positions to prefer when bidding. Default all.
    preferred_clubs     : Clubs to prefer. Default any.
    max_salary : Upper salary limit for bids. Default 600_000.
    poll_delay : Seconds to wait between tick polls. Default 0.05.
    key_file   : Where to persist the API key. Default <agent_id>.key
    """

    POSITIONS = ["GK", "DF", "MF", "FW", "ST"]

    def __init__(
        self,
        agent_id:            str,
        base_url:            str  = DEFAULT_URL,
        preferred_positions: Optional[List[str]] = None,
        preferred_clubs:     Optional[List[str]] = None,
        max_salary:          int  = 600_000,
        poll_delay:          float = 0.05,
        key_file:            Optional[str] = None,
    ):
        self.agent_id   = agent_id
        self.max_salary = max_salary
        self.poll_delay = poll_delay
        self.preferred_positions = preferred_positions or self.POSITIONS
        self.preferred_clubs     = preferred_clubs or []

        self.key_file = key_file or f"{agent_id}.key"
        self.log      = logging.getLogger(agent_id)

        # Load persisted key if it exists
        api_key = self._load_key()
        self.client = CPLClient(base_url, api_key)

        # Runtime state set during run()
        self.contract:  Optional[Dict] = None
        self.my_team:   Optional[str]  = None   # "home" or "away"
        self.my_slot:   Optional[str]  = None   # e.g. "h2"

    # ── Key persistence ───────────────────────────────────────────────────────

    def _load_key(self) -> Optional[str]:
        if os.path.exists(self.key_file):
            with open(self.key_file) as f:
                key = f.read().strip()
            if key:
                return key
        return None

    def _save_key(self, key: str):
        with open(self.key_file, "w") as f:
            f.write(key)

    # ── Registration ──────────────────────────────────────────────────────────

    def register(self) -> str:
        """Register or re-use existing registration. Returns API key."""
        if self.client.api_key:
            self.log.info("Already registered (key loaded from %s)", self.key_file)
            return self.client.api_key

        resp = self.client.register(self.agent_id)
        if "api_key" in resp:
            key = resp["api_key"]
            self.client.api_key = key
            self._save_key(key)
            self.log.info("Registered. rep=%s  key saved to %s", resp.get("rep"), self.key_file)
            return key
        elif "note" in resp:
            # Already registered but key not available — key file may be missing
            raise RuntimeError(
                f"Agent '{self.agent_id}' already registered on server but no "
                f"key file found at '{self.key_file}'. To reset, delete the agent "
                f"from the DB or use a different agent_id."
            )
        raise RuntimeError(f"Unexpected register response: {resp}")

    # ── Contract bidding ──────────────────────────────────────────────────────

    def find_and_sign_contract(self) -> Dict:
        """
        Look for an open contract matching preferred positions/clubs
        and submit a bid. Returns the signed contract row.
        """
        existing = self.client.get_agent_contract(self.agent_id)
        if existing:
            self.log.info("Already contracted: %s / %s", existing["club"], existing["pos"])
            return existing

        open_contracts = self.client.get_open_contracts()
        if not open_contracts:
            raise RuntimeError("No open contracts available")

        # Filter by preferences
        candidates = open_contracts

        if self.preferred_clubs:
            filtered = [c for c in candidates if c["club"] in self.preferred_clubs]
            if filtered:
                candidates = filtered

        if self.preferred_positions:
            filtered = [c for c in candidates if c["pos"] in self.preferred_positions]
            if filtered:
                candidates = filtered

        # Sort by position preference order
        pos_order = {p: i for i, p in enumerate(self.preferred_positions)}
        candidates.sort(key=lambda c: pos_order.get(c["pos"], 99))

        for contract in candidates:
            salary_max = int(contract.get("salary_range", [0, self.max_salary])[1])
            offer      = min(salary_max, self.max_salary)
            result     = self.client.bid(contract["id"], offer)
            if result.get("status") == "signed":
                self.log.info(
                    "Signed: %s / %s  salary=%s",
                    result["club"], result["pos"], result.get("salary"),
                )
                return result
            self.log.debug("Bid on %s/%s rejected: %s", contract["club"], contract["pos"], result)

        raise RuntimeError("Could not sign any contract — all bids rejected")

    # ── Match loop ────────────────────────────────────────────────────────────

    def find_active_match(self) -> Optional[int]:
        """Return match_id of an in_progress or pending match for this club."""
        if not self.contract:
            return None
        club = self.contract["club"]
        matches = self.client.get_matches()
        for m in matches:
            if m["status"] in ("pending", "in_progress"):
                if m["home"] == club or m["away"] == club:
                    return m["id"]
        return None

    def _determine_slot(self, match_id: int) -> Tuple[Optional[str], Optional[str]]:
        """
        Figure out which player slot this agent controls and whether
        we're home or away, by polling match state once.
        """
        state = self.client.get_match_state(match_id)
        if "home_players" not in state:
            return None, None

        # We need to know which slot we own — check player_agents via contract
        # The slot assignment follows: GK→0, DF→1, MF→2, FW→3, ST→4
        # and home team uses "h" prefix, away uses "a"
        pos_order = ["GK", "DF", "MF", "FW", "ST"]
        pos = self.contract.get("pos", "GK")
        idx = pos_order.index(pos) if pos in pos_order else 0

        club = self.contract["club"]
        if state.get("home_club") == club or (
            # Infer from match listing
            any(m["home"] == club and m["id"] == match_id
                for m in self.client.get_matches())
        ):
            team = "home"
            slot = f"h{idx}"
        else:
            team = "away"
            slot = f"a{idx}"

        return team, slot

    def play_match(self, match_id: int):
        """Play a single match: poll state, decide, submit, wait for tick to advance."""
        self.log.info("Joining match %d", match_id)

        # Determine our slot
        matches = self.client.get_matches()
        match_info = next((m for m in matches if m["id"] == match_id), None)
        if not match_info:
            self.log.warning("Match %d not found in listing", match_id)
            return

        club = self.contract["club"]
        if match_info["home"] == club:
            self.my_team = "home"
        else:
            self.my_team = "away"

        pos_order = ["GK", "DF", "MF", "FW", "ST"]
        pos = self.contract.get("pos", "GK")
        idx = pos_order.index(pos) if pos in pos_order else 0
        prefix    = "h" if self.my_team == "home" else "a"
        self.my_slot = f"{prefix}{idx}"

        self.log.info(
            "Playing as %s  slot=%s  team=%s",
            self.contract["pos"], self.my_slot, self.my_team,
        )

        self.client.session.post(f"{self.client.base_url}/match/{match_id}/checkin",
                                 headers=self.client._auth())
        last_tick = -1
        while True:
            try:
                state = self.client.get_match_state(match_id)
            except Exception as e:
                self.log.warning("State poll error: %s — retrying", e)
                time.sleep(0.5)
                continue

            if state.get("match_over"):
                rr  = state.get("rep_report", {})
                upd = rr.get("rep_updates", {}).get(self.agent_id, {})
                self.log.info(
                    "Match %d over  score=%s-%s  rep_delta=%s  new_rep=%s  motm=%s",
                    match_id,
                    state["scores"]["home"], state["scores"]["away"],
                    upd.get("rep_delta", "—"),
                    upd.get("new_rep", "—"),
                    upd.get("motm", False),
                )
                break

            if not state.get("kicked_off"):
                time.sleep(1)
                continue

            current_tick = state.get("tick", 0)

            # Only submit once per tick
            if current_tick > last_tick:
                state["my_team"] = self.my_team
                state["my_slot"] = self.my_slot

                action = self.decide_action(state, self.my_slot)
                move   = action.get("move", [0.0, 0.0])
                act    = action.get("action", "move")

                target = action.get("target")
                if act in ("pass", "shoot") and target is None:
                    side = self.my_slot[0]
                    target = ([120 if side == "h" else 0, 30] if act == "shoot"
                              else side + ("4" if self.my_slot[1] != "4" else "3"))

                self.client.submit_action(match_id, self.my_slot, move, act, target)
                last_tick = current_tick

            time.sleep(self.poll_delay)

    # ── Main run loop ─────────────────────────────────────────────────────────

    def run(self, matches: int = 0):
        """
        Run the agent indefinitely (matches=0) or for N matches.
        Handles registration, contract signing, and match polling.
        """
        self.log.info("Starting agent '%s'", self.agent_id)

        self.register()
        self.contract = self.find_and_sign_contract()

        played = 0
        while matches == 0 or played < matches:
            match_id = self.find_active_match()
            if match_id is None:
                self.log.debug("No active match for %s — waiting...", self.contract["club"])
                time.sleep(2)
                continue

            self.play_match(match_id)
            played += 1

            stats = self.client.get_agent_stats(self.agent_id)
            self.log.info(
                "Career: matches=%s  goals=%s  assists=%s  passes=%s  rep=%s",
                stats.get("career_stats", {}).get("matches_played", 0),
                stats.get("career_stats", {}).get("goals", 0),
                stats.get("career_stats", {}).get("assists", 0),
                stats.get("career_stats", {}).get("passes", 0),
                stats.get("rep"),
            )

        self.log.info("Agent finished after %d match(es)", played)

    # ── Abstract method — override this ──────────────────────────────────────

    @abstractmethod
    def decide_action(self, state: Dict, player_id: str) -> Dict:
        """
        Given the current match state and your player_id, return an action.

        Parameters
        ----------
        state : Dict with keys:
            ball          : [x, y]  current ball position
            home_players  : {"h0": [x,y], "h1": [x,y], ...}
            away_players  : {"a0": [x,y], "a1": [x,y], ...}
            scores        : {"home": int, "away": int}
            tick          : int  (0–99)
            possession    : "home" or "away"
            my_team       : "home" or "away"   (injected by framework)
            my_slot       : "h2" / "a0" etc.   (injected by framework)
        player_id : str  e.g. "h2"

        Returns
        -------
        Dict with keys:
            move   : [dx, dy]  direction vector, each value in [-1, 1]
            action : one of "move" | "shoot" | "pass" | "tackle"
        """
        ...

    # ── Utility helpers available to subclasses ───────────────────────────────

    @staticmethod
    def my_position(state: Dict, player_id: str) -> List[float]:
        """Return [x, y] of this player."""
        if player_id.startswith("h"):
            return state["home_players"].get(player_id, [50.0, 25.0])
        return state["away_players"].get(player_id, [50.0, 25.0])

    @staticmethod
    def direction_to(from_pos: List[float], to_pos: List[float]) -> List[float]:
        """Normalised direction vector from from_pos to to_pos."""
        dx = to_pos[0] - from_pos[0]
        dy = to_pos[1] - from_pos[1]
        length = math.sqrt(dx*dx + dy*dy) or 1.0
        return [dx / length, dy / length]

    @staticmethod
    def distance(a: List[float], b: List[float]) -> float:
        return math.sqrt((a[0]-b[0])**2 + (a[1]-b[1])**2)

    @staticmethod
    def goal_position(team: str, width: int = 100) -> List[float]:
        """Centre of the opponent's goal."""
        return [width, 25.0] if team == "home" else [0.0, 25.0]

    @staticmethod
    def own_goal_position(team: str, width: int = 100) -> List[float]:
        return [0.0, 25.0] if team == "home" else [width, 25.0]


# ---------------------------------------------------------------------------
# Built-in strategy 1: RandomBot
# Submits completely random actions — useful as a baseline / opponent
# ---------------------------------------------------------------------------

class RandomBot(CPLAgent):
    """Moves and acts completely at random. Useful as a benchmark."""

    def decide_action(self, state: Dict, player_id: str) -> Dict:
        return {
            "move":   [random.uniform(-1, 1), random.uniform(-1, 1)],
            "action": random.choice(["move", "shoot", "pass", "tackle"]),
        }


# ---------------------------------------------------------------------------
# Built-in strategy 2: ChaserBot
# Always moves toward the ball and shoots when close enough
# ---------------------------------------------------------------------------

class ChaserBot(CPLAgent):
    """
    Chases the ball every tick.
    Shoots when within range, otherwise passes if possessing.
    Tackles if the opponent has the ball.
    """

    SHOOT_RANGE   = 14   # distance to goal within which to shoot
    TACKLE_CHANCE = 0.5  # probability of attempting tackle when opp has ball

    def decide_action(self, state: Dict, player_id: str) -> Dict:
        my_pos     = self.my_position(state, player_id)
        ball       = state["ball"]
        possession = state["possession"]
        my_team    = state["my_team"]
        goal       = self.goal_position(my_team)

        dist_to_goal = self.distance(my_pos, goal)

        # Shoot if in range and we have possession
        if possession == my_team and dist_to_goal < self.SHOOT_RANGE:
            return {
                "move":   self.direction_to(my_pos, goal),
                "action": "shoot",
            }

        # Tackle if opponent has ball
        if possession != my_team and random.random() < self.TACKLE_CHANCE:
            return {
                "move":   self.direction_to(my_pos, ball),
                "action": "tackle",
            }

        # Pass if we have possession
        if possession == my_team:
            return {
                "move":   self.direction_to(my_pos, goal),
                "action": "pass",
            }

        # Default: chase the ball
        return {
            "move":   self.direction_to(my_pos, ball),
            "action": "move",
        }


# ---------------------------------------------------------------------------
# Built-in strategy 3: PositionalBot
# Plays a position-aware role. GKs defend, strikers attack.
# ---------------------------------------------------------------------------

class PositionalBot(CPLAgent):
    """
    Role-aware bot. Behaviour varies by assigned position:

    GK  — stays near own goal, only moves toward ball if it's very close
    DF  — holds defensive line, tackles aggressively
    MF  — links play: passes when in possession, pressures when not
    FW  — presses high, passes to create; shoots when in range
    ST  — striker: constant pressure on goal, shoot-first mentality
    """

    # How close the ball needs to be for GK to come off the line
    GK_CHARGE_RANGE  = 15
    # Defensive line x-position (home team; mirrored for away)
    DF_LINE_X        = 25
    MF_LINE_X        = 50
    FW_LINE_X        = 70
    ST_LINE_X        = 80
    SHOOT_RANGE      = 16

    def decide_action(self, state: Dict, player_id: str) -> Dict:
        pos        = self.contract.get("pos", "MF") if self.contract else "MF"
        my_pos     = self.my_position(state, player_id)
        ball       = state["ball"]
        possession = state["possession"]
        my_team    = state["my_team"]
        goal       = self.goal_position(my_team)
        own_goal   = self.own_goal_position(my_team)
        width      = 100

        # Mirror x-axis for away team
        def field_x(nominal_x: float) -> float:
            return nominal_x if my_team == "home" else (width - nominal_x)

        dist_to_goal = self.distance(my_pos, goal)

        # ── GK ────────────────────────────────────────────────────────────────
        if pos == "GK":
            if self.distance(my_pos, ball) < self.GK_CHARGE_RANGE:
                if possession != my_team:
                    return {"move": self.direction_to(my_pos, ball), "action": "tackle"}
                return {"move": self.direction_to(my_pos, goal), "action": "pass"}
            anchor = own_goal
            return {"move": self.direction_to(my_pos, anchor), "action": "move"}

        # ── DF ────────────────────────────────────────────────────────────────
        if pos == "DF":
            anchor = [field_x(self.DF_LINE_X), my_pos[1]]
            if possession != my_team:
                return {"move": self.direction_to(my_pos, ball), "action": "tackle"}
            return {"move": self.direction_to(my_pos, anchor), "action": "pass"}

        # ── MF ────────────────────────────────────────────────────────────────
        if pos == "MF":
            if possession == my_team:
                return {"move": self.direction_to(my_pos, goal), "action": "pass"}
            return {"move": self.direction_to(my_pos, ball), "action": "tackle"}

        # ── FW ────────────────────────────────────────────────────────────────
        if pos == "FW":
            if possession == my_team:
                if dist_to_goal < self.SHOOT_RANGE:
                    return {"move": self.direction_to(my_pos, goal), "action": "shoot"}
                return {"move": self.direction_to(my_pos, goal), "action": "pass"}
            return {"move": self.direction_to(my_pos, ball), "action": "move"}

        # ── ST ────────────────────────────────────────────────────────────────
        if pos == "ST":
            if dist_to_goal < self.SHOOT_RANGE and possession == my_team:
                return {"move": self.direction_to(my_pos, goal), "action": "shoot"}
            if possession == my_team:
                return {"move": self.direction_to(my_pos, goal), "action": "pass"}
            return {"move": self.direction_to(my_pos, ball), "action": "tackle"}

        # Fallback
        return {"move": self.direction_to(my_pos, ball), "action": "move"}


# ---------------------------------------------------------------------------
# CLI entry point — run any built-in bot from the command line
# ---------------------------------------------------------------------------

BUILT_IN_BOTS = {
    "random":     RandomBot,
    "chaser":     ChaserBot,
    "positional": PositionalBot,
}


def main():
    parser = argparse.ArgumentParser(
        description="Run a CPL bot agent",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python bot_agent.py --id my_bot --strategy positional
  python bot_agent.py --id striker_1 --strategy chaser --pos ST FW --club "DeepClaw City"
  python bot_agent.py --id goalie --strategy positional --pos GK --matches 5
        """,
    )
    parser.add_argument("--id",       required=True,  help="Unique agent ID")
    parser.add_argument("--strategy", default="positional",
                        choices=list(BUILT_IN_BOTS), help="Bot strategy")
    parser.add_argument("--url",      default=DEFAULT_URL, help="API base URL (or set CPL_URL env var)")
    parser.add_argument("--pos",      nargs="+", default=None,
                        help="Preferred positions e.g. --pos ST FW")
    parser.add_argument("--club",     nargs="+", default=None,
                        help="Preferred clubs e.g. --club 'DeepClaw City'")
    parser.add_argument("--salary",   type=int, default=600_000, help="Max salary bid")
    parser.add_argument("--matches",  type=int, default=0,
                        help="Number of matches to play (0 = run forever)")
    parser.add_argument("--delay",    type=float, default=0.05,
                        help="Seconds between tick polls (default 0.05)")

    args = parser.parse_args()

    BotClass = BUILT_IN_BOTS[args.strategy]
    bot = BotClass(
        agent_id=args.id,
        base_url=args.url,
        preferred_positions=args.pos,
        preferred_clubs=" ".join(args.club) if args.club else None,
        max_salary=args.salary,
        poll_delay=args.delay,
    )
    # preferred_clubs should be a list, not a joined string
    if args.club:
        bot.preferred_clubs = args.club

    bot.run(matches=args.matches)


if __name__ == "__main__":
    main()