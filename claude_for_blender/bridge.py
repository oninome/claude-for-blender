"""Claude for Blender: headless Claude Code bridge (no bpy import, testable outside Blender).

The Claude Code engine is taken from the Claude Desktop app when it is
installed (Desktop ships its own copy of Claude Code), otherwise from a
standalone Claude Code CLI on PATH. The Blender MCP server definition is
taken from Claude Desktop's config, then Claude Code's user config, then a
default `uvx blender-mcp`, and handed to Claude Code with --mcp-config so no
manual `claude mcp add` is needed.
"""

import base64
import glob
import json
import os
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from collections import deque

SYSTEM_SUFFIX = """
You are being invoked from Claude for Blender, a panel inside Blender. Use the Blender MCP server for Blender requests. Inspect before changing. Do not access unrelated files, shell commands, or network resources. Return a concise summary.
"""

BUILD_VERSION = "1.2.1"
BLENDER_MCP_SERVER_NAME = "blender"
BLENDER_MCP_PORT = 9876
# `blender-mcp` is now a compatibility wrapper around this package.
DEFAULT_MCP_PACKAGE = "mcp-for-blender"
# Claude Code gives MCP servers ~30 s to start by default; a first `uvx` run
# (download + install) can take longer than that.
MCP_STARTUP_TIMEOUT_MS = "90000"
AUTO_COMMAND = "auto"

SOURCE_DESKTOP = "Claude Desktop"
SOURCE_CLI = "Claude Code CLI"
SOURCE_CUSTOM = "custom path"


# ---------------------------------------------------------------------------
# Locating Claude Desktop and its bundled Claude Code
# ---------------------------------------------------------------------------

def _desktop_data_dirs():
    """Folders where Claude Desktop keeps its data, newest layout first.

    Windows: the Store/MSIX build keeps data in %LOCALAPPDATA%\\Claude-Data\\<id>,
    older builds in %APPDATA%\\Claude (possibly virtualised under Packages).
    macOS: ~/Library/Application Support/Claude.
    """
    out = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        roaming = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        out += sorted(glob.glob(os.path.join(local, "Claude-Data", "*")))
        out.append(os.path.join(roaming, "Claude"))
        out += sorted(glob.glob(os.path.join(local, "Packages", "Claude_*", "LocalCache", "Roaming", "Claude")))
    elif sys.platform == "darwin":
        out.append(os.path.expanduser("~/Library/Application Support/Claude"))
    else:
        out.append(os.path.expanduser("~/.config/Claude"))
    return [d for d in out if os.path.isdir(d)]


def _version_key(path):
    m = re.search(r"claude-code[\\/](\d+(?:\.\d+)*)", path)
    version = tuple(int(x) for x in m.group(1).split(".")) if m else ()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    return version, mtime


def find_desktop_claude():
    """Newest Claude Code executable bundled with Claude Desktop, or None.

    Desktop replaces the versioned folder when it updates, so this is resolved
    on every run instead of being stored in the preferences.
    """
    name = "claude.exe" if os.name == "nt" else "claude"
    found = []
    for base in _desktop_data_dirs():
        root = os.path.join(base, "claude-code")
        found += glob.glob(os.path.join(root, "*", name))
        found += glob.glob(os.path.join(root, "*", "*", name))
    found = [p for p in found if os.path.isfile(p)]
    if not found:
        return None
    return os.path.normpath(max(found, key=_version_key))


def find_desktop_configs():
    return [p for p in (os.path.join(d, "claude_desktop_config.json") for d in _desktop_data_dirs()) if os.path.isfile(p)]


