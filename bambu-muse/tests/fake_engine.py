"""测试用的假下游 MCP 引擎（stdio，一行一个 JSON），模拟 bambu-cloud-mcp 的行为。"""
import json
import sys


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


TOOLS = [
    {"name": "get_status", "description": "Fake status", "inputSchema": {"type": "object", "properties": {"printer": {"type": "string"}}}},
    {"name": "preflight_print", "description": "Fake preflight", "inputSchema": {"type": "object", "properties": {"file": {"type": "string"}}}},
    {"name": "print_file", "description": "Fake print", "inputSchema": {"type": "object", "properties": {"preview_id": {"type": "string"}}}},
    {"name": "pause_print", "description": "Fake pause", "inputSchema": {"type": "object"}},
    {"name": "camera_snapshot", "description": "Fake camera", "inputSchema": {"type": "object"}},
]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                                      "serverInfo": {"name": "fake-bambu-cloud-mcp", "version": "0.0.0"}}})
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments") or {}
        if name == "get_status":
            res = {"content": [{"type": "text", "text": json.dumps({"printer": args.get("printer"), "state": "IDLE", "progress": 0})}],
                   "structuredContent": {"state": "IDLE", "echo": args}}
        elif name == "print_file":
            res = {"content": [{"type": "text", "text": "print submitted"}],
                   "structuredContent": {"print_outcome": "started", "echo": args}}
        elif name == "camera_snapshot":
            res = {"content": [{"type": "text", "text": "snapshot"}, {"type": "image", "data": "AAAA", "mimeType": "image/jpeg"}]}
        else:
            res = {"content": [{"type": "text", "text": f"{name} called with {json.dumps(args)}"}]}
        send({"jsonrpc": "2.0", "id": rid, "result": res})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
