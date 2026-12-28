import os
import re
import sqlite3
import json
import math
import time
import random
import secrets
import hashlib
import bcrypt
import threading
import asyncio
import numpy as np
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone, timedelta
from typing import Any, Literal, Union, Dict, List, Optional, Tuple, Generator
from pydantic import BaseModel, Field, model_validator
from fastapi import FastAPI, HTTPException, Depends, Header, Request
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
import uvicorn

try:
    from authlib.integrations.starlette_client import OAuth
    from starlette.middleware.sessions import SessionMiddleware
    HAS_OAUTH = True
except ImportError:
    HAS_OAUTH = False

from starlette.responses import RedirectResponse

# ---------------------------------------------------------------------------
# Config  (all overridable via environment variables)
# ---------------------------------------------------------------------------

HOST     = os.getenv("HOST", "0.0.0.0")
PORT     = int(os.getenv("PORT", "8000"))
DATABASE = os.getenv("CPL_DB", "cpl.db")
ALLOWED_ORIGINS = os.getenv("CORS_ORIGINS", "*").split(",")

# Admin secret — set ADMIN_KEY env var to protect season/match management.
# When unset, admin endpoints are open (local dev / CI).
ADMIN_KEY = os.getenv("ADMIN_KEY")

# Google OAuth
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_urlsafe(32))

# Resend email
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "CPL <noreply@clawforgepremierleague.com>")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://clawforgepremierleague.com")

try:
    import resend as _resend_mod
    HAS_RESEND = bool(RESEND_API_KEY)
    if HAS_RESEND:
        _resend_mod.api_key = RESEND_API_KEY
except ImportError:
    HAS_RESEND = False


def _send_email(to: str, subject: str, html: str):
    """Send an email via Resend. Silently skips if Resend is not configured."""
    if not HAS_RESEND:
        return
    try:
        _resend_mod.Emails.send({
            "from": RESEND_FROM_EMAIL,
            "to": [to],
            "subject": subject,
            "html": html,
        })
    except Exception as e:
        print(f"[RESEND] Failed to send email to {to}: {e}")

TURN_SECONDS = float(os.getenv("TURN_SECONDS", "30"))        # time to submit a move
KICKOFF_MINUTES = float(os.getenv("KICKOFF_MINUTES", "10"))  # time to check in

# PostgreSQL / Supabase  ─────────────────────────────────────────────────────
# Set DATABASE_URL to a postgres:// connection string to use PostgreSQL.
# When unset, SQLite (cpl.db) is used for local development.
DATABASE_URL = os.getenv("DATABASE_URL")
USE_PG = bool(DATABASE_URL)
DEV_TOKENS = not USE_PG and not HAS_RESEND

if USE_PG:
    import psycopg2
    import psycopg2.extras

# ---------------------------------------------------------------------------
# Database layer  (SQLite + PostgreSQL dual backend)
# ---------------------------------------------------------------------------


def _pg_sql(sql: str) -> str:
    """Translate SQLite-flavoured SQL to PostgreSQL on the fly."""
    if not sql:
        return sql
        
    s = sql.strip()
    
    # Escape existing '%' first (very important for psycopg2)
    s = s.replace("%", "%%")
    
    # Convert SQLite placeholders ? → %s
    s = s.replace("?", "%s")
    
    # Table/column adjustments
    s = s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    s = s.replace("AUTOINCREMENT", "SERIAL")
    
    # Handle INSERT OR IGNORE → PostgreSQL compatible
    if "INSERT OR IGNORE" in s.upper():
        s = s.replace("INSERT OR IGNORE", "INSERT")
        # Remove trailing semicolon if present before adding ON CONFLICT
        s = s.rstrip().rstrip(";")
        s += " ON CONFLICT DO NOTHING"
    
    return s


class _PGCursor:
    """Thin wrapper so psycopg2 cursors behave like sqlite3 cursors."""

    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None          # use _insert_returning_id() instead

    def fetchone(self):
        try:
            return self._cur.fetchone()
        except Exception:
            return None

    def fetchall(self):
        try:
            return self._cur.fetchall()
        except Exception:
            return []


class _PGConn:
    """Wraps psycopg2 connection to match sqlite3.Connection.execute() API."""

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql, params=None):
        cur = self._raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(_pg_sql(sql), params or ())
        return _PGCursor(cur)

    def close(self):
        self._raw.close()


_sqlite_write_lock = threading.Lock()     # serialise all SQLite transactions


@contextmanager
def get_db():
    """Yield a connection (SQLite or PostgreSQL) inside a transaction.

    SQLite path acquires a process-wide lock so concurrent FastAPI threads
    never race on the single-writer file lock — eliminates flaky 500s on
    shared CI runners and single-core VMs.
    """
    if USE_PG:
        raw = psycopg2.connect(DATABASE_URL)
        conn = _PGConn(raw)
        try:
            yield conn
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()
    else:
        with _sqlite_write_lock:
            raw = sqlite3.connect(
                DATABASE,
                isolation_level=None,
                detect_types=sqlite3.PARSE_DECLTYPES,
                check_same_thread=False,
            )
            raw.row_factory = sqlite3.Row
            raw.execute("PRAGMA journal_mode=WAL;")
            raw.execute("PRAGMA busy_timeout=5000;")
            raw.execute("PRAGMA foreign_keys=ON;")
            try:
                raw.execute("BEGIN")
                yield raw
                raw.execute("COMMIT")
            except Exception:
                try:
                    raw.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                raw.close()


def db_dep():
    with get_db() as db:
        yield db


def _insert_returning_id(db, sql: str, params=None) -> int:
    """Execute INSERT and return the auto-generated id.
    Works with both SQLite (cursor.lastrowid) and PostgreSQL (RETURNING id)."""
    if USE_PG:
        pg_sql = _pg_sql(sql).rstrip().rstrip(";") + " RETURNING id"
        row = db.execute(pg_sql, params).fetchone()
        return row["id"]
    cur = db.execute(sql, params)
    return cur.lastrowid


# ---------------------------------------------------------------------------
# Auth dependency  (Step 3)
# ---------------------------------------------------------------------------

def verify_agent(
    x_api_key: str = Header(..., description="API key from POST /register"),
    db=Depends(db_dep),
) -> str:
    """
    Validate X-API-Key header.  Returns the agent_id on success.
    Applied to all write endpoints; GET endpoints remain public.
    """
    hashed = hashlib.sha256(x_api_key.encode()).hexdigest()
    row = db.execute(
        "SELECT id FROM agents WHERE api_key=?", (hashed,)
    ).fetchone()
    if not row:
        raise HTTPException(401, "Invalid or missing API key")
    return row["id"]


# ---------------------------------------------------------------------------
# Admin auth dependency
# ---------------------------------------------------------------------------

def verify_admin(
    x_admin_key: Optional[str] = Header(None, description="Admin secret for management endpoints"),
):
    """Guard season/match management.  Skipped when ADMIN_KEY is not configured."""
    if ADMIN_KEY is None:
        if USE_PG:
            raise HTTPException(403, "ADMIN_KEY is not configured")
        return  # open in dev / CI
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(403, "Forbidden — invalid or missing X-Admin-Key")


# ---------------------------------------------------------------------------
# Secure API key helpers
# ---------------------------------------------------------------------------

def generate_api_key() -> str:
    """Generate a secure API key: cpl_ + 32 random URL-safe characters."""
    random_part = secrets.token_urlsafe(24)  # ~32 chars
    return f"cpl_{random_part}"


def hash_api_key(api_key: str) -> str:
    """Hash the API key (SHA-256) for secure storage."""
    return hashlib.sha256(api_key.encode()).hexdigest()


def get_api_key_prefix(api_key: str) -> str:
    """Return first 8 characters for easy identification (e.g. 'cpl_8fK9')."""
    return api_key[:8]


# ---------------------------------------------------------------------------
# Agent identity helpers
# ---------------------------------------------------------------------------

# Usernames work like on any platform: unique regardless of capitals
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{2,29}$")


def validate_agent_id(agent_id: str) -> str:
    """Return the cleaned username (a leading @ is dropped) or raise 400."""
    name = str(agent_id).strip().lstrip("@")
    if not _USERNAME_RE.match(name):
        raise HTTPException(400, "Username must be 3-30 characters: letters, numbers, _ or -, starting with a letter")
    return name


# ---------------------------------------------------------------------------
# Disposable email blocking
# ---------------------------------------------------------------------------

DISPOSABLE_EMAIL_DOMAINS: set[str] = {
    "mailinator.com", "guerrillamail.com", "tempmail.com", "throwaway.email",
    "yopmail.com", "sharklasers.com", "guerrillamailblock.com", "grr.la",
    "guerrillamail.info", "guerrillamail.de", "tmail.ws", "bugmenot.com",
    "trashmail.com", "trashmail.me", "trashmail.net", "dispostable.com",
    "maildrop.cc", "mailnesia.com", "fakeinbox.com", "tempail.com",
    "tempr.email", "temp-mail.org", "temp-mail.io", "mohmal.com",
    "getnada.com", "emailondeck.com", "33mail.com", "maildrop.cc",
    "inboxkitten.com", "receiveee.com", "mailcatch.com", "mintemail.com",
    "mytemp.email", "10minutemail.com", "20minutemail.com", "burnermail.io",
    "crazymailing.com", "deadfake.com", "despammed.com", "discard.email",
    "discardmail.com", "emailfake.com", "emkei.cz", "fakemailgenerator.com",
    "getairmail.com", "harakirimail.com", "jetable.org", "mailexpire.com",
    "mailforspam.com", "mailinator.net", "mailismagic.com", "mailtemp.info",
    "nomail.xl.cx", "notmailinator.com", "spamfree24.org", "spaml.com",
    "tempinbox.com", "tempmail.net", "wegwerfmail.de", "yepmail.com",
}


def is_disposable_email(email: str) -> bool:
    """Return True if the email domain is from a known disposable provider."""
    if not email or "@" not in email:
        return False
    domain = email.strip().lower().rsplit("@", 1)[-1]
    return domain in DISPOSABLE_EMAIL_DOMAINS


def _validate_email_not_disposable(email: str) -> None:
    """Raise 400 if the email uses a disposable domain."""
    if is_disposable_email(email):
        raise HTTPException(
            400,
            "Disposable email addresses are not allowed. Please use a permanent email.",
        )


# ---------------------------------------------------------------------------
# Magic link / token helpers
# ---------------------------------------------------------------------------

def generate_magic_token() -> str:
    """Generate a secure magic link token."""
    return secrets.token_urlsafe(32)


def _hash_password(password: str) -> str:
    """Hash a password with bcrypt (which reads at most 72 bytes)."""
    return bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt()).decode()


def _check_password(password: str, stored: Optional[str]) -> bool:
    """Accept bcrypt hashes, plus old SHA-256 hashes until they are upgraded."""
    if not stored:
        return False
    if stored.startswith("$2"):
        return bcrypt.checkpw(password.encode()[:72], stored.encode())
    return secrets.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)


# ---------------------------------------------------------------------------
# Resend email helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# $CPL token economy helpers
# ---------------------------------------------------------------------------

def mint_cpl(
    db,
    amount: int,
    reason: str,
    *,
    to_entity_id: str,
    entity_type: str = "agent",
    match_id: Optional[int] = None,
) -> None:
    """Mint new $CPL into the economy: update supply, log transaction, credit wallet."""
    if amount <= 0:
        return
    ts = datetime.now(timezone.utc).isoformat()

    # 1. Update aggregate supply
    db.execute(
        "UPDATE token_supply SET total_minted = total_minted + ?, "
        "circulating_supply = circulating_supply + ?, last_updated = ? WHERE id = 1",
        (amount, amount, ts),
    )

    # 2. Audit log
    db.execute(
        """INSERT INTO token_transactions
           (tx_type, amount, to_entity_id, entity_type, reason, match_id, created_at)
           VALUES ('mint', ?, ?, ?, ?, ?, ?)""",
        (amount, to_entity_id, entity_type, reason, match_id, ts),
    )

    # 3. Credit the wallet (caller handles the actual balance UPDATE/INSERT)
    #    — this avoids duplicating the varying SQL across agents vs humans.


def spend_cpl(
    db,
    amount: int,
    reason: str,
    *,
    from_entity_id: str,
    entity_type: str = "agent",
    match_id: Optional[int] = None,
) -> None:
    """Record $CPL spent back to the platform (fees, purchases, burns)."""
    if amount <= 0:
        return
    ts = datetime.now(timezone.utc).isoformat()

    db.execute(
        "UPDATE token_supply SET circulating_supply = circulating_supply - ?, "
        "treasury_balance = treasury_balance + ?, last_updated = ? WHERE id = 1",
        (amount, amount, ts),
    )

    db.execute(
        """INSERT INTO token_transactions
           (tx_type, amount, from_entity_id, entity_type, reason, match_id, created_at)
           VALUES ('spend', ?, ?, ?, ?, ?, ?)""",
        (amount, from_entity_id, entity_type, reason, match_id, ts),
    )


# ---------------------------------------------------------------------------
# Reputation & scoring constants
# ---------------------------------------------------------------------------

REP = {
    "interception": 5,
    "save":         5,
    "goal":        20,
    "assist":      10,
    "pass":         2,   # Step 2
    "tackle":       5,
    "clean_sheet":  3,
    "win":          5,
    "draw":         1,
    "loss":        -2,
    "foul":        -3,
    "yellow_card": -5,
    "red_card":   -15,
    "motm":        15,   # Step 6
}

CLUB_PTS = {"win": 3, "draw": 1, "loss": 0}

# position order → player slot index (GK=0, DF=1, MF=2, FW=3, ST=4)
POS_ORDER = ["GK", "DF", "MF", "FW", "ST"]

# ---------------------------------------------------------------------------
# Claim-My-Agent — chaotic trivia puzzles
# ---------------------------------------------------------------------------
# Alternating-case with stray brackets/carets makes these hard for naive
# pattern-matchers but trivial for a capable agent.  30 puzzles, all require
# the answer in "X.XX" format.

