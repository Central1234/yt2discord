"""Optional Discord bot: post a link in a watched channel (or use /convert) and get the file back.

Enabled when DISCORD_BOT_TOKEN is set. Runs in its own thread next to the web UI.
"""
import asyncio
import logging
import os
import re
import threading

import discord
from discord import app_commands

import worker

log = logging.getLogger("yt2discord.bot")

TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
CHANNEL_IDS = {int(c) for c in re.split(r"[,\s]+", os.environ.get("BOT_CHANNEL_IDS", "")) if c.isdigit()}
DEFAULT_FORMAT = os.environ.get("BOT_DEFAULT_FORMAT", os.environ.get("DEFAULT_FORMAT", "mp3")).lower()
HOSTS = [h.strip().lower() for h in os.environ.get(
    "BOT_ALLOWED_HOSTS", "youtube.com,youtu.be,music.youtube.com,soundcloud.com,on.soundcloud.com").split(",") if h.strip()]

# channel id -> export target key: links posted there go straight to that folder (e.g. a YT Autopilot inbox)
ROUTES = {}
for _pair in re.split(r"[;,]\s*", os.environ.get("EXPORT_CHANNELS", "")):
    if "=" in _pair:
        _cid, _key = (x.strip() for x in _pair.split("=", 1))
        if _cid.isdigit() and _key.lower() in worker.EXPORT_TARGETS:
            ROUTES[int(_cid)] = _key.lower()
EXPORT_USERS = {int(u) for u in re.split(r"[,\s]+", os.environ.get("EXPORT_USER_IDS", "")) if u.isdigit()}
BUTTON_PREFIX = "y2d:x:"
BOOK_KEY = "__book"

URL_RE = re.compile(r"https?://[^\s<>]+")
RANGE_RE = re.compile(r"^((?:\d+:){0,2}\d+)-((?:\d+:){0,2}\d+)?$")
DONE = ("done", "failed")


def _allowed(url: str) -> bool:
    host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0].lower()
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def can_export(user, guild) -> bool:
    if user.id in EXPORT_USERS:
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(guild and perms and perms.manage_guild)


def export_view(job_id: str):
    job = worker.jobs.get(job_id) or {}
    book = worker.audiobook_ok(job)
    if not worker.EXPORT_TARGETS and not book:
        return None
    view = discord.ui.View(timeout=None)
    for t in list(worker.EXPORT_TARGETS.values())[:24]:
        emoji = "📚" if "lib" in t["key"] or "song" in t["label"].lower() else "🎬"
        view.add_item(discord.ui.Button(label=t["label"][:80], emoji=emoji, style=discord.ButtonStyle.secondary,
                                        custom_id=f"{BUTTON_PREFIX}{job_id}:{t['key']}"))
    if book:   # long videos (2h+ by default) can go to Emby as an audiobook
        view.add_item(discord.ui.Button(label="Save to Emby as audiobook", emoji="🎧", style=discord.ButtonStyle.primary,
                                        custom_id=f"{BUTTON_PREFIX}{job_id}:{BOOK_KEY}"))
    return view


def parse_message(text: str):
    """'<link> [format] [start-end]' -> (url, fmt, start, end) or None."""
    m = URL_RE.search(text)
    if not m:
        return None
    url = m.group(0).rstrip(">)")
    fmt, start, end = None, "", ""
    for word in text[m.end():].lower().split():
        if word in worker.FORMATS:
            fmt = word
        elif (r := RANGE_RE.match(word)):
            start, end = r.group(1), r.group(2) or ""
    return url, fmt, start, end


