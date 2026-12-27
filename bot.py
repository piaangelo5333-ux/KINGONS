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


class HubBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=CFG.get("prefix", "!"), intents=intents)
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.trade_cooldowns: Dict[int, float] = {}
        self.last_trade_hashes: Dict[int, tuple] = {}

    async def setup_hook(self) -> None:
        db.init_schema(force=True)
        self.http_session = aiohttp.ClientSession()
        self.add_view(VerifyView())
        self.add_view(SelfRoleView())
        self.add_view(GiveawayView())
        self.add_view(TradeView())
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

    async def log_mod(self, guild: discord.Guild, title: str, description: str, color=discord.Color.red()) -> None:
        ch = discord.utils.get(guild.text_channels, name=CFG["channels"]["mod_logs"])
        if ch:
            emb = discord.Embed(title=f"× ━━ {title} ━━ ×", description=description, color=color)
            await ch.send(embed=emb)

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
            emb = msg.embeds[0] if msg.embeds else discord.Embed(title="★ ━━ GIVEAWAY ENDED ━━ ★")
            if winners:
                mentions = ", ".join(f"<@{w}>" for w in winners)
                emb.title = "★ ━━ GIVEAWAY ENDED ━━ ★"
                emb.description = (
                    f"**Prize:** {g['prize']}\n"
                    f"**Winners:** {mentions}\n"
                    f"**Entries:** {len(entries)}\n"
                    f"**Host:** <@{g['host_id']}>"
                )
                emb.color = discord.Color.green()
                await msg.edit(embed=emb, view=None)
                prefix = "⇄ Rerolled" if reroll_only else "★ Winners for"
                await channel.send(f"{prefix} **{g['prize']}**: {mentions}! Claim with <@{g['host_id']}>.")
            else:
                emb.title = "× ━━ GIVEAWAY ENDED ━━ ×"
                emb.description = f"**Prize:** {g['prize']}\n**Result:** No valid entries."
                emb.color = discord.Color.dark_gray()
                await msg.edit(embed=emb, view=None)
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


class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="✓ Verify", style=discord.ButtonStyle.success, custom_id="hub_verify_btn")
    async def verify_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = discord.utils.get(interaction.guild.roles, name=CFG["roles"]["verified"])
        if not role:
            await interaction.response.send_message("[!] Verified role missing.", ephemeral=True)
            return
        if role in interaction.user.roles:
            await interaction.response.send_message("[i] Already verified.", ephemeral=True)
            return
        await interaction.user.add_roles(role, reason="Persistent verification")
        await interaction.response.send_message("[OK] Verified.", ephemeral=True)


class SelfRoleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _toggle(self, interaction: discord.Interaction, key: str):
        role_name = CFG["roles"][key]
        role = discord.utils.get(interaction.guild.roles, name=role_name)
        if not role:
            await interaction.response.send_message(f"[!] Role `{role_name}` missing.", ephemeral=True)
            return
        if role in interaction.user.roles:
            await interaction.user.remove_roles(role)
            await interaction.response.send_message(f"[-] Removed **{role_name}**", ephemeral=True)
        else:
            await interaction.user.add_roles(role)
            await interaction.response.send_message(f"[+] Added **{role_name}**", ephemeral=True)

    @discord.ui.button(label="※ SAB Trader", style=discord.ButtonStyle.primary, custom_id="hub_role_sab")
    async def sab(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "sab")

    @discord.ui.button(label="† MM2 Trader", style=discord.ButtonStyle.danger, custom_id="hub_role_mm2")
    async def mm2(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "mm2")

    @discord.ui.button(label="◈ Giveaway Ping", style=discord.ButtonStyle.secondary, custom_id="hub_role_gw")
    async def gw(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._toggle(interaction, "gw_ping")


class GiveawayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="✧ Enter", style=discord.ButtonStyle.success, custom_id="hub_gw_enter")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = db.fetch_one("SELECT * FROM giveaways WHERE message_id=?", (str(interaction.message.id),))
        if not row or row["status"] != "open":
            await interaction.response.send_message("[!] Giveaway closed.", ephemeral=True)
            return

        min_days = int(CFG.get("min_account_age_days", 0))
        if min_days > 0 and (discord.utils.utcnow() - interaction.user.created_at).days < min_days:
            await interaction.response.send_message(f"[!] Account must be at least {min_days}d old.", ephemeral=True)
            return

        if row["required_role"]:
            req = discord.utils.get(interaction.guild.roles, name=row["required_role"])
            if req and req not in interaction.user.roles:
                await interaction.response.send_message(f"[!] Requires **{row['required_role']}**.", ephemeral=True)
                return

        entries: List[str] = json.loads(row.get("entries_json") or "[]")
        uid = str(interaction.user.id)
        if uid in entries:
            entries.remove(uid)
            msg = "[-] Removed entry."
        else:
            if row["entry_cap"] and len(entries) >= int(row["entry_cap"]):
                await interaction.response.send_message("[!] Entry cap reached.", ephemeral=True)
                return
            entries.append(uid)
            msg = "[+] Entry recorded."

        now = int(time.time())
        db.execute(
            "UPDATE giveaways SET entries_json=?, updated_at=? WHERE message_id=?",
            (json.dumps(entries), now, str(interaction.message.id)),
        )
        button.label = f"✧ Enter ({len(entries)})"
        await interaction.message.edit(view=self)
        await interaction.response.send_message(msg, ephemeral=True)
        await bot.sync_api(
            "giveaway",
            {
                "message_id": str(interaction.message.id),
                "channel_id": str(interaction.channel.id),
                "prize": row["prize"],
                "winners_count": row["winners_count"],
                "host_id": row["host_id"],
                "ends_at": row["ends_at"],
                "status": "open",
                "entries": entries,
                "winners": json.loads(row.get("winners_json") or "[]"),
            },
        )


class TradeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    def _get_trade(self, msg_id: int):
        return db.fetch_one("SELECT * FROM trades WHERE message_id=?", (str(msg_id),))

    @discord.ui.button(label="⇄ DM Trader", style=discord.ButtonStyle.primary, custom_id="hub_trade_dm")
    async def dm_trader(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = self._get_trade(interaction.message.id)
        if not row:
            await interaction.response.send_message("[!] Trade record not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"» Contact <@{row['user_id']}> via DM to trade.", ephemeral=True)

    @discord.ui.button(label="◆ Private Server", style=discord.ButtonStyle.secondary, custom_id="hub_trade_ps")
    async def ps_link(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = self._get_trade(interaction.message.id)
        if not row or not row.get("private_server_link"):
            await interaction.response.send_message("[i] No private server link attached.", ephemeral=True)
            return
        await interaction.response.send_message(f"◆ Private Server: {row['private_server_link']}", ephemeral=True)

    @discord.ui.button(label="↑ Bump", style=discord.ButtonStyle.secondary, custom_id="hub_trade_bump")
    async def bump(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = self._get_trade(interaction.message.id)
        if not row or str(interaction.user.id) != row["user_id"]:
            await interaction.response.send_message("[!] Only the owner can bump.", ephemeral=True)
            return
        now = int(time.time())
        if now - int(row["last_bump"]) < CFG["trade_cooldown_sec"]:
            rem = CFG["trade_cooldown_sec"] - (now - int(row["last_bump"]))
            await interaction.response.send_message(f"[!] Wait {rem}s to bump.", ephemeral=True)
            return
        new_exp = now + int(CFG["trade_expiry_hours"]) * 3600
        db.execute("UPDATE trades SET last_bump=?, expires_at=? WHERE id=?", (now, new_exp, row["id"]))
        await interaction.response.send_message("[+] Bumped & expiry refreshed.", ephemeral=True)
        await bot.sync_api("trade", {**row, "last_bump": now, "expires_at": new_exp})

    @discord.ui.button(label="✓ Completed", style=discord.ButtonStyle.success, custom_id="hub_trade_done")
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = self._get_trade(interaction.message.id)
        if not row:
            return
        is_staff = interaction.user.guild_permissions.manage_messages
        if str(interaction.user.id) != row["user_id"] and not is_staff:
            await interaction.response.send_message("[!] Only owner or staff can close.", ephemeral=True)
            return
        db.execute("UPDATE trades SET status='completed' WHERE id=?", (row["id"],))
        emb = interaction.message.embeds[0]
        emb.title = f"✓ ━━ {row['game']} TRADE (COMPLETED) ━━ ✓"
        emb.color = discord.Color.dark_gray()
        await interaction.message.edit(embed=emb, view=None)
        await interaction.response.send_message("[OK] Marked completed.", ephemeral=True)
        await bot.sync_api("trade", {**row, "status": "completed"})


@bot.event
async def on_ready():
    print(f"Online: {bot.user} ({bot.user.id}) | Postgres={db.IS_POSTGRES} | SyncEnabled={bool(API_URL and BOT_SYNC_SECRET)}")


@bot.event
async def on_member_join(member: discord.Member):
    ch = discord.utils.get(member.guild.text_channels, name=CFG["channels"]["welcome"])
    if ch:
        await ch.send(f"» {member.mention} joined • Total: **{member.guild.member_count}**")
    watch = db.fetch_one("SELECT reason FROM watchlist WHERE user_id=?", (str(member.id),))
    if watch:
        await bot.log_mod(member.guild, "WATCHLIST JOIN", f"{member.mention} matched watchlist: {watch['reason']}")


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
    emb = discord.Embed(
        title="◈ ━━ VERIFICATION ━━ ◈",
        description="Click **✓ Verify** to unlock trading & giveaways.",
        color=discord.Color.green(),
    )
    await ctx.send(embed=emb, view=VerifyView())
    await ctx.message.delete()


@bot.command()
@commands.has_permissions(administrator=True)
async def post_roles(ctx):
    emb = discord.Embed(
        title="◈ ━━ SELF-ROLES ━━ ◈",
        description="» **※ SAB Trader**\n» **† MM2 Trader**\n» **◈ Giveaway Ping**",
        color=discord.Color.purple(),
    )
    await ctx.send(embed=emb, view=SelfRoleView())
    await ctx.message.delete()


@bot.command()
@commands.has_permissions(administrator=True)
async def post_rules(ctx):
    emb = discord.Embed(
        title="◈ ━━ RULES ━━ ◈",
        description="Strictly **Trading & Giveaways** (no middleman, no value checks).\n1. No scamming/phishing.\n2. No spam.\n3. Post proofs in `⇄│trade-proofs`.",
        color=discord.Color.dark_gold(),
    )
    await ctx.send(embed=emb)
    await ctx.message.delete()


@bot.command()
@commands.has_permissions(manage_messages=True)
async def giveaway(ctx, duration: str, winners_spec: str, *, prize: str):
    sec = parse_duration(duration)
    m = re.fullmatch(r"(\d+)x", winners_spec.strip().lower())
    if sec <= 0 or not m:
        await ctx.send("[!] Usage: `!giveaway 1h 2x Prize Name`", delete_after=8)
        return
    winners_count = int(m.group(1))
    ends_at = int(time.time()) + sec
    gw_ping = discord.utils.get(ctx.guild.roles, name=CFG["roles"]["gw_ping"])

    emb = discord.Embed(
        title="✧ ━━ GIVEAWAY ━━ ✧",
        description=f"**Prize:** {prize}\n**Winners:** {winners_count}x\n**Host:** {ctx.author.mention}\n**Ends:** <t:{ends_at}:R>",
        color=discord.Color.gold(),
    )
    msg = await ctx.send(content=gw_ping.mention if gw_ping else None, embed=emb, view=GiveawayView())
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
        await ctx.send("[!] Giveaway not found.")
        return
    await finalize_giveaway(bot, row, reroll_only=True)


@bot.command()
@commands.has_permissions(manage_messages=True)
async def end(ctx, message_id: str):
    row = db.fetch_one("SELECT * FROM giveaways WHERE message_id=?", (message_id,))
    if not row:
        await ctx.send("[!] Giveaway not found.")
        return
    await finalize_giveaway(bot, row, reroll_only=False)


@bot.command()
@commands.has_permissions(manage_messages=True)
async def drop(ctx, *, prize: str):
    view = discord.ui.View(timeout=300)
    claimed = {"done": False}

    async def claim_cb(interaction: discord.Interaction):
        if claimed["done"]:
            await interaction.response.send_message("[!] Already claimed.", ephemeral=True)
            return
        claimed["done"] = True
        for item in view.children:
            item.disabled = True
        await interaction.message.edit(view=view)
        await interaction.response.send_message(f"★ Claimed **{prize}**!", ephemeral=True)
        await ctx.send(f"✧ Flash Drop claimed by {interaction.user.mention}: **{prize}**")

    btn = discord.ui.Button(label="✧ Claim Drop", style=discord.ButtonStyle.success)
    btn.callback = claim_cb
    view.add_item(btn)
    emb = discord.Embed(
        title="✧ ━━ FLASH DROP ━━ ✧",
        description=f"**Prize:** {prize}\nFirst click wins.",
        color=discord.Color.gold(),
    )
    await ctx.send(embed=emb, view=view)
    await ctx.message.delete()


class TradeModal(discord.ui.Modal, title="⇄ Post Trade Ad"):
    game = discord.ui.TextInput(label="Game (SAB or MM2)", placeholder="SAB", max_length=8)
    offering = discord.ui.TextInput(label="Offering", placeholder="Strawberry Elephant", max_length=120)
    wanting = discord.ui.TextInput(label="Wanting", placeholder="Harvester / Offers", max_length=120)
    ps_link = discord.ui.TextInput(label="Private Server Link (optional)", required=False, max_length=200)

    async def on_submit(self, interaction: discord.Interaction):
        game_val = self.game.value.strip().upper()
        if game_val not in ("SAB", "MM2"):
            await interaction.response.send_message("[!] Game must be SAB or MM2.", ephemeral=True)
            return

        now = time.time()
        if now - bot.trade_cooldowns.get(interaction.user.id, 0) < CFG["trade_cooldown_sec"]:
            await interaction.response.send_message("[!] Trade cooldown active.", ephemeral=True)
            return

        sig_hash = hashlib.sha256(f"{game_val}:{self.offering.value}:{self.wanting.value}".encode()).hexdigest()
        prev_hash, prev_ts = bot.last_trade_hashes.get(interaction.user.id, ("", 0))
        if sig_hash == prev_hash and now - prev_ts < 600:
            await interaction.response.send_message("[!] Duplicate trade ad blocked.", ephemeral=True)
            return

        ch_name = CFG["channels"]["sab_trading"] if game_val == "SAB" else CFG["channels"]["mm2_trading"]
        ch = discord.utils.get(interaction.guild.text_channels, name=ch_name)
        if not ch:
            await interaction.response.send_message(f"[!] Channel `{ch_name}` missing.", ephemeral=True)
            return

        bot.trade_cooldowns[interaction.user.id] = now
        bot.last_trade_hashes[interaction.user.id] = (sig_hash, now)

        trusted_role = discord.utils.get(interaction.guild.roles, name=CFG["roles"]["trusted"])
        is_trusted = 1 if (trusted_role and trusted_role in interaction.user.roles) else 0
        trade_id = f"tr_{int(now)}_{interaction.user.id}"
        expires_at = int(now) + int(CFG["trade_expiry_hours"]) * 3600

        emb = discord.Embed(
            title=f"⇄ ━━ {game_val} TRADE ━━ ⇄",
            description=(
                f"**Trader:** {interaction.user.mention} {'◆' if is_trusted else ''}\n"
                f"**Offering:** {self.offering.value}\n"
                f"**Wanting:** {self.wanting.value}\n"
                f"**Expires:** <t:{expires_at}:R>"
            ),
            color=discord.Color.purple() if game_val == "SAB" else discord.Color.red(),
        )
        msg = await ch.send(embed=emb, view=TradeView())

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
                payload["id"],
                payload["message_id"],
                payload["channel_id"],
                payload["user_id"],
                payload["username"],
                payload["trusted"],
                payload["game"],
                payload["offering"],
                payload["wanting"],
                payload["private_server_link"],
                payload["status"],
                payload["last_bump"],
                payload["created_at"],
                payload["expires_at"],
            ),
        )
        await interaction.response.send_message(f"[OK] Posted in <#{ch.id}>.", ephemeral=True)
        await bot.sync_api("trade", payload)


@bot.tree.command(name="trade", description="Open the SAB/MM2 trade ad builder")
async def slash_trade(interaction: discord.Interaction):
    await interaction.response.send_modal(TradeModal())


@bot.tree.command(name="vouch", description="Log a completed trade proof")
async def slash_vouch(interaction: discord.Interaction, user: discord.Member, item: str, proof: discord.Attachment):
    if user.id == interaction.user.id:
        await interaction.response.send_message("[!] Cannot vouch for yourself.", ephemeral=True)
        return
    if not proof.content_type or not proof.content_type.startswith("image/"):
        await interaction.response.send_message("[!] Proof must be an image.", ephemeral=True)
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
        emb = discord.Embed(
            title="✓ ━━ TRADE VOUCH ━━ ✓",
            description=f"**Trader:** {user.mention} (Total: **{total}**)\n**From:** {interaction.user.mention}\n**Item:** {item}",
            color=discord.Color.green(),
        )
        emb.set_image(url=proof.url)
        await proof_ch.send(embed=emb)

    await interaction.response.send_message(f"[OK] Vouch logged for {user.mention} ({total} total).", ephemeral=True)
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
        db.execute(
            "INSERT OR REPLACE INTO watchlist (user_id, reason, added_at) VALUES (?,?,?)",
            (str(user.id), reason, now),
        )
    db.execute(
        "INSERT INTO reports (reporter_id, target_id, reason, proof_url, status, created_at) VALUES (?,?,?,?,'open',?)",
        (str(interaction.user.id), str(user.id), reason, proof_url, now),
    )
    await bot.log_mod(
        interaction.guild,
        "SCAM REPORT",
        f"**Reporter:** {interaction.user.mention}\n**Target:** {user.mention}\n**Reason:** {reason}",
    )
    await interaction.response.send_message("[OK] Report sent to staff.", ephemeral=True)
    await bot.sync_api("report", {"reporter_id": str(interaction.user.id), "target_id": str(user.id), "reason": reason, "proof_url": proof_url})


if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing.")

bot.run(TOKEN)
