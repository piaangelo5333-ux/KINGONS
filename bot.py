import datetime
import hashlib
import hmac
import json
import os
import random
import re
import time
from typing import Dict, List, Optional

import aiohttp
import discord
from discord.ext import commands, tasks

import db

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
API_URL = os.getenv("API_SYNC_URL", "").strip()
BOT_SYNC_SECRET = os.getenv("BOT_SYNC_SECRET", "").strip()


def load_config() -> dict:
    with open("config.json", "r", encoding="utf-8") as f:
        return json.load(f)


CFG = load_config()

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

COLOR_SAB = 0x9B5CFF
COLOR_MM2 = 0xFF3B5C
COLOR_GOLD = 0xF5B942
COLOR_OK = 0x22C55E
COLOR_WARN = 0xF97316
COLOR_MUTED = 0x475569


def _has_v2() -> bool:
    return all(
        hasattr(discord.ui, attr)
        for attr in ("LayoutView", "Container", "Section", "TextDisplay", "Separator", "ActionRow")
    )


def _sep() -> "discord.ui.Separator":
    spacing = getattr(discord, "SeparatorSpacing", None)
    small = getattr(spacing, "small", 1) if spacing else 1
    return discord.ui.Separator(visible=True, spacing=small)


def build_card_layout(
    header: str,
    body_lines: List[str],
    accent_color: int,
    footer: str,
    custom_prefix: str = "hub",
    mode: str = "none",
    entry_count: int = 0,
) -> "discord.ui.LayoutView":
    view = discord.ui.LayoutView(timeout=None)
    children: List[discord.ui.Item] = [
        discord.ui.TextDisplay(f"### ◈  {header}\n" + "\n".join(body_lines)),
        _sep(),
        discord.ui.TextDisplay(f"-# SAB × MM2 Hub  •  {footer}"),
    ]

    if mode == "verify":
        row = discord.ui.ActionRow()
        btn = discord.ui.Button(label="✓ Verify Access", style=discord.ButtonStyle.success, custom_id=f"{custom_prefix}_verify_btn")

        async def _verify_cb(interaction: discord.Interaction):
            role = discord.utils.get(interaction.guild.roles, name=CFG["roles"]["verified"])
            if not role:
                await interaction.response.send_message("× Verified role missing.", ephemeral=True)
                return
            if role in interaction.user.roles:
                await interaction.response.send_message("◈ Already verified.", ephemeral=True)
                return
            await interaction.user.add_roles(role, reason="Components V2 verification")
            await interaction.response.send_message("✓ Access granted.", ephemeral=True)

        btn.callback = _verify_cb
        row.add_item(btn)
        children.append(row)

    elif mode == "roles":
        row = discord.ui.ActionRow()
        specs = [
            ("※ SAB Trader", "sab", discord.ButtonStyle.primary, "hub_role_sab"),
            ("† MM2 Trader", "mm2", discord.ButtonStyle.danger, "hub_role_mm2"),
            ("◈ Giveaway Ping", "gw_ping", discord.ButtonStyle.secondary, "hub_role_gw"),
        ]
        for label, key, style, cid in specs:
            b = discord.ui.Button(label=label, style=style, custom_id=cid)

            async def _toggle_cb(interaction: discord.Interaction, k=key):
                role_name = CFG["roles"][k]
                role = discord.utils.get(interaction.guild.roles, name=role_name)
                if not role:
                    await interaction.response.send_message(f"× Role `{role_name}` missing.", ephemeral=True)
                    return
                if role in interaction.user.roles:
                    await interaction.user.remove_roles(role)
                    await interaction.response.send_message(f"− Removed **{role_name}**", ephemeral=True)
                else:
                    await interaction.user.add_roles(role)
                    await interaction.response.send_message(f"+ Equipped **{role_name}**", ephemeral=True)

            b.callback = _toggle_cb
            row.add_item(b)
        children.append(row)

    elif mode == "giveaway":
        row = discord.ui.ActionRow()
        btn = discord.ui.Button(label=f"✧ Enter ({entry_count})", style=discord.ButtonStyle.success, custom_id="hub_gw_enter_v2")

        async def _gw_cb(interaction: discord.Interaction):
            msg_id = str(interaction.message.id)
            row_db = db.fetch_one("SELECT * FROM giveaways WHERE message_id=?", (msg_id,))
            if not row_db or row_db["status"] != "open":
                await interaction.response.send_message("× Giveaway closed.", ephemeral=True)
                return

            min_days = int(CFG.get("min_account_age_days", 0))
            if min_days > 0 and (discord.utils.utcnow() - interaction.user.created_at).days < min_days:
                await interaction.response.send_message(f"× Account must be at least **{min_days}d** old.", ephemeral=True)
                return

            if row_db["required_role"] if "required_role" in row_db and row_db["required_role"] else False:
                req = discord.utils.get(interaction.guild.roles, name=row_db["required_role"])
                if req and req not in interaction.user.roles:
                    await interaction.response.send_message(f"× Requires **{row_db['required_role']}**.", ephemeral=True)
                    return

            entries: List[str] = json.loads(row_db.get("entries_json") or "[]")
            uid = str(interaction.user.id)
            if uid in entries:
                entries.remove(uid)
                status_msg = "− Entry withdrawn."
            else:
                if row_db.get("entry_cap") and len(entries) >= int(row_db["entry_cap"]):
                    await interaction.response.send_message("× Entry cap reached.", ephemeral=True)
                    return
                entries.append(uid)
                status_msg = "✧ Entry locked in."

            now = int(time.time())
            db.execute(
                "UPDATE giveaways SET entries_json=?, updated_at=? WHERE message_id=?",
                (json.dumps(entries), now, msg_id),
            )
            updated_layout = build_card_layout(
                "FEATURED GIVEAWAY",
                [
                    f"✧ **Prize** — `{row_db['prize']}`",
                    f"★ **Winners** — `{row_db['winners_count']}x`  •  **Host** — <@{row_db['host_id']}>",
                    f"◈ **Ends** — <t:{row_db['ends_at']}:R>  •  **Boosters** — `2×` weight",
                ],
                accent_color=COLOR_GOLD,
                footer="Live Raffle • Components V2",
                mode="giveaway",
                entry_count=len(entries),
            )
            await interaction.message.edit(view=updated_layout)
            await interaction.response.send_message(status_msg, ephemeral=True)
            await bot.sync_api(
                "giveaway",
                {
                    "message_id": msg_id,
                    "channel_id": str(interaction.channel.id),
                    "prize": row_db["prize"],
                    "winners_count": row_db["winners_count"],
                    "host_id": row_db["host_id"],
                    "ends_at": row_db["ends_at"],
                    "status": "open",
                    "entries": entries,
                    "winners": json.loads(row_db.get("winners_json") or "[]"),
                },
            )

        btn.callback = _gw_cb
        row.add_item(btn)
        children.append(row)

    elif mode == "trade":
        row = discord.ui.ActionRow()

        def _get_trade(msg_id: str):
            return db.fetch_one("SELECT * FROM trades WHERE message_id=?", (msg_id,))

        b_dm = discord.ui.Button(label="⇄ DM Trader", style=discord.ButtonStyle.primary, custom_id="hub_trade_dm_v2")
        b_ps = discord.ui.Button(label="◆ Private Server", style=discord.ButtonStyle.secondary, custom_id="hub_trade_ps_v2")
        b_bump = discord.ui.Button(label="↑ Bump", style=discord.ButtonStyle.secondary, custom_id="hub_trade_bump_v2")
        b_done = discord.ui.Button(label="✓ Completed", style=discord.ButtonStyle.success, custom_id="hub_trade_done_v2")

        async def _dm_cb(interaction: discord.Interaction):
            rec = _get_trade(str(interaction.message.id))
            if not rec:
                await interaction.response.send_message("× Trade not found.", ephemeral=True)
                return
            await interaction.response.send_message(f"⇄ DM <@{rec['user_id']}> to trade.", ephemeral=True)

        async def _ps_cb(interaction: discord.Interaction):
            rec = _get_trade(str(interaction.message.id))
            if not rec or not rec.get("private_server_link"):
                await interaction.response.send_message("◈ No private server link attached.", ephemeral=True)
                return
            await interaction.response.send_message(f"◆ Private Server: {rec['private_server_link']}", ephemeral=True)

        async def _bump_cb(interaction: discord.Interaction):
            rec = _get_trade(str(interaction.message.id))
            if not rec or str(interaction.user.id) != rec["user_id"]:
                await interaction.response.send_message("× Only owner can bump.", ephemeral=True)
                return
            now = int(time.time())
            if now - int(rec["last_bump"]) < CFG["trade_cooldown_sec"]:
                rem = CFG["trade_cooldown_sec"] - (now - int(rec["last_bump"]))
                await interaction.response.send_message(f"◈ Cooldown: **{rem}s** left.", ephemeral=True)
                return
            new_exp = now + int(CFG["trade_expiry_hours"]) * 3600
            db.execute("UPDATE trades SET last_bump=?, expires_at=? WHERE id=?", (now, new_exp, rec["id"]))
            await interaction.response.send_message("↑ Bumped & timer refreshed.", ephemeral=True)
            await bot.sync_api("trade", {**rec, "last_bump": now, "expires_at": new_exp})

        async def _done_cb(interaction: discord.Interaction):
            rec = _get_trade(str(interaction.message.id))
            if not rec:
                return
            is_staff = interaction.user.guild_permissions.manage_messages
            if str(interaction.user.id) != rec["user_id"] and not is_staff:
                await interaction.response.send_message("× Only owner or staff can close.", ephemeral=True)
                return
            db.execute("UPDATE trades SET status='completed' WHERE id=?", (rec["id"],))
            closed = build_card_layout(
                f"{rec['game']} TRADE  •  COMPLETED",
                [
                    f"◆ **Trader** — <@{rec['user_id']}>",
                    f"⇄ **Offering** — `{rec['offering']}`",
                    f"✧ **Wanting** — `{rec['wanting']}`",
                ],
                accent_color=COLOR_MUTED,
                footer="Archived • Components V2",
                mode="none",
            )
            await interaction.message.edit(view=closed)
            await interaction.response.send_message("✓ Trade marked completed.", ephemeral=True)
            await bot.sync_api("trade", {**rec, "status": "completed"})

        b_dm.callback = _dm_cb
        b_ps.callback = _ps_cb
        b_bump.callback = _bump_cb
        b_done.callback = _done_cb
        for b in (b_dm, b_ps, b_bump, b_done):
            row.add_item(b)
        children.append(row)

    container = discord.ui.Container(*children, accent_color=accent_color)
    view.add_item(container)
    return view


