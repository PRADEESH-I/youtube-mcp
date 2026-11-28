FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno lets yt-dlp solve YouTube's JavaScript challenges (fewer missing formats / blocks)
COPY --from=denoland/deno:bin-2.5.6 /deno /usr/local/bin/deno

RUN pip install --no-cache-dir "mcp[cli]>=1.20,<2" "yt-dlp[default]"

# Hugging Face Spaces run as user 1000
RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/app
COPY --chown=user server.py .

ENV MCP_TRANSPORT=http PORT=7860 PYTHONUNBUFFERED=1
EXPOSE 7860
CMD ["python", "server.py"]
