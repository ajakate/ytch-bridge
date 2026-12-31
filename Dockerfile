FROM python:3.12-slim-trixie

# ffmpeg 7.x (needs >= 6.1 for -readrate_initial_burst), a font for the
# "technical difficulties" card, and Intel VA-API drivers for ENCODER=vaapi.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg fonts-dejavu-core ca-certificates curl unzip \
      intel-media-va-driver i965-va-driver vainfo \
 && rm -rf /var/lib/apt/lists/*

# Deno: yt-dlp needs a JavaScript runtime to solve YouTube's player challenges.
RUN curl -fsSL -o /tmp/deno.zip \
      https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip \
 && unzip -q /tmp/deno.zip -d /usr/local/bin \
 && rm /tmp/deno.zip \
 && deno --version

RUN pip install --no-cache-dir "yt-dlp[default]"

WORKDIR /app
COPY ytchtv.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8089
VOLUME /data
EXPOSE 8089
ENTRYPOINT ["/app/entrypoint.sh"]
