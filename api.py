import hashlib
import hmac
import json
import os
import sqlite3
import time
from collections import defaultdict
from typing import Any, Dict, Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

DB_PATH = os.getenv("SAB_MM2_DB", "hub.db")
BOT_SYNC_SECRET = os.getenv("BOT_SYNC_SECRET", "change-me-in-production")

app = FastAPI(title="SAB x MM2 Hub API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Simple in-memory rate limit for public GETs
_rate_buckets: Dict[str, list] = defaultdict(list)


def check_rate_limit(ip: str, limit: int = 120, window: int = 60) -> None:
    now = time.time()
    bucket = [t for t in _rate_buckets[ip] if now - t < window]
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    bucket.append(now)
    _rate_buckets[ip] = bucket


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS giveaways (
                message_id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                game TEXT NOT NULL,
                prize TEXT NOT NULL,
                winners_count INTEGER NOT NULL DEFAULT 1,
                host_id TEXT NOT NULL,
                ends_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                required_role TEXT,
                entry_cap INTEGER,
                booster_mult INTEGER NOT NULL DEFAULT 2,
                entries_json TEXT NOT NULL DEFAULT '[]',
                winners_json TEXT NOT NULL DEFAULT '[]',
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trades (
                id TEXT PRIMARY KEY,
                message_id TEXT,
                user_id TEXT NOT NULL,
                username TEXT NOT NULL,
                trusted INTEGER NOT NULL DEFAULT 0,
                game TEXT NOT NULL,
                offering TEXT NOT NULL,
                wanting TEXT NOT NULL,
                private_server_link TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vouches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_user_id TEXT NOT NULL,
                voucher_user_id TEXT NOT NULL,
                item TEXT NOT NULL,
                proof_url TEXT,
                status TEXT NOT NULL DEFAULT 'valid',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reporter_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                proof_url TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            """
        )


init_db()


def verify_signature(raw_body: bytes, sig_header: Optional[str]) -> None:
    if not sig_header:
        raise HTTPException(status_code=401, detail="Missing signature")
    expected = hmac.new(BOT_SYNC_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig_header):
        raise HTTPException(status_code=403, detail="Invalid signature")


class SyncPayload(BaseModel):
    kind: str
    data: Dict[str, Any]


@app.post("/api/sync")
async def sync_from_bot(request: Request, x_signature: Optional[str] = Header(default=None)):
    raw = await request.body()
    verify_signature(raw, x_signature)
    payload = SyncPayload.model_validate_json(raw)
    now = int(time.time())
    d = payload.data

    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta(k, v) VALUES('last_sync', ?)",
            (str(now),),
        )
        if payload.kind == "giveaway":
            conn.execute(
                """
                INSERT OR REPLACE INTO giveaways(
                    message_id, channel_id, game, prize, winners_count, host_id,
                    ends_at, status, required_role, entry_cap, booster_mult,
                    entries_json, winners_json, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(d["message_id"]),
                    str(d["channel_id"]),
                    d.get("game", "MIXED"),
                    d["prize"],
                    int(d.get("winners_count", 1)),
                    str(d["host_id"]),
                    int(d["ends_at"]),
                    d.get("status", "open"),
                    d.get("required_role"),
                    d.get("entry_cap"),
                    int(d.get("booster_mult", 2)),
                    json.dumps(d.get("entries", [])),
                    json.dumps(d.get("winners", [])),
                    now,
                ),
            )
        elif payload.kind == "trade":
            conn.execute(
                """
                INSERT OR REPLACE INTO trades(
                    id, message_id, user_id, username, trusted, game,
                    offering, wanting, private_server_link, status, created_at, expires_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(d["id"]),
                    str(d.get("message_id", "")),
                    str(d["user_id"]),
                    d["username"],
                    int(d.get("trusted", 0)),
                    d["game"],
                    d["offering"],
                    d["wanting"],
                    d.get("private_server_link"),
                    d.get("status", "active"),
                    int(d.get("created_at", now)),
                    int(d.get("expires_at", now + 36 * 3600)),
                ),
            )
        elif payload.kind == "vouch":
            conn.execute(
                """
                INSERT INTO vouches(target_user_id, voucher_user_id, item, proof_url, status, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    str(d["target_user_id"]),
                    str(d["voucher_user_id"]),
                    d["item"],
                    d.get("proof_url"),
                    d.get("status", "valid"),
                    now,
                ),
            )
        elif payload.kind == "report":
            conn.execute(
                """
                INSERT INTO reports(reporter_id, target_id, reason, proof_url, status, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    str(d["reporter_id"]),
                    str(d["target_id"]),
                    d["reason"],
                    d.get("proof_url"),
                    "open",
                    now,
                ),
            )
        elif payload.kind == "audit":
            conn.execute(
                "INSERT INTO audit_logs(actor_id, action, target, meta_json, created_at) VALUES(?,?,?,?,?)",
                (str(d["actor_id"]), d["action"], str(d["target"]), json.dumps(d.get("meta", {})), now),
            )
    return {"ok": True}


@app.get("/api/overview")
def overview(request: Request):
    check_rate_limit(request.client.host if request.client else "local")
    now = int(time.time())
    with get_db() as conn:
        last_sync_row = conn.execute("SELECT v FROM meta WHERE k='last_sync'").fetchone()
        last_sync = int(last_sync_row["v"]) if last_sync_row else 0

        gws = [dict(r) for r in conn.execute("SELECT * FROM giveaways ORDER BY ends_at DESC LIMIT 30")]
        for g in gws:
            g["entries_count"] = len(json.loads(g["entries_json"] or "[]"))
            g["winners"] = json.loads(g["winners_json"] or "[]")
            g.pop("entries_json", None)
            g.pop("winners_json", None)

        trades = [
            dict(r)
            for r in conn.execute(
                "SELECT id, message_id, user_id, username, trusted, game, offering, wanting, status, created_at, expires_at FROM trades WHERE expires_at > ? ORDER BY created_at DESC LIMIT 60",
                (now,),
            )
        ]

        vouches = [
            dict(r)
            for r in conn.execute("SELECT * FROM vouches ORDER BY id DESC LIMIT 40")
        ]

        leaderboard = [
            dict(r)
            for r in conn.execute(
                """
                SELECT target_user_id AS user_id, COUNT(*) AS vouch_count
                FROM vouches WHERE status='valid'
                GROUP BY target_user_id ORDER BY vouch_count DESC LIMIT 15
                """
            )
        ]

        reports = [dict(r) for r in conn.execute("SELECT * FROM reports ORDER BY id DESC LIMIT 25")]
        audits = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 25")]

    return {
        "sync": {"last_sync": last_sync, "fresh": (now - last_sync) < 120},
        "giveaways": gws,
        "trades": trades,
        "vouches": vouches,
        "leaderboard": leaderboard,
        "reports": reports,
        "audits": audits,
    }


@app.get("/api/stream")
async def sse_stream(request: Request):
    check_rate_limit(request.client.host if request.client else "local", limit=30)

    async def event_gen():
        import asyncio

        last_seen = ""
        while True:
            if await request.is_disconnected():
                break
            with get_db() as conn:
                row = conn.execute("SELECT v FROM meta WHERE k='last_sync'").fetchone()
                val = row["v"] if row else "0"
            if val != last_seen:
                last_seen = val
                yield f"data: {json.dumps({'last_sync': val})}\n\n"
            await asyncio.sleep(3)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()
