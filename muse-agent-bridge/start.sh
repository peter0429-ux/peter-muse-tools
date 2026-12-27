#!/bin/bash
# Start muse-agent-bridge on loopback only.
export MUSE_AGENTS_HOME="$HOME/workspace/tools/muse-agent-bridge-home"
exec "$HOME/workspace/tools/node-v24.24.0-linux-x64/bin/node" \
  "$HOME/workspace/tools/muse-agent-bridge/bin/muse-agents.mjs" \
  serve --http --host 127.0.0.1 --port 8787
