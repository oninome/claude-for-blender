"""Run with any Python 3.10+ (Blender's bundled python works): python tests/test_claude_backend.py"""
import importlib.util, json, os, sys, threading, time, tempfile
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("bridge", os.path.join(here, "..", "claude_for_blender", "bridge.py"))
b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)

ws = os.path.join(tempfile.gettempdir(), "cfb_test_ws"); os.makedirs(ws, exist_ok=True)
bindir = tempfile.mkdtemp()
fake_py = os.path.join(here, "fake_claude.py")
if os.name == "nt":
    fake = os.path.join(bindir, "claude.cmd")
    open(fake, "w").write('@"%s" "%s" %%*\n' % (sys.executable, fake_py))
else:
    fake = os.path.join(bindir, "claude")
    open(fake, "w").write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, fake_py))
    os.chmod(fake, 0o755)
log = os.path.join(tempfile.mkdtemp(), "calls.log"); os.environ["FAKE_LOG"] = log
ENTRY = {"command": "uvx", "args": ["blender-mcp"]}

def client(**kw):
    return b.ClaudeCLIClient(fake, ws, kw.get("model", ""), kw.get("approve", True), "", "blender",
                             kw.get("strict", True), ENTRY)

def calls():
    return [json.loads(l) for l in open(log)]

# 1) happy path, tool-call note, session captured, second turn resumes, flags
os.environ["FAKE_MODE"] = "ok"
c = client(model="sonnet")
r = c.run_turn("ciao")
assert not r["stopped"] and r["message"].endswith("ciao"), r
assert any("accepted: get_scene_info" in n for n in r["approvals"]), r
assert c.session_id == "sess-1"
c.session_id = "abc-123"
r = c.run_turn("again"); assert r["message"].endswith("again")
a0, a1 = calls()
assert "--resume" not in a0 and a1[a1.index("--resume")+1] == "abc-123"
assert a0[a0.index("--tools")+1] == "" and "dontAsk" in a0 and a0[a0.index("--allowedTools")+1] == "mcp__blender"
assert a0[a0.index("--model")+1] == "sonnet" and "-p" in a0 and "--verbose" in a0
assert json.loads(a0[a0.index("--mcp-config")+1]) == {"mcpServers": {"blender": ENTRY}}, "mcp-config JSON must survive argv quoting"
assert "--strict-mcp-config" in a0
for bad in ("--dangerously-skip-permissions", "Bash", "Edit", "Read"):
    assert bad not in a0
print("happy path + resume + flags + inline mcp-config OK")

# 2) approval disabled -> no allowedTools; strict off -> no --strict-mcp-config
open(log, "w").close()
r = client(approve=False, strict=False).run_turn("x"); a = calls()[0]
assert "--allowedTools" not in a and "--strict-mcp-config" not in a
assert not any("accepted" in n for n in r["approvals"])
print("auto-approve off / strict off OK")

# 3) denials reported as blocked
os.environ["FAKE_MODE"] = "denied"; r = client().run_turn("x")
assert any(n.startswith("Blocked tool request: Bash") for n in r["approvals"]), r
print("denials OK")

# 4) MCP server that did not start
os.environ["FAKE_MODE"] = "noserver"; r = client().run_turn("x")
assert any("did not start" in n for n in r["approvals"]), r
print("missing server note OK")

# 5) errors: not logged in hint, crash with stderr, stale session reset
os.environ["FAKE_MODE"] = "error"
try: client().run_turn("x"); raise SystemExit("no raise")
except RuntimeError as e: assert "Sign in to Claude" in str(e), e
os.environ["FAKE_MODE"] = "crash"
try: client().run_turn("x"); raise SystemExit("no raise")
except RuntimeError as e: assert "boom" in str(e), e
os.environ["FAKE_MODE"] = "stale"; c = client(); c.session_id = "old"
try: c.run_turn("x")
except RuntimeError: pass
assert c.session_id is None
print("errors + login hint + stale session reset OK")

# 6) stop while hanging
os.environ["FAKE_MODE"] = "hang"; c = client(); ev = threading.Event()
threading.Timer(1.0, ev.set).start(); t = time.time()
r = c.run_turn("x", ev)
assert r["stopped"] and time.time() - t < 8, r
print("stop OK (%.1fs)" % (time.time() - t))

# 7) get_client reuses / New Chat drops session
os.environ["FAKE_MODE"] = "ok"
c1 = b.get_client(fake, ws, "", True, "", "blender", True)
assert b.get_client(fake, ws, "", True, "", "blender", True) is c1
c1.session_id = "keep"; b.close_client()
c2 = b.get_client(fake, ws, "", True, "", "blender", True); assert c2 is not c1 and c2.session_id is None
b.close_client(); print("get_client/close OK")

