# Claude for Blender

A Blender 5.2 add-on that lets you type a prompt in Blender and have Claude work on the scene through [Blender MCP](https://github.com/ahujasid/blender-mcp). It uses the Claude Code engine that ships inside **Claude Desktop**, so no separate CLI install and no `claude mcp add` is needed.

## Version

**v1.2.1**: Fix Blender MCP no longer fails on Windows (UTF-8 for child Python processes); correct elapsed times in the panel; a prompt started right after enabling the add-on is no longer marked Stopped.
v1.2.0: **Fix Blender MCP** button; Check Setup also checks the Blender side (conflict with Blender Lab's "MCP" extension, missing/disabled "MCP for Blender", server not running); default server is now `uvx mcp-for-blender`; MCP startup timeout raised to 90 s.
v1.1.0: attach images and videos to a prompt.
v1.0.0: first release, based on Astra for Blender v0.13.0 (Claude Code backend). The Codex backend was removed.

## Images and videos

Click **Attach image / video** under the prompt and pick one or more files (PNG, JPG, WebP, BMP, TGA, TIFF, EXR, HDR, GIF; MP4, MOV, AVI, MKV, WebM, M4V, MPG, OGV, WMV, FLV). Attachments are sent with the next prompt only, like in a chat, and then removed.

- **Images** are downscaled to at most 1568 px and saved as JPEG by Blender itself before sending.
- **Videos**: Claude reads images, not video, so a video is sent as evenly spaced frames (default 8, set **Frames per video** in the preferences, max 20). Claude is told which frames come from which video and at what time. Frames are extracted with Blender's own Video Sequencer: no ffmpeg needed. Colours are passed through unchanged, also with custom OCIO configs such as ACES.
- At most 20 images per prompt in total. Prepared files live in the system temp folder and are deleted after sending.

## What you need

- **Claude Desktop** (claude.ai/download), with a Claude account. A standalone Claude Code CLI also works.
- **uv / uvx** (to start `blender-mcp`): `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"` on Windows.
- The **Blender MCP add-on** (`addon.py` from the blender-mcp project), enabled in Blender with its server started (port 9876).

## Install

1. Blender > Edit > Preferences > Add-ons > Install from Disk, pick `claude-for-blender-v1.2.1.zip`, enable **Claude for Blender**.
2. Enable the Blender MCP add-on and start its MCP server from its sidebar panel.
3. Open the **Claude** tab in the 3D View sidebar (N key).
4. Click **Check Setup**. It shows which engine was found (Claude Desktop or CLI), whether you are signed in, and where the Blender MCP configuration comes from.
5. If it says *Signed in: NO*, click **Sign in to Claude** and finish the sign-in in the window that opens. This is needed once: Claude Desktop signs its engine in only for its own windows, so the engine needs its own sign-in when Blender uses it.
6. Write a prompt and click **Ask Claude**. The conversation continues across prompts; **New Chat** starts a fresh one.

## How it finds things

- **Engine**: with *Claude engine* = `auto` (default) the add-on looks for the newest Claude Code bundled with Claude Desktop (Windows: `%LOCALAPPDATA%\Claude-Data\…\claude-code\<version>\…\claude.exe` or `%APPDATA%\Claude\claude-code`; macOS: `~/Library/Application Support/Claude/claude-code`). It is found again on every run, so Desktop updates don't break it. Otherwise it uses `claude` from PATH. A full path can be set in the preferences.
- **Blender MCP server**: the server named `blender` in Claude Desktop's `claude_desktop_config.json` if you configured it there, else in Claude Code's `~/.claude.json`, else the default `uvx blender-mcp`. It is passed to Claude with `--mcp-config` (inline, nothing written to disk).

## Safety and privacy

Each prompt runs `claude -p` locally in your workspace folder (default `Documents/Claude for Blender`). Built-in tools (files, shell, web) are switched off, only tools of the `blender` MCP server are pre-approved, and everything else is denied, never prompted. With **Load only the Blender MCP server** (default) other MCP servers you configured in Claude are not started. Blender MCP tools can change your scene and run Python inside Blender: save your work and use it in trusted environments.

## Troubleshooting

- **Blocked: Blender MCP server 'blender' status is 'failed'**: click **Check Setup**, then **Fix Blender MCP**. The usual cause is Blender Lab's own **"MCP" extension** (lab.blender.org): it listens on the same port 9876 with a different protocol, so the server stalls and Claude gives up. The fix disables it, installs **MCP for Blender** for the running Blender version (add-ons are per version: a 5.2 install does not carry over to 5.3), enables it and starts its server. `uvx` must be installed.
- **Not logged in**: click **Sign in to Claude**, then **Check Setup**.
- **Claude not found**: install or open Claude Desktop once, or set the path to `claude.exe` in the preferences.

## Source layout

- `claude_for_blender/__init__.py`: add-on registration and preferences.
- `claude_for_blender/bridge.py`: Claude Desktop / CLI discovery, Blender MCP config lookup, `ClaudeCLIClient`.
- `claude_for_blender/media.py`: image downscaling and video frame extraction (Blender only).
- `claude_for_blender/mcp_setup.py`: Blender-side MCP checks and the Fix Blender MCP steps.
- `claude_for_blender/operators.py`: Blender actions and task lifecycle.
- `claude_for_blender/ui.py`: sidebar panel.
- `tests/`: backend tests that run outside Blender with a fake `claude`.

## License

MIT, see [LICENSE](LICENSE).
