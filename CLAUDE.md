# Claude for Blender

Blender 5.2 add-on (Python, MIT) that runs the Claude Code engine bundled with **Claude Desktop** (or a standalone `claude` CLI) headless (`claude -p`) from a 3D View sidebar panel. Claude talks to Blender through the separate **Blender MCP** add-on (server name `blender`, port 9876). Derived from Astra for Blender v0.13.0; the Codex backend was removed.

## Layout

- `claude_for_blender/__init__.py`: `bl_info`, preferences, `ClaudeForBlenderState`, register/unregister, reload logic.
- `claude_for_blender/bridge.py`: no `bpy`. Desktop engine discovery (`find_desktop_claude`, `resolve_claude`), Blender MCP config lookup (`blender_mcp_config`: Desktop config > `~/.claude.json` > `uvx blender-mcp`), `ClaudeCLIClient` (one process per turn, `--resume`), auth helpers.
- `claude_for_blender/media.py`: main thread only. Images → JPEG ≤1568 px via `bpy.data.images`; videos → N frames via a temporary scene + movie strip. Two traps: render with `context.temp_override(scene=...)` (`render(scene=...)` uses the context scene's frame), and keep `_passthrough_color` (raw colorspaces) or custom OCIO configs wash frames out. Use `editor.strips if hasattr(...)`: an empty collection is falsy.
- Attachments are sent as one `--input-format stream-json` user message (`bridge.user_message_line`), images before text; plain prompts still go as plain stdin.
- `claude_for_blender/operators.py`: `claude_blender.*` operators, worker threads, `bpy.app.timers` poller.
- `claude_for_blender/ui.py`: sidebar panel (`Claude` tab).

## Hard rules

1. Never touch `bpy` from worker threads; workers write `_pending` under `_lock`, `_poll_result` applies it on the main thread.
2. Keep `--tools ""`, `--permission-mode dontAsk`, `--allowedTools mcp__<server>` only when approval is on. Never add Bash/Edit/Read/WebFetch or `--dangerously-skip-permissions`. Prompt goes via stdin.
3. The MCP config is passed inline (`--mcp-config '<json>'`), never written to disk (it may hold env secrets).
4. Don't store the resolved Desktop engine path in preferences: it changes with every Desktop update.
5. Reload order `bridge` → `media` → `mcp_setup` → `operators` → `ui`.
8. Port 9876 is shared by "MCP for Blender" (ahujasid, our server) and Blender Lab's "MCP" extension (`bl_ext.*.mcp`, different protocol: the server stalls ~40 s per request, then Claude marks it failed). `mcp_setup` detects this; checks run only when the configured server is mcp-for-blender (`applies_to`). `MCP_TIMEOUT` is set to 90 s for the CLI.
9. Child processes that may run Python get `bridge.utf8_env()`: on Windows a piped Python child uses cp1252 and crashes printing '→' (mcp-for-blender install-addon did).
10. Never store wall-clock times in a FloatProperty (32-bit: ~128 s steps at time.time() size); `operators._run_started` uses `time.monotonic()`.
11. "MCP for Blender" refuses to start its server under `blender -b`: test the Fix/run flow with a GUI Blender (a timer-driven script that quits itself).
6. Workspace validation keeps refusing empty paths, drive roots and the home folder (blank pref → `Documents/Claude for Blender`).
7. Windows matters: `taskkill /T /F`, `CREATE_NO_WINDOW`, MSIX data under `%LOCALAPPDATA%\Claude-Data`.

## Version bumps

`bl_info["version"]`, `BUILD_VERSION` in `bridge.py`, README "Version", ZIP name.

## Testing without Blender

```
python -m py_compile claude_for_blender/*.py
python tests/test_claude_backend.py
```
Blender's bundled Python works if no other Python is installed. UI/operators need Blender: install the ZIP, Check Setup, Sign in, run a read-only prompt, test Stop / Force Stop / New Chat.

## Communication

The maintainer writes in Italian. Reply in the language of the message; keep code, comments and README in English.
