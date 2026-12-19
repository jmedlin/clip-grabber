FROM denoland/deno:bin AS deno

FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Deno is yt-dlp's JavaScript runtime for YouTube's signature challenges.
COPY --from=deno /deno /usr/local/bin/deno

RUN useradd --create-home --uid 1000 clip \
 && python -m venv /venv && chown -R clip /venv
ENV PATH="/venv/bin:$PATH" PYTHONUNBUFFERED=1

USER clip
WORKDIR /srv
COPY --chown=clip requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=clip app ./app
COPY --chown=clip entrypoint.sh .

ENV CLIP_WORK_DIR=/tmp/clip
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')"
CMD ["./entrypoint.sh"]
