# yt2discord

Turn YouTube and SoundCloud links into audio files and post them to Discord.

- **Web UI**: paste a link, pick a format, and it's posted to your channel through a webhook
- **Discord bot** (optional): paste a link in a watched channel, @mention the bot, DM it, or use `/convert`. The file is posted back in the same channel.
- **Formats**: mp3 (default), m4a, opus, ogg, wav, flac
- **Fits Discord's limit**: lossy formats are re-encoded at whatever bitrate fits (10 MB by default). With the bot, it picks up the server's Boost limit automatically.
- **Clips**: optional start/end, e.g. `0:30` to `1:45`

## 1. Build the image

Push this folder to a GitHub repo (e.g. `Central1234/yt2discord`). The included workflow builds
`ghcr.io/<owner>/yt2discord:latest` for amd64 and arm64 on every push, and rebuilds it weekly.
After the first build, open the package's settings on GitHub and set its visibility to **Public** so Unraid can pull it without logging in.

Or build it on the Unraid box: `docker build -t yt2discord .` and set the template's Repository to `yt2discord`.

## 2. Install on Unraid

1. Copy `unraid/yt2discord.xml` to `/boot/config/plugins/dockerMan/templates-user/my-yt2discord.xml`
   (if your repo name isn't `Central1234/yt2discord`, change the `<Repository>` line first)
2. Docker tab → **Add Container** → choose **yt2discord** from the template dropdown
3. Fill in the webhook and/or bot token and click Apply. The web UI is on port 8085.

## 3. Discord setup

**Webhook (for the web UI):** Channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL.

**Bot (for posting links in Discord):**
1. Go to https://discord.com/developers/applications → New Application → **Bot** → Reset Token, and copy the token into `DISCORD_BOT_TOKEN`
2. On the same page, turn on **Message Content Intent**. Without it, only `/convert` works.
3. OAuth2 → URL Generator: tick the `bot` and `applications.commands` scopes, plus the Send Messages, Attach Files, Add Reactions and Read Message History permissions. Open the URL to invite the bot.
4. To watch channels, turn on Developer Mode in Discord, right-click a channel → Copy Channel ID, and add it to `BOT_CHANNEL_IDS` (comma-separated)

Using the bot:
```
https://youtu.be/abc123                     → mp3
https://soundcloud.com/artist/track opus    → opus
https://youtu.be/abc123 m4a 1:10-2:30       → m4a clip
/convert url:… format:flac start:0:30
```
The bot reacts ⏳ while it works, then replies with the file and adds ✅, or ❌ with the reason.
In watched channels it only picks up YouTube/SoundCloud links (change this with `BOT_ALLOWED_HOSTS`). When you @mention or DM it, any link yt-dlp supports will work.

## Settings

| Variable | Default | |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | | Default webhook for the web UI/API |
| `DISCORD_BOT_TOKEN` | | Enables the bot |
| `BOT_CHANNEL_IDS` | | Channels where links are converted automatically |
| `BOT_ALLOWED_HOSTS` | youtube.com, youtu.be, music.youtube.com, soundcloud.com, on.soundcloud.com | |
| `MAX_UPLOAD_MB` | 10 | Webhook/web UI limit: 10 normally, 50 at Boost level 2, 100 at level 3 |
| `DEFAULT_FORMAT` | mp3 | |
| `KEEP_FILES` | false | Keep a copy of each file in `/downloads` |
| `API_TOKEN` | | Locks the UI/API behind a bearer token |
| `AUTO_UPDATE_YTDLP` | true | Updates yt-dlp on every container start |
| `PUID` / `PGID` | 99 / 100 | |

## API

```
curl -X POST http://unraid:8085/api/jobs -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/abc123","format":"mp3","start":"0:30","end":"1:45"}'
```
Optional fields are `webhook`, `message` and `max_mb`. If `API_TOKEN` is set, add `-H 'Authorization: Bearer TOKEN'`.
This works well with an iOS Shortcut on the share sheet.

## Notes

- If downloads start failing, restart the container so it pulls the latest yt-dlp.
- WAV and FLAC are lossless, so they can't be shrunk. Anything longer than about a minute of WAV will go over 10 MB.
- Lossy formats are limited to 32 kbps at the lowest. At 10 MB, that covers roughly 40 minutes; for anything longer, use start/end.
