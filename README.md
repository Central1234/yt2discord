# yt2discord

A self-hosted Discord bot that turns YouTube and SoundCloud links into audio files.

Post a link in a channel, and the bot replies with an MP3 (or another format you choose), sized to fit the server's upload limit.

```
https://youtu.be/dQw4w9WgXcQ
https://soundcloud.com/artist/track opus
https://youtu.be/dQw4w9WgXcQ m4a 1:10-2:30
/convert url:https://youtu.be/dQw4w9WgXcQ format:flac start:0:30 end:1:00
```

## Features

- **Paste and go**: links posted in watched channels are converted automatically. You can also @mention the bot in any channel, or DM it.
- **Slash command**: `/convert` takes a URL, a format, and optional start and end times
- **Formats**: mp3 (default), m4a, opus, ogg, wav, flac
- **Clips**: add `start-end` after the link, e.g. `0:30-1:45`
- **Fits the upload limit**: lossy formats are re-encoded at the highest bitrate that fits the server's limit, including Boost tiers
- **Status at a glance**: ⏳ while working, then a reply with the file and ✅, or ❌ with the reason
- **Optional web UI and API** for sending links from a browser, script or phone shortcut, posted through a webhook
- Runs as a single Docker container, with an Unraid template included

## Setting up the bot

### 1. Create the Discord application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**
2. Go to the **Bot** tab and click **Reset Token**. Copy the token and keep it private.
3. On the same tab, under **Privileged Gateway Intents**, turn on **Message Content Intent**.
   The bot needs this to read links in messages. Without it, only `/convert` will work.

### 2. Invite the bot to your server

1. Go to **OAuth2 → URL Generator**
2. Under Scopes, tick `bot` and `applications.commands`
3. Under Bot Permissions, tick:
   - View Channels
   - Send Messages
   - Attach Files
   - Add Reactions
   - Read Message History
4. Open the generated URL and pick your server

### 3. Choose channels to watch (optional)

In Discord, turn on **Settings → Advanced → Developer Mode**. Then right-click a channel and choose **Copy Channel ID**.
Put one or more IDs, separated by commas, in `BOT_CHANNEL_IDS`. Any YouTube or SoundCloud link posted in those channels (or in their threads) is converted.

Without any watched channels, the bot still responds to @mentions, DMs and `/convert`.

### 4. Run the container

**Docker Compose**

```yaml
services:
  yt2discord:
    image: ghcr.io/YOUR_GITHUB_USER/yt2discord:latest   # or build: .
    container_name: yt2discord
    environment:
      - DISCORD_BOT_TOKEN=your-bot-token
      - BOT_CHANNEL_IDS=123456789012345678
      - DEFAULT_FORMAT=mp3
    volumes:
      - ./config:/config
      - ./downloads:/downloads
      - POT_PROVIDER_URL=http://bgutil:4416
    ports:
      - "8085:8080"   # only needed for the web UI
    restart: unless-stopped

  bgutil:   # YouTube token provider, see below
    image: brainicism/bgutil-ytdlp-pot-provider:latest
    init: true
    restart: unless-stopped
```

**Docker CLI**

```
docker run -d --name yt2discord \
  -e DISCORD_BOT_TOKEN=your-bot-token \
  -e BOT_CHANNEL_IDS=123456789012345678 \
  -v ./config:/config -v ./downloads:/downloads \
  -p 8085:8080 --restart unless-stopped \
  ghcr.io/YOUR_GITHUB_USER/yt2discord:latest
```

**Unraid**

1. Edit the `<Repository>` line in `unraid/yt2discord.xml` to point at your image
2. Copy the file to `/boot/config/plugins/dockerMan/templates-user/`
3. In the Docker tab, click **Add Container**, choose **yt2discord**, and fill in the bot token and channel IDs

Check the logs for `Discord bot logged in as …` to confirm it's connected. Slash commands can take a minute to appear the first time.

## Using the bot

| Message | Result |
|---|---|
| `<link>` | Audio in the default format |
| `<link> opus` | Audio in the chosen format |
| `<link> 0:30-1:45` | Only that section of the track |
| `<link> mp3 1:00-` | From 1:00 to the end |
| `@yt2discord <link>` | Works in any channel, and with any site yt-dlp supports |
| `/convert` | Slash command with fields for the link, format, start and end |
| `/cookies` | Admins: upload YouTube cookies and test access (see below) |

