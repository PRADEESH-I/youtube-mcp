#!/bin/sh
# Starts the helpers, then the MCP server.

# 1) PO token provider (bgutil) on 127.0.0.1:4416
if [ -f /opt/bgutil/build/main.js ]; then
  (cd /opt/bgutil && node build/main.js --port 4416 > /tmp/pot.log 2>&1 &)
else
  echo "bgutil main.js not found; contents of /opt/bgutil:" > /tmp/pot.log
  ls -la /opt/bgutil /opt/bgutil/build >> /tmp/pot.log 2>&1
fi

# 2) Cloudflare WARP as a local SOCKS5 proxy on 127.0.0.1:40000 (userspace, no root)
if [ "${WARP:-1}" != "0" ] && command -v wgcf >/dev/null && command -v wireproxy >/dev/null; then
  (
    mkdir -p /tmp/warp && cd /tmp/warp &&
    wgcf register --accept-tos > /tmp/warp.log 2>&1 &&
    wgcf generate >> /tmp/warp.log 2>&1 &&
    printf 'WGConfig = /tmp/warp/wgcf-profile.conf\n\n[Socks5]\nBindAddress = 127.0.0.1:40000\n' > /tmp/warp/wireproxy.conf &&
    wireproxy -c /tmp/warp/wireproxy.conf >> /tmp/warp.log 2>&1
  ) &
fi

exec python /home/user/app/server.py