class Bot(discord.Client):
    def __init__(self, read_messages: bool):
        intents = discord.Intents.default()
        intents.message_content = read_messages
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        fmt_choices = [app_commands.Choice(name=f, value=f) for f in worker.FORMATS]
        target_choices = [app_commands.Choice(name=t["label"][:100], value=k) for k, t in worker.EXPORT_TARGETS.items()][:25]

        @self.tree.command(name="convert", description="Convert a YouTube/SoundCloud link to audio and post it here")
        @app_commands.describe(url="YouTube or SoundCloud link", format="Audio format (default mp3)",
                               start="Clip start, e.g. 0:30", end="Clip end, e.g. 1:45",
                               send_to="Also send a lossless copy here (e.g. a YT Autopilot inbox)")
        @app_commands.choices(format=fmt_choices, **({"send_to": target_choices} if target_choices else {}))
        async def convert(interaction: discord.Interaction, url: str,
                          format: app_commands.Choice[str] | None = None, start: str = "", end: str = "",
                          send_to: str | None = None):
            if send_to and not can_export(interaction.user, interaction.guild):
                await interaction.response.send_message("You need Manage Server (or be in EXPORT_USER_IDS) to use send_to.", ephemeral=True)
                return
            if not URL_RE.fullmatch(url.strip()):
                await interaction.response.send_message("That doesn't look like a link.", ephemeral=True)
                return
            await interaction.response.send_message(f"⏳ Working on <{url.strip()}>…")
            status_msg = await interaction.original_response()
            await self.run_job(interaction.channel, url.strip(), format.value if format else DEFAULT_FORMAT,
                               start, end, status_msg=status_msg, guild=interaction.guild,
                               export_to=[send_to] if send_to else None)

        @self.tree.command(name="cookies", description="Upload YouTube cookies (admins only). Leave the file empty to see the status")
        @app_commands.describe(file="cookies.txt or JSON export from youtube.com", test="Test YouTube after saving")
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.guild_only()
        async def cookies(interaction: discord.Interaction, file: discord.Attachment | None = None, test: bool = True):
            await interaction.response.defer(ephemeral=True, thinking=True)
            if file is None:
                st = worker.cookies_status()
                text = ("No cookies saved." if not st["present"] else
                        f"Cookies saved: {st['youtube_cookies']} YouTube cookies, "
                        f"{'signed in' if st['signed_in'] else 'not signed in'}.")
            else:
                if file.size > 25_000_000:
                    await interaction.followup.send("That file is over 25 MB, which is too big for a cookies export.", ephemeral=True)
                    return
                try:
                    st = worker.save_cookies((await file.read()).decode("utf-8", errors="replace"))
                except worker.JobError as e:
                    await interaction.followup.send(f"❌ {e}", ephemeral=True)
                    return
                text = "✅ Cookies saved" + ("" if st["signed_in"] else
                                             " — but no sign-in cookies found; export while signed in to YouTube")
            if test:
                result = await asyncio.to_thread(worker.test_youtube)
                text += f"\n{'✅' if result['ok'] else '❌'} {result['message']}"
            await interaction.followup.send(text, ephemeral=True)

        await self.tree.sync()

    async def on_ready(self):
        log.info("Discord bot logged in as %s (watching %s)", self.user,
                 ", ".join(map(str, CHANNEL_IDS)) or "mentions and DMs only")

    async def on_message(self, msg: discord.Message):
        if msg.author.bot:
            return
        parent = getattr(msg.channel, "parent_id", None)
        route = ROUTES.get(msg.channel.id) or ROUTES.get(parent)
        watched = route or msg.channel.id in CHANNEL_IDS or parent in CHANNEL_IDS
        mentioned = self.user in msg.mentions
        is_dm = isinstance(msg.channel, discord.DMChannel)
        if not (watched or mentioned or is_dm):
            return
        parsed = parse_message(msg.content)
        if not parsed:
            return
        url, fmt, start, end = parsed
        # In watched channels only react to supported hosts; mentions/DMs accept any link yt-dlp can handle.
        if watched and not (mentioned or is_dm) and not _allowed(url):
            return
        if route:
            if not can_export(msg.author, msg.guild):
                await msg.reply("⛔ Only admins can send tracks to the render queue.", mention_author=False)
                return
            await self.run_job(msg.channel, url, worker.EXPORT_FORMAT, start, end, source_msg=msg, guild=msg.guild,
                               export_to=[route], post=False)
            return
        await self.run_job(msg.channel, url, fmt or DEFAULT_FORMAT, start, end, source_msg=msg, guild=msg.guild)

    async def on_interaction(self, interaction: discord.Interaction):
        cid = (interaction.data or {}).get("custom_id", "") if interaction.type == discord.InteractionType.component else ""
        if not cid.startswith(BUTTON_PREFIX):
            return
        job_id, _, key = cid[len(BUTTON_PREFIX):].partition(":")
        if not can_export(interaction.user, interaction.guild):
            await interaction.response.send_message("⛔ Only admins can send tracks there.", ephemeral=True)
            return
        job = worker.jobs.get(job_id)
        if key == BOOK_KEY:
            await self.save_audiobook(interaction, job)
            return
        target = worker.EXPORT_TARGETS.get(key)
        if not job or not target:
            await interaction.response.send_message("That track or destination no longer exists. Post the link again.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            path = await asyncio.to_thread(worker.export, job, key)
            await interaction.followup.send(f"✅ Sent **{job.get('title')}** to {target['label']} as `{path.name}`", ephemeral=True)
            if interaction.message:
                await _react(interaction.message, "🎬")
        except worker.JobError as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)

    async def save_audiobook(self, interaction: discord.Interaction, job):
        if not job:
            await interaction.response.send_message("That video no longer exists. Post the link again.", ephemeral=True)
            return
        if job.get("audiobook"):
            await interaction.response.send_message(f"Already saved as an audiobook: `{job['audiobook']}`", ephemeral=True)
            return
        if job.get("_book_busy"):
            await interaction.response.send_message("Already being saved as an audiobook…", ephemeral=True)
            return
        job["_book_busy"] = True
        hours = float(job.get("duration") or 0) / 3600
        await interaction.response.send_message(
            f"🎧 Making the audiobook ({hours:.1f} h of audio, a few minutes)… I'll reply here when it's in Emby.",
            ephemeral=True)
        try:
            path = await asyncio.to_thread(worker.export_audiobook, job)
            text = (f"🎧 **{job.get('title')}** is in Emby's audiobooks as `{job['audiobook']}`"
                    + ("" if worker.EMBY_URL and worker.EMBY_API_KEY else " (it shows up at Emby's next library scan)"))
            if interaction.message:
                await interaction.message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                await _react(interaction.message, "🎧")
        except worker.JobError as e:
            if interaction.message:
                await interaction.message.reply(f"❌ Couldn't make the audiobook: {e}", mention_author=False)
        except Exception as e:  # noqa: BLE001
            log.exception("audiobook failed")
            if interaction.message:
                await interaction.message.reply(f"❌ Couldn't make the audiobook: {e}", mention_author=False)
        finally:
            job.pop("_book_busy", None)

    async def run_job(self, channel, url, fmt, start, end, source_msg=None, status_msg=None, guild=None,
                      export_to=None, post=True):
        loop = asyncio.get_running_loop()
        limit_mb = (guild.filesize_limit if guild else 10 * 1024 * 1024) / 1048576

        holder = {}

        async def send(path, content):
            kwargs = dict(content=content, allowed_mentions=discord.AllowedMentions.none())
            if path is not None:          # None: too big for Discord, the message carries a download link
                kwargs["file"] = discord.File(str(path))
            if (view := export_view(holder["id"])):
                kwargs["view"] = view
            if source_msg:
                await source_msg.reply(mention_author=False, **kwargs)
            else:
                await channel.send(**kwargs)

        def deliver(path, content):  # called from the worker thread
            asyncio.run_coroutine_threadsafe(send(path, content), loop).result(timeout=600)

        if source_msg:
            await _react(source_msg, "⏳")
        job = worker.submit(url, fmt, "", "", limit_mb, start, end, deliver=deliver, source="discord",
                            export_to=export_to, post=post)
        holder["id"] = job["id"]

        while job["status"] not in DONE:
            await asyncio.sleep(2)

        if source_msg:
            await _unreact(source_msg, "⏳", self.user)
            await _react(source_msg, "✅" if job["status"] == "done" else "❌")
            if job["status"] == "failed":
                await source_msg.reply(f"Couldn't convert that: {job['note']}", mention_author=False)
            elif not post and job.get("exports"):
                labels = ", ".join(worker.EXPORT_TARGETS[e["target"]]["label"] for e in job["exports"]
                                   if e["target"] in worker.EXPORT_TARGETS)
                await source_msg.reply(f"🎬 Sent **{job['title']}** to {labels}", mention_author=False,
                                       allowed_mentions=discord.AllowedMentions.none())
        if status_msg:
            text = f"✅ **{job['title']}**" if job["status"] == "done" else f"❌ {job['note']}"
            try:
                await status_msg.edit(content=text)
            except discord.HTTPException:
                pass


async def _react(msg, emoji):
    try:
        await msg.add_reaction(emoji)
    except discord.HTTPException:
        pass


async def _unreact(msg, emoji, user):
    try:
        await msg.remove_reaction(emoji, user)
    except discord.HTTPException:
        pass


def _run():
    want_read = os.environ.get("BOT_READ_MESSAGES", "true").lower() == "true"
    try:
        Bot(read_messages=want_read).run(TOKEN, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        log.warning("Message Content intent isn't enabled for this bot in the Discord Developer Portal. "
                    "Pasting links won't work, but /convert will. Enable it under Bot > Privileged Gateway Intents.")
        Bot(read_messages=False).run(TOKEN, log_handler=None)
    except discord.LoginFailure:
        log.error("DISCORD_BOT_TOKEN is invalid; bot disabled")


def start_bot():
    if not TOKEN:
        return
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=_run, daemon=True, name="discord-bot").start()
