"""测试用的假下游 MCP 引擎（stdio，一行一个 JSON），模拟 bambu-cloud-mcp 的行为。

环境变量 FAKE_ENGINE_STATUS_JSON 可覆盖 get_status(format=json) 返回的原始状态（测试/联调用）。
"""
import json
import os
import sys

DEFAULT_STATUS = {
    "gcode_state": "IDLE",
    "nozzle_temper": 24,
    "bed_temper": 23,
    "ams": {"ams": [{"id": "0", "tray": [
        {"id": "0", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_color": "00AE42FF", "remain": 87},
        {"id": "1", "tray_type": "", "tray_color": "00000000", "remain": -1},
    ]}]},
    "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}},
}


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


TOOLS = [
    {"name": "get_status", "description": "Fake status", "inputSchema": {"type": "object", "properties": {"printer": {"type": "string"}}}},
    {"name": "preflight_print", "description": "Fake preflight", "inputSchema": {"type": "object", "properties": {"file": {"type": "string"}}}},
    {"name": "print_file", "description": "Fake print", "inputSchema": {"type": "object", "properties": {"preview_id": {"type": "string"}, "file": {"type": "string"}}, "required": ["file", "preview_id"]}},
    {"name": "pause_print", "description": "Fake pause", "inputSchema": {"type": "object"}},
    {"name": "camera_snapshot", "description": "Fake camera", "inputSchema": {"type": "object"}},
]

PREVIEWS = {}
_SEQ = [0]


def _status():
    path = os.environ.get("FAKE_ENGINE_STATUS_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except OSError:
            pass
    raw = os.environ.get("FAKE_ENGINE_STATUS_JSON")
    return json.loads(raw) if raw else DEFAULT_STATUS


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
            if args.get("format") == "json":
                status = _status()
                res = {"content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}],
                       "structuredContent": {"state": status.get("gcode_state", "UNKNOWN"), "echo": args,
                                             "pid": os.getpid()}}
            else:
                res = {"content": [{"type": "text", "text": json.dumps({"printer": args.get("printer"), "state": "IDLE", "progress": 0})}],
                       "structuredContent": {"state": "IDLE", "echo": args, "pid": os.getpid()}}
        elif name == "preflight_print":
            _SEQ[0] += 1
            pv = f"pv-{os.getpid()}-{_SEQ[0]}"
            PREVIEWS[pv] = {"args": args, "pid": os.getpid()}
            res = {"content": [{"type": "text", "text": json.dumps(
                       {"ok": True, "preview_id": pv, "pid": os.getpid()}, ensure_ascii=False)}],
                   "structuredContent": {"preview_id": pv, "pid": os.getpid(), "echo": args}}
        elif name == "print_file":
            pv = str(args.get("preview_id") or "")
            if not isinstance(args.get("file"), str) or not args["file"]:
                res = {"isError": True, "content": [{"type": "text", "text":
                           "Invalid arguments for tool print_file: expected string, received undefined at file"}],
                       "structuredContent": {"error": "missing_file"}}
            elif pv not in PREVIEWS:
                res = {"isError": True, "content": [{"type": "text", "text":
                           f"preview_id not found or expired: {pv!r} (engine pid {os.getpid()}); "
                           f"preflight_print and print_file must run in the same engine process"}],
                       "structuredContent": {"error": "preview_not_found", "preview_id": pv, "pid": os.getpid()}}
            else:
                PREVIEWS.pop(pv, None)   # 一次性
                res = {"content": [{"type": "text", "text": "print submitted"}],
                       "structuredContent": {"print_outcome": "started", "echo": args, "pid": os.getpid()}}
        elif name == "camera_snapshot":
            res = {"content": [{"type": "text", "text": "snapshot"}, {"type": "image", "data": "AAAA", "mimeType": "image/jpeg"}],
                   "structuredContent": {"pid": os.getpid()}}
        else:
            res = {"content": [{"type": "text", "text": f"{name} called with {json.dumps(args)}"}],
                   "structuredContent": {"pid": os.getpid()}}
        send({"jsonrpc": "2.0", "id": rid, "result": res})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