In watched channels, the bot only picks up links from the sites in `BOT_ALLOWED_HOSTS`, so other links don't trigger it.

## Sending tracks to other apps (e.g. a render pipeline)

yt2discord can drop a **full-length, lossless** copy of a track into folders you choose, for example the inbox of a video-rendering bot or a song library.
These copies skip Discord's size limit and aren't re-compressed.

Define the folders (mounted into the container) with `EXPORT_TARGETS`, as `key|Label|/path` entries separated by `;`:

```
EXPORT_TARGETS=main|Main channel|/export/main/inbox;second|Second channel|/export/second/inbox;library|Song library|/export/songs
```

Then send tracks there in any of these ways:
- **Buttons:** every file the bot posts gets a button for each target. Press one to send that track.
- **Route channels:** `EXPORT_CHANNELS=<channel id>=<key>` (several separated by `;`). Links posted in those channels go straight to the target without being posted in Discord, and the bot replies "🎬 Sent … to …".
- **`/convert send_to:`** posts the file and also sends a copy
- **Web UI / API:** the *Send a lossless copy to* option, the → buttons on finished jobs, or `"send_to": "main", "post": false` in `POST /api/jobs`

Notes:
- Files are written as `.<name>.part` and renamed once complete, so folder watchers never see half-written files
- Exported files are tagged with TITLE, ARTIST, ALBUM, PUBLISHER (the uploading channel, often the label), SOURCE_URL and DATE, so the receiving app can fill in titles and credits
- Sending the same track to the same target twice is blocked, to avoid duplicates
- Only members with **Manage Server**, or users listed in `EXPORT_USER_IDS`, can send tracks to targets
- Downloads are cached for `CACHE_HOURS` (default 24), so pressing a button later doesn't download the track again

## Configuration

| Variable | Default | Description |
|---|---|---|
| `DISCORD_BOT_TOKEN` | | Bot token. Leave it empty to run without the bot. |
| `BOT_CHANNEL_IDS` | | Comma-separated channel IDs to watch for links |
| `BOT_ALLOWED_HOSTS` | `youtube.com,youtu.be,music.youtube.com,soundcloud.com,on.soundcloud.com` | Sites that trigger conversion in watched channels |
| `BOT_READ_MESSAGES` | `true` | Set to `false` to use only `/convert`, without the Message Content intent |
| `DEFAULT_FORMAT` | `mp3` | One of mp3, m4a, opus, ogg, wav, flac |
| `DISCORD_WEBHOOK_URL` | | Default webhook for the web UI and API |
| `MAX_UPLOAD_MB` | `10` | Size limit for webhook uploads. The bot detects each server's limit by itself. |
| `PUBLIC_URL` | | How Discord users reach this web UI (e.g. `http://192.168.8.126:8085`). Audio too long to fit Discord at a decent quality (hours-long mixes) is kept at full quality and posted as a download link starting with this. |
| `MIN_KBPS` | `96` | Lowest bitrate worth squeezing into Discord; below this the file goes out as a link instead. |
| `FILE_HOURS` | `72` | How long those download links keep working. |
| `JOB_TIMEOUT_HOURS` | `12` | Longest any single download or conversion step may run. |
| `AUDIOBOOK_DIR` | | Folder (mounted from your Emby/Jellyfin/Audiobookshelf audiobook library) where long videos can be saved as `.m4b` audiobooks with YouTube's chapters and the thumbnail as cover. Turns on a "Save to Emby as audiobook" button. |
| `AUDIOBOOK_MIN_HOURS` | `2` | Videos at least this long get the audiobook button. |
| `AUDIOBOOK_KBPS` | `128` | AAC bitrate for audiobooks. |
| `EMBY_URL` / `EMBY_API_KEY` | | Optional: refresh Emby's library as soon as an audiobook is saved. |
| `API_TOKEN` | | If set, the web UI and API require `Authorization: Bearer <token>` |
| `KEEP_FILES` | `false` | Keep a copy of each converted file in `/downloads` |
| `AUTO_UPDATE_YTDLP` | `true` | Update yt-dlp each time the container starts |
| `YTDLP_CHANNEL` | `nightly` | `nightly` gets YouTube fixes fastest; `stable` for the release channel |
| `POT_PROVIDER_URL` | | URL of a bgutil PO token provider, e.g. `http://bgutil:4416` |
| `EXPORT_TARGETS` | | Folders to send lossless copies to: `key|Label|/path;…` |
| `EXPORT_CHANNELS` | | Route channels: `channelid=key;…` |
| `EXPORT_USER_IDS` | | Users allowed to send tracks to targets (besides Manage Server members) |
| `EXPORT_FORMAT` | `flac` | `flac`, `wav` or `mp3` (320 kbps) |
| `CACHE_HOURS` | `24` | How long downloads are kept for later sending |
| `YT_FALLBACK_CLIENTS` | `tv_simply;web_safari;mweb;tv;web_embedded;android_vr` | YouTube clients tried in turn after a 403 |
| `YTDLP_EXTRA_ARGS` | | Extra yt-dlp arguments, e.g. `--extractor-args youtube:player_client=default` |
| `PUID` / `PGID` | `99` / `100` | User and group IDs that own the files |

