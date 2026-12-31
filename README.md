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
   - With `channelsurfer`, the guide covers 12 hours (`GUIDE_HOURS`), so set **Dashboard → Scheduled Tasks → Refresh Guide** to **every 2–4 hours**. That also picks up playlist changes on the site.
   - With `ytch`, YTCH only decides about an hour ahead, so set it to **every 30 minutes to 1 hour**. Beyond that the guide shows "More <channel>" placeholder blocks.
4. Run **Refresh Guide** once by hand. The channels then show up under **Live TV**.

Clients (Google TV, Roku, web) get a standard H.264 + AAC stream, so Jellyfin only has to repackage it, not re-encode.

## Settings (environment variables)

| Variable | Default | What it does |
|---|---|---|
| `SOURCE` | `channelsurfer` | `channelsurfer` (full 24 h guide, own schedule) or `ytch` (mirror ytch.tv live) |
| `GUIDE_HOURS` | `12` | How far ahead the guide goes (channelsurfer). 12 h is about 2,600 entries across 49 channels; 24 h is about 5,200 and makes Jellyfin's guide slower to load |
| `CHANNELSURFER_CHECK_MINUTES` | `10` | How often to check the site's version file for lineup changes |
| `CHANNELSURFER_REFRESH_HOURS` | `2` | Re-download the lineup at least this often, even with no version change |
| `BASE_URL` | from request | Address put in the M3U links, e.g. `http://192.168.1.50:8089` |
| `ENCODER` | `libx264` | `libx264` (CPU) or `vaapi` (Intel Quick Sync, needs `/dev/dri`) |
| `WIDTH` / `HEIGHT` / `FPS` | `854` / `480` / `30` | Output size. Every video is fitted to this with black bars as needed |
| `VIDEO_BITRATE` / `AUDIO_BITRATE` | `1500k` / `128k` | Stream bitrates (about 0.75 GB per hour of watching) |
| `VAAPI_LOW_POWER` | `auto` | Intel low-power encoder mode: `auto` (the startup test picks), `0` or `1` |
| `VAAPI_RC` / `VAAPI_QP` | `auto` / `26` | Rate control: `vbr` (uses `VIDEO_BITRATE`) or `cqp` (fixed quality `VAAPI_QP`; works on Intel low-power encoders without HuC firmware). `auto` tries vbr, then cqp |
| `X264_PRESET` | `veryfast` | Use `superfast` or `ultrafast` if CPU is tight |
| `WARM_MODE` | `nearby` | `nearby`, `all` or `none` (see below) |
| `WARM_RADIUS` | `2` | How many channels either side of a watched channel to pre-resolve |
| `WARM_RECENT_HOURS` | `3` | How long a watched channel counts as "recent" for warming |
| `WARM_NICE` / `NEXT_NICE` | `15` / `5` | CPU priority of background warming / of the next-video lookup on a watched channel (0 = normal, 19 = lowest) |
| `IDLE_GRACE_SECONDS` | `90` | How long a channel keeps running after the last viewer leaves, so flipping back is instant |
| `MAX_IDLE_CHANNELS` | `2` | How many channels with no viewers may keep running at once. Older ones stop right away, so channel surfing doesn't pile up streams |
| `BURST_SECONDS` | `4` | Seconds of video sent as fast as possible on tune-in, to fill the player's buffer |
| `EPG_FILL_HOURS` | `12` | How far ahead to pad the guide with placeholder blocks |
| `YT_FORMAT` | `18/…` | yt-dlp format selector. The default prefers format 18 (360p, one file, fastest to open), then ≤480p |
| `YTDLP_COOKIES` | (empty) | Path to a cookies.txt, if YouTube starts asking to "confirm you're not a bot" |
| `YTDLP_PLAYER_CLIENT` | (empty) | Override yt-dlp's YouTube client list, e.g. `tv,web_safari` |
| `YTDLP_FALLBACK_CLIENT` | `web_safari` | Client used to get a fresh link when YouTube refuses one (HTTP 403); the video is retried once before being skipped |
| `AUTO_UPDATE` | `1` | Update yt-dlp on start and daily when idle (restarts the container if it changed) |

### Warming (fast channel switching)

Getting a stream URL from YouTube takes about 4–5 seconds. That's most of a cold tune-in. Cached URLs stay valid for hours and are saved in `/data/links.json`, so they survive restarts and updates, and a cached channel starts in about 1–2 seconds.

- `nearby` (default): every 45 s, the bridge resolves "now playing" for any channel you're watching or watched in the last 3 hours, plus 2 channels either side. Flipping up and down is usually instant.
- `all`: does the same for every channel. Every channel tunes fast once warmed, but it means near-constant YouTube lookups. Each lookup runs yt-dlp's JavaScript challenge solver, which is real CPU work: on a 2-core CPU (like an i3-6100T) this competes with the streams you're watching, and constant lookups can also get a home IP rate-limited. Use `nearby` on small machines.

Background lookups run one at a time at low CPU priority (`WARM_NICE`, default 15), so they yield to ffmpeg and Jellyfin.
- `none`: only resolves on tune-in.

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
