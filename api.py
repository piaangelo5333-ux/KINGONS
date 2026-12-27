import asyncio
import hashlib
import hmac
import json
import os
import time
from collections import defaultdict
from typing import Any, Dict, Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

import db

BOT_SYNC_SECRET = os.getenv("BOT_SYNC_SECRET", "change-me-in-production")

app = FastAPI(title="SAB x MM2 Hub API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_rate_buckets: Dict[str, list] = defaultdict(list)


@app.on_event("startup")
def on_startup() -> None:
    db.init_schema()


def check_rate_limit(ip: str, limit: int = 120, window: int = 60) -> None:
    now = time.time()
    bucket = [t for t in _rate_buckets[ip] if now - t < window]
    if len(bucket) >= limit:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    bucket.append(now)
    _rate_buckets[ip] = bucket


def verify_signature(raw_body: bytes, sig_header: Optional[str]) -> None:
    if not sig_header:
        raise HTTPException(status_code=401, detail="Missing signature")
    expected = hmac.new(BOT_SYNC_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig_header):
        raise HTTPException(status_code=403, detail="Invalid signature")


class SyncPayload(BaseModel):
    kind: str
    data: Dict[str, Any]


def _upsert_giveaway(d: Dict[str, Any], now: int) -> None:
    params = (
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
        int(d.get("claimed", 0)),
        now,
    )
    if db.IS_POSTGRES:
        db.execute(
            """
            INSERT INTO giveaways (
                message_id, channel_id, game, prize, winners_count, host_id,
                ends_at, status, required_role, entry_cap, booster_mult,
                entries_json, winners_json, claimed, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (message_id) DO UPDATE SET
                channel_id=EXCLUDED.channel_id, game=EXCLUDED.game, prize=EXCLUDED.prize,
                winners_count=EXCLUDED.winners_count, ends_at=EXCLUDED.ends_at,
                status=EXCLUDED.status, entries_json=EXCLUDED.entries_json,
                winners_json=EXCLUDED.winners_json, claimed=EXCLUDED.claimed,
                updated_at=EXCLUDED.updated_at
            """,
            params,
        )
    else:
        db.execute(
            """
            INSERT OR REPLACE INTO giveaways (
                message_id, channel_id, game, prize, winners_count, host_id,
                ends_at, status, required_role, entry_cap, booster_mult,
                entries_json, winners_json, claimed, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            params,
        )


def _upsert_trade(d: Dict[str, Any], now: int) -> None:
    params = (
        str(d["id"]),
        str(d.get("message_id", "")),
        str(d.get("channel_id", "")),
        str(d["user_id"]),
        d["username"],
        int(d.get("trusted", 0)),
        d["game"],
        d["offering"],
        d["wanting"],
        d.get("private_server_link"),
        d.get("status", "active"),
        int(d.get("last_bump", now)),
        int(d.get("created_at", now)),
        int(d.get("expires_at", now + 36 * 3600)),
    )
    if db.IS_POSTGRES:
        db.execute(
            """
            INSERT INTO trades (
                id, message_id, channel_id, user_id, username, trusted, game,
                offering, wanting, private_server_link, status, last_bump, created_at, expires_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (id) DO UPDATE SET
                status=EXCLUDED.status, last_bump=EXCLUDED.last_bump, expires_at=EXCLUDED.expires_at
            """,
            params,
        )
    else:
        db.execute(
            """
            INSERT OR REPLACE INTO trades (
                id, message_id, channel_id, user_id, username, trusted, game,
                offering, wanting, private_server_link, status, last_bump, created_at, expires_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            params,
        )


@app.post("/api/sync")
async def sync_from_bot(request: Request, x_signature: Optional[str] = Header(default=None)):
    raw = await request.body()
    verify_signature(raw, x_signature)
    payload = SyncPayload.model_validate_json(raw)
    now = int(time.time())
    d = payload.data

    if db.IS_POSTGRES:
        db.execute(
            "INSERT INTO meta (k, v) VALUES ('last_sync', ?) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v",
            (str(now),),
        )
    else:
        db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('last_sync', ?)", (str(now),))

    if payload.kind == "giveaway":
        _upsert_giveaway(d, now)
    elif payload.kind == "trade":
        _upsert_trade(d, now)
    elif payload.kind == "vouch":
        db.execute(
            """
            INSERT INTO vouches (target_user_id, voucher_user_id, item, proof_url, status, created_at)
            VALUES (?,?,?,?,?,?)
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
        db.execute(
            """
            INSERT INTO reports (reporter_id, target_id, reason, proof_url, status, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            (str(d["reporter_id"]), str(d["target_id"]), d["reason"], d.get("proof_url"), "open", now),
        )
    elif payload.kind == "audit":
        db.execute(
            "INSERT INTO audit_logs (actor_id, action, target, meta_json, created_at) VALUES (?,?,?,?,?)",
            (str(d["actor_id"]), d["action"], str(d["target"]), json.dumps(d.get("meta", {})), now),
        )
    return {"ok": True}


@app.get("/api/overview")
def overview(request: Request):
    check_rate_limit(request.client.host if request.client else "local")
    now = int(time.time())

    last_sync_row = db.fetch_one("SELECT v FROM meta WHERE k='last_sync'")
    last_sync = int(last_sync_row["v"]) if last_sync_row else 0

    gws = db.fetch_all("SELECT * FROM giveaways ORDER BY ends_at DESC LIMIT 30")
    for g in gws:
        g["entries_count"] = len(json.loads(g.get("entries_json") or "[]"))
        g["winners"] = json.loads(g.get("winners_json") or "[]")
        g.pop("entries_json", None)
        g.pop("winners_json", None)

    trades = db.fetch_all(
        """
        SELECT id, message_id, user_id, username, trusted, game, offering, wanting, status, created_at, expires_at
        FROM trades WHERE expires_at > ? ORDER BY created_at DESC LIMIT 60
        """,
        (now,),
    )
    vouches = db.fetch_all("SELECT * FROM vouches ORDER BY id DESC LIMIT 40")
    leaderboard = db.fetch_all(
        """
        SELECT target_user_id AS user_id, COUNT(*) AS vouch_count
        FROM vouches WHERE status='valid'
        GROUP BY target_user_id ORDER BY vouch_count DESC LIMIT 15
        """
    )
    reports = db.fetch_all("SELECT * FROM reports ORDER BY id DESC LIMIT 25")
    audits = db.fetch_all("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 25")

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
        last_seen = ""
        while True:
            if await request.is_disconnected():
                break
            row = db.fetch_one("SELECT v FROM meta WHERE k='last_sync'")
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
