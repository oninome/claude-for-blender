#!/usr/bin/env python3
"""Fake `claude` CLI: emits the same stream-json event shapes the real one does."""
import sys, json, os, time
args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("9.9.9 (Claude Code)"); sys.exit(0)
if args[:2] == ["auth", "status"]:
    ok = os.environ.get("FAKE_LOGGED_IN", "1") == "1"
    print(json.dumps({"loggedIn": ok, "authMethod": "claude.ai" if ok else "none"})); sys.exit(0 if ok else 1)
if os.environ.get("FAKE_ENV_LOG"):
    open(os.environ["FAKE_ENV_LOG"], "w").write(os.environ.get("MCP_TIMEOUT", ""))
log = os.environ.get("FAKE_LOG")
if log:
    open(log, "a").write(json.dumps(args) + "\n")
prompt = sys.stdin.read()
if "--input-format" in args and args[args.index("--input-format")+1] == "stream-json":
    msg = json.loads(prompt.splitlines()[0])
    assert msg["type"] == "user" and msg["message"]["role"] == "user"
    blocks = msg["message"]["content"]
    n_img = sum(1 for blk in blocks if blk["type"] == "image")
    prompt = "[%d images] " % n_img + "".join(blk["text"] for blk in blocks if blk["type"] == "text")
mode = os.environ.get("FAKE_MODE", "ok")
def emit(o): print(json.dumps(o), flush=True)
sid = args[args.index("--resume")+1] if "--resume" in args else "sess-1"
servers = [] if mode == "noserver" else [{"name": "blender", "status": "connected"}]
emit({"type": "system", "subtype": "init", "session_id": sid, "mcp_servers": servers})
if mode == "hang":
    time.sleep(60)
if mode == "crash":
    sys.stderr.write("boom\n"); sys.exit(3)
if mode == "stale":
    emit({"type": "result", "subtype": "success", "is_error": True, "result": "No conversation found with session ID: x", "session_id": sid}); sys.exit(1)
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__blender__get_scene_info", "input": {}}]}})
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "Scene has 3 objects. You said: " + prompt}]}})
denials = [{"tool_name": "Bash"}] if mode == "denied" else []
if mode == "error":
    emit({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in. Please run /login", "session_id": sid})
else:
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "Scene has 3 objects. You said: " + prompt, "session_id": sid, "permission_denials": denials})
