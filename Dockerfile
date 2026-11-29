# --- helper binaries: Cloudflare WARP (wgcf) + userspace WireGuard SOCKS proxy (wireproxy)
FROM debian:bookworm-slim AS tools
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /wgcf https://github.com/ViRb3/wgcf/releases/download/v2.3.1/wgcf_2.3.1_linux_amd64 \
    && chmod +x /wgcf \
    && mkdir /wp && curl -fsSL https://github.com/whyvl/wireproxy/releases/download/v1.1.3/wireproxy_linux_amd64.tar.gz | tar -xz -C /wp \
    && cp "$(find /wp -type f -name wireproxy | head -n1)" /wireproxy && chmod +x /wireproxy

# --- final image
FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates libstdc++6 libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Deno: lets yt-dlp solve YouTube's JavaScript challenges
COPY --from=denoland/deno:bin-2.5.6 /deno /usr/local/bin/deno
# Node + bgutil PO token provider server (prebuilt image, version matches the pip plugin)
COPY --from=node:26-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=brainicism/bgutil-ytdlp-pot-provider:2.0.2 --chown=1000:1000 /app /opt/bgutil
COPY --from=tools /wgcf /usr/local/bin/wgcf
COPY --from=tools /wireproxy /usr/local/bin/wireproxy

RUN pip install --no-cache-dir "mcp[cli]>=1.20,<2" "yt-dlp[default]" "bgutil-ytdlp-pot-provider==2.0.2"

RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/app
COPY --chown=user server.py start.sh ./

ENV MCP_TRANSPORT=http PORT=7860 PYTHONUNBUFFERED=1 \
    YT_MODES=warp,pot,cookies,ipv4
EXPOSE 7860
CMD ["sh", "/home/user/app/start.sh"]