def candidate_cli_paths():
    """Usual install locations of a standalone Claude Code CLI."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        out = [os.path.join(home, ".local", "bin", "claude.exe")]
        appdata = os.environ.get("APPDATA")
        if appdata:
            out.append(os.path.join(appdata, "npm", "claude.cmd"))
        return out
    return [os.path.join(home, ".local", "bin", "claude"), "/usr/local/bin/claude", "/opt/homebrew/bin/claude"]


def resolve_claude(command=AUTO_COMMAND):
    """Return (executable, source). 'auto' or blank prefers Claude Desktop's engine."""
    command = (command or "").strip()
    if command and command.lower() != AUTO_COMMAND:
        expanded = os.path.expandvars(os.path.expanduser(command))
        if os.path.isabs(expanded) and os.path.isfile(expanded):
            return os.path.normpath(expanded), SOURCE_CUSTOM
        found = shutil.which(expanded)
        if found:
            return os.path.normpath(found), SOURCE_CUSTOM
        return expanded, SOURCE_CUSTOM
    desktop = find_desktop_claude()
    if desktop:
        return desktop, SOURCE_DESKTOP
    found = shutil.which("claude")
    if found:
        return os.path.normpath(found), SOURCE_CLI
    for path in candidate_cli_paths():
        if os.path.isfile(path):
            return os.path.normpath(path), SOURCE_CLI
    raise FileNotFoundError(
        "Claude not found. Install Claude Desktop (claude.ai/download) or the Claude Code CLI, "
        "or set a full path in the add-on preferences."
    )


def _resolve_tool(command):
    """Absolute path for an MCP launcher such as uvx; Blender's PATH can be shorter than a shell's."""
    if not command or os.path.isabs(command):
        return command
    found = shutil.which(command)
    if found:
        return os.path.normpath(found)
    home = os.path.expanduser("~")
    exts = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
    for folder in (os.path.join(home, ".local", "bin"), os.path.join(home, ".cargo", "bin"), "/opt/homebrew/bin", "/usr/local/bin"):
        for ext in exts:
            path = os.path.join(folder, command + ext)
            if os.path.isfile(path):
                return os.path.normpath(path)
    return command


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _clean_server_entry(entry):
    if not isinstance(entry, dict):
        return None
    out = {}
    for key in ("type", "command", "args", "env", "url", "headers"):
        if key in entry:
            out[key] = entry[key]
    if not out.get("command") and not out.get("url"):
        return None
    if out.get("command"):
        out["command"] = _resolve_tool(out["command"])
    return out


def blender_mcp_config(server_name=BLENDER_MCP_SERVER_NAME, desktop_configs=None, user_config=None):
    """Return (server_entry, source) for the Blender MCP server.

    Order: the server of that name in Claude Desktop's claude_desktop_config.json,
    then in Claude Code's ~/.claude.json, then the default `uvx blender-mcp`.
    """
    if desktop_configs is None:
        desktop_configs = find_desktop_configs()
    for path in desktop_configs:
        data = _read_json(path) or {}
        entry = _clean_server_entry((data.get("mcpServers") or {}).get(server_name))
        if entry:
            return entry, "Claude Desktop config"
    if user_config is None:
        user_config = os.path.join(os.path.expanduser("~"), ".claude.json")
    data = _read_json(user_config) or {}
    entry = _clean_server_entry((data.get("mcpServers") or {}).get(server_name))
    if entry:
        return entry, "Claude Code config"
    return {"command": _resolve_tool("uvx"), "args": [DEFAULT_MCP_PACKAGE]}, f"default (uvx {DEFAULT_MCP_PACKAGE})"


def blender_port_open(host="127.0.0.1", port=BLENDER_MCP_PORT, timeout=1.0):
    """True if something listens on the Blender MCP port. Connects only, sends nothing."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def utf8_env(extra=None):
    """Environment for child processes that may run Python.

    On Windows a Python child writing to a pipe uses the ANSI code page
    (cp1252), and printing a character like '→' crashes it: mcp-for-blender's
    install-addon did exactly that after a successful install.
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.update(extra or {})
    return env


def install_mcp_addon(addons_dir, timeout=240):
    """Run `uvx mcp-for-blender install-addon` for one Blender addons folder. Returns (ok, output)."""
    uvx = _resolve_tool("uvx")
    proc = subprocess.run(
        [uvx, DEFAULT_MCP_PACKAGE, "install-addon", "--addons-dir", addons_dir],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=creation_flags(), env=utf8_env(),
    )
    return proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or "")).strip()[-1500:]


