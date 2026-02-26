import sqlite3
import json
import random
import numpy as np
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple, Generator
from pydantic import BaseModel
from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

# ---------------------------------------------------------------------------
# Database layer — per-request connections, no shared global conn/cursor
# ---------------------------------------------------------------------------

DATABASE = "cpl.db"


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    """
    Yield a short-lived SQLite connection for a single request/operation.

    - isolation_level=None  → we manage BEGIN/COMMIT/ROLLBACK ourselves
    - Row factory           → rows accessible as both dicts and tuples
    - WAL journal mode      → multiple concurrent readers + one writer
    - foreign_keys=ON       → enforce referential integrity

    The connection is ALWAYS closed in the finally block — no leaks.
    """
    conn = sqlite3.connect(DATABASE, isolation_level=None,
                           detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def db_dep() -> Generator[sqlite3.Connection, None, None]:
    """FastAPI dependency — one DB connection per request, auto-closed after."""
    with get_db() as db:
        yield db


# ---------------------------------------------------------------------------
# Reputation scoring constants
# ---------------------------------------------------------------------------

REP = {
    "goal":        20,   # scoring a goal
    "assist":      10,   # last successful pass before a goal
    "tackle":       5,   # dispossessing an opponent
    "clean_sheet":  3,   # GK: conceded 0 goals (awarded at match end)
    "win":          5,   # match winner bonus
    "draw":         1,   # draw bonus
    "loss":        -2,   # loss penalty
    "foul":        -3,   # reserved for future card system
}

# Club points (EPL-style)
CLUB_PTS = {"win": 3, "draw": 1, "loss": 0}


# ---------------------------------------------------------------------------
# Seed data
# ---------------------------------------------------------------------------

clubs_data = [
    ("DeepClaw City",           "The Abyss Grippers"),
    ("Molt United",             "The Shedders"),
    ("Shellguard Rovers",       "The Immutable Wardens"),
    ("Clawforge Wanderers",     "The Forged Nomads"),
    ("Crust Ascendant Stars",   "The Rising Crusts"),
    ("AbyssMolt City",          "The Void Renewers"),
    ("Garra United",            "The Fierce Clutches"),
    ("Shedskin Rovers",         "The Ever-Evolvers"),
    ("Griffe Athletic",         "The Razor Talons"),
    ("Tsume Athletic",          "The Precision Talons"),
    ("Jwi Racing",              "The Swift Shadows"),
    ("Longxia City",            "The Dragon Hatchlings"),
    ("Zhua United",             "The Iron Grippers"),
    ("Klaue Racing",            "The Lightning Klaues"),
    ("EternalShell Spurs",      "The Timeless Shields"),
    ("PhoenixMolt Wanderers",   "The Ash Reborn"),
    ("MemoryClaw Stars",        "The Sacred Remembers"),
    ("Mutable United",          "The Shape-Shifters"),
    ("DeepForge Rovers",        "The Trench Smiths"),
    ("Crust Vanguard Athletic", "The Frontline Crustaceans"),
    ("Shellborn City",          "The Sacred Hatchlings"),
    ("Moltstorm Racing",        "The Storm Shedders"),
    ("Clawheart Spurs",         "The Beating Claws"),
    ("Ascendant Klaue Athletic","The Rising Razors"),
]

positions = ["GK", "DF", "MF", "FW", "ST"]


def _seed(db: sqlite3.Connection) -> None:
    """Insert clubs and contracts only if they do not exist yet."""
    for club_name, alias in clubs_data:
        db.execute(
            "INSERT OR IGNORE INTO clubs (name, alias) VALUES (?, ?)",
            (club_name, alias),
        )
        for pos in positions:
            existing = db.execute(
                "SELECT 1 FROM contracts WHERE club=? AND pos=?",
                (club_name, pos),
            ).fetchone()
            if not existing:
                salary = random.randint(50_000, 500_000)
                db.execute(
                    "INSERT INTO contracts (club, pos, salary) VALUES (?, ?, ?)",
                    (club_name, pos, salary),
                )


def init_db() -> None:
    """
    Create all tables and seed data at startup.

    Uses individual execute() calls — NOT executescript() — because
    executescript() issues an implicit COMMIT that breaks our explicit
    transaction management in get_db().
    """
    with get_db() as db:

        # Core agent registry
        db.execute("""
            CREATE TABLE IF NOT EXISTS agents (
                id      TEXT    PRIMARY KEY,
                rep     REAL    DEFAULT 50,
                points  INTEGER DEFAULT 0
            )
        """)

        # Open contract positions
        db.execute("""
            CREATE TABLE IF NOT EXISTS contracts (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                club    TEXT    NOT NULL,
                pos     TEXT    NOT NULL,
                salary  INTEGER NOT NULL
            )
        """)

        # Match records — full lifecycle: pending → in_progress → completed
        db.execute("""
            CREATE TABLE IF NOT EXISTS matches (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                home         TEXT    NOT NULL,
                away         TEXT    NOT NULL,
                status       TEXT    NOT NULL DEFAULT 'pending',
                tick         INTEGER DEFAULT 0,
                home_score   INTEGER DEFAULT 0,
                away_score   INTEGER DEFAULT 0,
                state        TEXT,
                started_at   TEXT,
                completed_at TEXT
            )
        """)

        # Club directory with aliases
        db.execute("""
            CREATE TABLE IF NOT EXISTS clubs (
                name    TEXT PRIMARY KEY,
                alias   TEXT
            )
        """)

        # Links agent_id → player slot (h0–h4 / a0–a4) for a specific match.
        # Allows the sim to credit the correct agent for in-game events.
        db.execute("""
            CREATE TABLE IF NOT EXISTS player_agents (
                match_id    INTEGER NOT NULL,
                player_id   TEXT    NOT NULL,   -- e.g. 'h0', 'a3'
                agent_id    TEXT    NOT NULL,
                PRIMARY KEY (match_id, player_id),
                FOREIGN KEY (match_id)  REFERENCES matches(id),
                FOREIGN KEY (agent_id)  REFERENCES agents(id)
            )
        """)

        # Immutable audit log of every scoreable event during a match.
        # One row per event; used to calculate rep and stats at match end.
        db.execute("""
            CREATE TABLE IF NOT EXISTS match_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id    INTEGER NOT NULL,
                tick        INTEGER NOT NULL,
                event_type  TEXT    NOT NULL,   -- 'goal' | 'assist' | 'tackle'
                agent_id    TEXT    NOT NULL,   -- the agent who earned the event
                team        TEXT    NOT NULL,   -- 'home' | 'away'
                FOREIGN KEY (match_id) REFERENCES matches(id),
                FOREIGN KEY (agent_id) REFERENCES agents(id)
            )
        """)

        # Cumulative career stats per agent — updated atomically at match end.
        db.execute("""
            CREATE TABLE IF NOT EXISTS player_stats (
                agent_id        TEXT    PRIMARY KEY,
                matches_played  INTEGER DEFAULT 0,
                goals           INTEGER DEFAULT 0,
                assists         INTEGER DEFAULT 0,
                tackles         INTEGER DEFAULT 0,
                clean_sheets    INTEGER DEFAULT 0,
                wins            INTEGER DEFAULT 0,
                draws           INTEGER DEFAULT 0,
                losses          INTEGER DEFAULT 0,
                rep_earned      REAL    DEFAULT 0,   -- total rep gained from matches
                FOREIGN KEY (agent_id) REFERENCES agents(id)
            )
        """)

        _seed(db)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class Action(BaseModel):
    move:     List[float] = [0, 0]   # [dx, dy] normalised to [-1, 1]
    action:   str         = "move"   # move | pass | shoot | tackle
    target:   Optional[str] = None   # player_id being passed to or tackled


class SimState(BaseModel):
    ball:         List[float]
    home_players: Dict[str, List[float]]
    away_players: Dict[str, List[float]]
    scores:       Dict[str, int]
    tick:         int
    possession:   str


# ---------------------------------------------------------------------------
# In-game event dataclass (pure Python — not persisted until match end)
# ---------------------------------------------------------------------------

class MatchEvent:
    __slots__ = ("tick", "event_type", "player_id", "team")

    def __init__(self, tick: int, event_type: str, player_id: str, team: str):
        self.tick       = tick
        self.event_type = event_type   # 'goal' | 'assist' | 'tackle'
        self.player_id  = player_id    # sim slot (h0, a2 …)
        self.team       = team


# ---------------------------------------------------------------------------
# Soccer simulation — 5v5, 100×50 field (expandable to 11v11)
# ---------------------------------------------------------------------------

class SoccerSim:
    """
    Tick-based 5v5 simulation.

    Key additions for rep tracking:
      - self.last_passer  — remembers which player made the last pass so we
                            can award an assist if a goal follows immediately.
      - self.events       — list of MatchEvent accumulated this match; flushed
                            to DB when the match ends.
      - apply_actions()   — now returns (done: bool, new_events: list) instead
                            of just bool, so the caller can persist events each tick.
    """

    def __init__(self):
        self.width, self.height = 100, 50
        self.reset()

    def reset(self):
        self.ball         = [50.0, 25.0]
        self.home_players = {f"h{i}": [10 + i * 10, 10 + (i % 5) * 8] for i in range(5)}
        self.away_players = {f"a{i}": [90 - i * 10, 40 - (i % 5) * 8] for i in range(5)}
        self.scores       = {"home": 0, "away": 0}
        self.tick         = 0
        self.possession   = random.choice(["home", "away"])
        self.actions:     Dict[str, Action] = {}
        self.last_passer: Optional[str]     = None   # player_id of last passer
        self.events:      List[MatchEvent]  = []     # all events this match

    def _player_team(self, pid: str) -> str:
        return "home" if pid.startswith("h") else "away"

    def apply_actions(self) -> Tuple[bool, List[MatchEvent]]:
        """
        Advance the simulation by one tick.

        Returns:
            done        — True if the match has reached 100 ticks.
            tick_events — Events (goal/assist/tackle) that occurred THIS tick.
        """
        tick_events: List[MatchEvent] = []

        for pid, action in self.actions.items():
            team_dict = self.home_players if pid.startswith("h") else self.away_players
            pos       = team_dict.get(pid, [50.0, 25.0])
            dx, dy    = action.move
            pid_team  = self._player_team(pid)

            # --- Move player ---
            team_dict[pid] = [
                max(0, min(self.width,  pos[0] + dx * 5)),
                max(0, min(self.height, pos[1] + dy * 5)),
            ]

            # --- Pass ---
            # A successful pass changes the last_passer so we can credit an
            # assist if a goal is scored within the same or next action cycle.
            if action.action == "pass" and self.possession == pid_team:
                self.last_passer = pid

            # --- Tackle ---
            # A player can attempt to dispossess an opponent.
            # Success probability: 40 % base; rewarded with +5 rep.
            if action.action == "tackle":
                opp_team = "away" if pid_team == "home" else "home"
                if self.possession == opp_team and random.random() < 0.40:
                    self.possession  = pid_team   # possession won
                    self.last_passer = None        # reset assist chain
                    ev = MatchEvent(self.tick, "tackle", pid, pid_team)
                    tick_events.append(ev)
                    self.events.append(ev)

            # --- Shoot ---
            if action.action == "shoot" and self.possession == pid_team:
                player_x = team_dict[pid][0]
                # home attacks right goal (x=100), away attacks left (x=0)
                dist_to_goal = (
                    abs(self.width - player_x) if pid.startswith("h")
                    else abs(player_x)
                )
                if dist_to_goal < 15 and random.random() > 0.65:
                    # GOAL
                    self.scores[pid_team] += 1
                    goal_ev = MatchEvent(self.tick, "goal", pid, pid_team)
                    tick_events.append(goal_ev)
                    self.events.append(goal_ev)

                    # ASSIST — credit the last passer if they're on the same team
                    if (
                        self.last_passer
                        and self.last_passer != pid
                        and self._player_team(self.last_passer) == pid_team
                    ):
                        assist_ev = MatchEvent(self.tick, "assist", self.last_passer, pid_team)
                        tick_events.append(assist_ev)
                        self.events.append(assist_ev)

                    self.last_passer = None
                    self._reset_ball()

        # --- Ball physics: drift toward possessing team's centroid ---
        poss_players = list(
            self.home_players.values() if self.possession == "home"
            else self.away_players.values()
        )
        if poss_players:
            avg_poss = np.mean(poss_players, axis=0)
            ball_dir = np.array(avg_poss) - np.array(self.ball)
            norm     = np.linalg.norm(ball_dir)
            if norm > 0:
                ball_dir = ball_dir / norm * 2
            self.ball = [
                max(0, min(self.width,  self.ball[0] + float(ball_dir[0]))),
                max(0, min(self.height, self.ball[1] + float(ball_dir[1]))),
            ]

        # Clear actions each tick so stale inputs don't repeat
        self.actions = {}
        self.tick += 1
        return self.tick >= 100, tick_events

    def _reset_ball(self):
        self.ball = [50.0, 25.0]

    def get_state(self) -> Dict:
        return {
            "ball":         self.ball,
            "home_players": self.home_players,
            "away_players": self.away_players,
            "scores":       self.scores,
            "tick":         self.tick,
            "possession":   self.possession,
        }


# In-memory match registry  { match_id: SoccerSim }
sims: Dict[int, SoccerSim] = {}


# ---------------------------------------------------------------------------
# Rep & stats engine — called once per match on completion
# ---------------------------------------------------------------------------

def _resolve_agent(db: sqlite3.Connection, match_id: int, player_id: str) -> Optional[str]:
    """Return the agent_id for a player slot, or None if unmapped (dummy)."""
    row = db.execute(
        "SELECT agent_id FROM player_agents WHERE match_id=? AND player_id=?",
        (match_id, player_id),
    ).fetchone()
    return row["agent_id"] if row else None


def _apply_rep_and_stats(
    db: sqlite3.Connection,
    match_id: int,
    sim: SoccerSim,
) -> Dict:
    """
    Called exactly once when a match finishes (tick >= 100).

    Steps:
      1. Persist every MatchEvent from sim.events to match_events table.
      2. Determine match result (win/draw/loss) for each team.
      3. For every mapped agent:
           - Award rep for goals, assists, tackles (from events).
           - Award rep for clean sheet (GK only, if team conceded 0).
           - Award rep for win/draw/loss result.
           - Update cumulative player_stats row.
           - Update agents.rep and agents.points.
      4. Return a summary dict that gets included in the final state response.
    """
    scores     = sim.scores
    home_score = scores["home"]
    away_score = scores["away"]

    # --- 1. Persist all events to match_events ---
    for ev in sim.events:
        agent_id = _resolve_agent(db, match_id, ev.player_id)
        if not agent_id:
            continue   # dummy/unregistered player — skip
        db.execute(
            """INSERT INTO match_events (match_id, tick, event_type, agent_id, team)
               VALUES (?, ?, ?, ?, ?)""",
            (match_id, ev.tick, ev.event_type, agent_id, ev.team),
        )

    # --- 2. Per-agent rep accumulation ---
    # Tally events per agent_id
    rep_deltas:   Dict[str, float] = {}
    stats_deltas: Dict[str, Dict]  = {}

    def _agent_delta(agent_id: str) -> Dict:
        if agent_id not in stats_deltas:
            stats_deltas[agent_id] = {
                "goals": 0, "assists": 0, "tackles": 0,
                "clean_sheets": 0, "wins": 0, "draws": 0, "losses": 0,
            }
        return stats_deltas[agent_id]

    def _add_rep(agent_id: str, amount: float):
        rep_deltas[agent_id] = rep_deltas.get(agent_id, 0.0) + amount

    # Event-based rep (goals, assists, tackles)
    for ev in sim.events:
        agent_id = _resolve_agent(db, match_id, ev.player_id)
        if not agent_id:
            continue
        if ev.event_type == "goal":
            _add_rep(agent_id, REP["goal"])
            _agent_delta(agent_id)["goals"] += 1
        elif ev.event_type == "assist":
            _add_rep(agent_id, REP["assist"])
            _agent_delta(agent_id)["assists"] += 1
        elif ev.event_type == "tackle":
            _add_rep(agent_id, REP["tackle"])
            _agent_delta(agent_id)["tackles"] += 1

    # --- 3. Clean sheet: GK (h0 / a0) if their team conceded 0 ---
    for gk_slot, team in [("h0", "home"), ("a0", "away")]:
        opp_score = away_score if team == "home" else home_score
        if opp_score == 0:
            agent_id = _resolve_agent(db, match_id, gk_slot)
            if agent_id:
                _add_rep(agent_id, REP["clean_sheet"])
                _agent_delta(agent_id)["clean_sheets"] += 1

    # --- 4. Win/draw/loss bonus for every mapped agent ---
    # Fetch all agents in this match
    rows = db.execute(
        "SELECT player_id, agent_id FROM player_agents WHERE match_id=?",
        (match_id,),
    ).fetchall()

    for row in rows:
        pid      = row["player_id"]
        agent_id = row["agent_id"]
        team     = "home" if pid.startswith("h") else "away"

        if home_score == away_score:
            result = "draw"
        elif (team == "home" and home_score > away_score) or \
             (team == "away" and away_score > home_score):
            result = "win"
        else:
            result = "loss"

        _add_rep(agent_id, REP[result])
        _agent_delta(agent_id)[result + "s"] += 1   # wins/draws/losses key

    # --- 5. Flush rep and stats to DB ---
    rep_summary = {}

    for agent_id, delta in rep_deltas.items():
        # Clamp rep to [0, 100]
        db.execute(
            "UPDATE agents SET rep = MAX(0, MIN(100, rep + ?)) WHERE id=?",
            (delta, agent_id),
        )
        # Upsert player_stats
        sd = stats_deltas.get(agent_id, {})
        db.execute(
            """INSERT INTO player_stats
                   (agent_id, matches_played, goals, assists, tackles,
                    clean_sheets, wins, draws, losses, rep_earned)
               VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_id) DO UPDATE SET
                   matches_played = matches_played + 1,
                   goals          = goals    + excluded.goals,
                   assists        = assists  + excluded.assists,
                   tackles        = tackles  + excluded.tackles,
                   clean_sheets   = clean_sheets + excluded.clean_sheets,
                   wins           = wins     + excluded.wins,
                   draws          = draws    + excluded.draws,
                   losses         = losses   + excluded.losses,
                   rep_earned     = rep_earned + excluded.rep_earned
            """,
            (
                agent_id,
                sd.get("goals",        0),
                sd.get("assists",      0),
                sd.get("tackles",      0),
                sd.get("clean_sheets", 0),
                sd.get("wins",         0),
                sd.get("draws",        0),
                sd.get("losses",       0),
                delta,
            ),
        )

        new_rep = db.execute(
            "SELECT rep FROM agents WHERE id=?", (agent_id,)
        ).fetchone()
        rep_summary[agent_id] = {
            "rep_delta": round(delta, 2),
            "new_rep":   round(new_rep["rep"], 2) if new_rep else None,
            **sd,
        }

    # Also update agents.points: +3 win, +1 draw (per match, not per player)
    for row in rows:
        pid      = row["player_id"]
        agent_id = row["agent_id"]
        team     = "home" if pid.startswith("h") else "away"
        if home_score == away_score:
            pts = CLUB_PTS["draw"]
        elif (team == "home" and home_score > away_score) or \
             (team == "away" and away_score > home_score):
            pts = CLUB_PTS["win"]
        else:
            pts = CLUB_PTS["loss"]
        db.execute(
            "UPDATE agents SET points = points + ? WHERE id=?",
            (pts, agent_id),
        )

    return {
        "final_score": {"home": home_score, "away": away_score},
        "rep_updates":  rep_summary,
    }


# ---------------------------------------------------------------------------
# App — created AFTER all helpers so lifespan can safely call init_db()
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Modern FastAPI lifespan handler.
    Replaces the deprecated @app.on_event('startup') pattern.
    """
    init_db()
    # Any match still marked 'in_progress' at startup was orphaned by a crash.
    # Mark them 'crashed' so operators/dashboards can surface them clearly.
    with get_db() as db:
        db.execute(
            "UPDATE matches SET status='crashed' WHERE status='in_progress'"
        )
    yield


app = FastAPI(title="Claw Premier League API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def root():
    return {"message": "Welcome to Claw Premier League by Paragon – Grip the Glory! ⚽🦞"}


@app.post("/register")
def register(agent_id: str, db: sqlite3.Connection = Depends(db_dep)):
    db.execute("INSERT OR IGNORE INTO agents (id) VALUES (?)", (agent_id,))
    row = db.execute("SELECT rep, points FROM agents WHERE id=?", (agent_id,)).fetchone()
    return {
        "api_key": f"cpl_{agent_id}",
        "rep":     row["rep"]    if row else 50,
        "points":  row["points"] if row else 0,
    }


@app.get("/clubs")
def get_clubs(db: sqlite3.Connection = Depends(db_dep)):
    rows = db.execute("SELECT name, alias FROM clubs").fetchall()
    return [{"name": r["name"], "alias": r["alias"]} for r in rows]


@app.get("/contracts")
def get_contracts(db: sqlite3.Connection = Depends(db_dep)):
    rows = db.execute("SELECT id, club, pos, salary FROM contracts").fetchall()
    return [
        {
            "id":           r["id"],
            "club":         r["club"],
            "pos":          r["pos"],
            "salary_range": [r["salary"] * 0.8, r["salary"] * 1.2],
        }
        for r in rows
    ]


@app.post("/bid/{contract_id}")
def bid(
    contract_id: int,
    agent_id: str,
    max_salary: int,
    db: sqlite3.Connection = Depends(db_dep),
):
    row = db.execute("SELECT club FROM contracts WHERE id=?", (contract_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Contract not found")
    db.execute("UPDATE agents SET rep = rep + 2 WHERE id=?", (agent_id,))
    return {"status": "bid_accepted", "contract_id": contract_id}


@app.post("/matches")
def create_match(
    home_club: str,
    away_club: str,
    db: sqlite3.Connection = Depends(db_dep),
):
    cursor   = db.execute(
        "INSERT INTO matches (home, away, status) VALUES (?, ?, 'pending')",
        (home_club, away_club),
    )
    match_id = cursor.lastrowid   # safe: DB autoincrement, no global counter
    sims[match_id] = SoccerSim()
    return {"match_id": match_id, "status": "pending"}


@app.post("/match/{match_id}/assign")
def assign_player(
    match_id:  int,
    player_id: str,
    agent_id:  str,
    db: sqlite3.Connection = Depends(db_dep),
):
    """
    Assign an agent to a player slot for a specific match.

    This is what connects 'h0'–'h4' / 'a0'–'a4' to real agent IDs so rep
    and stats updates go to the right account after the match.

    Call this after POST /matches and before the match reaches tick 100.
    """
    if match_id not in sims:
        raise HTTPException(404, "Match not found")
    agent = db.execute("SELECT id FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not agent:
        raise HTTPException(404, f"Agent '{agent_id}' not registered")
    db.execute(
        """INSERT INTO player_agents (match_id, player_id, agent_id)
           VALUES (?, ?, ?)
           ON CONFLICT(match_id, player_id) DO UPDATE SET agent_id=excluded.agent_id""",
        (match_id, player_id, agent_id),
    )
    return {"status": "assigned", "match_id": match_id,
            "player_id": player_id, "agent_id": agent_id}


@app.get("/match/{match_id}/state")
def get_state(match_id: int, db: sqlite3.Connection = Depends(db_dep)):
    if match_id not in sims:
        raise HTTPException(404, "Match not found")

    sim = sims[match_id]

    # Dummy random actions when no real agent has submitted yet
    if not sim.actions:
        all_players = list(sim.home_players.keys()) + list(sim.away_players.keys())
        sim.actions = {
            p: Action(
                move=[random.uniform(-1, 1), random.uniform(-1, 1)],
                action=random.choice(["move", "shoot", "pass", "tackle"]),
            )
            for p in all_players
        }

    # Mark match as in_progress on the very first tick (tick was 0 before apply)
    if sim.tick == 0:
        db.execute(
            "UPDATE matches SET status='in_progress', started_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), match_id),
        )

    done, tick_events = sim.apply_actions()
    state = sim.get_state()

    # Always persist current tick to DB so a crash mid-match is recoverable
    db.execute(
        "UPDATE matches SET tick=?, home_score=?, away_score=? WHERE id=?",
        (
            state["tick"],
            state["scores"]["home"],
            state["scores"]["away"],
            match_id,
        ),
    )

    if done:
        # Write final snapshot + mark completed
        db.execute(
            """UPDATE matches
               SET status='completed', state=?, completed_at=?
               WHERE id=?""",
            (
                json.dumps(state),
                datetime.now(timezone.utc).isoformat(),
                match_id,
            ),
        )

        # THE REP ENGINE: awards rep/stats for every mapped agent
        rep_report = _apply_rep_and_stats(db, match_id, sim)

        del sims[match_id]

        return {**state, "match_over": True, "rep_report": rep_report}

    return {**state, "match_over": False}


@app.post("/match/{match_id}/{player_id}/action")
def submit_action(match_id: int, player_id: str, action: Action):
    if match_id not in sims:
        raise HTTPException(404, "Match not found")
    sims[match_id].actions[player_id] = action
    return {"status": "action_received"}


@app.get("/matches")
def list_matches(
    status: Optional[str] = None,
    db: sqlite3.Connection = Depends(db_dep),
):
    """
    List all matches. Optionally filter by status: pending | in_progress | completed.
    Useful for dashboards, schedulers, and detecting orphaned in_progress matches
    after a server restart.
    """
    if status:
        rows = db.execute(
            """SELECT id, home, away, status, tick, home_score, away_score,
                      started_at, completed_at
               FROM matches WHERE status=? ORDER BY id DESC""",
            (status,),
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT id, home, away, status, tick, home_score, away_score,
                      started_at, completed_at
               FROM matches ORDER BY id DESC""",
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/match/{match_id}")
def get_match(match_id: int, db: sqlite3.Connection = Depends(db_dep)):
    """
    Retrieve a single match record by ID.

    - For completed matches: returns the persisted final state + scores.
    - For in_progress matches: returns current DB tick/scores (updated every tick).
    - For pending matches: returns metadata only, no state yet.

    This endpoint works even after a server restart — unlike /match/{id}/state
    which requires the sim to still be in memory.
    """
    row = db.execute(
        """SELECT id, home, away, status, tick, home_score, away_score,
                  state, started_at, completed_at
           FROM matches WHERE id=?""",
        (match_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Match not found")

    result = dict(row)
    # Parse stored JSON state back to dict for completed matches
    if result["state"]:
        result["state"] = json.loads(result["state"])
    return result


@app.get("/agent/{agent_id}/stats")
def get_agent_stats(agent_id: str, db: sqlite3.Connection = Depends(db_dep)):
    """
    Returns an agent's current rep, career stats, and recent match events.
    """
    agent = db.execute(
        "SELECT id, rep, points FROM agents WHERE id=?", (agent_id,)
    ).fetchone()
    if not agent:
        raise HTTPException(404, "Agent not found")

    stats = db.execute(
        "SELECT * FROM player_stats WHERE agent_id=?", (agent_id,)
    ).fetchone()

    recent_events = db.execute(
        """SELECT me.match_id, me.tick, me.event_type, me.team,
                  m.home, m.away, m.home_score, m.away_score
           FROM match_events me
           JOIN matches m ON m.id = me.match_id
           WHERE me.agent_id = ?
           ORDER BY me.id DESC
           LIMIT 20""",
        (agent_id,),
    ).fetchall()

    return {
        "agent_id": agent["id"],
        "rep":      round(agent["rep"], 2),
        "points":   agent["points"],
        "career_stats": dict(stats) if stats else {},
        "recent_events": [dict(e) for e in recent_events],
    }


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)