# 8) version + auth status helpers
assert b.claude_version(fake, ws)[0].startswith("9.9.9")
os.environ["FAKE_LOGGED_IN"] = "1"; assert b.claude_auth_status(fake, ws) == (True, "claude.ai")
os.environ["FAKE_LOGGED_IN"] = "0"; assert b.claude_auth_status(fake, ws)[0] is False
print("version/auth helpers OK")

# 9) Blender MCP config lookup order: Desktop config > Claude Code config > default
tmp = tempfile.mkdtemp()
desk = os.path.join(tmp, "claude_desktop_config.json"); user = os.path.join(tmp, ".claude.json")
json.dump({"mcpServers": {"blender": {"command": "uvx", "args": ["blender-mcp", "--x"], "env": {"A": "1"}, "junk": 1}}}, open(desk, "w"))
json.dump({"mcpServers": {"blender": {"command": "other", "args": []}}}, open(user, "w"))
e, src = b.blender_mcp_config("blender", [desk], user)
assert src == "Claude Desktop config" and e["args"] == ["blender-mcp", "--x"] and e["env"] == {"A": "1"} and "junk" not in e
e, src = b.blender_mcp_config("blender", [], user); assert src == "Claude Code config"
e, src = b.blender_mcp_config("blender", [], os.path.join(tmp, "missing.json"))
assert src.startswith("default") and e["args"] == ["mcp-for-blender"]
print("mcp config lookup OK")

# 10) Desktop engine discovery picks the newest version; explicit path wins
fake_home = tempfile.mkdtemp()
name = "claude.exe" if os.name == "nt" else "claude"
for ver in ("2.1.9", "2.1.335", "2.1.40"):
    d = os.path.join(fake_home, "Claude-Data", "claude_x", "claude-code", ver, "hash"); os.makedirs(d)
    open(os.path.join(d, name), "w").close()
os.makedirs(os.path.join(fake_home, "Claude-Data", "claude_x", "claude-code-spare", "9.9.9"))
orig = b._desktop_data_dirs
b._desktop_data_dirs = lambda: [os.path.join(fake_home, "Claude-Data", "claude_x")]
exe, src = b.resolve_claude("auto")
assert src == b.SOURCE_DESKTOP and "2.1.335" in exe, exe
assert b.resolve_claude(fake) == (os.path.normpath(fake), b.SOURCE_CUSTOM)
b._desktop_data_dirs = orig
print("desktop engine discovery OK")

# 11) workspace rules unchanged
assert not b.validate_workspace("")[0]
assert not b.validate_workspace(os.path.expanduser("~"))[0]
assert b.validate_workspace(ws)[0]
print("workspace rules OK")

# 12) images go as one stream-json user message; plain prompts keep plain stdin
import base64
imgdir = tempfile.mkdtemp()
png = os.path.join(imgdir, "a.png"); open(png, "wb").write(b"\x89PNG fake")
jpg = os.path.join(imgdir, "b.jpg"); open(jpg, "wb").write(b"\xff\xd8 fake")
blk = b.image_block(png)
assert blk["source"]["media_type"] == "image/png" and base64.b64decode(blk["source"]["data"]) == b"\x89PNG fake"
line = json.loads(b.user_message_line("hello", [png, jpg]))
kinds = [c["type"] for c in line["message"]["content"]]
assert kinds == ["image", "image", "text"] and line["message"]["content"][2]["text"] == "hello"
open(log, "w").close(); os.environ["FAKE_MODE"] = "ok"
r = client().run_turn("what is this", None, [png, jpg])
assert r["message"].endswith("[2 images] what is this"), r
a = calls()[0]; assert a[a.index("--input-format")+1] == "stream-json"
open(log, "w").close(); client().run_turn("plain"); assert "--input-format" not in calls()[0]
for bad in (os.path.join(imgdir, "x.bmp"),):
    open(bad, "wb").write(b"x")
    try: b.image_block(bad); raise SystemExit("no raise")
    except ValueError: pass
big = os.path.join(imgdir, "big.jpg"); open(big, "wb").write(b"0" * (b.MAX_IMAGE_BYTES + 1))
try: client().run_turn("x", None, [big]); raise SystemExit("no raise")
except ValueError as e: assert "too large" in str(e)
print("image attachments OK")

# 13) MCP startup timeout is raised for the CLI; port probe sends nothing
os.environ.pop("MCP_TIMEOUT", None); os.environ["FAKE_MODE"] = "ok"
envlog = os.path.join(tempfile.mkdtemp(), "env.txt"); os.environ["FAKE_ENV_LOG"] = envlog
client().run_turn("x"); assert open(envlog).read() == b.MCP_STARTUP_TIMEOUT_MS
import socket as _s
srv = _s.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); port = srv.getsockname()[1]
assert b.blender_port_open(port=port); srv.close(); assert not b.blender_port_open(port=port)
print("mcp timeout + port probe OK")
print("ALL OK")