# ---------------------------------------------------------------------------
# Workspace and process helpers
# ---------------------------------------------------------------------------

def default_workspace():
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    base = docs if os.path.isdir(docs) else os.path.expanduser("~")
    return os.path.join(base, "Claude for Blender")


def normalize_workspace(workspace):
    return os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser((workspace or "").strip()))))


def effective_workspace(workspace):
    """Blank preference -> a dedicated default folder, created on first use."""
    if (workspace or "").strip():
        return workspace
    path = default_workspace()
    os.makedirs(path, exist_ok=True)
    return path


def validate_workspace(workspace):
    path = normalize_workspace(workspace)
    if not (workspace or "").strip():
        return False, path, "Workspace is empty."
    if not os.path.isdir(path):
        return False, path, f"Workspace does not exist: {path}"
    drive = os.path.splitdrive(path)[0]
    drive_root = os.path.abspath(drive + os.sep) if drive else os.path.abspath(os.sep)
    home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    if os.path.normcase(path) in {os.path.normcase(drive_root), home}:
        return False, path, "Choose a dedicated subfolder, not a drive root or your whole user profile."
    return True, path, "OK"


def creation_flags():
    flags = 0
    if os.name == "nt":
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return flags


def _run_quick(args, cwd, timeout=40):
    return subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=creation_flags(),
    )


def claude_version(exe, workspace):
    proc = _run_quick([exe, "--version"], workspace, 20)
    return (proc.stdout or proc.stderr).strip(), proc.returncode


def claude_auth_status(exe, workspace):
    """(logged_in, method). Desktop's engine run outside Desktop needs its own sign-in once."""
    proc = _run_quick([exe, "auth", "status"], workspace, 30)
    try:
        data = json.loads(proc.stdout or "{}")
    except Exception:
        return proc.returncode == 0, ""
    return bool(data.get("loggedIn")), str(data.get("authMethod") or "")


def open_login_terminal(exe):
    """Open a visible console running `claude auth login`; the user signs in themselves."""
    if os.name == "nt":
        subprocess.Popen([exe, "auth", "login"], creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        return True
    if sys.platform == "darwin":
        script = f'tell application "Terminal" to do script "{shlex.quote(exe)} auth login"'
        subprocess.Popen(["osascript", "-e", script, "-e", 'tell application "Terminal" to activate'])
        return True
    return False


def _kill_process_tree(proc):
    """Kill the CLI process and its children (MCP helpers) without blocking on pipes."""
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=3, check=False,
            )
        else:
            proc.kill()
            proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp",
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # API limit per image (before base64)


def image_block(path):
    """Claude API image content block for a prepared image file."""
    media_type = IMAGE_MEDIA_TYPES.get(os.path.splitext(path)[1].lower())
    if not media_type:
        raise ValueError(f"Unsupported image type: {os.path.basename(path)}")
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"Image too large for Claude (max 5 MB): {os.path.basename(path)}")
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.b64encode(data).decode("ascii")}}


def user_message_line(prompt, image_paths):
    """One stream-json input line: images first, then the text (Claude reads them in order)."""
    content = [image_block(p) for p in image_paths]
    content.append({"type": "text", "text": prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}, separators=(",", ":")) + "\n"


def claude_tool_label(tool_name, server_name):
    prefix = f"mcp__{server_name}__"
    return tool_name[len(prefix):] if tool_name.startswith(prefix) else tool_name


# ---------------------------------------------------------------------------
# Claude Code client
# ---------------------------------------------------------------------------

