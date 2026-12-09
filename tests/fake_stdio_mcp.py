"""A minimal stdio MCP server used by the probe tests: newline-delimited
JSON-RPC on stdin/stdout, exactly like real stdio MCP servers."""
import json
import sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "serverInfo": {"name": "fake-stdio", "version": "1.0.0"}}}),
            flush=True)
    elif method == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"tools": [
            {"name": "fake_echo", "description": "echo back",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "fake_time", "description": "get the time",
             "inputSchema": {"type": "object", "properties": {}}},
        ]}}), flush=True)
