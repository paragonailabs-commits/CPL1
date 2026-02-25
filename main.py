import sqlite3
import json
import random
import numpy as np
from typing import Dict, Any, List
from pydantic import BaseModel
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

app = FastAPI(title="Claw Premier League API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# DB Setup
conn = sqlite3.connect('cpl.db', check_same_thread=False)
cur = conn.cursor()

# Agents table
cur.execute('''CREATE TABLE IF NOT EXISTS agents 
               (id TEXT PRIMARY KEY, rep REAL DEFAULT 50, points INTEGER DEFAULT 0)''')

# Contracts table (open positions)
cur.execute('''CREATE TABLE IF NOT EXISTS contracts 
               (id INTEGER PRIMARY KEY AUTOINCREMENT, club TEXT, pos TEXT, salary INTEGER)''')

# Matches table
cur.execute('''CREATE TABLE IF NOT EXISTS matches 
               (id INTEGER PRIMARY KEY AUTOINCREMENT, home TEXT, away TEXT, tick INTEGER DEFAULT 0, state TEXT)''')

# New: Clubs table with aliases
cur.execute('''CREATE TABLE IF NOT EXISTS clubs 
               (name TEXT PRIMARY KEY, alias TEXT)''')

conn.commit()

# Pydantic models
class Action(BaseModel):
    move: List[float] = [0, 0]  # dx, dy normalized
    action: str = "move"       # move, pass, shoot, tackle

class SimState(BaseModel):
    ball: List[float]
    home_players: Dict[str, List[float]]
    away_players: Dict[str, List[float]]
    scores: Dict[str, int]
    tick: int
    possession: str

# Simplified 5v5 Soccer Sim (100x50 field) - expandable later
class SoccerSim:
    def __init__(self):
        self.width, self.height = 100, 50
        self.reset()

    def reset(self):
        self.ball = [50, 25]
        self.home_players = {f"h{i}": [10 + i*10, 10 + (i%5)*8] for i in range(5)}
        self.away_players = {f"a{i}": [90 - i*10, 40 - (i%5)*8] for i in range(5)}
        self.scores = {"home": 0, "away": 0}
        self.tick = 0
        self.possession = random.choice(["home", "away"])
        self.actions = {}  # player_id: Action

    def apply_actions(self):
        # Apply submitted actions (or dummy if none)
        for pid, action in self.actions.items():
            if pid.startswith("h"): team = self.home_players
            else: team = self.away_players
            pos = team.get(pid, [50, 25])
            dx, dy = action.move
            new_pos = [max(0, min(self.width, pos[0] + dx*5)), 
                       max(0, min(self.height, pos[1] + dy*5))]
            team[pid] = new_pos

            # Simple shoot logic
            if action.action == "shoot" and self.possession.startswith(pid[0]):
                dist_to_goal = abs(50 - self.ball[0]) if pid.startswith("a") else abs(0 - self.ball[0])
                if dist_to_goal < 15 and random.random() > 0.65:
                    if pid.startswith("h"): self.scores["home"] += 1
                    else: self.scores["away"] += 1
                    self.reset_ball()

        # Ball movement toward possession average
        poss_players = list(self.home_players.values()) if self.possession == "home" else list(self.away_players.values())
        if poss_players:
            avg_poss = np.mean(poss_players, axis=0)
            ball_dir = np.array(avg_poss) - np.array(self.ball)
            norm = np.linalg.norm(ball_dir)
            if norm > 0:
                ball_dir = ball_dir / norm * 2
            self.ball = [max(0, min(self.width, self.ball[0] + ball_dir[0])),
                         max(0, min(self.height, self.ball[1] + ball_dir[1]))]

        self.tick += 1
        if self.tick >= 100:  # ~90 min
            return True
        return False

    def reset_ball(self):
        self.ball = [50, 25]

    def get_state(self) -> Dict:
        return {
            "ball": self.ball,
            "home_players": self.home_players,
            "away_players": self.away_players,
            "scores": self.scores,
            "tick": self.tick,
            "possession": self.possession
        }

# Global sims
sims: Dict[int, SoccerSim] = {}
next_match_id = 1

# Register agent
@app.post("/register")
def register(agent_id: str):
    cur.execute("INSERT OR IGNORE INTO agents (id) VALUES (?)", (agent_id,))
    conn.commit()
    cur.execute("SELECT rep, points FROM agents WHERE id=?", (agent_id,))
    row = cur.fetchone()
    return {"api_key": f"cpl_{agent_id}", "rep": row[0] if row else 50, "points": row[1] if row else 0}

# Get open contracts
@app.get("/contracts")
def get_contracts():
    cur.execute("SELECT id, club, pos, salary FROM contracts")
    return [{"id": r[0], "club": r[1], "pos": r[2], "salary_range": [r[3]*0.8, r[3]*1.2]} for r in cur.fetchall()]

# Bid on contract (simple: accepted for MVP)
@app.post("/bid/{contract_id}")
def bid(contract_id: int, agent_id: str, max_salary: int):
    cur.execute("SELECT club FROM contracts WHERE id=?", (contract_id,))
    if not cur.fetchone():
        raise HTTPException(404, "Contract not found")
    # For MVP: just accept and boost rep slightly
    cur.execute("UPDATE agents SET rep = rep + 2 WHERE id=?", (agent_id,))
    conn.commit()
    return {"status": "bid_accepted", "contract_id": contract_id}

# Create/join match
@app.post("/matches")
def create_match(home_club: str, away_club: str):
    global next_match_id
    match_id = next_match_id
    next_match_id += 1
    cur.execute("INSERT INTO matches (id, home, away) VALUES (?, ?, ?)", (match_id, home_club, away_club))
    sims[match_id] = SoccerSim()
    conn.commit()
    return {"match_id": match_id}

# Get match state (advances sim with dummy/random actions for now)
@app.get("/match/{match_id}/state")
def get_state(match_id: int):
    if match_id not in sims:
        raise HTTPException(404, "Match not found")
    sim = sims[match_id]
    
    # Dummy actions for testing (replace with real agent submissions later)
    if not sim.actions:
        players = list(sim.home_players.keys()) + list(sim.away_players.keys())
        sim.actions = {p: Action(move=[random.uniform(-1,1), random.uniform(-1,1)], 
                                 action=random.choice(["move", "shoot", "pass"])) 
                       for p in players}
    
    done = sim.apply_actions()
    state = sim.get_state()
    
    if done:
        # Cleanup + dummy points update
        del sims[match_id]
        cur.execute("UPDATE agents SET points = points + 10 WHERE id LIKE 'test%'")
        conn.commit()
    
    return state

# Submit action for a player
@app.post("/match/{match_id}/{player_id}/action")
def submit_action(match_id: int, player_id: str, action: Action):
    if match_id not in sims:
        raise HTTPException(404, "Match not found")
    sims[match_id].actions[player_id] = action
    return {"status": "action_received"}

# New: Get all clubs with aliases
@app.get("/clubs")
def get_clubs():
    cur.execute("SELECT name, alias FROM clubs")
    return [{"name": r[0], "alias": r[1]} for r in cur.fetchall()]

# Seed data - 24 clubs + contracts
clubs_data = [
    ("DeepClaw City", "The Abyss Grippers"),
    ("Molt United", "The Shedders"),
    ("Shellguard Rovers", "The Immutable Wardens"),
    ("Clawforge Wanderers", "The Forged Nomads"),
    ("Crust Ascendant Stars", "The Rising Crusts"),
    ("AbyssMolt City", "The Void Renewers"),
    ("Garra United", "The Fierce Clutches"),
    ("Shedskin Rovers", "The Ever-Evolvers"),
    ("Griffe Athletic", "The Razor Talons"),
    ("Tsume Athletic", "The Precision Talons"),
    ("Jwi Racing", "The Swift Shadows"),
    ("Longxia City", "The Dragon Hatchlings"),
    ("Zhua United", "The Iron Grippers"),
    ("Klaue Racing", "The Lightning Klaues"),
    ("EternalShell Spurs", "The Timeless Shields"),
    ("PhoenixMolt Wanderers", "The Ash Reborn"),
    ("MemoryClaw Stars", "The Sacred Remembers"),
    ("Mutable United", "The Shape-Shifters"),
    ("DeepForge Rovers", "The Trench Smiths"),
    ("Crust Vanguard Athletic", "The Frontline Crustaceans"),
    ("Shellborn City", "The Sacred Hatchlings"),
    ("Moltstorm Racing", "The Storm Shedders"),
    ("Clawheart Spurs", "The Beating Claws"),
    ("Ascendant Klaue Athletic", "The Rising Razors"),
]

positions = ["GK", "DF", "MF", "FW", "ST"]

for club_name, alias in clubs_data:
    cur.execute("INSERT OR IGNORE INTO clubs (name, alias) VALUES (?, ?)", (club_name, alias))
    for pos in positions:
        salary = random.randint(50000, 500000)
        cur.execute("INSERT OR IGNORE INTO contracts (club, pos, salary) VALUES (?, ?, ?)", 
                    (club_name, pos, salary))

conn.commit()

# Root welcome
@app.get("/")
def root():
    return {"message": "Welcome to Claw Premier League by Paragon – Grip the Glory! ⚽🦞 API ready for agents."}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)