## Web UI and API (optional)

The web UI is on port 8080 inside the container. Paste a link, pick a format, and the file is posted to the webhook in `DISCORD_WEBHOOK_URL`, or to a webhook you enter in the UI.
To create a webhook, open the channel's settings and go to **Integrations → Webhooks → New Webhook → Copy Webhook URL**.

```
curl -X POST http://localhost:8085/api/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/dQw4w9WgXcQ","format":"mp3","start":"0:30","end":"1:45"}'
```

The optional fields are `webhook`, `message` and `max_mb`. `GET /api/jobs` lists recent jobs.

## Building the image

The workflow in `.github/workflows/docker.yml` builds the image for amd64 and arm64 and pushes it to `ghcr.io/<owner>/<repo>:latest`.
It runs on every push to `main` and again once a week, so the image keeps up with ffmpeg updates.
GHCR packages start out private. To let Docker pull the image without logging in, open the package's settings and set its visibility to Public.

To build locally instead, run `docker build -t yt2discord .`.

## PO token provider (recommended for YouTube)

YouTube now asks for "proof of origin" tokens before it serves audio. Without them, downloads often fail with `HTTP Error 403`.
The included `docker-compose.yml` runs [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) next to the bot to generate those tokens. The bot uses it when `POT_PROVIDER_URL` is set (`http://bgutil:4416` in the compose file).
If you run the provider elsewhere, point `POT_PROVIDER_URL` at it.

## YouTube cookies (if YouTube still blocks downloads)

YouTube sometimes stops serving streams to an address it thinks is a bot. You'll see `403` or `No video formats found`.
Cookies from a signed-in session usually fix this.

**1. Export the cookies (on a computer)**
1. Allow the extension in private windows (Chrome: `chrome://extensions` → Details → *Allow in Incognito*; Firefox: *Run in Private Windows*), then open a private window and sign in to YouTube. A spare Google account is safest.
   In the same tab, go to `youtube.com/robots.txt` so nothing else on YouTube is open
2. Use the "Get cookies.txt LOCALLY" extension to export cookies for youtube.com. Netscape or JSON format both work.
3. Close the private window straight away, without signing out. If that session stays open in a browser, YouTube "rotates" the cookies and they stop working

**2. Give them to the bot, using whichever is easiest**
- **Discord:** run `/cookies` and attach the file. Only members with Manage Server can use it, and the reply is visible only to you. The bot saves the file and tests YouTube straight away. Run `/cookies` with no file to see the current status.
- **Web UI:** paste the file or upload it in the *YouTube cookies* card, then tap **Test YouTube**
- **Manually:** save it as `/config/cookies.txt`

No restart is needed. The bot saves back the cookies YouTube refreshes during downloads, so the session stays current. Cookies expire eventually, so upload a fresh set if downloads start failing again.

## Troubleshooting

- **The bot doesn't respond to links**: check that Message Content Intent is turned on and that the channel ID is in `BOT_CHANNEL_IDS`. Also make sure the bot can see the channel.
- **`/convert` doesn't appear**: re-invite the bot with the `applications.commands` scope, then restart the Discord app.
- **Downloads fail with 403**: restart the container so it pulls the latest yt-dlp. The log's first line shows the yt-dlp and Deno versions. If 403s continue, add cookies (see above).
- **"Too long to fit the limit"**: at 10 MB, lossy formats cover about 40 minutes. WAV and FLAC can't be compressed further, so for longer audio use a clip or a lossy format.

## License

GPL-3.0. See [LICENSE](LICENSE).
