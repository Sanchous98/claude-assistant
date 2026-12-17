#!/usr/bin/env bash
# Smoke test to run inside the claude-assistant image (as root via entrypoint or
# via `docker compose run --rm claude-assistant /opt/assistant/scripts/smoke-test.sh`).
set -euo pipefail

echo "== binaries =="
claude --version
python3 --version
node --version
git --version
jq --version
crontab -V 2>/dev/null || true

echo "== python modules =="
/opt/venv/bin/python - <<'PY'
import assistant
from assistant import claude_runner, mcp_server, slack_bot, splunk
import claude_agent_sdk
import slack_bolt
import slack_sdk
print("assistant", assistant.__version__)
print("claude-agent-sdk ok")
print("slack-bolt ok")
PY

echo "== unittest =="
/opt/venv/bin/python -m unittest discover -s /opt/assistant/tests -v

echo "== mcp handshake + memory tool =="
TMP_MEM="$(mktemp -d)"
export MEMORY_DIR="$TMP_MEM"
/opt/venv/bin/python - <<'PY'
import json, os, subprocess, sys
env = {k: v for k, v in os.environ.items() if not k.startswith(("SLACK_", "SPLUNK_", "GITHUB_"))}
env["PYTHONPATH"] = "/opt/assistant"
proc = subprocess.Popen(
    [sys.executable, "-m", "assistant.mcp_server"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, env=env,
)
def call(obj):
    proc.stdin.write(json.dumps(obj) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line)

init = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
assert init["result"]["serverInfo"]["name"] == "claude-assistant-ops", init
proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
proc.stdin.flush()
listed = call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
names = {t["name"] for t in listed["result"]["tools"]}
for required in ("slack_post_message", "splunk_search", "github_create_issue", "memory_save_note"):
    assert required in names, names
saved = call({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
    "name": "memory_save_note",
    "arguments": {"title": "Smoke test", "content": "container works", "tags": ["smoke"]},
}})
assert saved["result"]["isError"] is False, saved
read = call({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
    "name": "memory_search_notes", "arguments": {"query": "container works"},
}})
assert "Smoke test" in read["result"]["content"][0]["text"], read
proc.stdin.close()
proc.terminate()
print("mcp ok:", sorted(names))
PY
rm -rf "$TMP_MEM"

echo "== workspace / cron layout =="
test -r /workspace/project
test -w /workspace/work
test -d /data/memory
test -d /data/state
command -v crontab >/dev/null
test -x /usr/local/bin/claude-ask
test -x /usr/local/bin/ops-mcp
echo "smoke test passed"