class ClaudeCLIClient:
    """Headless Claude Code backend.

    One `claude -p --output-format stream-json` process per turn; the
    conversation continues across turns with `--resume <session_id>`.

    Safety model: built-in tools are disabled (`--tools ""`), only tools of the
    Blender MCP server are pre-approved (`--allowedTools mcp__blender`), and
    `--permission-mode dontAsk` turns everything else into a denial instead of
    a prompt nobody can answer. With `strict_mcp` only the Blender server is
    loaded, so other MCP servers the user has configured never start here.
    """

    def __init__(self, command, workspace, model, approve_blender_mcp=True, extra_args="",
                 mcp_server=BLENDER_MCP_SERVER_NAME, strict_mcp=True, mcp_entry=None):
        ok, self.workspace, reason = validate_workspace(workspace)
        if not ok:
            raise ValueError(reason)
        self.exe, self.source = resolve_claude(command)
        self.model = (model or "").strip()
        self.approve_blender_mcp = bool(approve_blender_mcp)
        self.extra_args = extra_args or ""
        self.mcp_server = (mcp_server or BLENDER_MCP_SERVER_NAME).strip() or BLENDER_MCP_SERVER_NAME
        self.strict_mcp = bool(strict_mcp)
        if mcp_entry is None:
            mcp_entry, self.mcp_source = blender_mcp_config(self.mcp_server)
        else:
            self.mcp_source = "given"
        self.mcp_entry = mcp_entry
        self.session_id = None
        self.proc = None
        self._approval_notes = queue.Queue()
        self._stderr = deque(maxlen=80)

    def alive(self):
        return True  # no persistent process: each turn spawns its own

    def build_command(self, with_media=False):
        cmd = [
            self.exe, "-p",
            "--output-format", "stream-json",
        ]
        if with_media:
            # Images can't go through a plain-text prompt: send one stream-json user message.
            cmd += ["--input-format", "stream-json"]
        cmd += [
            "--verbose",
            "--tools", "",
            "--permission-mode", "dontAsk",
            "--append-system-prompt", SYSTEM_SUFFIX.strip(),
            # Inline JSON: nothing (env values included) is written to disk.
            "--mcp-config", json.dumps({"mcpServers": {self.mcp_server: self.mcp_entry}}, separators=(",", ":")),
        ]
        if self.strict_mcp:
            cmd.append("--strict-mcp-config")
        if self.approve_blender_mcp:
            cmd += ["--allowedTools", f"mcp__{self.mcp_server}"]
        if self.model:
            cmd += ["--model", self.model]
        if self.session_id:
            cmd += ["--resume", self.session_id]
        if self.extra_args:
            cmd += shlex.split(self.extra_args, posix=(os.name != "nt"))
        return cmd

    def stderr_text(self):
        return "\n".join(self._stderr)[-6000:]

    def drain_approval_notes(self):
        notes = []
        while True:
            try:
                notes.append(self._approval_notes.get_nowait())
            except queue.Empty:
                return notes

    def _handle_event(self, msg, state):
        kind = msg.get("type")
        if kind == "system" and msg.get("subtype") == "init":
            self.session_id = msg.get("session_id") or self.session_id
            servers = msg.get("mcp_servers") or []
            by_name = {s.get("name"): s.get("status") for s in servers if isinstance(s, dict)}
            status = by_name.get(self.mcp_server)
            if status != "connected":
                where = "did not start" if status is None else f"status is '{status}'"
                self._approval_notes.put(
                    f"Blocked: Blender MCP server '{self.mcp_server}' {where}. "
                    "Click Check Setup, then Fix Blender MCP if it reports a problem."
                )
        elif kind == "assistant":
            content = (msg.get("message") or {}).get("content") or []
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    state["last_text"] = block["text"]
                elif block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    if name.startswith(f"mcp__{self.mcp_server}__") and self.approve_blender_mcp:
                        self._approval_notes.put(f"Blender MCP tool call accepted: {claude_tool_label(name, self.mcp_server)}")
        elif kind == "result":
            state["result"] = msg
            for denial in msg.get("permission_denials") or []:
                name = denial.get("tool_name") if isinstance(denial, dict) else str(denial)
                self._approval_notes.put(f"Blocked tool request: {claude_tool_label(str(name), self.mcp_server)}")

    def run_turn(self, prompt, stop_event=None, image_paths=None):
        self.drain_approval_notes()
        self._stderr.clear()
        image_paths = list(image_paths or [])
        # Build the payload before spawning, so a bad file fails without a stray process.
        payload = user_message_line(prompt, image_paths) if image_paths else prompt
        env = utf8_env()  # the MCP server is a Python child of Claude Code
        env.setdefault("MCP_TIMEOUT", os.environ.get("MCP_TIMEOUT") or MCP_STARTUP_TIMEOUT_MS)
        proc = subprocess.Popen(
            self.build_command(with_media=bool(image_paths)),
            cwd=self.workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creation_flags(),
        )
        self.proc = proc
        lines = queue.Queue()

        def read_stdout():
            try:
                for line in proc.stdout:
                    lines.put(line)
            except Exception:
                pass
            lines.put(None)

        def read_stderr():
            try:
                for line in proc.stderr:
                    line = line.rstrip()
                    if line:
                        self._stderr.append(line)
            except Exception:
                pass

        threading.Thread(target=read_stdout, daemon=True, name="cfb-claude-reader").start()
        threading.Thread(target=read_stderr, daemon=True, name="cfb-claude-stderr").start()

        # The prompt goes through stdin: no quoting problems, no argv length limit.
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except OSError:
            pass

        state = {"last_text": "", "result": None}
        try:
            while True:
                if stop_event and stop_event.is_set():
                    self.interrupt()
                    return {"stopped": True, "message": "", "approvals": self.drain_approval_notes()}
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if isinstance(msg, dict):
                    self._handle_event(msg, state)
                    if state["result"] is not None:
                        break
        finally:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except Exception:
                    _kill_process_tree(proc)
            self.proc = None

        result = state["result"]
        if result is None:
            if stop_event and stop_event.is_set():
                return {"stopped": True, "message": "", "approvals": self.drain_approval_notes()}
            detail = self.stderr_text()
            raise RuntimeError("Claude exited without a result." + (f"\n{detail}" if detail else ""))

        text = str(result.get("result") or state["last_text"] or "").strip()
        if result.get("is_error"):
            low = text.lower()
            if "no conversation found" in low:
                self.session_id = None  # stale session: next turn starts a fresh one
            if "not logged in" in low or "/login" in low or "authentication" in low:
                text += "\nClick 'Sign in to Claude' in the panel (one time only)."
            raise RuntimeError(text or f"Claude failed ({result.get('terminal_reason') or result.get('subtype')}).")
        self.session_id = result.get("session_id") or self.session_id
        return {"stopped": False, "message": text or "Done.", "approvals": self.drain_approval_notes()}

    def interrupt(self):
        _kill_process_tree(self.proc)

    def close(self, force=False):
        # The session id is kept on the object; Restart drops the whole client.
        _kill_process_tree(self.proc)
        self.proc = None


_client = None
_client_key = None
_client_lock = threading.Lock()


def get_client(command, workspace, model, approve_blender_mcp, extra_args,
               mcp_server=BLENDER_MCP_SERVER_NAME, strict_mcp=True):
    global _client, _client_key
    key = (
        resolve_claude(command)[0],
        normalize_workspace(workspace),
        (model or "").strip(),
        bool(approve_blender_mcp),
        extra_args or "",
        (mcp_server or "").strip(),
        bool(strict_mcp),
    )
    with _client_lock:
        if _client is None or _client_key != key or not _client.alive():
            if _client:
                try:
                    _client.close()
                except Exception:
                    pass
            _client = ClaudeCLIClient(command, workspace, model, approve_blender_mcp, extra_args, mcp_server, strict_mcp)
            _client_key = key
        return _client


def stop_client_turn():
    with _client_lock:
        client = _client
    if client:
        client.interrupt()


def close_client():
    global _client, _client_key
    with _client_lock:
        client = _client
        _client = None
        _client_key = None
    if client:
        try:
            client.close()
        except Exception:
            pass


def force_close_client():
    close_client()
