# YouTube MCP

A small MCP server that lets Claude research YouTube:

- `youtube_search` – find videos on a topic
- `youtube_video_info` – title, channel, date, views, chapters, description
- `youtube_transcript` – the spoken text with timestamps (paged for long videos)
- `youtube_frames` – screenshots at chosen moments so Claude can see the screen

## Local use (Claude Code / Claude desktop app)

```
python -m venv .venv
.venv\Scripts\pip install "mcp[cli]>=1.20,<2" yt-dlp
claude mcp add --scope user youtube -- .venv\Scripts\python.exe server.py
```

Needs `ffmpeg` on PATH for `youtube_frames`.

## Cloud use (claude.ai web + mobile)

Deployed on Render from this repo (`render.yaml`, Docker). Set `MCP_SECRET` to a long
random string. The connector URL is:

```
https://<your-service>.onrender.com/<MCP_SECRET>/mcp
```

The secret in the path acts as the password; without it the server returns 404.
