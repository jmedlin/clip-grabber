# Clip Grabber

A one-box web app: paste a link to a reel, short, or video and tap **Download**. The server fetches it with
[yt-dlp](https://github.com/yt-dlp/yt-dlp) and transcodes it with FFmpeg to an iPhone-friendly MP4:
H.264 (High, yuv420p) + AAC, `+faststart`, with the short side capped at 1080p and CRF 26. Most clips come out
smaller and play everywhere, including Photos and iMessage.

On iOS the result page has **Save or Share**, which opens the native share sheet (Save Video, Messages, …).

## Run

```bash
docker build -t clip-grabber .
docker run -p 8000:8000 clip-grabber
```

Then open http://localhost:8000. `/?url=<link>` starts a download right away, which is handy for an iOS Shortcut
that receives URLs from the share sheet and opens `https://<your-host>/?url=<Shortcut Input>`.

## Settings (environment variables)

| Variable | Default | |
|---|---|---|
| `CLIP_CRF` | `26` | x264 quality: lower is better and bigger (18–28 is reasonable) |
| `CLIP_PRESET` | `medium` | x264 speed preset |
| `CLIP_MAX_HEIGHT` | `1080` | Cap on the short side of the video |
| `CLIP_MAX_DURATION_SECONDS` | `900` | Refuse anything longer |
| `CLIP_MAX_AGE_SECONDS` | `3600` | Delete finished files after this long |
| `CLIP_WORKERS` | `2` | Jobs that run at once |
| `CLIP_AUTO_UPDATE` | `1` | `pip install -U yt-dlp` on every container start |
| `CLIP_COOKIES_FILE` | `/config/cookies.txt` | Netscape-format cookies, used if the file exists |

## Cookies (Instagram / Facebook)

Some Instagram and Facebook posts only download when the request is logged in. Export cookies from a logged-in
browser in Netscape `cookies.txt` format and mount the file at `/config/cookies.txt` (in Coolify, add it as a file
mount under **Persistent Storage**). Never commit it: `.gitignore` excludes it. Consider using a throwaway account.

## Notes

- yt-dlp is updated on every start, so restarting the container usually fixes a site that broke.
- Files live in `/tmp/clip` and are deleted after an hour; nothing is kept permanently.
- There is no login. If the app is reachable from the internet, consider turning on HTTP basic auth in your proxy.
