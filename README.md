# ytch-bridge

Watch curated YouTube "TV channels" as Live TV in Jellyfin, with a real program guide.

Two channel sources:

- **`SOURCE=channelsurfer` (default)**: [channelsurfer.tv](https://channelsurfer.tv)'s channels, airing **exactly what the website airs, at the same moment**. The site's schedule is deterministic (each channel loops its playlist in order from a fixed start time), so the bridge reproduces it and can fill the guide with real titles, creators and years as far ahead as you like.
- **`SOURCE=ytch`**: mirrors [YTCH](https://ytch.tv)'s live schedule, so channels match ytch.tv exactly. YTCH only decides about an hour ahead, so the guide shows real titles for roughly the next hour, then placeholders.

What you get either way:

- **M3U playlist** of all channels, numbered like the source site.
- **XMLTV guide** with titles, creators and thumbnails.
- **Live**: tuning in drops you into whatever is airing at that moment.
- **On demand only**: nothing streams unless someone is watching. The last 2 channels you left keep running for 90 s so flipping back is instant; everything else stops right away.
- **No downloads**: video streams from YouTube through ffmpeg to Jellyfin. Disk use is a few MB of cache.
- **Fast channel flipping**: stream URLs are cached for hours (and across restarts), and channels near the ones you watch are resolved ahead of time.

## How it works

**Schedule.** With `channelsurfer`, the bridge reads the channel lineup the website itself uses. The site ships it inside one of its JavaScript files, whose name changes with each site update, so the bridge finds it automatically. Every channel loops its playlist in order, starting at midnight UTC on 1 Jan 2026 (the same formula as the site's code), so what's on now, and the whole guide, follows directly from the lineup.

- Every 10 minutes the bridge checks the site's tiny `channels-meta.json` version file, and downloads the lineup again when it changed (and at least every 2 hours). When the site updates its playlists, the bridge follows within minutes, staying in sync with the website.
- If the site's code can't be read, the bridge falls back to `/channels.json` with the same formula. That file can be out of date, so the timing may then differ from the website; `/status` shows which one is in use (`lineup.origin`).
- The lineup is cached in `/data`, so restarts don't need the site.
- Unplayable videos (deleted, private) are skipped, and the channel moves to the next video.

With `ytch`, the bridge mirrors YTCH's rolling schedule from `https://ytch.tv/lists/list.json`, where every video has an absolute start time and a duration.

**Playback.** When you tune in, the bridge:

1. finds the video airing now and how far into it the channel is,
2. gets a direct stream URL with yt-dlp (or uses the cached one). It prefers YouTube's 360p single-file format, which opens about twice as fast as separate video and audio streams, and falls back to ≤480p,
3. starts ffmpeg at that offset and sends a 480p H.264/AAC MPEG-TS stream to Jellyfin,
4. rolls straight into the next scheduled video when one ends, with continuous timestamps, so the player sees one unbroken channel.

If a video won't play (deleted, age-restricted, region-locked), the bridge skips to the next one. If the schedule runs out (for example, if YTCH is down), it shows a "We'll be right back" card and keeps retrying.

## Install

Every push to `main` builds the image with GitHub Actions and publishes it as `ghcr.io/ajakate/ytch-bridge:latest`. Each build is also tagged with its short commit SHA, so you can pin or roll back to a specific build.

1. **One-time login (private repo only).** The image is private while the repo is.
   - Create a GitHub personal access token (classic) with only the `read:packages` scope.
   - On the server, run:
     ```bash
     echo <token> | docker login ghcr.io -u ajakate --password-stdin
     ```
2. Add the service from `docker-compose.yml` to your compose file. Set `BASE_URL` to your server's LAN IP.
3. Start it:
   ```bash
   docker compose pull ytch-bridge && docker compose up -d ytch-bridge
   docker logs -f ytch-bridge
   ```
4. Check that it works: open `http://<server-ip>:8089/` in a browser, then `/playlist.m3u` and `/epg.xml`.

### Updating after a change

Wait for the **Build and publish Docker image** run to go green under the repo's **Actions** tab (a few minutes), then run:

```bash
docker compose pull ytch-bridge && docker compose up -d ytch-bridge
```

To roll back, change the image tag in your compose file to an older build's `sha-xxxxxxx` tag.

### Building locally instead

```bash
docker build -t ytch-bridge . && docker run --rm -p 8089:8089 -v $PWD/data:/data ytch-bridge
```

## Jellyfin setup

1. **Dashboard → Live TV → Tuner Devices → Add (+)**
   - Tuner type: **M3U Tuner**
   - File or URL: `http://<server-ip>:8089/playlist.m3u`
   - If you see **Allow stream sharing**, turn it on.
   - If you see **Read input at native frame rate**, turn it off. The bridge already paces the stream, and this setting slows tune-in.
2. **Dashboard → Live TV → TV Guide Data Providers → Add → XMLTV**
   - File or URL: `http://<server-ip>:8089/epg.xml`
   - Enable it for all tuners/channels.
3. **Make the guide refresh more often.** Jellyfin refreshes guide data once a day by default.
   - With `channelsurfer`, the guide covers 6 hours (`GUIDE_HOURS`), so set **Dashboard → Scheduled Tasks → Refresh Guide** to **every 1–2 hours**. That also picks up playlist changes on the site.
   - With `ytch`, YTCH only decides about an hour ahead, so set it to **every 30 minutes to 1 hour**. Beyond that the guide shows "More <channel>" placeholder blocks.
4. Run **Refresh Guide** once by hand. The channels then show up under **Live TV**.

Clients (Google TV, Roku, web) get a standard H.264 + AAC stream, so Jellyfin only has to repackage it, not re-encode.

## Settings (environment variables)

### How to set them

Settings go in the `environment:` list of the `ytch-bridge` service in your compose file, one `NAME=value` per line:

```yaml
services:
  ytch-bridge:
    image: ghcr.io/ajakate/ytch-bridge:latest
    environment:
      - TZ=America/Chicago
      - BASE_URL=http://192.168.1.50:8089
      - GUIDE_HOURS=6
      - ENCODER=vaapi
      - WARM_MODE=all
```

Anything you leave out uses its default. After changing a setting, apply it with:

```bash
docker-compose up -d ytch-bridge     # or: docker compose up -d ytch-bridge
```

Then check `http://<server-ip>:8089/status` or `docker logs ytch-bridge` to confirm.

### Channel source and guide

| Variable | Default | Options | What it does |
|---|---|---|---|
| `SOURCE` | `channelsurfer` | `channelsurfer`, `ytch` | Where channels come from. `channelsurfer`: channelsurfer.tv's lineup, airing exactly what the website airs, with a full guide. `ytch`: mirror ytch.tv live (guide only knows about the next hour) |
| `GUIDE_HOURS` | `6` | hours, e.g. `4`, `6`, `12`, `24` | How far ahead the guide goes (`channelsurfer`). More hours means a bigger guide that Jellyfin loads more slowly: about 1,300 entries for 6 h, 2,600 for 12 h, 5,200 for 24 h across 49 channels. Set Jellyfin's **Refresh Guide** task to run well within this (every 1–2 h for 6 h) |
| `CHANNELSURFER_CHECK_MINUTES` | `10` | minutes | How often to check channelsurfer.tv's small version file; the lineup is downloaded again only when it changed |
| `CHANNELSURFER_REFRESH_HOURS` | `2` | hours | Download the lineup again at least this often, even if the version didn't change |
| `CHANNELSURFER_SITE` | `https://channelsurfer.tv` | URL | Site to read the lineup from (no need to change) |
| `EPG_FILL_HOURS` | `12` | hours | `ytch` only: how far ahead to pad the guide with "More …" placeholder blocks after YTCH's known schedule |
| `LIST_REFRESH_SECONDS` | `600` | seconds | How often the background loop refreshes the schedule (both sources) and looks up guide titles for `ytch` |
| `YTCH_LIST_URL` | `https://ytch.tv/lists/list.json` | URL | `ytch` only: where YTCH's schedule is read from (no need to change) |

### Network

| Variable | Default | Options | What it does |
|---|---|---|---|
| `BASE_URL` | (from the request) | URL, e.g. `http://192.168.1.50:8089` | Address written into the M3U channel links. Must be an address Jellyfin can reach, and should match the playlist URL you gave Jellyfin |
| `PORT` | `8089` | port number | Port the bridge listens on inside the container. If you change it, change the `ports:` mapping too |
| `TZ` | (UTC) | time zone, e.g. `America/Chicago` | Time zone for log timestamps. The guide itself is always correct regardless |

### Video output

| Variable | Default | Options | What it does |
|---|---|---|---|
| `ENCODER` | `libx264` | `libx264`, `vaapi` | `libx264` encodes on the CPU. `vaapi` uses the GPU (Intel Quick Sync), which is far lighter on the CPU; needs `devices: - /dev/dri:/dev/dri`. If hardware encoding doesn't work, the bridge falls back to `libx264` automatically (see below) |
| `WIDTH` / `HEIGHT` | `854` / `480` | pixels, e.g. `640` / `360` | Output picture size. Every video is fitted to it with black bars as needed |
| `FPS` | `30` | frames per second | Output frame rate |
| `VIDEO_BITRATE` | `1500k` | e.g. `1000k`, `2500k` | Video bitrate for `libx264`, and for `vaapi` in `vbr` mode |
| `AUDIO_BITRATE` | `128k` | e.g. `96k`, `192k` | Audio bitrate (AAC stereo) |
| `X264_PRESET` | `veryfast` | `ultrafast`, `superfast`, `veryfast`, `faster`, `fast` | `libx264` speed/quality trade-off. Faster presets use less CPU and look slightly blockier |
| `BURST_SECONDS` | `4` | seconds | How far ahead of the player the stream is kept. Sent as fast as possible on tune-in and topped up after each video change, so playback never runs dry |
| `SLATE_FONT` | DejaVu Sans Bold | path to a `.ttf` | Font for the "We'll be right back" / "Technical difficulties" cards |

### Hardware encoding (`ENCODER=vaapi`)

| Variable | Default | Options | What it does |
|---|---|---|---|
| `VAAPI_DEVICE` | `/dev/dri/renderD128` | device path | GPU device to use |
| `VAAPI_LOW_POWER` | `auto` | `auto`, `0`, `1` | Intel's low-power encoder mode. `auto` lets the startup test pick |
| `VAAPI_RC` | `auto` | `auto`, `vbr`, `cqp` | Rate control. `vbr` targets `VIDEO_BITRATE`; `cqp` encodes at a fixed quality (`VAAPI_QP`) and works on Intel low-power encoders without extra firmware. `auto` tries `vbr`, then `cqp` |
| `VAAPI_QP` | `26` | `18`–`36` (lower = better quality, bigger stream) | Quality level for `cqp` |
| `LIBVA_DRIVER_NAME` | (auto) | `iHD`, `i965` | Force a specific Intel driver. Usually leave unset; `i965` can crash on current systems |

### Channel switching speed

| Variable | Default | Options | What it does |
|---|---|---|---|
| `WARM_MODE` | `nearby` | `nearby`, `all`, `none` | Which channels get their stream links looked up ahead of time (see "Warming" below) |
| `WARM_RADIUS` | `2` | number of channels | `nearby`: how many channels either side of a watched channel to keep warm |
| `WARM_RECENT_HOURS` | `3` | hours | `nearby`: how long a channel you watched counts as "recent" |
| `WARM_NICE` | `15` | `0` (normal) – `19` (lowest) | CPU priority of background warming lookups |
| `NEXT_NICE` | `5` | `0` – `19` | CPU priority of looking up the next video on a channel someone is watching |
| `IDLE_GRACE_SECONDS` | `90` | seconds | How long a channel keeps running after its last viewer leaves, so flipping back is instant |
| `MAX_IDLE_CHANNELS` | `2` | number | How many channels with no viewers may keep running at once. Older idle ones stop right away. Each one that keeps running costs CPU and about 0.7 GB/hour of download |

### YouTube

| Variable | Default | Options | What it does |
|---|---|---|---|
| `YT_FORMAT` | `18/bv*[height<=480][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=480]+ba/b[height<=480]/b` | yt-dlp format selector | Which YouTube stream to use. The default prefers format 18 (360p, video and audio in one file: fastest to open), then ≤480p |
| `YTDLP_PLAYER_CLIENT` | (yt-dlp's default) | comma-separated clients, e.g. `tv`, `tv,web_safari` | Which YouTube clients yt-dlp asks for streams. A single client can make lookups faster |
| `YTDLP_FALLBACK_CLIENT` | `web_safari` | a yt-dlp client name, or empty to disable | Client used when a lookup fails or YouTube refuses a link (HTTP 403). A refused video is retried with a fresh link, then with this client, before being skipped |
| `YTDLP_COOKIES` | (none) | path inside the container, e.g. `/data/cookies.txt` | A YouTube cookies.txt, if YouTube starts asking to "confirm you're not a bot" |

### Maintenance

| Variable | Default | Options | What it does |
|---|---|---|---|
| `AUTO_UPDATE` | `1` | `1`, `0` | Update yt-dlp on start and once a day when nothing is playing (the container restarts itself if it changed) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` | How much goes into `docker logs` |
| `DATA_DIR` | `/data` | path inside the container | Where caches are kept (lineup, stream links, titles, recent channels). Keep it on the mounted volume |

### Warming (fast channel switching)

Getting a stream URL from YouTube takes about 4–5 seconds. That's most of a cold tune-in. Cached URLs stay valid for hours and are saved in `/data/links.json`, so they survive restarts and updates, and a cached channel starts in about 1–2 seconds.

- `nearby` (default): every 45 s, the bridge resolves "now playing" for any channel you're watching or watched in the last 3 hours, plus 2 channels either side. Flipping up and down is usually instant.
- `all`: does the same for every channel. Every channel tunes fast once warmed, but it means near-constant YouTube lookups. Each lookup runs yt-dlp's JavaScript challenge solver, which is real CPU work: on a 2-core CPU (like an i3-6100T) this competes with the streams you're watching, and constant lookups can also get a home IP rate-limited. Use `nearby` on small machines.
- `none`: only resolves on tune-in.

Background lookups run one at a time at low CPU priority (`WARM_NICE`, default 15), so they yield to ffmpeg and Jellyfin.

For each warmed channel, both the video on now and the one on next are resolved, so a warmed channel stays fast across video changes. While you watch a channel, its next two videos are always resolved ahead of time, so moving from one video to the next has no lookup delay.

If a lookup fails for a reason another YouTube client might get around (for example "Requested format is not available"), it is retried once with `YTDLP_FALLBACK_CLIENT`. Private and removed videos are skipped right away.

### Using Quick Sync (ENCODER=vaapi)

The i3-6100T's HD 530 graphics can encode H.264 in hardware, which cuts CPU use a lot. To try it:

1. Uncomment the `devices:` lines in the compose file.
2. Set `ENCODER=vaapi`.
3. Check it with `docker exec ytch-bridge vainfo | grep -i h264`:
   - `VAEntrypointEncSlice` means the normal mode works as is.
   - `VAEntrypointEncSliceLP` only means the chip has just the low-power mode with this driver. The startup test handles this. (`LIBVA_DRIVER_NAME=i965` selects Intel's older driver, but on current systems it can crash, so leave it unset unless you've checked it works.)

You can usually just set `ENCODER=vaapi`: on startup the bridge tries normal and low-power mode, with bitrate control and then fixed quality, using a 2-second test encode for each, and keeps the first that works. The log says either `hardware encoding (VA-API) works`, or `hardware encoding failed, falling back to libx264` with the reason, so a bad setting can't leave you with black channels.

## Checking on it

`http://<server-ip>:8089/status` shows active channels, viewer counts, what's playing, cache hits and misses, which channels are being warmed, and the system load. The `first video sent … after tune-in` log line also shows the load: if it's above the number of CPUs, the machine is overloaded and everything will start slowly.

## Troubleshooting

- **"Sign in to confirm you're not a bot" in the logs.** YouTube is throttling your IP. Export your YouTube cookies to a `cookies.txt` file, mount it into the container, and set `YTDLP_COOKIES=/data/cookies.txt`. Also set `WARM_MODE=nearby` or `none`.
- **Lots of videos failing at once.** yt-dlp is probably out of date. Run `docker restart ytch-bridge` (it updates on start).
- **YTCH changed something.** If `/status` shows `channels: 0`, YTCH may have moved `list.json` or changed how video IDs are scrambled. The schedule cache in `/data` keeps the last schedule, but it will run out after about 2 hours.

## A note on creators

Like YTCH itself, this plays videos without YouTube's ads, so creators don't earn from these views. Consider supporting the ones you end up liking.