async def send_v2_or_embed(
    target: discord.abc.Messageable,
    header: str,
    lines: List[str],
    accent_color: int,
    footer: str,
    content: Optional[str] = None,
    mode: str = "none",
    entry_count: int = 0,
):
    if _has_v2():
        layout = build_card_layout(header, lines, accent_color, footer, mode=mode, entry_count=entry_count)
        if content:
            await target.send(content=content, allowed_mentions=discord.AllowedMentions(roles=True))
        return await target.send(view=layout)
    emb = discord.Embed(title=f"◈ {header}", description="\n".join(lines), color=accent_color)
    emb.set_footer(text=footer)
    return await target.send(content=content, embed=emb)


class HubBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=CFG.get("prefix", "!"), intents=intents)
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.trade_cooldowns: Dict[int, float] = {}
        self.last_trade_hashes: Dict[int, tuple] = {}

    async def setup_hook(self) -> None:
        db.init_schema(force=True)
        self.http_session = aiohttp.ClientSession()
        if _has_v2():
            self.add_view(build_card_layout("VERIFICATION GATE", ["Ready"], COLOR_OK, "Init", mode="verify"))
            self.add_view(build_card_layout("ROLE SELECTOR", ["Ready"], COLOR_SAB, "Init", mode="roles"))
            self.add_view(build_card_layout("FEATURED GIVEAWAY", ["Ready"], COLOR_GOLD, "Init", mode="giveaway"))
            self.add_view(build_card_layout("TRADE LISTING", ["Ready"], COLOR_SAB, "Init", mode="trade"))
        self.maintenance_loop.start()
        await self.tree.sync()

    async def close(self) -> None:
        if self.maintenance_loop.is_running():
            self.maintenance_loop.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def sync_api(self, kind: str, data: dict) -> None:
        if not self.http_session or not API_URL or not BOT_SYNC_SECRET:
            return
        if "127.0.0.1" in API_URL or "localhost" in API_URL:
            return
        body = json.dumps({"kind": kind, "data": data}).encode()
        sig = hmac.new(BOT_SYNC_SECRET.encode(), body, hashlib.sha256).hexdigest()
        try:
            async with self.http_session.post(
                API_URL,
                data=body,
                headers={"Content-Type": "application/json", "X-Signature": sig},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status >= 400:
                    print(f"[sync] HTTP {resp.status} for {kind}")
        except Exception:
            pass

    async def log_mod(self, guild: discord.Guild, title: str, description: str, color: int = COLOR_MM2) -> None:
        ch = discord.utils.get(guild.text_channels, name=CFG["channels"]["mod_logs"])
        if ch:
            await send_v2_or_embed(ch, title, [description], color, "Moderation Log")

    @tasks.loop(seconds=30)
    async def maintenance_loop(self) -> None:
        try:
            now = int(time.time())
            db.execute("UPDATE trades SET status='expired' WHERE status='active' AND expires_at <= ?", (now,))
            due = db.fetch_all("SELECT * FROM giveaways WHERE status='open' AND ends_at <= ?", (now,))
            for g in due:
                await finalize_giveaway(self, g, reroll_only=False)
        except Exception as exc:
            print(f"[maintenance_loop] Error: {exc}")

    @maintenance_loop.before_loop
    async def before_maintenance_loop(self) -> None:
        db.init_schema(force=True)
        await self.wait_until_ready()


bot = HubBot()


def parse_duration(s: str) -> int:
    m = re.fullmatch(r"(\d+)([smhdSMHD])", s.strip())
    if not m:
        return 0
    val, unit = int(m.group(1)), m.group(2).lower()
    return val * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def weighted_draw(guild: Optional[discord.Guild], user_ids: List[str], count: int, booster_mult: int) -> List[str]:
    pool: List[str] = []
    booster_role = discord.utils.get(guild.roles, name=CFG["roles"]["booster"]) if guild else None
    for uid in user_ids:
        weight = 1
        if guild and booster_role:
            member = guild.get_member(int(uid))
            if member and booster_role in member.roles:
                weight = max(1, booster_mult)
        pool.extend([uid] * weight)
    winners: List[str] = []
    available = set(user_ids)
    while available and len(winners) < count:
        weighted = [u for u in pool if u in available]
        pick = random.choice(weighted)
        winners.append(pick)
        available.remove(pick)
    return winners


async def finalize_giveaway(client: HubBot, g: dict, reroll_only: bool = False) -> None:
    entries: List[str] = json.loads(g.get("entries_json") or "[]")
    count = int(g["winners_count"])
    channel = client.get_channel(int(g["channel_id"]))

    winners = (
        weighted_draw(
            channel.guild if isinstance(channel, discord.TextChannel) else None,
            entries,
            count,
            int(g.get("booster_mult", 2)),
        )
        if entries
        else []
    )
    status = "ended" if winners else "empty"
    db.execute(
        "UPDATE giveaways SET status=?, winners_json=?, updated_at=? WHERE message_id=?",
        (status, json.dumps(winners), int(time.time()), g["message_id"]),
    )

    if isinstance(channel, discord.TextChannel):
        try:
            msg = await channel.fetch_message(int(g["message_id"]))
            if winners:
                mentions = ", ".join(f"<@{w}>" for w in winners)
                ended = build_card_layout(
                    "GIVEAWAY CONCLUDED",
                    [
                        f"✧ **Prize** — `{g['prize']}`",
                        f"★ **Winners** — {mentions}",
                        f"◈ **Entries** — `{len(entries)}`  •  **Host** — <@{g['host_id']}>",
                    ],
                    accent_color=COLOR_OK,
                    footer="Rerolled" if reroll_only else "Completed",
                )
                await msg.edit(view=ended)
                prefix = "⇄ **Rerolled**" if reroll_only else "★ **Winners**"
                await channel.send(f"{prefix} for **{g['prize']}** → {mentions}")
            else:
                empty = build_card_layout(
                    "GIVEAWAY CLOSED",
                    [f"✧ **Prize** — `{g['prize']}`", "× **Result** — No valid entries."],
                    accent_color=COLOR_MUTED,
                    footer="Empty Pool",
                )
                await msg.edit(view=empty)
        except Exception:
            pass

    for w in winners:
        try:
            user = await client.fetch_user(int(w))
            await user.send(f"★ You won **{g['prize']}**! Contact <@{g['host_id']}> to claim.")
        except Exception:
            pass

    await client.sync_api(
        "giveaway",
        {
            "message_id": g["message_id"],
            "channel_id": g["channel_id"],
            "prize": g["prize"],
            "winners_count": count,
            "host_id": g["host_id"],
            "ends_at": g["ends_at"],
            "status": status,
            "entries": entries,
            "winners": winners,
        },
    )


@bot.event
async def on_ready():
    print(f"Online: {bot.user} ({bot.user.id}) | V2={_has_v2()} | Postgres={db.IS_POSTGRES} | Sync={bool(API_URL and BOT_SYNC_SECRET)}")


@bot.event
async def on_member_join(member: discord.Member):
    ch = discord.utils.get(member.guild.text_channels, name=CFG["channels"]["welcome"])
    if ch:
        await send_v2_or_embed(
            ch,
            "MEMBER ARRIVED",
            [f"◈ {member.mention} joined", f"✧ **Roster** — `{member.guild.member_count}`"],
            COLOR_SAB,
            "Welcome",
        )
    watch = db.fetch_one("SELECT reason FROM watchlist WHERE user_id=?", (str(member.id),))
    if watch:
        await bot.log_mod(member.guild, "WATCHLIST JOIN", f"{member.mention}: `{watch['reason']}`", COLOR_WARN)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    lower = message.content.lower()
    if any(dom in lower for dom in CFG.get("blocked_domains", [])):
        try:
            await message.delete()
            await message.author.timeout(discord.utils.utcnow() + datetime.timedelta(hours=1), reason="Phishing link")
        except Exception:
            pass
        await bot.log_mod(message.guild, "PHISHING BLOCKED", f"From {message.author.mention} in <#{message.channel.id}>")
        await bot.sync_api("audit", {"actor_id": str(bot.user.id), "action": "phishing_block", "target": str(message.author.id)})
        return
    await bot.process_commands(message)


@bot.command()
@commands.has_permissions(administrator=True)
async def post_verify(ctx):
    await send_v2_or_embed(
        ctx.channel,
        "VERIFICATION GATE",
        ["Click **✓ Verify Access** to unlock trading & giveaways.", "◈ Direct trading only *(no MM / no value checks)*."],
        COLOR_OK,
        "Components V2",
        mode="verify",
    )
    await ctx.message.delete()


@bot.command()
@commands.has_permissions(administrator=True)
async def post_roles(ctx):
    await send_v2_or_embed(
        ctx.channel,
        "ROLE SELECTOR",
        ["※ **SAB Trader**", "† **MM2 Trader**", "◈ **Giveaway Ping**"],
        COLOR_SAB,
        "Components V2",
        mode="roles",
    )
    await ctx.message.delete()


@bot.command()
@commands.has_permissions(administrator=True)
async def post_rules(ctx):
    await send_v2_or_embed(
        ctx.channel,
        "HUB CHARTER",
        [
            "1. **Trading & Giveaways only** — no middleman or value checks.",
            "2. **Zero phishing/scams** — auto-timeout on blocked links.",
            "3. **Use `/trade`** and log proofs with `/vouch`.",
        ],
        COLOR_GOLD,
        "Components V2",
    )
    await ctx.message.delete()


@bot.command()
@commands.has_permissions(manage_messages=True)
async def giveaway(ctx, duration: str, winners_spec: str, *, prize: str):
    sec = parse_duration(duration)
    m = re.fullmatch(r"(\d+)x", winners_spec.strip().lower())
    if sec <= 0 or not m:
        await ctx.send("× Usage: `!giveaway 1h 2x Prize Name`", delete_after=8)
        return
    winners_count = int(m.group(1))
    ends_at = int(time.time()) + sec
    gw_ping = discord.utils.get(ctx.guild.roles, name=CFG["roles"]["gw_ping"])

    msg = await send_v2_or_embed(
        ctx.channel,
        "FEATURED GIVEAWAY",
        [
            f"✧ **Prize** — `{prize}`",
            f"★ **Winners** — `{winners_count}x`  •  **Host** — {ctx.author.mention}",
            f"◈ **Ends** — <t:{ends_at}:R>  •  **Boosters** — `2×` weight",
        ],
        COLOR_GOLD,
        "Live Raffle • Components V2",
        content=gw_ping.mention if gw_ping else None,
        mode="giveaway",
        entry_count=0,
    )
    await ctx.message.delete()

    now = int(time.time())
    db.execute(
        """
        INSERT INTO giveaways (message_id, channel_id, game, prize, winners_count, host_id, ends_at, status, booster_mult, entries_json, winners_json, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (str(msg.id), str(ctx.channel.id), "MIXED", prize, winners_count, str(ctx.author.id), ends_at, "open", 2, "[]", "[]", now),
    )
    await bot.sync_api(
        "giveaway",
        {
            "message_id": str(msg.id),
            "channel_id": str(ctx.channel.id),
            "prize": prize,
            "winners_count": winners_count,
            "host_id": str(ctx.author.id),
            "ends_at": ends_at,
            "status": "open",
            "entries": [],
            "winners": [],
        },
    )


@bot.command()
@commands.has_permissions(manage_messages=True)
async def reroll(ctx, message_id: str):
    row = db.fetch_one("SELECT * FROM giveaways WHERE message_id=?", (message_id,))
    if not row:
        await ctx.send("× Giveaway not found.")
        return
    await finalize_giveaway(bot, row, reroll_only=True)


@bot.command()
@commands.has_permissions(manage_messages=True)
async def end(ctx, message_id: str):
    row = db.fetch_one("SELECT * FROM giveaways WHERE message_id=?", (message_id,))
    if not row:
        await ctx.send("× Giveaway not found.")
        return
    await finalize_giveaway(bot, row, reroll_only=False)


@bot.command()
@commands.has_permissions(manage_messages=True)
async def drop(ctx, *, prize: str):
    view = discord.ui.View(timeout=300)
    claimed = {"done": False}

    async def claim_cb(interaction: discord.Interaction):
        if claimed["done"]:
            await interaction.response.send_message("× Already claimed.", ephemeral=True)
            return
        claimed["done"] = True
        for item in view.children:
            item.disabled = True
        await interaction.message.edit(view=view)
        await interaction.response.send_message(f"★ Claimed **{prize}**!", ephemeral=True)
        await ctx.send(f"✧ **Flash Drop** claimed by {interaction.user.mention} → `{prize}`")

    btn = discord.ui.Button(label="✧ Claim Drop", style=discord.ButtonStyle.success)
    btn.callback = claim_cb
    view.add_item(btn)
    await ctx.send(f"### ◈ FLASH DROP\n✧ **Prize** — `{prize}`\n-# First verified click wins.", view=view)
    await ctx.message.delete()


class TradeModal(discord.ui.Modal, title="⇄ Post Trade Ad"):
    game = discord.ui.TextInput(label="Game (SAB or MM2)", placeholder="SAB", max_length=8)
    offering = discord.ui.TextInput(label="Offering", placeholder="Strawberry Elephant", max_length=120)
    wanting = discord.ui.TextInput(label="Wanting", placeholder="Harvester / Offers", max_length=120)
    ps_link = discord.ui.TextInput(label="Private Server Link (optional)", required=False, max_length=200)

    async def on_submit(self, interaction: discord.Interaction):
        game_val = self.game.value.strip().upper()
        if game_val not in ("SAB", "MM2"):
            await interaction.response.send_message("× Game must be `SAB` or `MM2`.", ephemeral=True)
            return
        now = time.time()
        if now - bot.trade_cooldowns.get(interaction.user.id, 0) < CFG["trade_cooldown_sec"]:
            await interaction.response.send_message("◈ Trade cooldown active.", ephemeral=True)
            return
        sig_hash = hashlib.sha256(f"{game_val}:{self.offering.value}:{self.wanting.value}".encode()).hexdigest()
        prev_hash, prev_ts = bot.last_trade_hashes.get(interaction.user.id, ("", 0))
        if sig_hash == prev_hash and now - prev_ts < 600:
            await interaction.response.send_message("× Duplicate listing blocked.", ephemeral=True)
            return
        ch_name = CFG["channels"]["sab_trading"] if game_val == "SAB" else CFG["channels"]["mm2_trading"]
        ch = discord.utils.get(interaction.guild.text_channels, name=ch_name)
        if not ch:
            await interaction.response.send_message(f"× Channel `{ch_name}` missing.", ephemeral=True)
            return

        bot.trade_cooldowns[interaction.user.id] = now
        bot.last_trade_hashes[interaction.user.id] = (sig_hash, now)
        trusted_role = discord.utils.get(interaction.guild.roles, name=CFG["roles"]["trusted"])
        is_trusted = 1 if (trusted_role and trusted_role in interaction.user.roles) else 0
        trade_id = f"tr_{int(now)}_{interaction.user.id}"
        expires_at = int(now) + int(CFG["trade_expiry_hours"]) * 3600
        badge = "  `◆ TRUSTED`" if is_trusted else ""

        msg = await send_v2_or_embed(
            ch,
            f"{game_val} TRADE LISTING",
            [
                f"◈ **Trader** — {interaction.user.mention}{badge}",
                f"⇄ **Offering** — `{self.offering.value}`",
                f"✧ **Wanting** — `{self.wanting.value}`",
                f"◆ **Expires** — <t:{expires_at}:R>",
            ],
            COLOR_SAB if game_val == "SAB" else COLOR_MM2,
            f"{game_val} Board • Components V2",
            mode="trade",
        )

        payload = {
            "id": trade_id,
            "message_id": str(msg.id),
            "channel_id": str(ch.id),
            "user_id": str(interaction.user.id),
            "username": str(interaction.user),
            "trusted": is_trusted,
            "game": game_val,
            "offering": self.offering.value,
            "wanting": self.wanting.value,
            "private_server_link": self.ps_link.value or None,
            "status": "active",
            "last_bump": int(now),
            "created_at": int(now),
            "expires_at": expires_at,
        }
        db.execute(
            """
            INSERT INTO trades (id, message_id, channel_id, user_id, username, trusted, game, offering, wanting, private_server_link, status, last_bump, created_at, expires_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                payload["id"], payload["message_id"], payload["channel_id"], payload["user_id"],
                payload["username"], payload["trusted"], payload["game"], payload["offering"],
                payload["wanting"], payload["private_server_link"], payload["status"],
                payload["last_bump"], payload["created_at"], payload["expires_at"],
            ),
        )
        await interaction.response.send_message(f"✓ Posted in <#{ch.id}>.", ephemeral=True)
        await bot.sync_api("trade", payload)


@bot.tree.command(name="trade", description="Open the SAB/MM2 trade ad builder")
async def slash_trade(interaction: discord.Interaction):
    await interaction.response.send_modal(TradeModal())


@bot.tree.command(name="vouch", description="Log a completed trade proof")
async def slash_vouch(interaction: discord.Interaction, user: discord.Member, item: str, proof: discord.Attachment):
    if user.id == interaction.user.id:
        await interaction.response.send_message("× Cannot vouch for yourself.", ephemeral=True)
        return
    if not proof.content_type or not proof.content_type.startswith("image/"):
        await interaction.response.send_message("× Proof must be an image.", ephemeral=True)
        return

    now = int(time.time())
    db.execute(
        "INSERT INTO vouches (target_user_id, voucher_user_id, item, proof_url, status, created_at) VALUES (?,?,?,?,'valid',?)",
        (str(user.id), str(interaction.user.id), item, proof.url, now),
    )
    row = db.fetch_one("SELECT COUNT(*) AS c FROM vouches WHERE target_user_id=? AND status='valid'", (str(user.id),))
    total = int(row["c"]) if row else 0

    if total >= int(CFG.get("trusted_vouch_threshold", 10)):
        t_role = discord.utils.get(interaction.guild.roles, name=CFG["roles"]["trusted"])
        if t_role and t_role not in user.roles:
            await user.add_roles(t_role, reason="Trusted Trader vouch milestone")

    proof_ch = discord.utils.get(interaction.guild.text_channels, name=CFG["channels"]["trade_proofs"])
    if proof_ch:
        await send_v2_or_embed(
            proof_ch,
            "VERIFIED VOUCH",
            [
                f"◆ **Trader** — {user.mention}  •  `{total}` vouches",
                f"⇄ **From** — {interaction.user.mention}",
                f"✧ **Item** — `{item}`",
                f"◈ **Proof** — {proof.url}",
            ],
            COLOR_OK,
            "Proof Logged • Components V2",
        )

    await interaction.response.send_message(f"✓ Vouch logged (`{total}` total).", ephemeral=True)
    await bot.sync_api("vouch", {"target_user_id": str(user.id), "voucher_user_id": str(interaction.user.id), "item": item, "proof_url": proof.url})


@bot.tree.command(name="report", description="Report a scammer to staff")
async def slash_report(interaction: discord.Interaction, user: discord.Member, reason: str, proof_url: Optional[str] = None):
    now = int(time.time())
    if db.IS_POSTGRES:
        db.execute(
            "INSERT INTO watchlist (user_id, reason, added_at) VALUES (?,?,?) ON CONFLICT (user_id) DO UPDATE SET reason=EXCLUDED.reason",
            (str(user.id), reason, now),
        )
    else:
        db.execute("INSERT OR REPLACE INTO watchlist (user_id, reason, added_at) VALUES (?,?,?)", (str(user.id), reason, now))
    db.execute(
        "INSERT INTO reports (reporter_id, target_id, reason, proof_url, status, created_at) VALUES (?,?,?,?,'open',?)",
        (str(interaction.user.id), str(user.id), reason, proof_url, now),
    )
    await bot.log_mod(
        interaction.guild,
        "SCAM REPORT",
        f"× **Reporter** — {interaction.user.mention}\n◆ **Target** — {user.mention}\n◈ **Reason** — `{reason}`",
        COLOR_MM2,
    )
    await interaction.response.send_message("✓ Report filed.", ephemeral=True)
    await bot.sync_api("report", {"reporter_id": str(interaction.user.id), "target_id": str(user.id), "reason": reason, "proof_url": proof_url})


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing.")
    bot.run(TOKEN)