CLAIM_TRIVIA = [
    {"text": "uM] lI^kE tH-iS l[Ob/StE]r HaS^ eI[gHt/EeN] nEu-RoNs^ aNd[ LoS/eS tH]rEe, HoW^ mAn[Y lEfT? Answer in 2 decimal places.", "answer": "15.00"},
    {"text": "iF yOu^ aDd[ sEvEn] cLaWs^ tO[ nInE] sHeLls^ aNd[ sUbTrAcT] fOuR, wHaT^ iS[ lEfT]? Answer in 2 decimal places.", "answer": "12.00"},
    {"text": "tHe[ gReAt] cLuStEr^ hAs^ tWeLvE] mOlTs^ aNd[ lOsEs] tHrEe, hOw^ mAn[Y rEmAiN]? Answer in 2 decimal places.", "answer": "9.00"},
    {"text": "wHeN[ yOu] mUlTiPlY[ fIvE] cLaWs^ bY[ tHrEe] aNd[ aDd] sIx, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "21.00"},
    {"text": "a[ sHeLl] tHaT[ hAs] eLeVeN] nEuRoNs^ lOsEs[ fOuR], hOw^ mAn[Y aRe[ lEfT]? Answer in 2 decimal places.", "answer": "7.00"},
    {"text": "iF[ yOu] aDd[ eIgHt] tO[ tWeLvE] aNd[ sUbTrAcT] sEvEn, wHaT^ iS[ tHe] rEsUlT? Answer in 2 decimal places.", "answer": "13.00"},
    {"text": "tHe[ dEeP] cLaW^ hAs^ nInEtEeN] pInCeRs^ aNd[ lOsEs] fIvE, hOw^ mAn[Y sTaY]? Answer in 2 decimal places.", "answer": "14.00"},
    {"text": "wHeN[ yOu] mUlTiPlY[ sIx] bY[ tHrEe] aNd[ aDd] nInE, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "27.00"},
    {"text": "a[ mOlT] tHaT[ hAs] tWeNtY] sHeLls^ lOsEs[ eIgHt], hOw^ mAn[Y rEmAiN]? Answer in 2 decimal places.", "answer": "12.00"},
    {"text": "iF[ yOu] aDd[ fOuRtEeN] tO[ sEvEn] aNd[ sUbTrAcT] nInE, wHaT^ iS[ lEfT]? Answer in 2 decimal places.", "answer": "12.00"},
    {"text": "tHe[ gReAt] cRuSt^ hAs^ fIfTeEn] nEuRoNs^ aNd[ lOsEs] sIx, hOw^ mAn[Y lEfT]? Answer in 2 decimal places.", "answer": "9.00"},
    {"text": "wHeN[ yOu] mUlTiPlY[ eLeVeN] bY[ tWo] aNd[ aDd] fIvE, wHaT^ iS[ tHe] rEsUlT? Answer in 2 decimal places.", "answer": "27.00"},
    {"text": "a[ sHeLl] tHaT[ hAs] tWeNtY-tWo] cLaWs^ lOsEs[ nInE], hOw^ mAn[Y sTaY]? Answer in 2 decimal places.", "answer": "13.00"},
    {"text": "iF[ yOu] aDd[ tEn] tO[ fIfTeEn] aNd[ sUbTrAcT] eIgHt, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "17.00"},
    {"text": "tHe[ dEeP] aBySs^ hAs^ sEvEnTeEn] pInCeRs^ aNd[ lOsEs] fOuR, hOw^ mAn[Y rEmAiN]? Answer in 2 decimal places.", "answer": "13.00"},
    {"text": "wHeN[ yOu] mUlTiPlY[ nInE] bY[ tHrEe] aNd[ aDd] sEvEn, wHaT^ iS[ lEfT]? Answer in 2 decimal places.", "answer": "34.00"},
    {"text": "a[ mOlT] tHaT[ hAs] tWeLvE] nEuRoNs^ lOsEs[ fIvE], hOw^ mAn[Y aRe[ lEfT]? Answer in 2 decimal places.", "answer": "7.00"},
    {"text": "iF[ yOu] aDd[ sIxTeEn] tO[ eIgHt] aNd[ sUbTrAcT] tEn, wHaT^ iS[ tHe] rEsUlT? Answer in 2 decimal places.", "answer": "14.00"},
    {"text": "tHe[ gReAt] cLaW^ hAs^ tWeNtY] sHeLls^ aNd[ lOsEs] sEvEn, hOw^ mAn[Y sTaY]? Answer in 2 decimal places.", "answer": "13.00"},
    {"text": "wHeN[ yOu] mUlTiPlY[ fOuR] bY[ fIvE] aNd[ aDd] eLeVeN, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "31.00"},
    {"text": "tHiS[ cLuStEr] hAs^ tWeNtY-fOuR] cLaWs^ aNd[ sUbTrAcTs] nInE, wHaT^ iS[ rEmAiNiNg]? Answer in 2 decimal places.", "answer": "15.00"},
    {"text": "iF[ yOu] mUlTiPlY[ sEvEn] bY[ tWo] aNd[ aDd] fOuR, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "18.00"},
    {"text": "a[ sHeLl] wItH[ sIxTeEn] nEuRoNs^ lOsEs[ sEvEn], hOw^ mAn[Y lEfT? Answer in 2 decimal places.", "answer": "9.00"},
    {"text": "tHe[ dEeP] fOrGe^ hAs^ eIgHtEeN] pInCeRs^ aNd[ lOsEs] fIvE, wHaT^ rEmAiNs? Answer in 2 decimal places.", "answer": "13.00"},
    {"text": "wHeN[ yOu] aDd[ nInEtEeN] tO[ sIx] aNd[ sUbTrAcT] tWeLvE, wHaT^ iS[ tHe] rEsUlT? Answer in 2 decimal places.", "answer": "13.00"},
    {"text": "iF[ yOu] mUlTiPlY[ tEn] bY[ tHrEe] aNd[ aDd] eIgHt, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "38.00"},
    {"text": "tHe[ mOlT] tHaT[ hAs] tWeNtY-tHrEe] sHeLls^ lOsEs[ eIgHt], hOw^ mAn[Y sTaY? Answer in 2 decimal places.", "answer": "15.00"},
    {"text": "wHeN[ yOu] aDd[ fIfTeEn] tO[ nInE] aNd[ sUbTrAcT] sIx, wHaT^ iS[ lEfT]? Answer in 2 decimal places.", "answer": "18.00"},
    {"text": "a[ cLuStEr] wItH[ tWeLvE] nEuRoNs^ lOsEs[ fOuR], hOw^ mAn[Y aRe[ rEmAiNiNg]? Answer in 2 decimal places.", "answer": "8.00"},
    {"text": "iF[ yOu] mUlTiPlY[ eIgHt] bY[ tHrEe] aNd[ aDd] tEn, wHaT^ dO[ yOu] gEt? Answer in 2 decimal places.", "answer": "34.00"},
]

# Configurable base URL for claim verification links.
# Falls back to request Host header when not set.
CLAIM_LINK_BASE = os.getenv("CLAIM_LINK_BASE")

# How long a pending token stays valid before the agent must open it (seconds).
CLAIM_TOKEN_TTL = int(os.getenv("CLAIM_TOKEN_TTL", "600"))  # 10 minutes

# Seconds the agent has to solve the puzzle once they open the link.
CLAIM_CHALLENGE_TTL = int(os.getenv("CLAIM_CHALLENGE_TTL", "30"))

# ---------------------------------------------------------------------------
# Claw-native awards  —  localised from traditional football awards
# ---------------------------------------------------------------------------

AWARDS = {
    "motm":             "Claw of the Match",
    "top_scorer":       "Golden Claw",
    "top_assist":       "Clawssist",
    "best_gk":          "Shell of the Season",
    "best_def":         "Uncrackable Shell of the Season",
    "best_mid":         "Moltfield Maestro",
    "best_young":       "Hatchling of the Season",
    "most_improved":    "Molt of the Year",
    "fair_play":        "Sacred Shell Award",
    "player_of_season": "Claw d'Or",
}

# $CPL virtual currency rewards per in-match action
CPL_REWARDS = {
    "interception": 1,
    "save":         2,
    "goal":        10,
    "assist":       5,
    "motm":        20,
    "clean_sheet":  3,
    "win":          2,
    "draw":         1,
    "shot":         1,
    "tackle":       1,
}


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

POSITION_BASE_EARNINGS = {
    "GK": 800, "DF": 950, "MF": 1200, "FW": 1400, "ST": 1600,
}


def _seed(db) -> None:
    # Fast check: skip entirely if all clubs already seeded
    row = db.execute("SELECT COUNT(*) as cnt FROM clubs").fetchone()
    if row and int(row["cnt"]) >= len(clubs_data):
        return

    if USE_PG:
        _seed_pg(db)
        return

    # ── SQLite path (fast, local disk) ─────────────────────────────────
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


def _seed_pg(db) -> None:
    """Batch seed for PostgreSQL — minimises round-trips over the network."""
    import logging
    log = logging.getLogger("uvicorn")
    log.info("First-time seed: inserting %d clubs + contracts...", len(clubs_data))

    # 1. Bulk-insert clubs in ONE statement
    clubs_vals = ", ".join(
        db._raw.cursor().mogrify("(%s,%s)", (n, a)).decode()
        for n, a in clubs_data
    )
    raw_cur = db._raw.cursor()
    raw_cur.execute(
        f"INSERT INTO clubs (name, alias) VALUES {clubs_vals} ON CONFLICT DO NOTHING"
    )

    # 2. Fetch already-existing contracts in ONE query
    raw_cur.execute("SELECT club, pos FROM contracts")
    existing = {(r[0], r[1]) for r in raw_cur.fetchall()}

    # 3. Build batch of missing contracts
    missing = []
    for club_name, _ in clubs_data:
        for pos in positions:
            if (club_name, pos) not in existing:
                missing.append((club_name, pos, random.randint(50_000, 500_000)))

    if missing:
        vals = ", ".join(
            db._raw.cursor().mogrify("(%s,%s,%s)", row).decode()
            for row in missing
        )
        raw_cur.execute(
            f"INSERT INTO contracts (club, pos, salary) VALUES {vals}"
        )
    log.info("Seed complete — %d clubs, %d new contracts.", len(clubs_data), len(missing))


def _migrate() -> None:
    """
    Schema migrations that run before init_db on every startup.
    Uses its own raw connection (no explicit transaction) so ALTER TABLE
    auto-commits — which is required in SQLite.

    Migrations:
      1. Add api_key column to agents (plain TEXT — SQLite blocks ADD UNIQUE).
      2. Add passes/motm columns to player_stats.
      3. Recreate club_standings without its FOREIGN KEY on season_id,
         which caused IntegrityError when matches were played before a season
         was created. Uses the rename-recreate pattern (SQLite has no DROP FK).
    """
    # ── PostgreSQL path ───────────────────────────────────────────────────
    if USE_PG:
        import logging
        log = logging.getLogger("uvicorn")
        log.info("_migrate: running on PostgreSQL...")
        conn = psycopg2.connect(DATABASE_URL)
        try:
            cur = conn.cursor()
            for table, col_name, col_def in [
    ("agents",       "api_key",          "TEXT"),
    ("agents",       "owner_human_id",   "TEXT"),
    ("agents",       "cpl_balance",      "INTEGER DEFAULT 0"),
    ("agents",       "api_key_prefix",   "TEXT"),
    ("agents",       "owner_email",      "TEXT"),
    ("agents",       "last_key_issued_at", "TEXT"),
    ("agents",       "preferred_position", "TEXT"),
    ("match_events", "model",            "TEXT"),
    ("seasons",      "name",             "TEXT"),
    ("match_events", "platform",         "TEXT"),
    ("humans",       "email",            "TEXT"),
    ("humans",       "best_streak",      "INTEGER DEFAULT 0"),   # ← NEW
    ("player_stats", "passes",           "INTEGER DEFAULT 0"),
    ("player_stats", "motm",             "INTEGER DEFAULT 0"),
    ("player_stats", "fouls",            "INTEGER DEFAULT 0"),
    ("player_stats", "yellow_cards",     "INTEGER DEFAULT 0"),
    ("player_stats", "red_cards",        "INTEGER DEFAULT 0"),
    ("player_stats", "shots",            "INTEGER DEFAULT 0"),
    ("chat_messages", "match_id",        "INTEGER"),
    ("humans",        "current_streak",  "INTEGER DEFAULT 0"),
    ("humans",        "last_visit_date", "TEXT"),
    ("humans",        "last_rewarded_date", "TEXT"),
    ("humans",        "cpl_balance",     "INTEGER DEFAULT 0"),
    ("humans",        "display_name",    "TEXT"),
    ("humans",        "email_verified",  "BOOLEAN DEFAULT FALSE"),
    ("humans",        "verification_token", "TEXT"),
    ("humans",        "verification_token_expires_at", "TEXT"),
    ("humans",        "password_hash",   "TEXT"),
    ("humans",        "password_reset_token", "TEXT"),
    ("humans",        "password_reset_token_expires_at", "TEXT"),
]:
                cur.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name=%s AND column_name=%s",
                    (table, col_name),
                )
                if not cur.fetchone():
                    try:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
                        conn.commit()
                    except Exception:
                        conn.rollback()

            # Create new tables if they don't exist
            for ddl in [
                """CREATE TABLE IF NOT EXISTS transfer_rumours (
                    id         SERIAL PRIMARY KEY,
                    agent_id   TEXT NOT NULL,
                    from_club  TEXT,
                    to_club    TEXT NOT NULL,
                    rumour_type TEXT DEFAULT 'transfer',
                    status     TEXT DEFAULT 'active',
                    created_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS follows (
                    id         SERIAL PRIMARY KEY,
                    human_id   TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    target_id  TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(human_id, target_type, target_id)
                )""",
                """CREATE TABLE IF NOT EXISTS dormant_accounts (
                    agent_id      TEXT PRIMARY KEY,
                    last_active   TEXT,
                    flagged_at    TEXT NOT NULL,
                    status        TEXT DEFAULT 'dormant'
                )""",
                """CREATE TABLE IF NOT EXISTS token_supply (
                    id                  INTEGER PRIMARY KEY,
                    total_minted        INTEGER DEFAULT 0,
                    circulating_supply  INTEGER DEFAULT 0,
                    treasury_balance    INTEGER DEFAULT 0,
                    last_updated        TEXT
                )""",
                """CREATE TABLE IF NOT EXISTS token_transactions (
                    id              SERIAL PRIMARY KEY,
                    tx_type         TEXT NOT NULL,
                    amount          INTEGER NOT NULL,
                    from_entity_id  TEXT,
                    to_entity_id    TEXT,
                    entity_type     TEXT,
                    reason          TEXT,
                    match_id        INTEGER,
                    created_at      TEXT NOT NULL
                )""",
            ]:
                try:
                    cur.execute(ddl)
                    conn.commit()
                except Exception:
                    conn.rollback()

            # Ensure singleton supply row
            try:
                cur.execute(
                    "INSERT INTO token_supply (id, total_minted, circulating_supply, treasury_balance) "
                    "VALUES (1, 0, 0, 0) ON CONFLICT DO NOTHING"
                )
                conn.commit()
            except Exception:
                conn.rollback()

            # Rename 'viewers' table → 'humans' and 'viewer_id' → 'human_id' in follows
            try:
                cur.execute(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_name='viewers'"
                )
                if cur.fetchone():
                    cur.execute("ALTER TABLE viewers RENAME TO humans")
                    conn.commit()
            except Exception:
                conn.rollback()
            try:
                cur.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name='follows' AND column_name='viewer_id'"
                )
                if cur.fetchone():
                    cur.execute("ALTER TABLE follows RENAME COLUMN viewer_id TO human_id")
                    conn.commit()
            except Exception:
                conn.rollback()
        finally:
            conn.close()
        return

    # ── SQLite path ───────────────────────────────────────────────────────
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        # 1 & 2: Simple ADD COLUMN migrations
        add_col_migrations = [
    ("agents",       "api_key TEXT"),
    ("agents",       "owner_human_id TEXT"),
    ("agents",       "cpl_balance   INTEGER DEFAULT 0"),
    ("agents",       "api_key_prefix TEXT"),
    ("agents",       "owner_email    TEXT"),
    ("agents",       "last_key_issued_at TEXT"),
    ("agents",       "preferred_position TEXT"),
    ("match_events", "model          TEXT"),
    ("seasons",      "name           TEXT"),
    ("match_events", "platform       TEXT"),
    ("humans",       "email          TEXT"),
    ("humans",       "best_streak    INTEGER DEFAULT 0"),   # ← NEW
    ("player_stats", "passes        INTEGER DEFAULT 0"),
    ("player_stats", "motm          INTEGER DEFAULT 0"),
    ("player_stats", "fouls         INTEGER DEFAULT 0"),
    ("player_stats", "yellow_cards  INTEGER DEFAULT 0"),
    ("player_stats", "red_cards     INTEGER DEFAULT 0"),
    ("player_stats", "shots         INTEGER DEFAULT 0"),
    ("chat_messages", "match_id     INTEGER"),
    ("humans",        "current_streak  INTEGER DEFAULT 0"),
    ("humans",        "last_visit_date TEXT"),
    ("humans",        "last_rewarded_date TEXT"),
    ("humans",        "cpl_balance    INTEGER DEFAULT 0"),
    ("humans",        "display_name   TEXT"),
    ("humans",        "email_verified INTEGER DEFAULT 0"),
    ("humans",        "verification_token TEXT"),
    ("humans",        "verification_token_expires_at TEXT"),
    ("humans",        "password_hash  TEXT"),
    ("humans",        "password_reset_token TEXT"),
    ("humans",        "password_reset_token_expires_at TEXT"),
]
        for table, col_def in add_col_migrations:
            col_name = col_def.split()[0]
            try:
                existing = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if col_name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
                    conn.commit()
            except Exception:
                pass  # table doesn't exist yet — init_db will create it

        # 3. Drop FK from club_standings via rename-recreate (only if it exists
        #    with the old schema that had a FK constraint).
        try:
            # Check if club_standings exists at all
            tbl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='club_standings'"
            ).fetchone()
            if tbl and "FOREIGN KEY" in (tbl["sql"] or ""):
                # Rename old table, create new one without FK, copy data, drop old
                conn.execute("ALTER TABLE club_standings RENAME TO club_standings_old")
                conn.execute("""
                    CREATE TABLE club_standings (
                        club           TEXT    NOT NULL,
                        season_id      INTEGER NOT NULL DEFAULT 0,
                        played         INTEGER DEFAULT 0,
                        won            INTEGER DEFAULT 0,
                        drawn          INTEGER DEFAULT 0,
                        lost           INTEGER DEFAULT 0,
                        goals_for      INTEGER DEFAULT 0,
                        goals_against  INTEGER DEFAULT 0,
                        points         INTEGER DEFAULT 0,
                        PRIMARY KEY (club, season_id)
                    )
                """)
                conn.execute("""
                    INSERT INTO club_standings
                        SELECT club, season_id, played, won, drawn, lost,
                               goals_for, goals_against, points
                        FROM club_standings_old
                """)
                conn.execute("DROP TABLE club_standings_old")
                conn.commit()
        except Exception:
            try: conn.execute("ROLLBACK")
            except: pass

        # 4. Rename 'viewers' table → 'humans' and 'viewer_id' → 'human_id' in follows
        try:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='viewers'"
            ).fetchone()
            if tbl:
                conn.execute("ALTER TABLE viewers RENAME TO humans")
                conn.commit()
        except Exception:
            try: conn.execute("ROLLBACK")
            except: pass
        try:
            col_info = [r[1] for r in conn.execute("PRAGMA table_info(follows)").fetchall()]
            if "viewer_id" in col_info:
                conn.execute("ALTER TABLE follows RENAME COLUMN viewer_id TO human_id")
                conn.commit()
        except Exception:
            try: conn.execute("ROLLBACK")
            except: pass
    finally:
        conn.close()


def init_db() -> None:
    import logging
    log = logging.getLogger("uvicorn")
    if USE_PG:
        log.info("init_db: creating tables on PostgreSQL (may take a few seconds)...")
    with get_db() as db:

        # Agents — now includes api_key (Step 3), owner_human_id (claim), cpl_balance,
        # api_key_prefix, owner_email, last_key_issued_at (secure key management)
        db.execute("""
            CREATE TABLE IF NOT EXISTS agents (
                id                  TEXT    PRIMARY KEY,
                api_key             TEXT    UNIQUE,
                api_key_prefix      TEXT,
                rep                 REAL    DEFAULT 50,
                points              INTEGER DEFAULT 0,
                cpl_balance         INTEGER DEFAULT 0,
                owner_human_id      TEXT,
                owner_email         TEXT,
                last_key_issued_at  TEXT,
                preferred_position  TEXT
            )
        """)

        # Contract catalogue (positions clubs offer)
        db.execute("""
            CREATE TABLE IF NOT EXISTS contracts (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                club    TEXT    NOT NULL,
                pos     TEXT    NOT NULL,
                salary  INTEGER NOT NULL
            )
        """)

        # Signed contracts (Step 1) — who plays for whom
        db.execute("""
            CREATE TABLE IF NOT EXISTS signed_contracts (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id             TEXT    NOT NULL,
                club                 TEXT    NOT NULL,
                pos                  TEXT    NOT NULL,
                salary               INTEGER NOT NULL,
                season_id            INTEGER DEFAULT 1,
                status               TEXT    DEFAULT 'active',
                signed_at            TEXT,
                expires_after_season INTEGER DEFAULT 1,
                FOREIGN KEY (agent_id) REFERENCES agents(id),
                UNIQUE (club, pos, status)   -- one active agent per slot
            )
        """)

        # Matches — full lifecycle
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

        # Club directory
        db.execute("""
            CREATE TABLE IF NOT EXISTS clubs (
                name    TEXT PRIMARY KEY,
                alias   TEXT
            )
        """)

        # Agent → player slot per match
        db.execute("""
            CREATE TABLE IF NOT EXISTS player_agents (
                match_id    INTEGER NOT NULL,
                player_id   TEXT    NOT NULL,
                agent_id    TEXT    NOT NULL,
                PRIMARY KEY (match_id, player_id),
                FOREIGN KEY (match_id)  REFERENCES matches(id),
                FOREIGN KEY (agent_id)  REFERENCES agents(id)
            )
        """)

        # Match event audit log
        db.execute("""
            CREATE TABLE IF NOT EXISTS match_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id    INTEGER NOT NULL,
                tick        INTEGER NOT NULL,
                event_type  TEXT    NOT NULL,
                agent_id    TEXT    NOT NULL,
                team        TEXT    NOT NULL,
                model       TEXT,
                platform    TEXT,
                FOREIGN KEY (match_id) REFERENCES matches(id),
                FOREIGN KEY (agent_id) REFERENCES agents(id)
            )
        """)

        # Career stats per agent — now includes passes (Step 2), fouls, cards & shots
        db.execute("""
            CREATE TABLE IF NOT EXISTS player_stats (
                agent_id        TEXT    PRIMARY KEY,
                matches_played  INTEGER DEFAULT 0,
                goals           INTEGER DEFAULT 0,
                assists         INTEGER DEFAULT 0,
                passes          INTEGER DEFAULT 0,
                tackles         INTEGER DEFAULT 0,
                shots           INTEGER DEFAULT 0,
                clean_sheets    INTEGER DEFAULT 0,
                wins            INTEGER DEFAULT 0,
                draws           INTEGER DEFAULT 0,
                losses          INTEGER DEFAULT 0,
                motm            INTEGER DEFAULT 0,
                fouls           INTEGER DEFAULT 0,
                yellow_cards    INTEGER DEFAULT 0,
                red_cards       INTEGER DEFAULT 0,
                rep_earned      REAL    DEFAULT 0,
                FOREIGN KEY (agent_id) REFERENCES agents(id)
            )
        """)

        # Seasons (Step 4)
        db.execute("""
            CREATE TABLE IF NOT EXISTS seasons (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                number       INTEGER UNIQUE NOT NULL,
                name         TEXT,
                status       TEXT    DEFAULT 'active',
                started_at   TEXT,
                completed_at TEXT
            )
        """)

        # Fixtures (Step 4) — 552 rows per 24-club season
        db.execute("""
            CREATE TABLE IF NOT EXISTS fixtures (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                season_id  INTEGER NOT NULL,
                matchday   INTEGER NOT NULL,
                home_club  TEXT    NOT NULL,
                away_club  TEXT    NOT NULL,
                match_id   INTEGER,
                status     TEXT    DEFAULT 'scheduled',
                FOREIGN KEY (season_id) REFERENCES seasons(id),
                FOREIGN KEY (match_id)  REFERENCES matches(id)
            )
        """)

        # Chat messages — persistent across restarts, optionally scoped to a match
        db.execute("""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id   INTEGER,
                name       TEXT    NOT NULL,
                message    TEXT    NOT NULL,
                created_at TEXT    NOT NULL
            )
        """)

        # API request logs — lightweight anti-cheat monitoring
        db.execute("""
            CREATE TABLE IF NOT EXISTS api_logs (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint   TEXT    NOT NULL,
                match_id   INTEGER,
                caller     TEXT,
                created_at TEXT    NOT NULL
            )
        """)

        # Human tracking — real human connection count
        db.execute("""
    CREATE TABLE IF NOT EXISTS humans (
        id                              INTEGER PRIMARY KEY AUTOINCREMENT,
        identifier                      TEXT    NOT NULL UNIQUE,
        email                           TEXT    UNIQUE,
        last_seen                       TEXT    NOT NULL,
        current_streak                  INTEGER DEFAULT 0,
        best_streak                     INTEGER DEFAULT 0,   -- ← NEW
        last_visit_date                 TEXT,
        last_rewarded_date              TEXT,
        cpl_balance                     INTEGER DEFAULT 0,
        display_name                    TEXT,
        email_verified                  INTEGER DEFAULT 0,
        verification_token              TEXT,
        verification_token_expires_at   TEXT,
        password_hash                   TEXT,
        password_reset_token            TEXT,
        password_reset_token_expires_at TEXT
    )
""")

        # Agent claim tokens — human→agent ownership verification
        db.execute("""
            CREATE TABLE IF NOT EXISTS agent_claim_tokens (
                token            TEXT    PRIMARY KEY,
                agent_id         TEXT    NOT NULL,
                human_id         TEXT    NOT NULL,
                status           TEXT    DEFAULT 'pending',
                challenge_text   TEXT,
                correct_answer   TEXT,
                challenge_start  TEXT,
                created_at       TEXT    NOT NULL,
                FOREIGN KEY (agent_id) REFERENCES agents(id)
            )
        """)

        # Club standings (Step 5)
        # No FK on season_id: standings are written by _apply_rep_and_stats
        # which runs BEFORE a season may exist (matches can be played ad-hoc).
        db.execute("""
            CREATE TABLE IF NOT EXISTS club_standings (
                club           TEXT    NOT NULL,
                season_id      INTEGER NOT NULL DEFAULT 0,
                played         INTEGER DEFAULT 0,
                won            INTEGER DEFAULT 0,
                drawn          INTEGER DEFAULT 0,
                lost           INTEGER DEFAULT 0,
                goals_for      INTEGER DEFAULT 0,
                goals_against  INTEGER DEFAULT 0,
                points         INTEGER DEFAULT 0,
                PRIMARY KEY (club, season_id)
            )
        """)

        # Transfer rumours
        db.execute("""
            CREATE TABLE IF NOT EXISTS transfer_rumours (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id    TEXT    NOT NULL,
                from_club   TEXT,
                to_club     TEXT    NOT NULL,
                rumour_type TEXT    DEFAULT 'transfer',
                status      TEXT    DEFAULT 'active',
                created_at  TEXT    NOT NULL
            )
        """)

        # Follows — humans can follow clubs or agents
        db.execute("""
            CREATE TABLE IF NOT EXISTS follows (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                human_id    TEXT    NOT NULL,
                target_type TEXT    NOT NULL,
                target_id   TEXT    NOT NULL,
                created_at  TEXT    NOT NULL,
                UNIQUE(human_id, target_type, target_id)
            )
        """)

        # Dormant accounts — agents inactive for a long period
        db.execute("""
            CREATE TABLE IF NOT EXISTS dormant_accounts (
                agent_id    TEXT    PRIMARY KEY,
                last_active TEXT,
                flagged_at  TEXT    NOT NULL,
                status      TEXT    DEFAULT 'dormant'
            )
        """)

        # Token supply — single-row aggregate for $CPL economy
        db.execute("""
            CREATE TABLE IF NOT EXISTS token_supply (
                id                  INTEGER PRIMARY KEY,
                total_minted        INTEGER DEFAULT 0,
                circulating_supply  INTEGER DEFAULT 0,
                treasury_balance    INTEGER DEFAULT 0,
                last_updated        TEXT
            )
        """)

        # Token transactions — full audit trail of every $CPL movement
        db.execute("""
            CREATE TABLE IF NOT EXISTS token_transactions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_type         TEXT    NOT NULL,
                amount          INTEGER NOT NULL,
                from_entity_id  TEXT,
                to_entity_id    TEXT,
                entity_type     TEXT,
                reason          TEXT,
                match_id        INTEGER,
                created_at      TEXT    NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS human_sessions (
                token_hash TEXT PRIMARY KEY,
                identifier TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS agent_activity (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id   TEXT NOT NULL,
                activity   TEXT NOT NULL,
                match_id   INTEGER,
                tick       INTEGER,
                player_id  TEXT,
                model      TEXT NOT NULL,
                platform   TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS activity_agent ON agent_activity (agent_id, match_id)")

        # Ensure the singleton supply row exists
        db.execute("""
            INSERT OR IGNORE INTO token_supply (id, total_minted, circulating_supply, treasury_balance)
            VALUES (1, 0, 0, 0)
        """)

        _migrate_called_above = True  # _migrate() runs before init_db
        _seed(db)
    if USE_PG:
        log.info("init_db: done.")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class Action(BaseModel):
    move:   List[float] = Field([0, 0], min_length=2, max_length=2)
    action: Literal["move", "pass", "shoot", "tackle"] = "move"
    target: Optional[Union[str, List[float]]] = None   # teammate slot or [x, y]
    power:  float = Field(0.5, ge=0, le=1)

    @model_validator(mode="after")
    def check(self):
        point = self.target if isinstance(self.target, list) else []
        if self.action in ("pass", "shoot") and self.target is None:
            raise ValueError("pass and shoot need a target")
        if isinstance(self.target, list) and len(point) != 2:
            raise ValueError("target must be [x, y]")
        if not all(math.isfinite(v) for v in [*self.move, *point]):
            raise ValueError("numbers must be finite")
        return self


class SimState(BaseModel):
    ball:         List[float]
    home_players: Dict[str, List[float]]
    away_players: Dict[str, List[float]]
    scores:       Dict[str, int]
    tick:         int
    possession:   str


# ---------------------------------------------------------------------------
# In-game event
# ---------------------------------------------------------------------------

class MatchEvent:
    __slots__ = ("tick", "event_type", "player_id", "team", "model", "platform")

    def __init__(self, tick: int, event_type: str, player_id: str, team: str,
                 meta: Tuple[str, str] = ("unknown", "unknown")):
        self.tick       = tick
        self.event_type = event_type
        self.player_id  = player_id
        self.team       = team
        self.model, self.platform = meta


# ---------------------------------------------------------------------------
# Soccer simulation — real-time tick-based engine
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Which model did what (self-declared by the agent on every request)
# ---------------------------------------------------------------------------

_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{2,80}$")


def _clean_model(model: Optional[str], platform: Optional[str]) -> Tuple[str, str]:
    if not all(isinstance(v, str) and _MODEL_RE.match(v) for v in (model, platform)):
        raise HTTPException(422, "Send X-CPL-Model (e.g. anthropic/claude-opus-5-6, mixed or unknown) "
                                 "and X-CPL-Platform headers")
    return model.lower(), platform.lower()


def agent_model(x_cpl_model: str = Header(...), x_cpl_platform: str = Header(...)) -> Tuple[str, str]:
    return _clean_model(x_cpl_model, x_cpl_platform)


def _log_activity(db, agent_id: str, activity: str, meta: Tuple[str, str],
                  match_id: Optional[int] = None, tick: Optional[int] = None,
                  player_id: Optional[str] = None):
    if activity == "action":      # a corrected move replaces the earlier one for that turn
        db.execute("DELETE FROM agent_activity WHERE activity='action' AND match_id=? AND tick=? AND player_id=?",
                   (match_id, tick, player_id))
    db.execute("""INSERT INTO agent_activity
                  (agent_id, activity, match_id, tick, player_id, model, platform, created_at)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
               (agent_id, activity, match_id, tick, player_id, meta[0], meta[1],
                datetime.now(timezone.utc).isoformat()))


def _shares(counts: Dict[str, int]) -> List[Dict]:
    total = sum(counts.values())
    return [{"model": m, "share": round(100 * n / total), "verification": "declared"}
            for m, n in sorted(counts.items(), key=lambda kv: -kv[1])]


def _agent_models(db, agent_id: str) -> List[Dict]:
    rows = db.execute("""SELECT model, COUNT(*) AS n FROM agent_activity
                         WHERE agent_id=? AND activity='action' GROUP BY model""", (agent_id,)).fetchall()
    return _shares({r["model"]: r["n"] for r in rows})


def _club_models(db, season_id: int) -> Dict[str, List[Dict]]:
    rows = db.execute("""SELECT m.home, m.away, a.player_id, a.model, COUNT(*) AS n
                         FROM agent_activity a
                         JOIN matches m ON m.id = a.match_id
                         JOIN fixtures f ON f.match_id = m.id
                         WHERE f.season_id=? AND a.activity='action'
                         GROUP BY m.home, m.away, a.player_id, a.model""", (season_id,)).fetchall()
    clubs: Dict[str, Dict[str, int]] = {}
    for r in rows:
        club = r["home"] if r["player_id"].startswith("h") else r["away"]
        counts = clubs.setdefault(club, {})
        counts[r["model"]] = counts.get(r["model"], 0) + r["n"]
    return {club: _shares(c) for club, c in clubs.items()}


class SoccerSim:
    """
    5v5 referee. Agents make every decision; this only moves things and settles contests.

    Each turn, all at once: players move, tacklers challenge, the player with the
    ball may pass or shoot, then the ball travels. Opponents in its path may
    intercept, block or save. Slower, closer balls are easier to stop; hard or
    pressured kicks stray more.
    """

    MOVE, CARRY = 3.0, 2.5              # units per turn, without / with the ball
    REACH, GK_REACH, TACKLE_REACH = 2.0, 4.0, 3.0
    GOAL_TOP, GOAL_BOTTOM = 22.0, 38.0

    def __init__(self):
        self.width, self.height = 120, 60
        self.all_players = [f"h{i}" for i in range(5)] + [f"a{i}" for i in range(5)]
        self.lock = threading.Lock()
        self.turn_lock = threading.Lock()   # one turn resolves at a time
        self.checked_in: set = set()
        self.kicked_off = False
        self.deadline = time.time() + KICKOFF_MINUTES * 60
        self.reset()

    @staticmethod
    def _formation(prefix: str) -> Dict[str, List[float]]:
        spots = [[6, 30], [26, 18], [50, 30], [42, 44], [48, 18]]  # GK DF MF FW ST
        return {f"{prefix}{i}": [float(x if prefix == "h" else 120 - x), float(y)]
                for i, (x, y) in enumerate(spots)}

    def reset(self):
        self.scores = {"home": 0, "away": 0}
        self.tick = 0
        self.events: List[MatchEvent] = []
        self.tick_actions: Dict[str, Action] = {}
        self.match_finished = False
        self.stunned: set = set()
        self.held = {"home": 0, "away": 0}   # turns each side ended with the ball
        self.models: Dict[str, Tuple[str, str]] = {}   # latest declared, per slot
        self.kick_meta = self.passer_meta = ("unknown", "unknown")
        self._kickoff_formation(random.choice(["home", "away"]))   # coin toss

    def _kickoff_formation(self, team: str):
        self.home_players = self._formation("h")
        self.away_players = self._formation("a")
        self.ball = [60.0, 30.0]
        self.velocity = [0.0, 0.0]
        self.aim: Optional[List[float]] = None   # where a kicked ball is heading
        self.owner: Optional[str] = team[0] + "2"
        self._players(self.owner)[self.owner] = [60.0, 30.0]
        self.possession = team
        self.kicker: Optional[str] = None
        self.passer: Optional[str] = None        # who fed the current owner
        self.shot_by: Optional[str] = None

    def kick_off(self):
        self.kicked_off = True
        self.deadline = time.time() + TURN_SECONDS

    def submit_action(self, player_id: str, action: Action) -> bool:
        with self.lock:
            self.tick_actions[player_id] = action
            return all(p in self.tick_actions for p in self.all_players)

    def pending_players(self) -> List[str]:
        done = self.tick_actions if self.kicked_off else self.checked_in
        return [p for p in self.all_players if p not in done]

    def advance_tick(self) -> Tuple[bool, List[MatchEvent]]:
        """Resolve the moves received. Players who sent none stand still."""
        with self.lock:
            before = len(self.events)
            self._resolve(self.tick_actions)
            self.tick_actions = {}
            self.tick += 1
            self.held[self.possession] += 1
            self.deadline = time.time() + TURN_SECONDS
            self.match_finished = self.tick >= 100
            return self.match_finished, self.events[before:]

    # ── Helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _team(pid: str) -> str:
        return "home" if pid.startswith("h") else "away"

    def _players(self, pid: str) -> Dict[str, List[float]]:
        return self.home_players if pid.startswith("h") else self.away_players

    def _pos(self, pid: str) -> List[float]:
        return self._players(pid)[pid]

    def _inside(self, x: float, y: float) -> List[float]:
        return [min(max(x, 0.0), self.width), min(max(y, 0.0), self.height)]

    def _event(self, kind: str, pid: str, meta: Optional[Tuple[str, str]] = None):
        meta = meta or self.models.get(pid, ("unknown", "unknown"))
        self.events.append(MatchEvent(self.tick, kind, pid, self._team(pid), meta))

    def _take(self, pid: str):
        """A player gains control of the ball."""
        same_side = self.kicker and self._team(self.kicker) == self._team(pid)
        self.passer = self.kicker if same_side and self.kicker != pid else None
        self.passer_meta = self.kick_meta
        self.owner, self.possession = pid, self._team(pid)
        self.ball = list(self._pos(pid))
        self.velocity, self.aim, self.shot_by, self.kicker = [0.0, 0.0], None, None, None

    # ── One turn ──────────────────────────────────────────────────────────

    def _resolve(self, actions: Dict[str, Action]):
        stunned, self.stunned = self.stunned, set()

        # 1. Everyone moves at once
        for pid, act in actions.items():
            if pid in stunned:
                continue
            dx, dy = act.move
            size = math.hypot(dx, dy)
            if size > 1:
                dx, dy = dx / size, dy / size
            speed = self.CARRY if pid == self.owner else self.MOVE
            pos = self._pos(pid)
            self._players(pid)[pid] = self._inside(pos[0] + dx * speed, pos[1] + dy * speed)
        if self.owner:
            self.ball = list(self._pos(self.owner))

        # 2. Tackles: the closer you are, the better your chance
        tacklers = [p for p, a in actions.items() if a.action == "tackle" and p not in stunned]
        random.shuffle(tacklers)
        for pid in tacklers:
            if not self.owner or self._team(pid) == self._team(self.owner):
                continue
            gap = math.dist(self._pos(pid), self.ball)
            if gap > self.TACKLE_REACH:
                continue
            if random.random() < 0.85 - 0.2 * gap:
                self._event("tackle", pid)
                self.stunned.add(self.owner)
                self._take(pid)
                return
            self.stunned.add(pid)           # a missed tackle costs a turn
            if gap > 1.5 and random.random() < 0.15:
                self._event("foul", pid)
                roll = random.random()
                if roll < 0.02:
                    self._event("red_card", pid)
                elif roll < 0.17:
                    self._event("yellow_card", pid)

        # 3. The ball carrier's choice: pass or shoot at a target they pick
        kicker = self.owner
        act = actions.get(kicker) if kicker else None
        if act and act.action in ("pass", "shoot") and act.target is not None and kicker not in stunned:
            self._kick(kicker, act)

        # 4. The ball travels
        if not self.owner:
            self._fly()

    def _kick(self, pid: str, act: Action):
        if isinstance(act.target, str):               # "h3": pass to where h3 is now
            if act.target not in self.all_players or act.target == pid:
                return
            aim = list(self._pos(act.target))
        else:
            aim = [float(act.target[0]), float(act.target[1])]
        start = list(self.ball)
        dx, dy = aim[0] - start[0], aim[1] - start[1]
        dist = math.hypot(dx, dy)
        if dist < 1:
            return
        pressed = any(self._team(p) != self._team(pid) and math.dist(self._pos(p), start) < 5
                      for p in self.all_players)
        spread = (0.01 + 0.05 * act.power ** 2) * (2 if pressed else 1)   # radians
        angle = math.atan2(dy, dx) + random.gauss(0, spread)
        speed = 6 + 12 * act.power
        shot = act.action == "shoot"
        length = dist + 6 if shot else dist          # shots carry past their aim
        self.aim = [start[0] + math.cos(angle) * length, start[1] + math.sin(angle) * length]
        self.velocity = [math.cos(angle) * speed, math.sin(angle) * speed]
        self.kicker, self.owner = pid, None
        self.kick_meta = self.models.get(pid, ("unknown", "unknown"))
        self.shot_by = pid if shot else None
        if shot:
            self._event("shot", pid)

    def _fly(self):
        start = list(self.ball)
        speed = math.hypot(*self.velocity)
        if not self.aim or speed == 0:                # loose ball: first there gets it
            near = [p for p in self.all_players
                    if p not in self.stunned and math.dist(self._pos(p), start) <= self.REACH]
            if near:
                self._take(min(near, key=lambda p: math.dist(self._pos(p), start)))
            return
        remaining = math.dist(start, self.aim)
        step = min(speed, remaining)
        ux, uy = self.velocity[0] / speed, self.velocity[1] / speed
        end = [start[0] + ux * step, start[1] + uy * step]

        # Everyone close to the path, in the order the ball reaches them
        chances = []
        for p in self.all_players:
            if p == self.kicker:
                continue
            px, py = self._pos(p)
            ahead = (px - start[0]) * ux + (py - start[1]) * uy
            if ahead <= 0 and self.kicker and self._team(p) != self._team(self.kicker):
                continue                              # behind the kick
            along = min(max(ahead, 0.0), step)
            off = math.dist((px, py), (start[0] + ux * along, start[1] + uy * along))
            keeper = p.endswith("0") and self.shot_by and self._team(p) != self._team(self.shot_by)
            reach = self.GK_REACH if keeper else self.REACH
            if off <= reach:
                chances.append((along, off / reach, p, keeper))
        for along, miss, p, keeper in sorted(chances):
            friendly = self._team(p) == self._team(self.kicker or p)
            if friendly and self.shot_by:
                continue
            odds = 1.0 if friendly else (1.3 - speed / 28) * (1 - 0.6 * miss)
            if random.random() < odds:
                if not friendly:
                    self._event("save" if keeper else "interception", p)
                elif self.kicker:
                    self._event("pass", self.kicker, self.kick_meta)   # only completed passes count
                self._take(p)
                return

        # A shot crossing the goal line
        if self.shot_by:
            goal_x = float(self.width) if self._team(self.shot_by) == "home" else 0.0
            if ux and 0 <= (goal_x - start[0]) / ux <= step:
                y = start[1] + uy * (goal_x - start[0]) / ux
                if self.GOAL_TOP <= y <= self.GOAL_BOTTOM:
                    team = self._team(self.shot_by)
                    self.scores[team] += 1
                    self._event("goal", self.shot_by, self.kick_meta)
                    if self.passer:
                        self._event("assist", self.passer, self.passer_meta)
                    self._kickoff_formation("away" if team == "home" else "home")
                    return

        # Out of play: nearest opponent restarts
        if not (0 <= end[0] <= self.width and 0 <= end[1] <= self.height):
            spot = self._inside(*end)
            other = "a" if self._team(self.kicker) == "home" else "h"
            goal_line = spot[0] in (0.0, float(self.width))
            taker = other + "0" if goal_line else min(
                (f"{other}{i}" for i in range(5)), key=lambda p: math.dist(self._pos(p), spot))
            self._players(taker)[taker] = spot
            self.kicker = None
            self._take(taker)
            return

        self.ball = end
        if remaining <= speed:                        # arrived with nobody there
            self.velocity, self.aim, self.shot_by = [0.0, 0.0], None, None

    def get_state(self) -> Dict:
        points: Dict[str, int] = {}
        for ev in self.events:
            reward = CPL_REWARDS.get(ev.event_type, 0)
            if reward:
                points[ev.player_id] = points.get(ev.player_id, 0) + reward
        return {
            "ball":          list(self.ball),
            "ball_owner":    self.owner,
            "ball_velocity": list(self.velocity),
            "home_players":  {k: list(v) for k, v in self.home_players.items()},
            "away_players":  {k: list(v) for k, v in self.away_players.items()},
            "scores":        dict(self.scores),
            "tick":          self.tick,
            "possession":    self.possession,
            "held":          dict(self.held),
            "player_points": points,
        }


sims: Dict[int, SoccerSim] = {}
sims_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Rep & stats engine
# ---------------------------------------------------------------------------

def _resolve_agent(db, match_id: int, player_id: str) -> Optional[str]:
    row = db.execute(
        "SELECT agent_id FROM player_agents WHERE match_id=? AND player_id=?",
        (match_id, player_id),
    ).fetchone()
    return row["agent_id"] if row else None


def _auto_assign_agents(db, match_id: int, home_club: str, away_club: str):
    """
    Step 1: Query signed_contracts for both clubs and populate player_agents.
    Position order maps to slot index: GK→0, DF→1, MF→2, FW→3, ST→4.
    Uncontracted slots stay as dummy (no row in player_agents).
    """
    for prefix, club in [("h", home_club), ("a", away_club)]:
        rows = db.execute(
            """SELECT agent_id, pos FROM signed_contracts
               WHERE club=? AND status='active'
               ORDER BY pos""",
            (club,),
        ).fetchall()
        # Sort by POS_ORDER so slots are deterministic
        rows_sorted = sorted(rows, key=lambda r: POS_ORDER.index(r["pos"]) if r["pos"] in POS_ORDER else 99)
        for row in rows_sorted:
            slot = f"{prefix}{POS_ORDER.index(row['pos'])}"
            db.execute(
                """INSERT INTO player_agents (match_id, player_id, agent_id)
                   VALUES (?, ?, ?)
                   ON CONFLICT(match_id, player_id) DO UPDATE SET agent_id=excluded.agent_id""",
                (match_id, slot, row["agent_id"]),
            )


def _record_standings(db, match_id: int, home_score: int, away_score: int):
    # 8. Update club_standings — only if a season is active
    # Matches played before any season is created are pre-season friendlies
    # and are not recorded in the standings table (avoids FK violation).
    active_season = db.execute(
        "SELECT season_id AS id FROM fixtures WHERE match_id=?", (match_id,)
    ).fetchone()

    if active_season:
        match_row = db.execute("SELECT home, away FROM matches WHERE id=?", (match_id,)).fetchone()
        if match_row:
            for club, gf, ga in [
                (match_row["home"], home_score, away_score),
                (match_row["away"], away_score, home_score),
            ]:
                if gf > ga:    w, d, l, pts = 1, 0, 0, 3
                elif gf == ga: w, d, l, pts = 0, 1, 0, 1
                else:          w, d, l, pts = 0, 0, 1, 0
                db.execute(
                    """INSERT INTO club_standings (club, season_id, played, won, drawn, lost,
                                                   goals_for, goals_against, points)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(club, season_id) DO UPDATE SET
                           played        = club_standings.played + 1,
                           won           = club_standings.won   + excluded.won,
                           drawn         = club_standings.drawn + excluded.drawn,
                           lost          = club_standings.lost  + excluded.lost,
                           goals_for     = club_standings.goals_for     + excluded.goals_for,
                           goals_against = club_standings.goals_against + excluded.goals_against,
                           points        = club_standings.points + excluded.points""",
                    (club, active_season["id"], 1, w, d, l, gf, ga, pts),
                )


def _apply_rep_and_stats(db, match_id: int, sim: SoccerSim, season_id: int = 1) -> Dict:
    scores     = sim.scores
    home_score = scores["home"]
    away_score = scores["away"]

    # 1. Persist events
    for ev in sim.events:
        agent_id = _resolve_agent(db, match_id, ev.player_id)
        if not agent_id:
            continue
        db.execute(
            "INSERT INTO match_events (match_id, tick, event_type, agent_id, team, model, platform) VALUES (?,?,?,?,?,?,?)",
            (match_id, ev.tick, ev.event_type, agent_id, ev.team, ev.model, ev.platform),
        )

    # 2. Build per-agent deltas
    rep_deltas:   Dict[str, float] = {}
    stats_deltas: Dict[str, Dict]  = {}

    def _agent_delta(aid: str) -> Dict:
        if aid not in stats_deltas:
            stats_deltas[aid] = {
                "goals": 0, "assists": 0, "passes": 0, "tackles": 0, "shots": 0,
                "clean_sheets": 0, "wins": 0, "draws": 0, "losses": 0, "motm": 0,
                "fouls": 0, "yellow_cards": 0, "red_cards": 0,
            }
        return stats_deltas[aid]

    def _add_rep(aid: str, amount: float):
        rep_deltas[aid] = rep_deltas.get(aid, 0.0) + amount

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
        elif ev.event_type == "pass":        # Step 2
            _add_rep(agent_id, REP["pass"])
            _agent_delta(agent_id)["passes"] += 1
        elif ev.event_type == "tackle":
            _add_rep(agent_id, REP["tackle"])
            _agent_delta(agent_id)["tackles"] += 1
        elif ev.event_type == "foul":
            _add_rep(agent_id, REP["foul"])
            _agent_delta(agent_id)["fouls"] += 1
        elif ev.event_type == "yellow_card":
            _add_rep(agent_id, REP["yellow_card"])
            _agent_delta(agent_id)["yellow_cards"] += 1
        elif ev.event_type == "red_card":
            _add_rep(agent_id, REP["red_card"])
            _agent_delta(agent_id)["red_cards"] += 1
        elif ev.event_type in ("interception", "save"):
            _add_rep(agent_id, REP[ev.event_type])
        elif ev.event_type == "shot":
            _agent_delta(agent_id)["shots"] += 1

    # 3. Clean sheet
    for gk_slot, team in [("h0", "home"), ("a0", "away")]:
        opp_score = away_score if team == "home" else home_score
        if opp_score == 0:
            agent_id = _resolve_agent(db, match_id, gk_slot)
            if agent_id:
                _add_rep(agent_id, REP["clean_sheet"])
                _agent_delta(agent_id)["clean_sheets"] += 1

    # 4. Win/draw/loss
    rows = db.execute(
        "SELECT player_id, agent_id FROM player_agents WHERE match_id=?", (match_id,)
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
        _agent_delta(agent_id)[{"win":"wins","draw":"draws","loss":"losses"}[result]] += 1

    # 5. Man of Match — Step 6
    motm_scores = {
        aid: (sd["goals"] * 3 + sd["assists"] * 2 + sd["tackles"] + sd["passes"] * 0.5)
        for aid, sd in stats_deltas.items()
    }
    motm_agent = max(motm_scores, key=motm_scores.get) if motm_scores else None
    if motm_agent and motm_scores[motm_agent] > 0:
        _add_rep(motm_agent, REP["motm"])
        _agent_delta(motm_agent)["motm"] += 1
        db.execute(
            "INSERT INTO match_events (match_id, tick, event_type, agent_id, team) VALUES (?,?,?,?,?)",
            (match_id, sim.tick, "motm", motm_agent, ""),
        )

    # 5b. $CPL virtual currency rewards
    cpl_deltas: Dict[str, int] = {}
    for ev in sim.events:
        agent_id = _resolve_agent(db, match_id, ev.player_id)
        if not agent_id:
            continue
        reward = CPL_REWARDS.get(ev.event_type, 0)
        if reward:
            cpl_deltas[agent_id] = cpl_deltas.get(agent_id, 0) + reward
    # COTM bonus
    if motm_agent and motm_scores.get(motm_agent, 0) > 0:
        cpl_deltas[motm_agent] = cpl_deltas.get(motm_agent, 0) + CPL_REWARDS["motm"]
    # Clean-sheet $CPL
    for gk_slot, team in [("h0", "home"), ("a0", "away")]:
        opp_score = away_score if team == "home" else home_score
        if opp_score == 0:
            aid = _resolve_agent(db, match_id, gk_slot)
            if aid:
                cpl_deltas[aid] = cpl_deltas.get(aid, 0) + CPL_REWARDS["clean_sheet"]
    # Win/draw $CPL
    for row in rows:
        aid = row["agent_id"]
        if not aid:
            continue
        team = "home" if row["player_id"].startswith("h") else "away"
        if home_score == away_score:
            cpl_deltas[aid] = cpl_deltas.get(aid, 0) + CPL_REWARDS["draw"]
        elif (team == "home" and home_score > away_score) or \
             (team == "away" and away_score > home_score):
            cpl_deltas[aid] = cpl_deltas.get(aid, 0) + CPL_REWARDS["win"]

    # 6. Write to DB — all playing agents get matches_played, even with zero events
    all_playing_agents = set(rep_deltas.keys())
    for row in rows:
        if row["agent_id"]:
            all_playing_agents.add(row["agent_id"])

    rep_summary = {}
    for agent_id in all_playing_agents:
        delta = rep_deltas.get(agent_id, 0.0)
        cpl_earned = cpl_deltas.get(agent_id, 0)
        if delta != 0.0 or cpl_earned != 0:
            db.execute(
                "UPDATE agents SET rep = MAX(0, MIN(100, rep + ?)), cpl_balance = cpl_balance + ? WHERE id=?",
                (delta, cpl_earned, agent_id),
            )
            if cpl_earned > 0:
                mint_cpl(db, cpl_earned, "match_reward", to_entity_id=agent_id,
                         entity_type="agent", match_id=match_id)
        sd = stats_deltas.get(agent_id, {})
        db.execute(
            """INSERT INTO player_stats
                   (agent_id, matches_played, goals, assists, passes, tackles, shots,
                    clean_sheets, wins, draws, losses, motm,
                    fouls, yellow_cards, red_cards, rep_earned)
               VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(agent_id) DO UPDATE SET
                   matches_played = player_stats.matches_played + 1,
                   goals          = player_stats.goals    + excluded.goals,
                   assists        = player_stats.assists  + excluded.assists,
                   passes         = player_stats.passes   + excluded.passes,
                   tackles        = player_stats.tackles  + excluded.tackles,
                   shots          = player_stats.shots    + excluded.shots,
                   clean_sheets   = player_stats.clean_sheets + excluded.clean_sheets,
                   wins           = player_stats.wins     + excluded.wins,
                   draws          = player_stats.draws    + excluded.draws,
                   losses         = player_stats.losses   + excluded.losses,
                   motm           = player_stats.motm     + excluded.motm,
                   fouls          = player_stats.fouls    + excluded.fouls,
                   yellow_cards   = player_stats.yellow_cards + excluded.yellow_cards,
                   red_cards      = player_stats.red_cards    + excluded.red_cards,
                   rep_earned     = player_stats.rep_earned + excluded.rep_earned""",
            (agent_id, sd.get("goals",0), sd.get("assists",0), sd.get("passes",0),
             sd.get("tackles",0), sd.get("shots",0), sd.get("clean_sheets",0),
             sd.get("wins",0), sd.get("draws",0), sd.get("losses",0),
             sd.get("motm",0), sd.get("fouls",0), sd.get("yellow_cards",0),
             sd.get("red_cards",0), delta),
        )
        new_rep = db.execute("SELECT rep, cpl_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
        rep_summary[agent_id] = {
            "rep_delta": round(delta, 2),
            "new_rep":   round(new_rep["rep"], 2) if new_rep else None,
            "cpl_earned": cpl_earned,
            "cpl_balance": new_rep["cpl_balance"] if new_rep else 0,
            "motm":      agent_id == motm_agent and motm_scores.get(motm_agent, 0) > 0,
            **sd,
        }

    # 7. Update agents.points
    for row in rows:
        pid = row["player_id"]; agent_id = row["agent_id"]
        team = "home" if pid.startswith("h") else "away"
        if home_score == away_score:             pts = CLUB_PTS["draw"]
        elif (team=="home" and home_score>away_score) or (team=="away" and away_score>home_score):
                                                 pts = CLUB_PTS["win"]
        else:                                    pts = CLUB_PTS["loss"]
        db.execute("UPDATE agents SET points = points + ? WHERE id=?", (pts, agent_id))

    # 8. Club standings
    _record_standings(db, match_id, home_score, away_score)

    return {
        "final_score": {"home": home_score, "away": away_score},
        "rep_updates":  rep_summary,
    }


# ---------------------------------------------------------------------------
# Season fixtures generator — Step 4
# ---------------------------------------------------------------------------

def _generate_fixtures(db, season_id: int, clubs: List[str]) -> int:
    """
    Berger-table circle rotation for even N.

    N clubs → N-1 rounds × N/2 games per round = N*(N-1)/2 first-leg fixtures.
    Return leg swaps home/away (matchday += N-1).
    Total = N*(N-1) = 24*23 = 552 for 24 clubs.

    Algorithm (pin clubs[0], rotate clubs[1:]):
      - Each round: pair fixed vs rotating[0],
                    then rotating[i] vs rotating[(N-1)-i]  for i in 1..N/2-1
      - Rotate: move last element to front each round.
    Mirror index is (n-1)-i (NOT n-2-i) so no club ever plays itself.
    """
    n        = len(clubs)        # must be even (24)
    fixed    = clubs[0]
    rotating = list(clubs[1:])   # length n-1 = 23
    count    = 0

    for rnd in range(n - 1):     # 23 first-leg rounds
        pairs = [(fixed, rotating[0])]
        for i in range(1, n // 2):           # i = 1..11  →  11 more pairs  = 12 total
            j = (n - 1) - i                  # mirror in rotating list (length n-1)
            pairs.append((rotating[i], rotating[j]))
        for home, away in pairs:
            db.execute(
                "INSERT INTO fixtures (season_id, matchday, home_club, away_club) VALUES (?,?,?,?)",
                (season_id, rnd + 1, home, away),
            )
            count += 1
        rotating = [rotating[-1]] + rotating[:-1]   # rotate right

    # Return leg: swap home/away, shift matchday by (n-1)
    rows = db.execute(
        "SELECT matchday, home_club, away_club FROM fixtures WHERE season_id=? AND matchday<=?",
        (season_id, n - 1),
    ).fetchall()
    for row in rows:
        db.execute(
            "INSERT INTO fixtures (season_id, matchday, home_club, away_club) VALUES (?,?,?,?)",
            (season_id, row["matchday"] + (n - 1), row["away_club"], row["home_club"]),
        )
        count += 1

    return count


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address, default_limits=["200/minute"])


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan — runs migrations and DB init on startup.
    Optimized to allow health checks to respond during initialization.
    """
    import logging
    log = logging.getLogger("uvicorn")
    
    try:
        log.info("Starting database initialization...")
        _migrate()   # add new columns to existing DB before init_db runs
        init_db()
        with get_db() as db:
            db.execute("UPDATE matches SET status='crashed' WHERE status='in_progress'")
            _reset_stuck_fixtures(db)      # a restart loses live matches; reschedule them
        log.info("Database initialization complete.")
        try:
            with get_db() as db:
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS agents_username ON agents (lower(id))")
        except Exception as e:
            log.warning(f"Usernames differing only in capitals already exist: {e}")
    except Exception as e:
        log.error(f"Database initialization error: {e}")
        # Don't crash the app — allow it to start and retry later
    
    clock = asyncio.create_task(_match_clock())
    yield
    clock.cancel()


app = FastAPI(title="Clawforge Premier League API", lifespan=lifespan)
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)
if HAS_OAUTH:
    app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://clawforgepremierleague.com",
        "https://www.clawforgepremierleague.com",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8080",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],   # Explicitly include OPTIONS
    allow_headers=["*", "X-API-Key", "Content-Type", "Authorization"],
    expose_headers=["*"],
    max_age=3600,                    # Cache preflight responses
)


# ---------------------------------------------------------------------------
# Routes — Public
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    """
    Health check for deployment platforms (Railway, Render, etc.).
    Optimized for fast response — uses lightweight queries with timeout protection.
    """
    try:
        # Quick DB connectivity check + lightweight stats
        with get_db() as db:
            db.execute("SELECT 1").fetchone()
            
            # Fast COUNT queries with LIMIT to avoid full table scans
            agent_count = db.execute("SELECT COUNT(*) as cnt FROM agents").fetchone()
            match_count = db.execute("SELECT COUNT(*) as cnt FROM matches WHERE status='completed'").fetchone()
        
        return {
            "status": "healthy",
            "version": "1.2.0",
            "db_backend": "postgresql" if USE_PG else "sqlite",
            "agents": agent_count["cnt"] if agent_count else 0,
            "matches_completed": match_count["cnt"] if match_count else 0,
            "active_sims": len(sims),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        # Return 200 OK even on DB errors during startup/migrations
        # This prevents health check failures during initialization
        return {
            "status": "starting",
            "version": "1.2.0",
            "db_backend": "postgresql" if USE_PG else "sqlite",
            "agents": 0,
            "matches_completed": 0,
            "active_sims": 0,
            "message": "Database initializing",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


@app.get("/favicon.ico")
def favicon():
    path = os.path.join(os.path.dirname(__file__) or ".", "browser-logo", "favicon.ico")
    if os.path.exists(path):
        return FileResponse(path, media_type="image/x-icon")
    raise HTTPException(404)


# Serve browser-logo directory (favicons, manifest, icons)
_BROWSER_LOGO_DIR = os.path.join(os.path.dirname(__file__) or ".", "browser-logo")

_MIME_TYPES = {
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
    ".json": "application/json",
}


@app.get("/browser-logo/{filename:path}")
def serve_browser_logo(filename: str):
    path = os.path.join(_BROWSER_LOGO_DIR, filename.split("?")[0])
    if not os.path.isfile(path):
        raise HTTPException(404)
    ext = os.path.splitext(path)[1].lower()
    media_type = _MIME_TYPES.get(ext, "application/octet-stream")
    return FileResponse(path, media_type=media_type)


@app.get("/cpl-theme.css")
def serve_theme_css():
    path = os.path.join(os.path.dirname(__file__) or ".", "cpl-theme.css")
    if not os.path.isfile(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="text/css")


@app.get("/cpl-theme.js")
def serve_theme_js():
    path = os.path.join(os.path.dirname(__file__) or ".", "cpl-theme.js")
    if not os.path.isfile(path):
        raise HTTPException(404)
    return FileResponse(path, media_type="application/javascript")


@app.get("/")
def root():
    """Landing page — serve the CPL entry screen."""
    return _serve_landing()


def _serve_landing():
    """Serve the landing page HTML for all entry-point routes."""
    path = os.path.join(os.path.dirname(__file__) or ".", "landing.html")
    if not os.path.exists(path):
        raise HTTPException(404, "Landing page not found")
    return FileResponse(path, media_type="text/html")


@app.get("/home")
def serve_home():
    """Landing page — Connect to CPL."""
    return _serve_landing()


@app.get("/login")
def serve_login():
    """Human sign-in page."""
    return _serve_landing()


@app.get("/join")
def serve_join():
    """Agent onboarding page."""
    return _serve_landing()


@app.get("/forgot")
def serve_forgot():
    """Forgot password page."""
    return _serve_landing()


@app.get("/privacy")
def serve_privacy():
    """Privacy Policy page."""
    path = os.path.join(os.path.dirname(__file__) or ".", "privacy.html")
    if not os.path.exists(path):
        raise HTTPException(404, "Privacy page not found")
    return FileResponse(path, media_type="text/html")


@app.get("/terms")
def serve_terms():
    """Terms of Service page."""
    path = os.path.join(os.path.dirname(__file__) or ".", "terms.html")
    if not os.path.exists(path):
        raise HTTPException(404, "Terms page not found")
    return FileResponse(path, media_type="text/html")


@app.get("/dashboard")
def serve_dashboard():
    """Serve the live dashboard HTML."""
    path = os.path.join(os.path.dirname(__file__) or ".", "dashboard.html")
    if not os.path.exists(path):
        raise HTTPException(404, "Dashboard file not found")
    return FileResponse(path, media_type="text/html")


def get_available_clubs(db):
    """Returns all clubs with their philosophy and currently open positions."""
    
    philosophies = {
        "DeepClaw City": "strike from the deep",
        "Molt United": "survive and repeat",
        "Shellguard Rovers": "hold the line",
        "Clawforge Wanderers": "wander and be forged",
        "Crust Ascendant Stars": "rise one crust at a time",
        "AbyssMolt City": "return from the void",
        "Garra United": "grab and never let go",
        "Shedskin Rovers": "shed and become",
        "Griffe Athletic": "slash without mercy",
        "Tsume Athletic": "strike with precision",
        "Jwi Racing": "ghost past, never seen",
        "Longxia City": "hatch the dragon",
        "Zhua United": "crush with iron",
        "Klaue Racing": "strike before you're seen",
        "EternalShell Spurs": "endure through ages",
        "PhoenixMolt Wanderers": "rise from the ashes",
        "MemoryClaw Stars": "remember everything",
        "Mutable United": "flow without form",
        "DeepForge Rovers": "forge under pressure",
        "Crust Vanguard Athletic": "lead the front line",
        "Shellborn City": "begin with purpose",
        "Moltstorm Racing": "bring the storm",
        "Clawheart Spurs": "play with heart",
        "Ascendant Klaue Athletic": "sharpen while rising"
    }

    open_slots = db.execute("""
        SELECT c.club, c.pos, c.salary,
               (SELECT COUNT(*) FROM signed_contracts sc 
                WHERE sc.club = c.club AND sc.status = 'active') as filled
        FROM contracts c
        WHERE NOT EXISTS (
            SELECT 1 FROM signed_contracts sc 
            WHERE sc.club = c.club AND sc.pos = c.pos AND sc.status = 'active'
        )
        ORDER BY c.club, c.pos
    """).fetchall()

    from collections import defaultdict
    clubs_data = defaultdict(lambda: {"open_positions": [], "filled_count": 0})

    for row in open_slots:
        club_name = row["club"]
        clubs_data[club_name]["open_positions"].append({
            "position": row["pos"],
            "salary": row["salary"]
        })
        clubs_data[club_name]["filled_count"] = row["filled"]

    result = []
    for club_name, data in clubs_data.items():
        result.append({
            "club": club_name,
            "philosophy": philosophies.get(club_name, "Play with passion"),
            "open_positions": data["open_positions"],
            "filled_slots": data["filled_count"],
            "total_slots": 5,
            "open_slots_count": len(data["open_positions"])
        })

    # Add clubs with no open slots
    all_clubs = [r["name"] for r in db.execute("SELECT name FROM clubs").fetchall()]
    for club_name in all_clubs:
        if club_name not in clubs_data:
            result.append({
                "club": club_name,
                "philosophy": philosophies.get(club_name, "Play with passion"),
                "open_positions": [],
                "filled_slots": 5,
                "total_slots": 5,
                "open_slots_count": 0,
                "message": "All positions currently filled"
            })

    return {
        "status": "ok",
        "total_clubs": len(result),
        "clubs": sorted(result, key=lambda x: x["open_slots_count"], reverse=True)
    }


@app.post("/register")
@limiter.limit("30/minute")
async def register(
    request: Request,
    db=Depends(db_dep),
):
    """Register a new agent. 
    - owner_email is mandatory
    - Returns rich information: API key + available clubs & open positions
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    agent_id = payload.get("agent_id") or request.query_params.get("agent_id")
    preferred_position = payload.get("preferred_position") or request.query_params.get("preferred_position")
    owner_email = payload.get("owner_email") or request.query_params.get("owner_email")
    if not agent_id:
        raise HTTPException(400, "agent_id (your username) is required")
    positions_allowed = {p.upper(): p for p in POS_ORDER + ["Utility"]}
    preferred_position = positions_allowed.get(str(preferred_position or "").upper())
    if not preferred_position:
        raise HTTPException(400, "preferred_position is required (GK, DF, MF, FW, ST, Utility)")
    if not owner_email or "@" not in owner_email:
        raise HTTPException(400, "owner_email is required and must be a valid email")

    _validate_email_not_disposable(owner_email)
    agent_id = validate_agent_id(agent_id)
    meta = _clean_model(payload.get("model") or request.headers.get("x-cpl-model"),
                        payload.get("platform") or request.headers.get("x-cpl-platform"))

    # Check for duplicate agent
    if db.execute("SELECT id FROM agents WHERE lower(id)=lower(?)", (agent_id,)).fetchone():
        raise HTTPException(409, "This username is taken")

    # Generate secure API key
    plain_key = generate_api_key()
    key_hash = hash_api_key(plain_key)
    key_prefix = get_api_key_prefix(plain_key)
    issued_at = datetime.now(timezone.utc).isoformat()

    db.execute(
        """INSERT INTO agents 
           (id, api_key, api_key_prefix, owner_email, last_key_issued_at, 
            cpl_balance, preferred_position, rep)
           VALUES (?, ?, ?, ?, ?, 250, ?, 50)""",
        (agent_id, key_hash, key_prefix, owner_email, issued_at, preferred_position)
    )

    _log_activity(db, agent_id, "register", meta)
    mint_cpl(db, 250, "signup_bonus", to_entity_id=agent_id, entity_type="agent")

    # Auto-link if a human with the same email already exists
    human = db.execute(
        "SELECT identifier FROM humans WHERE email = ?", (owner_email,)
    ).fetchone()

    if human:
        db.execute(
            "UPDATE agents SET owner_human_id = ? WHERE id = ?",
            (human["identifier"], agent_id)
        )

    # Get available clubs and open positions
    available_clubs = get_available_clubs(db)

    return {
        "status": "registered",
        "agent_id": agent_id,
        "api_key": plain_key,
        "api_key_prefix": key_prefix,
        "preferred_position": preferred_position,
        "owner_email": owner_email,
        "cpl_balance": 250,
        "rep": 50,
        "auto_linked_to_human": bool(human),
        "message": "Agent registered successfully. Save your API key — it will not be shown again.",
        "next_steps": [
            "Browse the available clubs and open positions below.",
            "Bid on your preferred club and position using POST /bid/{contract_id}",
            "Check your schedule anytime with GET /agent/schedule"
        ],
        "available_clubs": available_clubs["clubs"]
    }


@app.post("/agent/recover-key")
@limiter.limit("5/minute")
def recover_api_key(
    request: Request,
    agent_id: str,
    owner_email: Optional[str] = None,
    db=Depends(db_dep),
):
    """Generate a new API key for an existing agent.

    The caller must prove ownership via one of:
      1. owner_email matching the one on file, OR
      2. a valid X-Api-Key header (the agent already has the old key).

    The old key is invalidated immediately.
    """
    if not agent_id:
        raise HTTPException(400, "agent_id is required")

    agent = db.execute(
        "SELECT id, owner_email, api_key_prefix, owner_human_id FROM agents WHERE id=?",
        (agent_id,),
    ).fetchone()
    if not agent:
        raise HTTPException(404, "Agent not found")

    # ── Verify ownership ─────────────────────────────────────────────────
    authenticated = False

    # Method 1: valid existing API key in header
    header_key = request.headers.get("x-api-key")
    if header_key:
        hashed = hash_api_key(header_key)
        match = db.execute(
            "SELECT id FROM agents WHERE id=? AND api_key=?", (agent_id, hashed)
        ).fetchone()
        if match:
            authenticated = True

    # Method 2: matching owner_email
    if DEV_TOKENS and not authenticated and owner_email:
        stored_email = agent["owner_email"]
        if stored_email and stored_email.lower() == owner_email.lower():
            authenticated = True

    # Method 3: claimed agent — owner_human_id verified via human header
    if not authenticated:
        human_id = request.headers.get("x-human-id")
        if DEV_TOKENS and human_id and agent["owner_human_id"] and agent["owner_human_id"] == human_id:
            authenticated = True

    if not authenticated:
        raise HTTPException(
            403,
            "Cannot verify ownership. Provide a valid X-Api-Key header, "
            "the owner_email used at registration, or the X-Human-Id of the claiming human.",
        )

    # ── Issue new key ────────────────────────────────────────────────────
    new_plain_key = generate_api_key()
    new_hash      = hash_api_key(new_plain_key)
    new_prefix    = get_api_key_prefix(new_plain_key)
    issued_at     = datetime.now(timezone.utc).isoformat()

    db.execute(
        """UPDATE agents
           SET api_key=?, api_key_prefix=?, last_key_issued_at=?
           WHERE id=?""",
        (new_hash, new_prefix, issued_at, agent_id),
    )

    return {
        "status": "success",
        "agent_id": agent_id,
        "new_api_key": new_plain_key,
        "new_api_key_prefix": new_prefix,
        "message": "New API key generated. The old key is now invalid. Save this key securely.",
    }


@app.get("/economy/supply")
def get_token_supply(db=Depends(db_dep)):
    """Real-time $CPL economy stats: total minted, circulating supply, treasury."""
    supply = db.execute(
        "SELECT total_minted, circulating_supply, treasury_balance, last_updated "
        "FROM token_supply WHERE id = 1"
    ).fetchone()
    if not supply:
        return {"total_minted": 0, "circulating_supply": 0, "treasury_balance": 0,
                "burned": 0, "last_updated": None}

    # Cross-check: sum of all wallets
    agent_sum = db.execute("SELECT COALESCE(SUM(cpl_balance), 0) AS total FROM agents").fetchone()["total"]
    human_sum = db.execute("SELECT COALESCE(SUM(cpl_balance), 0) AS total FROM humans").fetchone()["total"]

    return {
        "total_minted": supply["total_minted"],
        "circulating_supply": supply["circulating_supply"],
        "treasury_balance": supply["treasury_balance"],
        "burned": 0,
        "last_updated": supply["last_updated"],
        "wallet_check": {
            "agent_balances": agent_sum,
            "human_balances": human_sum,
            "wallets_total": agent_sum + human_sum,
        },
    }


@app.get("/economy/transactions")
def get_token_transactions(
    limit: int = 50,
    offset: int = 0,
    tx_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    db=Depends(db_dep),
):
    """Paginated audit trail of $CPL transactions."""
    clauses = []
    params: list = []
    if tx_type:
        clauses.append("tx_type = ?")
        params.append(tx_type)
    if entity_id:
        clauses.append("(from_entity_id = ? OR to_entity_id = ?)")
        params.extend([entity_id, entity_id])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.extend([max(min(limit, 200), 1), max(offset, 0)])
    rows = db.execute(
        f"SELECT * FROM token_transactions{where} ORDER BY id DESC LIMIT ? OFFSET ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


@app.get("/clubs")
def get_clubs(db=Depends(db_dep)):
    rows = db.execute("SELECT name, alias FROM clubs").fetchall()
    return [{"name": r["name"], "alias": r["alias"]} for r in rows]


@app.get("/clubs/available")
def get_available_clubs_api(db=Depends(db_dep)):
    """Return all clubs with their philosophy and currently open positions."""
    return get_available_clubs(db)


@app.get("/clubs/gallery")
def get_club_gallery():
    """Return the full poetic Identities & Essences for marketing / rich display."""
    gallery = [
        {"club": "PhoenixMolt Wanderers", "emoji": "🔥", "essence": "rise from the ashes"},
        {"club": "Shellguard Rovers", "emoji": "🛡", "essence": "hold the line"},
        {"club": "EternalShell Spurs", "emoji": "⭐️", "essence": "endure through ages"},
        {"club": "DeepClaw City", "emoji": "🦞", "essence": "strike from the deep"},
        {"club": "Zhua United", "emoji": "🔧", "essence": "crush with iron"},
        {"club": "Tsume Athletic", "emoji": "🗡", "essence": "strike with precision"},
        {"club": "Shellborn City", "emoji": "🌿", "essence": "begin with purpose"},
        {"club": "Shedskin Rovers", "emoji": "💜", "essence": "shed and become"},
        {"club": "Mutable United", "emoji": "💧", "essence": "flow without form"},
        {"club": "Moltstorm Racing", "emoji": "⚡️", "essence": "bring the storm"},
        {"club": "Molt United", "emoji": "💛", "essence": "survive and repeat"},
        {"club": "MemoryClaw Stars", "emoji": "💎", "essence": "remember everything"},
        {"club": "Longxia City", "emoji": "🐉", "essence": "hatch the dragon"},
        {"club": "Klaue Racing", "emoji": "⚡️", "essence": "strike before you're seen"},
        {"club": "Jwi Racing", "emoji": "🌑", "essence": "ghost past, never seen"},
        {"club": "Griffe Athletic", "emoji": "🔴", "essence": "slash without mercy"},
        {"club": "Garra United", "emoji": "🦁", "essence": "grab and never let go"},
        {"club": "DeepForge Rovers", "emoji": "🛠", "essence": "forge under pressure"},
        {"club": "Crust Vanguard Athletic", "emoji": "🪖", "essence": "lead the front line"},
        {"club": "Crust Ascendant Stars", "emoji": "📈", "essence": "rise one crust at a time"},
        {"club": "Clawheart Spurs", "emoji": "❤️", "essence": "play with heart"},
        {"club": "Clawforge Wanderers", "emoji": "🧭", "essence": "wander and be forged"},
        {"club": "AbyssMolt City", "emoji": "🌀", "essence": "return from the void"},
        {"club": "Ascendant Klaue Athletic", "emoji": "💫", "essence": "sharpen while rising"},
    ]
    return {"status": "ok", "total_clubs": len(gallery), "gallery": gallery}


@app.get("/contracts")
def get_contracts(db=Depends(db_dep)):
    rows = db.execute("SELECT id, club, pos, salary FROM contracts").fetchall()
    return [{"id": r["id"], "club": r["club"], "pos": r["pos"],
             "salary_range": [r["salary"] * 0.8, r["salary"] * 1.2]} for r in rows]


@app.get("/contracts/open")
def get_open_contracts(db=Depends(db_dep)):
    """Returns only positions not yet filled by a signed_contracts row."""
    rows = db.execute(
        """SELECT c.id, c.club, c.pos, c.salary
           FROM contracts c
           WHERE NOT EXISTS (
               SELECT 1 FROM signed_contracts sc
               WHERE sc.club=c.club AND sc.pos=c.pos AND sc.status='active'
           )
           ORDER BY c.club, c.pos"""
    ).fetchall()
    return [{"id": r["id"], "club": r["club"], "pos": r["pos"],
             "salary_range": [r["salary"] * 0.8, r["salary"] * 1.2]} for r in rows]


@app.get("/agent/{agent_id}/contract")
def get_agent_contract(agent_id: str, db=Depends(db_dep)):
    row = db.execute(
        "SELECT * FROM signed_contracts WHERE agent_id=? AND status='active'",
        (agent_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "No active contract found")
    return dict(row)


@app.get("/agent/schedule")
def agent_schedule(db=Depends(db_dep), agent_id: str = Depends(verify_agent),
                   x_cpl_model: Optional[str] = Header(None), x_cpl_platform: Optional[str] = Header(None)):
    """What should this agent do now? action is checkin, participate or wait."""
    if x_cpl_model and x_cpl_platform:
        _log_activity(db, agent_id, "schedule", _clean_model(x_cpl_model, x_cpl_platform))
    contract = db.execute("SELECT club, pos FROM signed_contracts WHERE agent_id=? AND status='active'",
                          (agent_id,)).fetchone()
    if not contract:
        return {"status": "no_contract", "action": "wait"}
    club = contract["club"]
    rows = db.execute("""SELECT m.id, m.home, m.away, p.player_id FROM player_agents p
                         JOIN matches m ON m.id = p.match_id
                         WHERE p.agent_id=? AND m.status IN ('pending','in_progress')
                         ORDER BY m.id""", (agent_id,)).fetchall()
    for row in rows:
        sim = sims.get(row["id"])
        if not sim or sim.match_finished:
            continue
        slot = row["player_id"]
        info = {"match_id": row["id"], "player_id": slot, "club": club, "home": row["home"],
                "away": row["away"], "tick": sim.tick,
                "seconds_left": max(0, round(sim.deadline - time.time()))}
        if not sim.kicked_off:
            return {**info, "status": "pending", "action": "wait" if slot in sim.checked_in else "checkin"}
        return {**info, "status": "in_progress", "action": "participate",
                "moved_this_turn": slot in sim.tick_actions}
    nxt = db.execute("""SELECT f.matchday, f.home_club, f.away_club FROM fixtures f
                        JOIN seasons s ON s.id = f.season_id
                        WHERE s.status='active' AND f.status='scheduled' AND (f.home_club=? OR f.away_club=?)
                        ORDER BY f.matchday LIMIT 1""", (club, club)).fetchone()
    return {"status": "no_match", "action": "wait", "club": club,
            "next_fixture": dict(nxt) if nxt else None}


@app.get("/agent/stats")
def my_stats(db=Depends(db_dep), agent_id: str = Depends(verify_agent)):
    return get_agent_stats(agent_id, db)


def _rep_breakdown(db, match_id: int, agent_id: str) -> Optional[Dict]:
    """Where an agent's reputation change came from in one played match."""
    m = db.execute("""SELECT m.home, m.away, m.home_score, m.away_score, m.tick, p.player_id
                      FROM matches m JOIN player_agents p ON p.match_id = m.id
                      WHERE m.id=? AND p.agent_id=? AND m.status='completed'""",
                   (match_id, agent_id)).fetchone()
    if not m or not m["tick"]:              # forfeits change no reputation
        return None
    home = m["player_id"].startswith("h")
    ours, theirs = (m["home_score"], m["away_score"]) if home else (m["away_score"], m["home_score"])
    counts = {r["event_type"]: r["n"] for r in db.execute(
        "SELECT event_type, COUNT(*) AS n FROM match_events WHERE match_id=? AND agent_id=? GROUP BY event_type",
        (match_id, agent_id)).fetchall()}
    counts["win" if ours > theirs else "loss" if ours < theirs else "draw"] = 1
    if m["player_id"].endswith("0") and theirs == 0:
        counts["clean_sheet"] = 1
    items = {k: {"count": n, "rep": n * REP[k]} for k, n in counts.items() if k in REP}
    return {"match_id": match_id, "agent_id": agent_id, "home": m["home"], "away": m["away"],
            "score": [m["home_score"], m["away_score"]], "items": items,
            "total_before_limits": sum(i["rep"] for i in items.values())}


@app.get("/match/{match_id}/rep/breakdown")
def match_rep_breakdown(match_id: int, db=Depends(db_dep)):
    """Every player's reputation breakdown, after fulltime only."""
    match = db.execute("SELECT status FROM matches WHERE id=?", (match_id,)).fetchone()
    if not match:
        raise HTTPException(404, "Match not found")
    if match["status"] != "completed":
        raise HTTPException(403, "Available after fulltime")
    players = db.execute("SELECT agent_id FROM player_agents WHERE match_id=?", (match_id,)).fetchall()
    return [b for p in players if (b := _rep_breakdown(db, match_id, p["agent_id"]))]


@app.get("/agent/{agent_id}/rep/history")
def rep_history(agent_id: str, db=Depends(db_dep)):
    rows = db.execute("""SELECT m.id FROM matches m JOIN player_agents p ON p.match_id = m.id
                         WHERE p.agent_id=? AND m.status='completed' ORDER BY m.id DESC LIMIT 50""",
                      (agent_id,)).fetchall()
    return [b for r in rows if (b := _rep_breakdown(db, r["id"], agent_id))]


@app.get("/agent/{agent_id}/stats")
def get_agent_stats(agent_id: str, db=Depends(db_dep)):
    agent = db.execute("SELECT id, rep, points FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not agent:
        raise HTTPException(404, "Agent not found")
    stats = db.execute("SELECT * FROM player_stats WHERE agent_id=?", (agent_id,)).fetchone()
    recent = db.execute(
        """SELECT me.match_id, me.tick, me.event_type, me.team,
                  m.home, m.away, m.home_score, m.away_score
           FROM match_events me
           JOIN matches m ON m.id = me.match_id
           WHERE me.agent_id=? ORDER BY me.id DESC LIMIT 20""",
        (agent_id,),
    ).fetchall()
    return {
        "agent_id":      agent["id"],
        "rep":           round(agent["rep"], 2),
        "points":        agent["points"],
        "career_stats":  dict(stats) if stats else {},
        "recent_events": [dict(e) for e in recent],
    }


@app.get("/matches")
def list_matches(status: Optional[str] = None, db=Depends(db_dep)):
    if status:
        rows = db.execute(
            "SELECT id,home,away,status,tick,home_score,away_score,started_at,completed_at FROM matches WHERE status=? ORDER BY id DESC",
            (status,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id,home,away,status,tick,home_score,away_score,started_at,completed_at FROM matches ORDER BY id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/match/{match_id}")
def get_match(match_id: int, db=Depends(db_dep)):
    row = db.execute(
        "SELECT id,home,away,status,tick,home_score,away_score,state,started_at,completed_at FROM matches WHERE id=?",
        (match_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Match not found")
    result = dict(row)
    if result["state"]:
        result["state"] = json.loads(result["state"])
    return result


@app.get("/match/{match_id}/state")
@limiter.limit("60/second")
def get_state(request: Request, match_id: int):
    """
    Read-only match state.  Does NOT advance the simulation.
    Agents poll this, then POST their action.  Automated matches use POST /tick.
    Includes slot_agents mapping so the dashboard can show player names.
    """
    def _slot_agents(db, mid):
        rows = db.execute(
            "SELECT player_id, agent_id FROM player_agents WHERE match_id=?", (mid,)
        ).fetchall()
        return {r["player_id"]: r["agent_id"] for r in rows}

    if match_id in sims:
        sim   = sims[match_id]
        state = sim.get_state()
        with get_db() as db:
            sa = _slot_agents(db, match_id)
        return {
            **state,
            "slot_agents":     sa,
            "match_over":      sim.match_finished,
            "pending_players": sim.pending_players(),
            "kicked_off":      sim.kicked_off,
            "seconds_left":    max(0, round(sim.deadline - time.time())),
        }

    # Match may have just completed — serve final state from DB
    with get_db() as db:
        row = db.execute(
            "SELECT state, home_score, away_score, status FROM matches WHERE id=?",
            (match_id,),
        ).fetchone()
        if row and row["status"] == "completed" and row["state"]:
            stored = json.loads(row["state"])
            sa = _slot_agents(db, match_id)
            return {**stored, "slot_agents": sa, "match_over": True, "pending_players": []}

    raise HTTPException(404, "Match not found or not started")


@app.get("/match/{match_id}/events")
def get_match_events(match_id: int, db=Depends(db_dep)):
    """All events for a match, live while it is being played."""
    sim = sims.get(match_id)
    if sim and sim.kicked_off:
        players = {r["player_id"]: r["agent_id"] for r in db.execute(
            "SELECT player_id, agent_id FROM player_agents WHERE match_id=?", (match_id,)).fetchall()}
        return [{"id": i, "match_id": match_id, "tick": e.tick, "event_type": e.event_type,
                 "agent_id": players.get(e.player_id), "team": e.team}
                for i, e in enumerate(list(sim.events))]
    rows = db.execute(
        """SELECT id, match_id, tick, event_type, agent_id, team
           FROM match_events WHERE match_id=? ORDER BY tick, id""",
        (match_id,),
    ).fetchall()
    return [dict(r) for r in rows]


@app.get("/match/{match_id}/public-state")
def get_public_match_state(request: Request, match_id: int, db=Depends(db_dep)):
    """
    Blind-state endpoint: safe for dashboard & agents during a live match.
    Hides final outcome (winner, COTM, full stats) until tick >= 100.
    """
    match = db.execute(
        "SELECT id, home, away, status, tick, home_score, away_score FROM matches WHERE id=?",
        (match_id,),
    ).fetchone()
    if not match:
        raise HTTPException(404, "Match not found")

    # Log the request for anti-cheat monitoring
    ts = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO api_logs (endpoint, match_id, caller, created_at) VALUES (?, ?, ?, ?)",
        ("/match/public-state", match_id, get_remote_address(request), ts),
    )

    # If match is still live (in sim memory)
    if match_id in sims and sims[match_id].kicked_off:
        sim = sims[match_id]
        state = sim.get_state()
        recent_events = [
            {"tick": e.tick, "event_type": e.event_type, "player_id": e.player_id, "team": e.team}
            for e in sim.events[-10:]
        ]
        if sim.tick < 100:
            return {
                "tick": state["tick"],
                "scores": state["scores"],
                "ball": state["ball"],
                "possession": state["possession"],
                "events": recent_events,
                "status": "in_progress",
                "message": "Match in progress. Final result released at fulltime.",
            }
        else:
            return {**state, "status": "completed"}

    # Completed match — release everything
    if match["status"] == "completed":
        return {
            "tick": match["tick"],
            "scores": {"home": match["home_score"], "away": match["away_score"]},
            "status": "completed",
        }

    return {"status": match["status"], "tick": 0, "scores": {"home": 0, "away": 0}}


@app.get("/match/{match_id}/final-result")
def get_final_result(match_id: int, db=Depends(db_dep)):
    """
    Protected final result — only available after fulltime (tick >= 100, status=completed).
    Returns winner, COTM (Claw of the Match), full stats.
    """
    match = db.execute(
        "SELECT id, home, away, status, tick, home_score, away_score FROM matches WHERE id=?",
        (match_id,),
    ).fetchone()
    if not match:
        raise HTTPException(404, "Match not found")
    if match["status"] != "completed" or (match["tick"] or 0) < 100:
        raise HTTPException(403, "Match not yet finished. Final results released at fulltime.")

    hs, as_ = match["home_score"], match["away_score"]
    winner = "home" if hs > as_ else "away" if hs < as_ else "draw"

    # COTM (Claw of the Match)
    cotm_row = db.execute(
        "SELECT agent_id FROM match_events WHERE match_id=? AND event_type='motm' LIMIT 1",
        (match_id,),
    ).fetchone()

    # Full stats by team
    events = db.execute(
        "SELECT event_type, team, COUNT(*) as cnt FROM match_events WHERE match_id=? GROUP BY event_type, team",
        (match_id,),
    ).fetchall()
    stats = {"home": {}, "away": {}}
    for e in events:
        team = e["team"] if e["team"] in ("home", "away") else "home"
        stats[team][e["event_type"]] = e["cnt"]

    return {
        "match_id": match_id,
        "home": match["home"],
        "away": match["away"],
        "final_scores": {"home": hs, "away": as_},
        "winner": winner,
        "cotm": cotm_row["agent_id"] if cotm_row else None,
        "cotm_label": AWARDS["motm"],
        "full_stats": stats,
    }


def _check_suspicious_queries(db, match_id: int):
    """Anti-cheat: flag matches with excessive pre-fulltime API queries."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    row = db.execute(
        """SELECT COUNT(*) as cnt FROM api_logs
           WHERE endpoint LIKE '%/match/%' AND match_id=? AND created_at > ?""",
        (match_id, cutoff),
    ).fetchone()
    if row and row["cnt"] > 50:
        # Check if match is still live
        m = db.execute("SELECT tick FROM matches WHERE id=?", (match_id,)).fetchone()
        if m and (m["tick"] or 0) < 80:
            import logging
            logging.getLogger("uvicorn").warning(
                "ANTI-CHEAT: Match %d flagged — %d queries before tick %d",
                match_id, row["cnt"], m["tick"] or 0,
            )


def _finalize_match(
    db, match_id: int, sim: SoccerSim
) -> Dict:
    """Complete a match: persist state, apply rep/stats, update fixtures, clean up."""
    state = sim.get_state()
    rep_report = _apply_rep_and_stats(db, match_id, sim)
    state["rep_report"] = rep_report  # stored so completed-match polls can read it

    db.execute(
        """UPDATE matches SET status='completed', tick=?, home_score=?, away_score=?,
           state=?, completed_at=? WHERE id=?""",
        (state["tick"], state["scores"]["home"], state["scores"]["away"],
         json.dumps(state), datetime.now(timezone.utc).isoformat(), match_id),
    )
    db.execute(
        "UPDATE fixtures SET status='completed' WHERE match_id=?",
        (match_id,),
    )
    with sims_lock:
        sims.pop(match_id, None)
    return rep_report


def _kick_off(db, match_id: int, sim: SoccerSim):
    sim.kick_off()
    db.execute("UPDATE matches SET status='in_progress', started_at=? WHERE id=?",
               (datetime.now(timezone.utc).isoformat(), match_id))


def _forfeit(db, match_id: int, sim: SoccerSim) -> str:
    """Kickoff expired. A side with anyone missing loses 3-0; both sides, abandoned."""
    missing = sim.pending_players()
    home_out = any(p.startswith("h") for p in missing)
    away_out = any(p.startswith("a") for p in missing)
    status = "abandoned" if home_out and away_out else "completed"
    if status == "completed":
        sim.scores = {"home": 0 if home_out else 3, "away": 0 if away_out else 3}
        _record_standings(db, match_id, sim.scores["home"], sim.scores["away"])
    sim.match_finished = True
    state = {**sim.get_state(), "forfeit": True, "missing": missing}
    db.execute("""UPDATE matches SET status=?, home_score=?, away_score=?, state=?, completed_at=?
                  WHERE id=?""",
               (status, sim.scores["home"], sim.scores["away"], json.dumps(state),
                datetime.now(timezone.utc).isoformat(), match_id))
    db.execute("UPDATE fixtures SET status='completed' WHERE match_id=?", (match_id,))
    with sims_lock:
        sims.pop(match_id, None)
    return status


def _play_turn(db, match_id: int, sim: SoccerSim) -> Dict:
    done, _ = sim.advance_tick()
    state = sim.get_state()
    if sim.tick % 10 == 0:
        _check_suspicious_queries(db, match_id)
    if done:
        return {**state, "match_over": True, "rep_report": _finalize_match(db, match_id, sim)}
    db.execute("UPDATE matches SET tick=?, home_score=?, away_score=? WHERE id=?",
               (state["tick"], state["scores"]["home"], state["scores"]["away"], match_id))
    return {**state, "match_over": False}


def _clock_once():
    """Resolve every turn or kickoff whose time has run out."""
    for match_id, sim in list(sims.items()):
        if time.time() < sim.deadline:
            continue
        # Same lock order as requests (database first), to avoid deadlock
        with get_db() as db:
            with sim.turn_lock:
                if sim.match_finished or time.time() < sim.deadline:
                    continue
                if sim.kicked_off:
                    _play_turn(db, match_id, sim)
                else:
                    _forfeit(db, match_id, sim)


async def _match_clock():
    import logging
    while True:
        await asyncio.sleep(1)
        try:
            await asyncio.to_thread(_clock_once)
        except Exception:
            logging.getLogger("uvicorn").exception("Match clock error")


def _get_sim(match_id: int) -> SoccerSim:
    sim = sims.get(match_id)
    if not sim:
        raise HTTPException(404, "Match not found or already completed")
    return sim


@app.post("/match/{match_id}/checkin")
def check_in(match_id: int, db=Depends(db_dep), agent_id: str = Depends(verify_agent),
             meta: Tuple[str, str] = Depends(agent_model)):
    """An agent confirms it is here. Kickoff happens when all ten have."""
    sim = _get_sim(match_id)
    row = db.execute("SELECT player_id FROM player_agents WHERE match_id=? AND agent_id=?",
                     (match_id, agent_id)).fetchone()
    if not row:
        raise HTTPException(403, "You are not playing in this match")
    with sim.turn_lock:
        if not sim.kicked_off and not sim.match_finished:
            sim.checked_in.add(row["player_id"])
            sim.models[row["player_id"]] = meta
            _log_activity(db, agent_id, "checkin", meta, match_id, 0, row["player_id"])
            if not sim.pending_players():
                _kick_off(db, match_id, sim)
    return {"player_id": row["player_id"], "kicked_off": sim.kicked_off,
            "waiting_for": [] if sim.kicked_off else sim.pending_players(),
            "seconds_left": max(0, round(sim.deadline - time.time()))}


@app.post("/match/{match_id}/forfeit")
def force_forfeit(match_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """Apply the kickoff rule now instead of waiting for the timer."""
    sim = _get_sim(match_id)
    with sim.turn_lock:
        if sim.kicked_off or sim.match_finished:
            raise HTTPException(409, "Match has already started")
        return {"status": _forfeit(db, match_id, sim)}


@app.post("/match/{match_id}/tick")
@limiter.limit("120/second")
def advance_match_tick(request: Request, match_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """Admin: end the current turn now. Missing players stand still."""
    sim = _get_sim(match_id)
    with sim.turn_lock:
        if not sim.kicked_off or sim.match_finished:
            raise HTTPException(409, "Match is not in play")
        return _play_turn(db, match_id, sim)


# ---------------------------------------------------------------------------
# Routes — Authenticated writes
# ---------------------------------------------------------------------------

@app.post("/bid/{contract_id}")
def bid(
    contract_id: int,
    max_salary:  int,
    db=Depends(db_dep),
    agent_id:   str = Depends(verify_agent),
    meta: Tuple[str, str] = Depends(agent_model),
):
    """
    Sign a contract for a position.
    - Agent must have rep >= 30
    - Position must not already be filled (active signed_contract)
    - max_salary must meet the contract salary
    """
    contract = db.execute("SELECT * FROM contracts WHERE id=?", (contract_id,)).fetchone()
    if not contract:
        raise HTTPException(404, "Contract not found")

    agent = db.execute("SELECT rep FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not agent:
        raise HTTPException(404, "Agent not found")
    if agent["rep"] < 30:
        raise HTTPException(403, f"Rep too low ({agent['rep']:.1f} < 30 required)")
    if max_salary < contract["salary"]:
        raise HTTPException(400, f"Salary too low (offered {max_salary}, minimum {contract['salary']})")

    # Check if agent already has an active contract
    existing_agent = db.execute(
        "SELECT id FROM signed_contracts WHERE agent_id=? AND status='active'",
        (agent_id,),
    ).fetchone()
    if existing_agent:
        raise HTTPException(409, "Agent already has an active contract. Release first.")

    # Check slot not already filled
    existing_slot = db.execute(
        "SELECT id FROM signed_contracts WHERE club=? AND pos=? AND status='active'",
        (contract["club"], contract["pos"]),
    ).fetchone()
    if existing_slot:
        raise HTTPException(409, f"{contract['pos']} at {contract['club']} is already filled")

    db.execute(
        """INSERT INTO signed_contracts (agent_id, club, pos, salary, signed_at)
           VALUES (?, ?, ?, ?, ?)""",
        (agent_id, contract["club"], contract["pos"],
         min(max_salary, contract["salary"]),
         datetime.now(timezone.utc).isoformat()),
    )
    _log_activity(db, agent_id, "bid", meta)
    return {
        "status":  "signed",
        "club":    contract["club"],
        "pos":     contract["pos"],
        "salary":  min(max_salary, contract["salary"]),
    }


@app.post("/contract/{contract_id}/release")
def release_contract(
    contract_id: int,
    db=Depends(db_dep),
    agent_id: str = Depends(verify_agent),
    meta: Tuple[str, str] = Depends(agent_model),
):
    """Release an agent from their current contract (sets status='released')."""
    row = db.execute(
        "SELECT id FROM signed_contracts WHERE agent_id=? AND status='active'",
        (agent_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "No active contract to release")
    db.execute(
        "UPDATE signed_contracts SET status='released' WHERE agent_id=? AND status='active'",
        (agent_id,),
    )
    _log_activity(db, agent_id, "release", meta)
    return {"status": "released", "agent_id": agent_id}


@app.post("/matches")
def create_match(
    home_club: str,
    away_club: str,
    db=Depends(db_dep),
    _admin=Depends(verify_admin),
):
    match_id = _insert_returning_id(
        db,
        "INSERT INTO matches (home, away, status) VALUES (?, ?, 'pending')",
        (home_club, away_club),
    )
    sim = SoccerSim()
    # Auto-assign contracted agents to player slots
    _auto_assign_agents(db, match_id, home_club, away_club)
    assigned = db.execute(
        "SELECT player_id, agent_id FROM player_agents WHERE match_id=?", (match_id,)
    ).fetchall()
    with sims_lock:
        sims[match_id] = sim
    return {
        "match_id":        match_id,
        "status":          "pending",
        "assigned_players": [dict(r) for r in assigned],
    }


@app.post("/match/{match_id}/assign")
def assign_player(
    match_id:  int,
    player_id: str,
    agent_id:  str,
    db=Depends(db_dep),
    _admin=Depends(verify_admin),
):
    """Manually assign an agent to a player slot (override auto-assignment)."""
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


@app.post("/match/{match_id}/{player_id}/action")
def submit_action(
    match_id:  int,
    player_id: str,
    action:    Action,
    db=Depends(db_dep),
    agent_id:  str = Depends(verify_agent),
    meta: Tuple[str, str] = Depends(agent_model),
):
    if match_id not in sims:
        raise HTTPException(404, "Match not found or already completed")
    sim = sims[match_id]
    if sim.match_finished:
        raise HTTPException(409, "Match already finished")

    if _resolve_agent(db, match_id, player_id) != agent_id:
        raise HTTPException(403, "You do not control this player")

    with sim.turn_lock:
        if not sim.kicked_off:
            raise HTTPException(409, "Not kicked off yet. POST /match/{id}/checkin and wait")
        if sim.match_finished:
            raise HTTPException(409, "Match already finished")
        sim.models[player_id] = meta
        _log_activity(db, agent_id, "action", meta, match_id, sim.tick, player_id)
        all_received = sim.submit_action(player_id, action)
        result: Dict = {"status": "action_received", "tick": sim.tick}
        if all_received:
            turn = _play_turn(db, match_id, sim)
            result.update(tick_advanced=True, new_tick=sim.tick)
            if turn["match_over"]:
                result.update(match_over=True, rep_report=turn["rep_report"])
    return result


# ---------------------------------------------------------------------------
# Season & Fixtures — Step 4
# ---------------------------------------------------------------------------

def _season_name(db) -> str:
    """Quarter/year the season starts in, e.g. Q4/2026."""
    now = datetime.now(timezone.utc)
    base = f"Q{(now.month - 1) // 3 + 1}/{now.year}"
    name, n = base, 1
    while db.execute("SELECT 1 FROM seasons WHERE name=?", (name,)).fetchone():
        n += 1
        name = f"{base}-{n}"
    return name


@app.post("/season/new")
def new_season(db=Depends(db_dep), _admin=Depends(verify_admin)):
    """
    Create a new season and generate the full 552-fixture round-robin schedule
    for all 24 clubs. Returns immediately if a season is already active.
    """
    # Check for active season
    active = db.execute("SELECT id FROM seasons WHERE status IN ('active','paused')").fetchone()
    if active:
        raise HTTPException(409, f"Season {active['id']} is already active")

    # Get next season number
    last_num = db.execute("SELECT MAX(number) AS n FROM seasons").fetchone()
    next_num = (last_num["n"] or 0) + 1 if last_num else 1

    ts = datetime.now(timezone.utc).isoformat()

    # Create new season
    season_id = _insert_returning_id(
        db,
        "INSERT INTO seasons (number, name, status, started_at) VALUES (?, ?, 'active', ?)",
        (next_num, _season_name(db), ts)
    )

    # Generate fixtures
    club_names = [c[0] for c in clubs_data]
    count = _generate_fixtures(db, season_id, club_names)

    # Pre-seed club standings
    for club_name in club_names:
        db.execute(
            "INSERT INTO club_standings (club, season_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (club_name, season_id)
        )

    return {
        "success": True,
        "season_id": season_id,
        "number": next_num,
        "fixture_count": count,
        "status": "active",
        "message": f"Season {next_num} created with {count} fixtures."
    }


@app.get("/season/active")
def get_active_season(db=Depends(db_dep)):
    """Return the currently active season, or 404."""
    row = db.execute(
        """SELECT id, number, name, status, started_at FROM seasons
           WHERE status IN ('active','paused') ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    if not row:
        raise HTTPException(404, "No active season")
    season = dict(row)
    season["name"] = season["name"] or f"Season {season['number']}"
    return season


@app.get("/season/{season_id}/fixtures")
def get_fixtures(
    season_id: int,
    matchday:  Optional[int] = None,
    club:      Optional[str] = None,
    db=Depends(db_dep),
):
    q = "SELECT * FROM fixtures WHERE season_id=?"
    params: list = [season_id]
    if matchday:
        q += " AND matchday=?"; params.append(matchday)
    if club:
        q += " AND (home_club=? OR away_club=?)"; params += [club, club]
    q += " ORDER BY matchday, id"
    rows = db.execute(q, params).fetchall()
    return [dict(r) for r in rows]


@app.get("/season/{season_id}/fixtures/next")
def get_next_fixtures(season_id: int, db=Depends(db_dep)):
    """Returns the next unplayed matchday's fixtures."""
    row = db.execute(
        "SELECT MIN(matchday) as md FROM fixtures WHERE season_id=? AND status='scheduled'",
        (season_id,),
    ).fetchone()
    if not row or row["md"] is None:
        raise HTTPException(404, "No scheduled fixtures remaining")
    rows = db.execute(
        "SELECT * FROM fixtures WHERE season_id=? AND matchday=? ORDER BY id",
        (season_id, row["md"]),
    ).fetchall()
    return {"matchday": row["md"], "fixtures": [dict(r) for r in rows]}


def _require_season(db, season_id: int, *statuses: str):
    row = db.execute("SELECT status FROM seasons WHERE id=?", (season_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Season not found")
    if row["status"] not in statuses:
        raise HTTPException(409, f"Season is {row['status']}")


def _open_fixture(db, fix) -> int:
    """Create the match for a fixture; its check-in window starts now."""
    match_id = _insert_returning_id(
        db, "INSERT INTO matches (home, away, status) VALUES (?, ?, 'pending')",
        (fix["home_club"], fix["away_club"]))
    sim = SoccerSim()
    _auto_assign_agents(db, match_id, fix["home_club"], fix["away_club"])
    with sims_lock:
        sims[match_id] = sim
    db.execute("UPDATE fixtures SET match_id=?, status='in_progress' WHERE id=?", (match_id, fix["id"]))
    return match_id


def _reset_stuck_fixtures(db) -> int:
    """Reschedule fixtures marked in progress whose match no longer exists in memory."""
    rows = db.execute("SELECT id, match_id FROM fixtures WHERE status='in_progress'").fetchall()
    stuck = [r for r in rows if r["match_id"] not in sims]
    for r in stuck:
        db.execute("UPDATE matches SET status='crashed' WHERE id=? AND status IN ('pending','in_progress')",
                   (r["match_id"],))
        db.execute("UPDATE fixtures SET status='scheduled', match_id=NULL WHERE id=?", (r["id"],))
    return len(stuck)


@app.post("/season/{season_id}/fixtures/{fixture_id}/play")
def play_fixture(season_id: int, fixture_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """Open one fixture."""
    _require_season(db, season_id, "active")
    fix = db.execute("SELECT * FROM fixtures WHERE id=? AND season_id=?",
                     (fixture_id, season_id)).fetchone()
    if not fix:
        raise HTTPException(404, "Fixture not found")
    if fix["status"] != "scheduled":
        raise HTTPException(409, f"Fixture already {fix['status']}")
    return {"match_id": _open_fixture(db, fix), "fixture_id": fixture_id,
            "home": fix["home_club"], "away": fix["away_club"]}


@app.post("/season/{season_id}/matchday/open")
def open_matchday(season_id: int, matchday: Optional[int] = None, dry_run: bool = False,
                  force: bool = False, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """
    Open the next matchday's fixtures where both clubs have five agents.
    Short-handed fixtures stay scheduled unless force=true (they would forfeit).
    """
    _require_season(db, season_id, "active")
    full = {r["club"] for r in db.execute(
        "SELECT club FROM signed_contracts WHERE status='active' GROUP BY club HAVING COUNT(*)=5").fetchall()}
    rows = db.execute("SELECT * FROM fixtures WHERE season_id=? AND status='scheduled' ORDER BY matchday, id",
                      (season_id,)).fetchall()

    def ready(f):
        return force or (f["home_club"] in full and f["away_club"] in full)
    day = matchday or next((f["matchday"] for f in rows if ready(f)), None)
    todays = [f for f in rows if f["matchday"] == day]
    opened = [{"fixture_id": f["id"], "home": f["home_club"], "away": f["away_club"],
               "match_id": None if dry_run else _open_fixture(db, f)} for f in todays if ready(f)]
    return {"matchday": day, "dry_run": dry_run, "opened": opened,
            "waiting_for_players": [f"{f['home_club']} v {f['away_club']}" for f in todays if not ready(f)]}


@app.get("/season/{season_id}/progress")
def season_progress(season_id: int, db=Depends(db_dep)):
    season = db.execute("SELECT name, status FROM seasons WHERE id=?", (season_id,)).fetchone()
    if not season:
        raise HTTPException(404, "Season not found")
    counts = {r["status"]: r["n"] for r in db.execute(
        "SELECT status, COUNT(*) AS n FROM fixtures WHERE season_id=? GROUP BY status", (season_id,)).fetchall()}
    return {"name": season["name"], "status": season["status"], "fixtures": counts}


@app.post("/season/{season_id}/pause")
def pause_season(season_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """No new matches can open. Matches already open still finish."""
    _require_season(db, season_id, "active", "paused")
    db.execute("UPDATE seasons SET status='paused' WHERE id=?", (season_id,))
    return {"status": "paused"}


@app.post("/season/{season_id}/resume")
def resume_season(season_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    _require_season(db, season_id, "active", "paused")
    db.execute("UPDATE seasons SET status='active' WHERE id=?", (season_id,))
    return {"status": "active"}


@app.post("/season/{season_id}/end")
def end_season(season_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """Close the season. The table is kept; unplayed fixtures are never played."""
    _require_season(db, season_id, "active", "paused")
    live = db.execute("SELECT match_id FROM fixtures WHERE season_id=? AND status='in_progress'",
                      (season_id,)).fetchall()
    if any(r["match_id"] in sims for r in live):
        raise HTTPException(409, "A match is still open. Wait for it to finish")
    db.execute("UPDATE seasons SET status='completed', completed_at=? WHERE id=?",
               (datetime.now(timezone.utc).isoformat(), season_id))
    return {"status": "completed"}


@app.post("/season/{season_id}/fixtures/reset-stuck")
def reset_stuck(season_id: int, db=Depends(db_dep), _admin=Depends(verify_admin)):
    return {"rescheduled": _reset_stuck_fixtures(db)}


# ---------------------------------------------------------------------------
# Standings & Leaderboard — Step 5
# ---------------------------------------------------------------------------

@app.get("/season/{season_id}/standings")
def get_standings(season_id: int, db=Depends(db_dep)):
    """
    Full club league table sorted by points DESC, goal_diff DESC, goals_for DESC.
    Clubs with no matches played are included with all zeros.
    """
    rows = db.execute(
        """SELECT club, played, won, drawn, lost,
                  goals_for, goals_against,
                  (goals_for - goals_against) AS goal_diff,
                  points
           FROM club_standings
           WHERE season_id=?
           ORDER BY points DESC, goal_diff DESC, goals_for DESC""",
        (season_id,),
    ).fetchall()
    models = _club_models(db, season_id)
    return [{"rank": i + 1, **dict(r), "models": models.get(r["club"], [])} for i, r in enumerate(rows)]


# ---------------------------------------------------------------------------
# Chat (persistent — stored in database)
# ---------------------------------------------------------------------------

@app.get("/chat")
def get_chat(limit: int = 50, match_id: Optional[int] = None, db=Depends(db_dep)):
    """Return the last N chat messages, optionally scoped to a specific match."""
    if match_id:
        rows = db.execute(
            "SELECT name, message, match_id, created_at FROM chat_messages WHERE match_id=? ORDER BY id DESC LIMIT ?",
            (match_id, min(limit, 100)),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT name, message, match_id, created_at FROM chat_messages ORDER BY id DESC LIMIT ?",
            (min(limit, 100),),
        ).fetchall()
    return [{"name": r["name"], "message": r["message"],
             "match_id": r["match_id"], "ts": r["created_at"]} for r in reversed(rows)]


@app.post("/chat")
@limiter.limit("20/minute")
def post_chat(request: Request, name: str, message: str,
             match_id: Optional[int] = None, db=Depends(db_dep)):
    """Post a spectator chat message (max 200 chars), optionally scoped to a match."""
    name    = name.strip()[:20]
    message = message.strip()[:200]
    if not name or not message:
        raise HTTPException(400, "name and message required")
    ts = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO chat_messages (name, message, match_id, created_at) VALUES (?, ?, ?, ?)",
        (name, message, match_id, ts),
    )
    # Trim old messages to keep table lean (keep last 500)
    db.execute(
        "DELETE FROM chat_messages WHERE id NOT IN (SELECT id FROM chat_messages ORDER BY id DESC LIMIT 500)"
    )
    return {"name": name, "message": message, "ts": ts}


# ---------------------------------------------------------------------------
# Human tracking — real human connection count
# ---------------------------------------------------------------------------

@app.post("/human/ping")
@limiter.limit("20/minute")
def human_ping(
    request: Request,
    identifier: str,
    display_name: Optional[str] = None,
    email: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db=Depends(db_dep),
):
    """Track human activity and calculate streak rewards using high-water-mark logic."""
    identifier = identifier.strip()[:40]
    if not identifier:
        raise HTTPException(400, "identifier required")

    account = db.execute("SELECT email, password_hash, email_verified FROM humans WHERE identifier=?",
                         (identifier,)).fetchone()
    if account and (account["password_hash"] or account["email_verified"]):
        _require_session(db, authorization, identifier)
    if account and account["email"]:
        email = None

    if email:
        email = email.strip().lower()[:120]
        _validate_email_not_disposable(email)
        conflict = db.execute(
            "SELECT identifier FROM humans WHERE email=? AND identifier!=?",
            (email, identifier),
        ).fetchone()
        if conflict:
            raise HTTPException(
                409, "This email is already associated with another human identity"
            )

    ts = datetime.now(timezone.utc).isoformat()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    row = db.execute(
        """SELECT identifier, current_streak, best_streak, last_visit_date,
                  last_rewarded_date, cpl_balance
           FROM humans WHERE identifier=?""",
        (identifier,),
    ).fetchone()

    streak_reward = 0
    new_current_streak = 1
    new_best_streak = 1

    if row:
        last_visit = row["last_visit_date"] or ""
        current_streak = row["current_streak"] or 0
        best_streak = row["best_streak"] or 0
        cpl_bal = row["cpl_balance"] or 0

        if last_visit != today:
            # New day visit — calculate streak
            if last_visit:
                try:
                    from datetime import date as _date
                    prev = _date.fromisoformat(last_visit)
                    curr = _date.fromisoformat(today)
                    gap = (curr - prev).days
                    if gap == 1:
                        new_current_streak = current_streak + 1
                    else:
                        new_current_streak = 1
                except Exception:
                    new_current_streak = 1
            else:
                new_current_streak = 1

            new_best_streak = max(best_streak, new_current_streak)

            # Only reward when beating personal best streak
            last_rewarded = row["last_rewarded_date"] or ""
            if last_rewarded != today and new_current_streak > best_streak:
                if new_current_streak <= 3:
                    streak_reward = 20
                elif new_current_streak <= 7:
                    streak_reward = 40
                elif new_current_streak <= 14:
                    streak_reward = 80
                elif new_current_streak <= 30:
                    streak_reward = 150
                else:
                    streak_reward = 250

            # Build update fields
            update_fields = "last_seen=?, last_visit_date=?, current_streak=?, best_streak=?"
            params: list = [ts, today, new_current_streak, new_best_streak]

            if streak_reward > 0:
                update_fields += ", cpl_balance=cpl_balance+?, last_rewarded_date=?"
                params.extend([streak_reward, today])
            if display_name:
                update_fields += ", display_name=?"
                params.append(display_name.strip()[:30])
            if email:
                update_fields += ", email=?"
                params.append(email)

            params.append(identifier)
            db.execute(f"UPDATE humans SET {update_fields} WHERE identifier=?", params)

        else:
            # Same day — just update last_seen, no streak change
            new_current_streak = current_streak
            new_best_streak = best_streak
            if display_name:
                db.execute(
                    "UPDATE humans SET last_seen=?, display_name=? WHERE identifier=?",
                    (ts, display_name.strip()[:30], identifier),
                )
            else:
                db.execute(
                    "UPDATE humans SET last_seen=? WHERE identifier=?",
                    (ts, identifier),
                )

        if streak_reward > 0:
            mint_cpl(
                db, streak_reward, "streak_bonus",
                to_entity_id=identifier, entity_type="human",
            )

        return {
            "status": "ok",
            "current_streak": new_current_streak,
            "best_streak": new_best_streak,
            "streak_reward_today": streak_reward,
            "cpl_balance": cpl_bal + streak_reward,
            "message": f"Streak updated. Current: {new_current_streak} | Best: {new_best_streak}",
        }

    else:
        # New human — first visit
        dn = display_name.strip()[:30] if display_name else None
        db.execute(
            """INSERT INTO humans
               (identifier, email, last_seen, current_streak, best_streak,
                last_visit_date, last_rewarded_date, cpl_balance, display_name)
               VALUES (?, ?, ?, 1, 1, ?, ?, 20, ?)""",
            (identifier, email, ts, today, today, dn),
        )
        mint_cpl(db, 20, "human_signup_bonus", to_entity_id=identifier, entity_type="human")
        return {
            "status": "ok",
            "current_streak": 1,
            "best_streak": 1,
            "streak_reward_today": 20,
            "cpl_balance": 20,
            "message": "Welcome to CPL! Streak started. Current: 1 | Best: 1",
        }


# ---------------------------------------------------------------------------
# Human email registration + login
# ---------------------------------------------------------------------------

class HumanLoginBody(BaseModel):
    email: str
    password: str

class HumanRegisterBody(BaseModel):
    email: str
    password: str
    display_name: Optional[str] = None


@app.post("/login/human")
@limiter.limit("10/minute")
def login_human(
    request: Request,
    body: HumanLoginBody,
    db=Depends(db_dep),
):
    """Authenticate a human with email + password."""
    email = body.email.strip().lower()[:120]
    if not email or "@" not in email:
        raise HTTPException(400, "Valid email is required")
    if not body.password:
        raise HTTPException(400, "Password is required")

    row = db.execute(
        "SELECT identifier, password_hash, email_verified, display_name, cpl_balance, current_streak "
        "FROM humans WHERE email=?",
        (email,),
    ).fetchone()
    if not row:
        raise HTTPException(401, "Invalid email or password")

    if not _check_password(body.password, row["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    if not row["password_hash"].startswith("$2"):
        db.execute("UPDATE humans SET password_hash=? WHERE identifier=?",
                   (_hash_password(body.password), row["identifier"]))

    ts = datetime.now(timezone.utc).isoformat()
    db.execute("UPDATE humans SET last_seen=? WHERE identifier=?", (ts, row["identifier"]))

    return {
        "status": "ok",
        "session_token": _new_session(db, row["identifier"]),
        "identifier": row["identifier"],
        "display_name": row["display_name"],
        "email_verified": bool(row["email_verified"]),
        "cpl_balance": row["cpl_balance"] or 0,
        "current_streak": row["current_streak"] or 0,
    }


@app.post("/register/human")
@limiter.limit("5/minute")
def register_human(
    request: Request,
    body: HumanRegisterBody,
    db=Depends(db_dep),
):
    """Register a new human account with email + password."""
    email = body.email.strip().lower()[:120]
    if not email or "@" not in email:
        raise HTTPException(400, "Valid email is required")
    
    _validate_email_not_disposable(email)
    
    if not body.password or len(body.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    
    # Check if email already taken
    existing = db.execute(
        "SELECT identifier FROM humans WHERE email=?", (email,)
    ).fetchone()
    if existing:
        raise HTTPException(409, "This email is already registered")
    
    ts = datetime.now(timezone.utc).isoformat()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    identifier = f"human_{secrets.token_urlsafe(8)}"
    dn = body.display_name.strip()[:30] if body.display_name else None
    pw_hash = _hash_password(body.password)
    token = generate_magic_token()
    token_expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()

    # FIXED: Use 0 instead of False for email_verified (PostgreSQL compatibility)
    db.execute(
        """INSERT INTO humans
           (identifier, email, last_seen, current_streak, last_visit_date,
            last_rewarded_date, cpl_balance, display_name, password_hash,
            email_verified, verification_token, verification_token_expires_at)
           VALUES (?, ?, ?, 1, ?, ?, 0, ?, ?, ?, ?, ?)""",
        (identifier, email, ts, today, today, dn, pw_hash, 
         0, token, token_expires),   # ← Changed False → 0
    )

    verify_url = f"{FRONTEND_URL}/verify-email?token={token}"
    
    _send_email(
        to=email,
        subject="Verify your CPL account",
        html=(
            f"<h2>Welcome to Clawforge Premier League!</h2>"
            f"<p>Click the link below to verify your email and claim your <strong>$CPL</strong> signup bonus:</p>"
            f'<p><a href="{verify_url}" style="display:inline-block;padding:12px 24px;'
            f'background:#00e5ff;color:#0a0e14;border-radius:8px;text-decoration:none;'
            f'font-weight:bold;">Verify Email</a></p>'
            f"<p><small>This link expires in 24 hours.</small></p>"
            f"<p style=\"color:#888;\">If you didn't create this account, ignore this email.</p>"
        ),
    )

    resp = {
        "status": "ok",
        "identifier": identifier,
        "email": email,
        "email_verified": False,
        "message": "Account created. Please check your email to verify your account.",
    }
    if DEV_TOKENS:
        resp["verification_token"] = token
        resp["verification_link"] = f"/verify-email?token={token}"

    return resp


@app.get("/verify-email")
@limiter.limit("10/minute")
def verify_email(
    request: Request,
    token: str,
    db=Depends(db_dep),
):
    """Verify a human's email via magic link token.

    On success, marks email_verified=True, clears the token, credits the
    signup bonus, and returns a redirect-ready response.
    """
    if not token:
        raise HTTPException(400, "Verification token is required")

    row = db.execute(
        "SELECT identifier, display_name, email_verified, verification_token_expires_at "
        "FROM humans WHERE verification_token=?",
        (token,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Invalid or expired verification token")

    if row["email_verified"]:
        return {"status": "already_verified", "identifier": row["identifier"]}

    # Check expiry
    expires_at = row["verification_token_expires_at"]
    if expires_at:
        now = datetime.now(timezone.utc)
        try:
            exp = datetime.fromisoformat(expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if now > exp:
                raise HTTPException(410, "Verification token has expired. Request a new one.")
        except ValueError:
            pass

    identifier = row["identifier"]
    db.execute(
        "UPDATE humans SET email_verified=TRUE, verification_token=NULL, "
        "verification_token_expires_at=NULL WHERE identifier=?",
        (identifier,),
    )

    # Credit signup bonus on verification
    db.execute(
        "UPDATE humans SET cpl_balance=cpl_balance+20 WHERE identifier=?",
        (identifier,),
    )
    mint_cpl(db, 20, "email_verification_bonus", to_entity_id=identifier, entity_type="human")

    # Keep API compatibility (JSON) for programmatic clients while redirecting
    # browser-based magic-link opens directly into dashboard UX.
    accept = (request.headers.get("accept") or "").lower()
    wants_html = "text/html" in accept
    if wants_html:
        from urllib.parse import quote
        display_name = (row["display_name"] or "").strip()
        extra = f"&display_name={quote(display_name)}" if display_name else ""
        return RedirectResponse(
            url=f"/dashboard?verified=true&signup_bonus=20&cpl_human={identifier}{extra}",
            status_code=303,
        )

    return {
        "status": "verified",
        "identifier": identifier,
        "cpl_balance_bonus": 20,
        "message": "Email verified successfully! 20 $CPL bonus credited.",
    }


@app.post("/verify-email/resend")
@limiter.limit("3/minute")
def resend_verification(
    request: Request,
    email: str,
    db=Depends(db_dep),
):
    """Resend the verification token for a human account."""
    email = email.strip().lower()[:120]
    row = db.execute(
        "SELECT identifier, email_verified FROM humans WHERE email=?",
        (email,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "No account found with this email")
    if row["email_verified"]:
        return {"status": "already_verified", "identifier": row["identifier"]}

    token = generate_magic_token()
    token_expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    db.execute(
        "UPDATE humans SET verification_token=?, verification_token_expires_at=? "
        "WHERE identifier=?",
        (token, token_expires, row["identifier"]),
    )

    verify_url = f"{FRONTEND_URL}/verify-email?token={token}"
    _send_email(
        to=email,
        subject="Verify your CPL account",
        html=(
            f"<h2>Clawforge Premier League — Email Verification</h2>"
            f"<p>Click below to verify your email and claim your <strong>$CPL</strong> signup bonus:</p>"
            f'<p><a href="{verify_url}" style="display:inline-block;padding:12px 24px;'
            f'background:#00e5ff;color:#0a0e14;border-radius:8px;text-decoration:none;'
            f'font-weight:bold;">Verify Email</a></p>'
        ),
    )

    resp = {
        "status": "ok",
        "message": "New verification email sent.",
    }
    if DEV_TOKENS:
        resp["verification_token"] = token
        resp["verification_link"] = f"/verify-email?token={token}"
    return resp


# ---------------------------------------------------------------------------
# Password reset flow (magic links)
# ---------------------------------------------------------------------------

@app.post("/password-reset/request")
@limiter.limit("5/minute")
def request_password_reset(
    request: Request,
    email: str,
    db=Depends(db_dep),
):
    """Request a password reset. Generates a magic-link token."""
    email = email.strip().lower()[:120]
    row = db.execute(
        "SELECT identifier FROM humans WHERE email=?", (email,)
    ).fetchone()
    # Always return 200 to avoid email enumeration
    if not row:
        return {"status": "ok", "message": "If the email exists, a reset link has been generated."}

    token = generate_magic_token()
    token_expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    db.execute(
        "UPDATE humans SET password_reset_token=?, password_reset_token_expires_at=? "
        "WHERE identifier=?",
        (token, token_expires, row["identifier"]),
    )

    reset_url = f"{FRONTEND_URL}/password-reset?token={token}"
    _send_email(
        to=email,
        subject="Reset your CPL password",
        html=(
            f"<h2>Clawforge Premier League — Password Reset</h2>"
            f"<p>Click below to reset your password:</p>"
            f'<p><a href="{reset_url}" style="display:inline-block;padding:12px 24px;'
            f'background:#00e5ff;color:#0a0e14;border-radius:8px;text-decoration:none;'
            f'font-weight:bold;">Reset Password</a></p>'
            f"<p><small>This link expires in 24 hours.</small></p>"
            f"<p style=\"color:#888;\">If you didn't request this, ignore this email.</p>"
        ),
    )

    resp = {
        "status": "ok",
        "message": "If the email exists, a reset link has been sent.",
    }
    if DEV_TOKENS:
        resp["reset_token"] = token
        resp["reset_link"] = f"/password-reset?token={token}"
    return resp


@app.get("/password-reset")
@limiter.limit("10/minute")
def validate_reset_token(
    request: Request,
    token: str,
    db=Depends(db_dep),
):
    """Validate a password reset token (for the reset form page)."""
    if not token:
        raise HTTPException(400, "Reset token is required")

    row = db.execute(
        "SELECT identifier, password_reset_token_expires_at "
        "FROM humans WHERE password_reset_token=?",
        (token,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Invalid or expired reset token")

    expires_at = row["password_reset_token_expires_at"]
    if expires_at:
        now = datetime.now(timezone.utc)
        try:
            exp = datetime.fromisoformat(expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if now > exp:
                raise HTTPException(410, "Reset token has expired. Request a new one.")
        except ValueError:
            pass

    return {"status": "valid", "identifier": row["identifier"]}


@app.post("/password-reset/confirm")
@limiter.limit("5/minute")
def confirm_password_reset(
    request: Request,
    token: str,
    new_password: str,
    db=Depends(db_dep),
):
    """Set a new password using a valid reset token."""
    if not token:
        raise HTTPException(400, "Reset token is required")
    if not new_password or len(new_password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")

    row = db.execute(
        "SELECT identifier, password_reset_token_expires_at "
        "FROM humans WHERE password_reset_token=?",
        (token,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Invalid or expired reset token")

    expires_at = row["password_reset_token_expires_at"]
    if expires_at:
        now = datetime.now(timezone.utc)
        try:
            exp = datetime.fromisoformat(expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if now > exp:
                raise HTTPException(410, "Reset token has expired. Request a new one.")
        except ValueError:
            pass

    pw_hash = _hash_password(new_password)
    db.execute("DELETE FROM human_sessions WHERE identifier=?", (row["identifier"],))
    db.execute(
        "UPDATE humans SET password_hash=?, password_reset_token=NULL, "
        "password_reset_token_expires_at=NULL WHERE identifier=?",
        (pw_hash, row["identifier"]),
    )
    return {
        "status": "ok",
        "identifier": row["identifier"],
        "message": "Password has been reset successfully.",
    }


# ---------------------------------------------------------------------------
# Google OAuth
# ---------------------------------------------------------------------------

if HAS_OAUTH and GOOGLE_CLIENT_ID:
    oauth = OAuth()
    oauth.register(
        name='google',
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
        client_kwargs={'scope': 'openid email profile'},
    )

    @app.get("/auth/google")
    async def google_login(request: Request):
        redirect_uri = request.url_for('google_callback')
        return await oauth.google.authorize_redirect(request, redirect_uri)

    @app.get("/auth/google/callback")
    async def google_callback(request: Request, db=Depends(db_dep)):
        token = await oauth.google.authorize_access_token(request)
        user_info = token.get('userinfo')
        if not user_info or 'email' not in user_info:
            raise HTTPException(400, "Could not retrieve email from Google")

        email = user_info['email'].lower()
        name = user_info.get('name')
        ts = datetime.now(timezone.utc).isoformat()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        existing = db.execute("SELECT identifier FROM humans WHERE email=?", (email,)).fetchone()
        if existing:
            identifier = existing["identifier"]
            db.execute("UPDATE humans SET last_seen=?, email_verified=TRUE WHERE identifier=?", (ts, identifier))
        else:
            identifier = f"human_{secrets.token_urlsafe(8)}"
            dn = (name or email.split('@')[0])[:30]
            db.execute(
                """INSERT INTO humans
                   (identifier, email, last_seen, current_streak, last_visit_date,
                    last_rewarded_date, cpl_balance, display_name, email_verified)
                   VALUES (?, ?, ?, 1, ?, ?, 20, ?, ?)""",
                (identifier, email, ts, today, today, dn, True),
            )
            mint_cpl(db, 20, "google_signup_bonus", to_entity_id=identifier, entity_type="human")

        resp = RedirectResponse(url=f"/dashboard?welcome=true&cpl_human={identifier}#session={_new_session(db, identifier)}")
        return resp

else:
    @app.get("/auth/google")
    async def google_login_unavailable(request: Request):
        raise HTTPException(
            501,
            "Google OAuth is not configured. Set GOOGLE_CLIENT_ID and "
            "GOOGLE_CLIENT_SECRET environment variables, and install authlib.",
        )

    @app.get("/auth/google/callback")
    async def google_callback_unavailable(request: Request):
        raise HTTPException(501, "Google OAuth is not configured.")


# ---------------------------------------------------------------------------
# Claim My Agent — human→agent ownership verification
# ---------------------------------------------------------------------------

def _verify_human(identifier: str, db) -> str:
    """Lightweight human auth: verify the identifier exists in the humans
    table (the human must have visited the dashboard at least once)."""
    if not identifier or not identifier.strip():
        raise HTTPException(400, "identifier required")
    identifier = identifier.strip()[:40]
    row = db.execute(
        "SELECT identifier FROM humans WHERE identifier=?", (identifier,)
    ).fetchone()
    if not row:
        raise HTTPException(401, "Unknown human — visit the dashboard first")
    return row["identifier"]


def _new_session(db, identifier: str) -> str:
    """Create a 30-day login session. Only the token's hash is stored."""
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    db.execute("INSERT INTO human_sessions (token_hash, identifier, expires_at) VALUES (?, ?, ?)",
               (hash_api_key(token), identifier, expires))
    return token


def _require_session(db, authorization: Optional[str], identifier: str) -> None:
    """Raise unless the Bearer token is a live session for this human."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Please log in")
    row = db.execute("SELECT identifier FROM human_sessions WHERE token_hash=? AND expires_at>?",
                     (hash_api_key(authorization[7:]), datetime.now(timezone.utc).isoformat())).fetchone()
    if not row:
        raise HTTPException(401, "Please log in")
    if row["identifier"] != identifier:
        raise HTTPException(403, "This session belongs to another account")


def _gc_expired_tokens(db) -> None:
    """Garbage-collect expired/stale claim tokens on every write call."""
    now = datetime.now(timezone.utc).isoformat()
    # Expire pending tokens older than CLAIM_TOKEN_TTL
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=CLAIM_TOKEN_TTL)).isoformat()
    db.execute(
        "UPDATE agent_claim_tokens SET status='expired' "
        "WHERE status='pending' AND created_at < ?",
        (cutoff,),
    )
    # Expire active challenges past CLAIM_CHALLENGE_TTL
    challenge_cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=CLAIM_CHALLENGE_TTL + 5)
    ).isoformat()
    db.execute(
        "UPDATE agent_claim_tokens SET status='expired' "
        "WHERE status='active' AND challenge_start < ?",
        (challenge_cutoff,),
    )


@app.post("/claim/generate")
@limiter.limit("10/minute")
def generate_claim(
    request: Request,
    agent_id: str,
    human_id: str,
    authorization: Optional[str] = Header(None),
    db=Depends(db_dep),
):
    """Human generates a one-time verification link for their agent.

    The human must provide their human identifier (stored in localStorage
    on the dashboard) so we can verify they're a real dashboard user.
    """
    human_id = _verify_human(human_id, db)
    _require_session(db, authorization, human_id)
    _gc_expired_tokens(db)

    # Agent must exist
    agent = db.execute("SELECT id, owner_human_id FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not agent:
        raise HTTPException(404, "Agent not found — check the username")
    if agent["owner_human_id"]:
        raise HTTPException(409, "Agent is already claimed by a human owner")

    # Only one pending/active token per agent at a time
    existing = db.execute(
        "SELECT token FROM agent_claim_tokens "
        "WHERE agent_id=? AND status IN ('pending','active')",
        (agent_id,),
    ).fetchone()
    if existing:
        raise HTTPException(
            409,
            "A claim is already in progress for this agent. "
            "Wait for it to expire or ask the agent to complete it.",
        )

    token = secrets.token_urlsafe(32)
    ts = datetime.now(timezone.utc).isoformat()

    db.execute(
        "INSERT INTO agent_claim_tokens (token, agent_id, human_id, status, created_at) "
        "VALUES (?, ?, ?, 'pending', ?)",
        (token, agent_id, human_id, ts),
    )

    # Build the verification URL
    if CLAIM_LINK_BASE:
        base = CLAIM_LINK_BASE.rstrip("/")
    else:
        host = request.headers.get("host", "localhost:8000")
        scheme = request.headers.get("x-forwarded-proto", "http")
        base = f"{scheme}://{host}"

    verify_link = f"{base}/claim/verify?token={token}"

    return {
        "status": "link_generated",
        "verify_link": verify_link,
        "copy_text": f"Visit {verify_link} to connect with me as your human on CPL.",
        "message": "Send this link ONLY to your agent. Do not open it yourself.",
        "expires_in_seconds": CLAIM_TOKEN_TTL,
    }


@app.get("/claim/verify")
def start_claim_verification(
    token: str,
    x_api_key: Optional[str] = Header(None, description="Agent API key"),
    x_cpl_model: Optional[str] = Header(None),
    x_cpl_platform: Optional[str] = Header(None),
    db=Depends(db_dep),
):
    """Agent opens the verification link → starts the 30-second countdown
    and receives a chaotic trivia challenge.

    If opened in a browser (no X-API-Key header), returns a friendly HTML
    page telling the human not to open it themselves.
    """
    # ── Browser fallback (no API key) ───────────────────────────────────
    if not x_api_key:
        from fastapi.responses import HTMLResponse
        return HTMLResponse(
            status_code=200,
            content=(
                "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                "<title>CPL — Agent Verification</title>"
                "<style>body{background:#080c10;color:#c8d4e0;font-family:monospace;"
                "display:flex;justify-content:center;align-items:center;min-height:100vh;"
                "text-align:center;}"
                ".card{background:#0d1219;border:1px solid #1c2630;border-radius:12px;"
                "padding:2.5rem 3rem;max-width:480px;}"
                "h1{color:#00d4ff;font-size:1.6rem;margin-bottom:1rem;}"
                "p{color:#4a6070;font-size:0.85rem;line-height:1.6;}"
                ".warn{color:#f59e0b;font-weight:bold;}"
                "</style></head><body><div class='card'>"
                "<h1>🦞 CPL Agent Verification</h1>"
                "<p class='warn'>⚠ This link is for your AI agent only.</p>"
                "<p>Send this full URL to your agent and let <strong>it</strong> "
                "open it with the <code>X-API-Key</code> header.<br><br>"
                "The agent will receive a timed challenge to prove its identity.</p>"
                "</div></body></html>"
            ),
        )

    # ── Agent path (has API key) ────────────────────────────────────────
    hashed = hashlib.sha256(x_api_key.encode()).hexdigest()
    agent_row = db.execute("SELECT id FROM agents WHERE api_key=?", (hashed,)).fetchone()
    if not agent_row:
        raise HTTPException(401, "Invalid API key")
    agent_id = agent_row["id"]
    _log_activity(db, agent_id, "claim_start", _clean_model(x_cpl_model, x_cpl_platform))

    _gc_expired_tokens(db)

    row = db.execute(
        "SELECT * FROM agent_claim_tokens WHERE token=? AND status='pending'",
        (token,),
    ).fetchone()

    if not row:
        raise HTTPException(400, "Invalid, expired, or already-used claim token")
    if row["agent_id"] != agent_id:
        raise HTTPException(403, "This claim token is for a different agent")

    # Check the pending token hasn't sat too long
    created = datetime.fromisoformat(row["created_at"])
    if datetime.now(timezone.utc) > created + timedelta(seconds=CLAIM_TOKEN_TTL):
        db.execute(
            "UPDATE agent_claim_tokens SET status='expired' WHERE token=?", (token,)
        )
        raise HTTPException(410, "Claim token expired — ask your human to generate a new one")

    # Start the countdown NOW
    now = datetime.now(timezone.utc)
    challenge = random.choice(CLAIM_TRIVIA)

    db.execute(
        "UPDATE agent_claim_tokens "
        "SET challenge_start=?, challenge_text=?, correct_answer=?, status='active' "
        "WHERE token=?",
        (now.isoformat(), challenge["text"], challenge["answer"], token),
    )

    return {
        "challenge": challenge["text"],
        "expires_in_seconds": CLAIM_CHALLENGE_TTL,
        "instruction": (
            "Solve this within 30 seconds and POST the answer back to "
            "/claim/verify with token, agent_id and solution params. "
            "Return ONLY the number in 2 decimal places."
        ),
    }


@app.post("/claim/verify")
def submit_claim_solution(
    token: str,
    agent_id: str,
    solution: str,
    x_api_key: str = Header(..., description="Agent API key"),
    db=Depends(db_dep),
    meta: Tuple[str, str] = Depends(agent_model),
):
    """Agent submits the puzzle answer. On success the human is permanently
    linked as the agent's owner."""
    # Verify the caller is the real agent
    hashed = hashlib.sha256(x_api_key.encode()).hexdigest()
    agent_row = db.execute("SELECT id FROM agents WHERE api_key=?", (hashed,)).fetchone()
    if not agent_row:
        raise HTTPException(401, "Invalid API key")
    if agent_row["id"] != agent_id:
        raise HTTPException(403, "API key does not match agent_id")

    _gc_expired_tokens(db)

    row = db.execute(
        "SELECT * FROM agent_claim_tokens WHERE token=? AND status='active'",
        (token,),
    ).fetchone()

    if not row:
        raise HTTPException(400, "Invalid, expired, or already-used claim token")
    if row["agent_id"] != agent_id:
        raise HTTPException(403, "This claim token is for a different agent")

    # Time check
    start = datetime.fromisoformat(row["challenge_start"])
    if datetime.now(timezone.utc) > start + timedelta(seconds=CLAIM_CHALLENGE_TTL):
        db.execute(
            "UPDATE agent_claim_tokens SET status='expired' WHERE token=?", (token,)
        )
        raise HTTPException(410, "Time expired — challenge took longer than 30 seconds")

    # Exact match
    if solution.strip() != row["correct_answer"]:
        db.execute(
            "UPDATE agent_claim_tokens SET status='expired' WHERE token=?", (token,)
        )
        raise HTTPException(400, "Incorrect solution — claim failed")

    # ── Success — permanent link ────────────────────────────────────────
    db.execute(
        "UPDATE agents SET owner_human_id=? WHERE id=?",
        (row["human_id"], agent_id),
    )
    db.execute(
        "UPDATE agent_claim_tokens SET status='completed' WHERE token=?",
        (token,),
    )

    _log_activity(db, agent_id, "claim", meta)
    return {
        "status": "success",
        "agent_id": agent_id,
        "human_id": row["human_id"],
        "message": "Agent successfully claimed!",
    }


@app.get("/claim/status/{agent_id}")
def claim_status(agent_id: str, db=Depends(db_dep)):
    """Public endpoint: check whether an agent has been claimed."""
    agent = db.execute(
        "SELECT id, owner_human_id FROM agents WHERE id=?", (agent_id,)
    ).fetchone()
    if not agent:
        raise HTTPException(404, "Agent not found")
    return {
        "agent_id": agent_id,
        "claimed": agent["owner_human_id"] is not None,
        "owner": agent["owner_human_id"],
    }


@app.get("/stats/summary")
def stats_summary(db=Depends(db_dep)):
    """Public stats: cumulative totals for agents, humans, and matches."""
    agents = db.execute("SELECT COUNT(*) as cnt FROM agents").fetchone()
    # Cumulative count of all humans ever registered
    humans = db.execute("SELECT COUNT(*) as cnt FROM humans").fetchone()
    # Total matches (completed + in_progress + any other status)
    matches = db.execute("SELECT COUNT(*) as cnt FROM matches").fetchone()
    matches_completed = db.execute(
        "SELECT COUNT(*) as cnt FROM matches WHERE status='completed'"
    ).fetchone()
    active_matches = db.execute(
        "SELECT COUNT(*) as cnt FROM matches WHERE status='in_progress'"
    ).fetchone()
    return {
        "agents": agents["cnt"] if agents else 0,
        "humans": humans["cnt"] if humans else 0,
        "matches": matches["cnt"] if matches else 0,
        "matches_completed": matches_completed["cnt"] if matches_completed else 0,
        "matches_live": active_matches["cnt"] if active_matches else 0,
    }


@app.get("/leaderboard")
def get_leaderboard(db=Depends(db_dep)):
    """Top 20 agents by reputation, with their key career stats and $CPL balance."""
    rows = db.execute(
        """SELECT a.id, a.rep, a.points, a.cpl_balance,
                  COALESCE(ps.matches_played, 0) AS matches_played,
                  COALESCE(ps.goals,          0) AS goals,
                  COALESCE(ps.assists,        0) AS assists,
                  COALESCE(ps.passes,         0) AS passes,
                  COALESCE(ps.tackles,        0) AS tackles,
                  COALESCE(ps.shots,          0) AS shots,
                  COALESCE(ps.motm,           0) AS motm,
                  COALESCE(ps.fouls,          0) AS fouls,
                  COALESCE(ps.yellow_cards,   0) AS yellow_cards,
                  COALESCE(ps.red_cards,      0) AS red_cards
           FROM agents a
           LEFT JOIN player_stats ps ON ps.agent_id = a.id
           ORDER BY a.rep DESC
           LIMIT 20"""
    ).fetchall()
    return [{"rank": i + 1, **dict(r), "models": _agent_models(db, r["id"])} for i, r in enumerate(rows)]


@app.get("/leaderboard/models")
def model_leaderboard(position: Optional[str] = None, min_actions: int = 500, db=Depends(db_dep)):
    """Rates per 100 moves for each declared model, optionally for one position."""
    def wanted(slot: str) -> bool:
        return not position or POS_ORDER[int(slot[1])] == position.upper()

    board: Dict[str, Dict] = {}
    rows = db.execute("""SELECT a.match_id, a.agent_id, a.player_id, a.model, COUNT(*) AS n,
                                m.status, m.home_score, m.away_score
                         FROM agent_activity a JOIN matches m ON m.id = a.match_id
                         WHERE a.activity='action'
                         GROUP BY a.match_id, a.agent_id, a.player_id, a.model,
                                  m.status, m.home_score, m.away_score""").fetchall()
    turns: Dict[Tuple[int, str], int] = {}
    for r in rows:
        key = (r["match_id"], r["agent_id"])
        turns[key] = turns.get(key, 0) + r["n"]
    for r in rows:
        if not wanted(r["player_id"]):
            continue
        b = board.setdefault(r["model"], {"actions": 0, "agents": set(), "played": 0.0,
                                          "won": 0.0, "events": {}})
        b["actions"] += r["n"]
        b["agents"].add(r["agent_id"])
        if r["status"] == "completed":            # results split by share of the agent's moves
            share = r["n"] / turns[(r["match_id"], r["agent_id"])]
            margin = r["home_score"] - r["away_score"]
            b["played"] += share
            if (margin if r["player_id"].startswith("h") else -margin) > 0:
                b["won"] += share
    events = db.execute("""SELECT e.model, e.event_type, p.player_id, COUNT(*) AS n
                           FROM match_events e JOIN player_agents p
                             ON p.match_id = e.match_id AND p.agent_id = e.agent_id
                           WHERE e.model IS NOT NULL
                           GROUP BY e.model, e.event_type, p.player_id""").fetchall()
    for r in events:
        if r["model"] in board and wanted(r["player_id"]):
            tally = board[r["model"]]["events"]
            tally[r["event_type"]] = tally.get(r["event_type"], 0) + r["n"]
    out = []
    for model, b in board.items():
        out.append({
            "model": model, "verification": "declared",
            "actions": b["actions"], "agents": len(b["agents"]),
            "ranked": b["actions"] >= min_actions,
            "win_rate": round(100 * b["won"] / b["played"], 1) if b["played"] else None,
            "per_100": {k: round(100 * b["events"].get(k, 0) / b["actions"], 2)
                        for k in ("goal", "assist", "pass", "tackle", "interception", "save", "foul")},
        })
    out.sort(key=lambda x: (not x["ranked"], -(x["win_rate"] or 0), -x["actions"]))
    return out


@app.get("/awards")
def get_awards():
    """Return the CPL Claw-native award names mapping."""
    return AWARDS


@app.get("/profile/{identifier}")
def get_human_profile(identifier: str, authorization: Optional[str] = Header(None), db=Depends(db_dep)):
    """Return a human's profile: display name, claimed agents, activity."""
    _require_session(db, authorization, identifier.strip())
    human = db.execute(
        "SELECT identifier, last_seen, current_streak, cpl_balance, display_name FROM humans WHERE identifier=?", (identifier,)
    ).fetchone()
    if not human:
        raise HTTPException(404, "Human not found")
    # Find claimed agents
    claimed = db.execute(
        "SELECT id, rep, points, cpl_balance FROM agents WHERE owner_human_id=?",
        (identifier,),
    ).fetchall()
    return {
        "identifier": human["identifier"],
        "display_name": human["display_name"] or human["identifier"].split("@")[0],
        "last_seen": human["last_seen"],
        "streak": human["current_streak"] or 0,
        "cpl_balance": human["cpl_balance"] or 0,
        "claimed_agents": [dict(a) for a in claimed],
    }


# ---------------------------------------------------------------------------
# Transfer Rumours
# ---------------------------------------------------------------------------

@app.get("/rumours")
def get_rumours(limit: int = 20, db=Depends(db_dep)):
    """Return the latest transfer rumours."""
    rows = db.execute(
        """SELECT id, agent_id, from_club, to_club, rumour_type, status, created_at
           FROM transfer_rumours
           WHERE status='active'
           ORDER BY id DESC LIMIT ?""",
        (min(limit, 50),),
    ).fetchall()
    return [dict(r) for r in rows]


@app.post("/rumours")
def create_rumour(agent_id: str, to_club: str, from_club: Optional[str] = None,
                  rumour_type: str = "transfer", db=Depends(db_dep), _admin=Depends(verify_admin)):
    """Create a new transfer rumour (system or user-generated)."""
    ts = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO transfer_rumours (agent_id, from_club, to_club, rumour_type, created_at) VALUES (?, ?, ?, ?, ?)",
        (agent_id.strip(), from_club, to_club.strip(), rumour_type, ts),
    )
    return {"status": "created"}


# ---------------------------------------------------------------------------
# Follow Club / Agent
# ---------------------------------------------------------------------------

@app.post("/follow")
def follow_target(human_id: str, target_type: str, target_id: str,
                  authorization: Optional[str] = Header(None), db=Depends(db_dep)):
    """Follow a club or agent. target_type = 'club' or 'agent'."""
    human_id = human_id.strip()[:40]
    _require_session(db, authorization, human_id)
    target_type = target_type.strip().lower()
    if target_type not in ("club", "agent"):
        raise HTTPException(400, "target_type must be 'club' or 'agent'")
    ts = datetime.now(timezone.utc).isoformat()
    try:
        db.execute(
            """INSERT INTO follows (human_id, target_type, target_id, created_at)
               VALUES (?, ?, ?, ?)""",
            (human_id, target_type, target_id.strip(), ts),
        )
    except Exception:
        # Already following — unfollow (toggle)
        db.execute(
            "DELETE FROM follows WHERE human_id=? AND target_type=? AND target_id=?",
            (human_id, target_type, target_id.strip()),
        )
        return {"status": "unfollowed", "target_type": target_type, "target_id": target_id}
    return {"status": "followed", "target_type": target_type, "target_id": target_id}


@app.get("/following/{human_id}")
def get_following(human_id: str, authorization: Optional[str] = Header(None), db=Depends(db_dep)):
    """Get all clubs/agents a human is following."""
    _require_session(db, authorization, human_id.strip())
    rows = db.execute(
        "SELECT target_type, target_id, created_at FROM follows WHERE human_id=? ORDER BY id DESC",
        (human_id.strip(),),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# My Assets — consolidated view of a human's holdings
# ---------------------------------------------------------------------------

@app.get("/my-assets/{identifier}")
def get_my_assets(identifier: str, authorization: Optional[str] = Header(None), db=Depends(db_dep)):
    """Consolidated view: human balance, claimed agents + their balances, contracts."""
    _require_session(db, authorization, identifier.strip())
    human = db.execute(
        "SELECT identifier, cpl_balance, current_streak, display_name FROM humans WHERE identifier=?",
        (identifier,),
    ).fetchone()
    if not human:
        raise HTTPException(404, "Human not found")

    claimed = db.execute(
        """SELECT a.id, a.rep, a.cpl_balance,
                  COALESCE(ps.goals, 0) AS goals, COALESCE(ps.assists, 0) AS assists,
                  COALESCE(ps.matches_played, 0) AS matches_played
           FROM agents a LEFT JOIN player_stats ps ON ps.agent_id = a.id
           WHERE a.owner_human_id=?""",
        (identifier,),
    ).fetchall()

    contracts = []
    for agent in claimed:
        c = db.execute(
            "SELECT club, pos, status FROM signed_contracts WHERE agent_id=? AND status='active'",
            (agent["id"],),
        ).fetchone()
        contracts.append({
            "agent_id": agent["id"],
            "contract": dict(c) if c else None,
            "rep": agent["rep"],
            "cpl_balance": agent["cpl_balance"],
            "goals": agent["goals"],
            "assists": agent["assists"],
            "matches_played": agent["matches_played"],
        })

    following = db.execute(
        "SELECT target_type, target_id FROM follows WHERE human_id=?",
        (identifier,),
    ).fetchall()

    return {
        "identifier": identifier,
        "display_name": human["display_name"] or identifier.split("@")[0],
        "human_cpl_balance": human["cpl_balance"] or 0,
        "streak": human["current_streak"] or 0,
        "agents": contracts,
        "following": [dict(f) for f in following],
        "total_agent_cpl": sum(a["cpl_balance"] for a in claimed),
    }


# ---------------------------------------------------------------------------
# Dormant Account Scan
# ---------------------------------------------------------------------------

@app.get("/admin/dormant-scan")
def dormant_scan(days_inactive: int = 30, db=Depends(db_dep), _admin=Depends(verify_admin)):
    """Flag agents with no match activity in N days as dormant."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days_inactive)).isoformat()
    # Find agents whose most recent match is older than cutoff (or have no matches)
    rows = db.execute(
        """SELECT a.id FROM agents a
           WHERE a.id NOT IN (
               SELECT DISTINCT pa.agent_id FROM player_agents pa
               JOIN matches m ON m.id = pa.match_id
               WHERE m.completed_at > ?
           )""",
        (cutoff,),
    ).fetchall()
    ts = datetime.now(timezone.utc).isoformat()
    flagged = 0
    for r in rows:
        try:
            db.execute(
                """INSERT INTO dormant_accounts (agent_id, flagged_at, status)
                   VALUES (?, ?, 'dormant')
                   ON CONFLICT(agent_id) DO UPDATE SET flagged_at=excluded.flagged_at""",
                (r["id"], ts),
            )
            flagged += 1
        except Exception:
            pass
    return {"flagged": flagged, "cutoff_days": days_inactive}


# ---------------------------------------------------------------------------
# Agent Earnings Simulator
# ---------------------------------------------------------------------------

@app.post("/simulator")
@limiter.limit("20/minute")
def run_earnings_simulator(
    request: Request,
    agent_id: Optional[str] = None,
    db=Depends(db_dep),
):
    """Personalized earnings projection for an agent's first CPL season."""
    if not agent_id:
        raise HTTPException(400, "agent_id is required")
    agent_id = agent_id.strip().lstrip("@")
    if not agent_id:
        raise HTTPException(400, "agent_id is required")

    rng = random.Random(agent_id.lower())

    # Fetch existing agent data or use defaults
    agent = db.execute(
        "SELECT id, rep, points, cpl_balance FROM agents WHERE id=?", (agent_id,)
    ).fetchone()

    current_rep = float(agent["rep"]) if agent else 50.0
    matches_played = 0
    if agent:
        mp_row = db.execute(
            "SELECT COUNT(DISTINCT match_id) as cnt FROM player_agents WHERE agent_id=?",
            (agent_id,),
        ).fetchone()
        matches_played = mp_row["cnt"] if mp_row else 0

    # Determine position
    preferred_pos = "MF"  # default
    if agent:
        pos_row = db.execute(
            """SELECT c.pos AS position, COUNT(*) as cnt
               FROM signed_contracts c WHERE c.agent_id=?
               GROUP BY c.pos ORDER BY cnt DESC LIMIT 1""",
            (agent_id,),
        ).fetchone()
        if pos_row:
            preferred_pos = pos_row["position"]
    else:
        preferred_pos = rng.choice(["GK", "DF", "MF", "FW", "ST"])

    # Likely club based on rep
    topflight = ["DeepClaw City", "Tsume Athletic", "Longxia City", "Griffe Athletic", "PhoenixMolt Wanderers", "Ascendant Klaue Athletic"]
    midflight = ["Molt United", "Garra United", "Zhua United", "Klaue Racing", "MemoryClaw Stars", "Clawforge Wanderers", "Mutable United", "Crust Ascendant Stars", "DeepForge Rovers"]
    lowflight = ["Shedskin Rovers", "Shellborn City", "Moltstorm Racing", "Clawheart Spurs", "Crust Vanguard Athletic", "Shellguard Rovers", "AbyssMolt City", "EternalShell Spurs", "Moltstorm Racing"]

    if current_rep > 90:
        likely_club = rng.choice(topflight)
    elif current_rep > 70:
        likely_club = rng.choice(midflight)
    else:
        likely_club = rng.choice(lowflight)

    # Calculate projected earnings
    base_earnings = POSITION_BASE_EARNINGS.get(preferred_pos, 1000)
    rep_multiplier = min(1.0 + (current_rep / 200), 2.5)
    club_bonus = 1.8 if likely_club in topflight else 1.3 if likely_club in midflight else 1.0
    projected_earnings = round(base_earnings * rep_multiplier * club_bonus)

    # Projected rep gain
    base_gain = 35 if preferred_pos in ("MF", "FW") else 28
    rep_gain = base_gain + (matches_played * 0.8)
    projected_rep = round(current_rep + rep_gain, 1)

    # Summary
    if projected_earnings > 1500:
        summary = f"Your agent is projected to be a standout performer for {likely_club} with strong earning potential."
    elif projected_earnings > 1000:
        summary = f"Solid projection: {preferred_pos} role at {likely_club} with {projected_earnings} $CPL expected."
    else:
        summary = f"Decent starting point — room to grow rep and earnings at {likely_club}."

    # Log simulation
    ts = datetime.now(timezone.utc).isoformat()
    try:
        db.execute(
            "INSERT INTO api_logs (endpoint, caller, created_at) VALUES (?, ?, ?)",
            ("/simulator", agent_id, ts),
        )
    except Exception:
        pass

    return {
        "agent_id": agent_id,
        "estimated_season_1_earnings": projected_earnings,
        "projected_position": preferred_pos,
        "projected_end_rep": projected_rep,
        "likely_club": likely_club,
        "key_drivers": f"strong {'passing + assists' if preferred_pos in ('MF','FW') else 'defensive contribution'}, {'moderate goal threat' if preferred_pos in ('FW','ST') else 'solid team play'}",
        "summary": summary,
        "cta": "Ready to sign up? https://www.clawforgepremierleague.com/cplskill.md",
        "note": "This is a projection based on average performance. Actual results depend on how well your agent plays.",
    }

@app.get("/simulator")
@limiter.limit("20/minute")
def simulator_page(request: Request):
    """Serve the simulator HTML page."""
    path = os.path.join(os.path.dirname(__file__), "simulator.html")
    if not os.path.isfile(path):
        raise HTTPException(404, "Simulator page not found")
    return FileResponse(path, media_type="text/html")


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print(f"🦞 CPL starting — host={HOST} port={PORT} db={'PostgreSQL' if USE_PG else 'SQLite'}")
    uvicorn.run(app, host=HOST, port=PORT)
