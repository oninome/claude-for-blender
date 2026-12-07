import os
import threading
import time
import bpy
from bpy.props import IntProperty, StringProperty, CollectionProperty
from . import media, mcp_setup
from .bridge import (
    get_client, stop_client_turn, close_client, force_close_client,
    resolve_claude, claude_version, claude_auth_status, open_login_terminal,
    blender_mcp_config, effective_workspace, validate_workspace, BUILD_VERSION,
)

_lock = threading.Lock()
_pending = None
_stop_event = threading.Event()
_stop_requested_at = 0.0
_force_in_progress = False
_run_serial = 0
STOP_GRACE_SECONDS = 4.0


_run_started = 0.0


def _set_started():
    # Kept in Python, not in a FloatProperty: Blender floats are 32-bit, and
    # at time.time() magnitudes (~1.7e9 s) they round to steps of 128 s.
    global _run_started
    _run_started = time.monotonic()


def _elapsed():
    return time.monotonic() - _run_started if _run_started else 0.0


def is_busy():
    """True while a prompt worker thread is really running in this session."""
    return any(t.name == "cfb-run" and t.is_alive() for t in threading.enumerate())


def _ensure_poll_timer():
    """Ensure stop/recovery can finish even after an add-on reload."""
    if not bpy.app.timers.is_registered(_poll_result):
        bpy.app.timers.register(_poll_result, first_interval=0.12)


def prefs(context):
    return context.preferences.addons[__package__].preferences


def _workspace(pref):
    return validate_workspace(effective_workspace(bpy.path.abspath(pref.workspace)))


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def _remember_prompt(state, prompt):
    """Keep a small, de-duplicated per-scene prompt history."""
    prompt = (prompt or "").strip()
    if not prompt:
        return
    for index in range(len(state.prompt_history) - 1, -1, -1):
        if state.prompt_history[index].text == prompt:
            state.prompt_history.remove(index)
    item = state.prompt_history.add()
    item.text = prompt
    limit = max(1, int(state.history_limit or 8))
    while len(state.prompt_history) > limit:
        state.prompt_history.remove(0)


MAX_IMAGES_PER_PROMPT = 20


def _fill_attachment(item, path, video_frames):
    """Prepare a file (main thread) and store the result on the attachment item."""
    kind = media.kind_of(path)
    if kind == "IMAGE":
        out, info = media.prepare_image(path)
        files, times = [out], []
    elif kind == "VIDEO":
        frames, info = media.prepare_video(path, video_frames)
        files = [f for f, _t in frames]
        times = [f"{t:.1f}" for _f, t in frames]
    else:
        raise ValueError(f"Not an image or video: {os.path.basename(path)}")
    item.name = os.path.basename(path)
    item.source = path
    item.kind = kind
    item.info = info
    item.files = "|".join(files)
    item.times = "|".join(times)


def _item_files(item):
    return [f for f in item.files.split("|") if f]


def _remove_prepared(item):
    for path in _item_files(item):
        try:
            os.remove(path)
        except OSError:
            pass


def _collect_attachments(state, pref):
    """Return (image_paths, text_note) for the attachments; re-prepare files that vanished (temp cleanup, restart)."""
    paths, lines = [], []
    for item in state.attachments:
        if not all(os.path.isfile(f) for f in _item_files(item)):
            if not os.path.isfile(item.source):
                raise FileNotFoundError(f"Attachment no longer exists: {item.source}")
            _fill_attachment(item, item.source, pref.video_frames)
        files = _item_files(item)
        start = len(paths) + 1
        paths += files
        if item.kind == "VIDEO":
            times = ", ".join(f"{t}s" for t in item.times.split("|") if t)
            lines.append(f"- Images {start}-{len(paths)}: frames of video '{item.name}' ({item.info}) at {times}")
        else:
            lines.append(f"- Image {start}: '{item.name}'")
    if len(paths) > MAX_IMAGES_PER_PROMPT:
        raise ValueError(f"Too many images ({len(paths)}); the limit is {MAX_IMAGES_PER_PROMPT} per prompt. Remove some or use fewer video frames.")
    note = ("Attached by the user:\n" + "\n".join(lines) + "\n\n") if lines else ""
    return paths, note


def _summarize_approvals(notes):
    notes = [str(note).strip() for note in (notes or []) if str(note).strip()]
    if not notes:
        return ""
    # A server that failed to start is the one note worth showing in full.
    for note in notes:
        if note.startswith("Blocked: Blender MCP server"):
            return note
    counts = {"accepted": 0, "declined": 0, "blocked": 0, "other": 0}
    for note in notes:
        low = note.lower()
        key = next((k for k in ("accepted", "blocked", "declined") if k in low), "other")
        counts[key] += 1
    parts = [f"{n} {k}" for k, n in counts.items() if n]
    return "Blender tools: " + "  •  ".join(parts)


def _force_stop_async():
    global _pending, _force_in_progress, _run_serial
    if _force_in_progress:
        return
    _force_in_progress = True
    _run_serial += 1  # Ignore a late result from the abandoned worker.

    def worker():
        global _pending, _force_in_progress
        try:
            force_close_client()
        finally:
            with _lock:
                _pending = {"stopped": True, "message": "", "approvals": []}
            _force_in_progress = False

    threading.Thread(target=worker, daemon=True, name="cfb-force-stop").start()


def _poll_result():
    global _pending, _stop_requested_at
    scene = getattr(bpy.context, "scene", None)
    if scene is None or not hasattr(scene, "claude_blender_state"):
        return None
    state = scene.claude_blender_state
    if state.running:
        state.elapsed = max(0.0, _elapsed())
        state.progress_phase = (state.progress_phase + 0.055) % 1.0
        state.progress_tick += 1
        if (
            state.status.startswith('Stopping')
            and _stop_requested_at
            and time.time() - _stop_requested_at >= STOP_GRACE_SECONDS
        ):
            state.status = 'Force stopping…'
            _force_stop_async()
        _redraw()
    with _lock:
        result = _pending
        _pending = None
    if result is None:
        return 0.12

    state.running = False
    state.elapsed = max(0.0, _elapsed())
    if isinstance(result, Exception):
        state.status = 'Error'
        state.output = str(result)
        state.approval_note = ""
    elif result.get('stopped'):
        state.status = 'Stopped'
        state.output = 'Task stopped by user.'
        state.approval_note = _summarize_approvals(result.get('approvals'))
    else:
        state.status = 'Done'
        state.output = result.get('message') or 'Done.'
        state.approval_note = _summarize_approvals(result.get('approvals'))
    _redraw()
    return None


class CLAUDEBL_OT_run(bpy.types.Operator):
    bl_idname = 'claude_blender.run'
    bl_label = 'Ask Claude'
    bl_description = 'Send the prompt to Claude; it works on the scene through Blender MCP'

    def execute(self, context):
        global _pending, _run_serial, _stop_requested_at
        state = context.scene.claude_blender_state
        pref = prefs(context)
        if state.running:
            return {'CANCELLED'}
        prompt = state.prompt.strip()
        if not prompt:
            return {'CANCELLED'}
        try:
            ok, workspace, reason = _workspace(pref)
        except OSError as exc:
            ok, workspace, reason = False, "", str(exc)
        if not ok:
            state.status = 'Setup needed'
            state.output = reason
            return {'CANCELLED'}
        # A wrong add-on on port 9876 makes the MCP server stall for minutes
        # and then fail: catch it here instead of after a long wait.
        try:
            entry, _src = blender_mcp_config(pref.mcp_server_name)
            mcp_issues = mcp_setup.problems() if mcp_setup.applies_to(entry) else []
        except Exception:
            mcp_issues = []
        if mcp_issues:
            state.status = 'Setup needed'
            state.output = "\n".join(mcp_issues)
            return {'CANCELLED'}
        try:
            image_paths, attach_note = _collect_attachments(state, pref)
        except Exception as exc:
            state.status = 'Attachment error'
            state.output = str(exc)
            return {'CANCELLED'}

        _remember_prompt(state, prompt)
        state.running = True
        state.status = 'Working...'
        _set_started()
        state.elapsed = 0.0
        state.progress_phase = 0.0
        state.progress_tick = 0
        state.approval_note = "Connecting to Blender MCP…"
        state.output = f'Sending {len(image_paths)} image(s) to Claude…' if image_paths else 'Starting Claude…'
        full_prompt = attach_note + prompt
        # Attachments go with this prompt only, like in a chat. The worker deletes
        # the prepared files once Claude has read them.
        state.attachments.clear()
        _stop_event.clear()
        _stop_requested_at = 0.0
        _run_serial += 1
        my_serial = _run_serial
        args = (pref.claude_command, workspace, pref.claude_model, pref.approve_blender_mcp,
                pref.extra_args, pref.mcp_server_name, pref.strict_mcp)

        def worker():
            global _pending
            try:
                client = get_client(*args)
                value = client.run_turn(full_prompt, _stop_event, image_paths)
            except Exception as exc:
                value = exc
            finally:
                for path in image_paths:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            with _lock:
                if my_serial == _run_serial:
                    _pending = value

        threading.Thread(target=worker, daemon=True, name="cfb-run").start()
        _ensure_poll_timer()
        return {'FINISHED'}


class CLAUDEBL_OT_stop(bpy.types.Operator):
    bl_idname = 'claude_blender.stop'
    bl_label = 'Stop'

    def execute(self, context):
        global _stop_requested_at
        state = context.scene.claude_blender_state
        if not state.running:
            return {'CANCELLED'}
        _stop_event.set()
        _stop_requested_at = time.time()
        state.status = 'Stopping…'
        _ensure_poll_timer()
        threading.Thread(target=stop_client_turn, daemon=True, name="cfb-stop").start()
        return {'FINISHED'}


class CLAUDEBL_OT_force_stop(bpy.types.Operator):
    bl_idname = 'claude_blender.force_stop'
    bl_label = 'Force Stop'

    def execute(self, context):
        global _stop_requested_at
        state = context.scene.claude_blender_state
        if not state.running:
            return {'CANCELLED'}
        _stop_event.set()
        _stop_requested_at = time.time()
        state.status = 'Force stopping…'
        _ensure_poll_timer()
        _force_stop_async()
        return {'FINISHED'}


class CLAUDEBL_OT_new_chat(bpy.types.Operator):
    bl_idname = 'claude_blender.new_chat'
    bl_label = 'New Chat'
    bl_description = 'Forget the current conversation; the next prompt starts a new one'

    def execute(self, context):
        state = context.scene.claude_blender_state
        if state.running:
            if state.status.startswith('Stopping') or state.status.startswith('Force stopping'):
                _stop_event.set()
                state.status = 'Force stopping…'
                _ensure_poll_timer()
                _force_stop_async()
                return {'FINISHED'}
            self.report({'WARNING'}, 'Stop the running task first.')
            return {'CANCELLED'}
        close_client()
        state.status = 'Ready'
        state.output = 'New chat. The next prompt starts a fresh conversation.'
        state.approval_note = ''
        state.elapsed = 0.0
        state.progress_tick = 0
        return {'FINISHED'}


class CLAUDEBL_OT_check(bpy.types.Operator):
    bl_idname = 'claude_blender.check'
    bl_label = 'Check Setup'
    bl_description = 'Find Claude Desktop, check sign-in and the Blender MCP configuration'

    def execute(self, context):
        pref = prefs(context)
        state = context.scene.claude_blender_state
        try:
            ok, workspace, reason = _workspace(pref)
            if not ok:
                raise ValueError(reason)
            exe, source = resolve_claude(pref.claude_command)
            version, rc = claude_version(exe, workspace)
            if rc:
                raise RuntimeError(version or f'claude --version exited {rc}')
            try:
                logged_in, method = claude_auth_status(exe, workspace)
            except Exception:
                logged_in, method = False, ""
            entry, mcp_source = blender_mcp_config(pref.mcp_server_name)
            launcher = " ".join([str(entry.get("command") or entry.get("url") or "")] + [str(a) for a in entry.get("args") or []])
            mcp_st = mcp_setup.status()
            mcp_issues = mcp_setup.problems(mcp_st) if mcp_setup.applies_to(entry) else []
            if not mcp_setup.applies_to(entry):
                addon_line = "Blender side: custom MCP server, not checked"
            elif mcp_issues:
                addon_line = "Blender side: PROBLEM\n" + "\n".join("- " + p for p in mcp_issues)
            else:
                addon_line = f"Blender side: 'MCP for Blender' on, server listening ({mcp_st['module']})"
            state.output = (
                f'Claude for Blender {BUILD_VERSION}\n'
                f'Engine: {source}, Claude Code {version}\n'
                f'Path: {exe}\n'
                f'Signed in: {"yes (" + method + ")" if logged_in else "NO, click Sign in to Claude"}\n'
                f'Blender MCP: {mcp_source}\n'
                f'Launcher: {launcher}\n'
                f'{addon_line}\n'
                f'Workspace: {workspace}\n'
                'Only Blender MCP tools are allowed; files, shell and web are off.'
            )
            if not logged_in:
                state.status = 'Sign-in needed'
            elif mcp_issues:
                state.status = 'Blender MCP needs fixing'
            else:
                state.status = 'Ready'
            state.approval_note = ''
            state.elapsed = 0.0
            state.progress_tick = 0
        except Exception as exc:
            state.status = 'Setup needed'
            state.output = str(exc)
        return {'FINISHED'}


class CLAUDEBL_OT_login(bpy.types.Operator):
    bl_idname = 'claude_blender.login'
    bl_label = 'Sign in to Claude'
    bl_description = (
        "Open a window to sign in with your Claude account (one time). "
        "Claude Desktop's engine needs its own sign-in when used from Blender"
    )

    def execute(self, context):
        state = context.scene.claude_blender_state
        try:
            exe, _source = resolve_claude(prefs(context).claude_command)
            if open_login_terminal(exe):
                state.status = 'Signing in…'
                state.output = 'Finish the sign-in in the window that opened, then click Check Setup.'
            else:
                state.status = 'Sign-in needed'
                state.output = f'Run this in a terminal, then click Check Setup:\n{exe} auth login'
        except Exception as exc:
            state.status = 'Setup needed'
            state.output = str(exc)
        return {'FINISHED'}


class CLAUDEBL_OT_fix_mcp(bpy.types.Operator):
    bl_idname = 'claude_blender.fix_mcp'
    bl_label = 'Fix Blender MCP'
    bl_description = (
        "Make 'MCP for Blender' the add-on Claude talks to: disable Blender Lab's 'MCP' extension "
        "(same port, other protocol), install 'MCP for Blender' for this Blender version if missing "
        "(uvx mcp-for-blender install-addon), enable it and start its server"
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        state = context.scene.claude_blender_state
        if state.running:
            return {'CANCELLED'}
        steps = []
        try:
            mcp_setup.fix(steps.append)
            remaining = mcp_setup.problems()
        except Exception as exc:
            state.status = 'Setup needed'
            state.output = "\n".join(steps + [str(exc)])
            return {'CANCELLED'}
        state.status = 'Blender MCP needs fixing' if remaining else 'Ready'
        state.output = "\n".join(steps + (remaining or ["Blender MCP is ready. Ask Claude something."]))
        return {'FINISHED'}


class CLAUDEBL_OT_add_media(bpy.types.Operator):
    bl_idname = 'claude_blender.add_media'
    bl_label = 'Attach Images / Videos'
    bl_description = (
        'Attach images or videos to the next prompt. '
        'Videos are sent as evenly spaced frames (see Frames per video in the preferences)'
    )

    filepath: StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    filter_glob: StringProperty(default=media.FILTER_GLOB, options={'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        state = context.scene.claude_blender_state
        pref = prefs(context)
        if state.running:
            return {'CANCELLED'}
        paths = [os.path.join(self.directory, f.name) for f in self.files if f.name] or [self.filepath]
        paths = [p for p in paths if p and os.path.isfile(p)]
        if not paths:
            return {'CANCELLED'}
        added, errors = 0, []
        context.window_manager.progress_begin(0, len(paths))
        try:
            for i, path in enumerate(paths):
                item = state.attachments.add()
                try:
                    _fill_attachment(item, path, pref.video_frames)
                    added += 1
                except Exception as exc:
                    state.attachments.remove(len(state.attachments) - 1)
                    errors.append(f"{os.path.basename(path)}: {exc}")
                context.window_manager.progress_update(i + 1)
        finally:
            context.window_manager.progress_end()
        if errors:
            state.status = 'Attachment error'
            state.output = "\n".join(errors)
            self.report({'WARNING'}, f"{len(errors)} file(s) could not be attached")
        if added:
            self.report({'INFO'}, f"Attached {added} file(s)")
        return {'FINISHED'} if added else {'CANCELLED'}


class CLAUDEBL_OT_remove_media(bpy.types.Operator):
    bl_idname = 'claude_blender.remove_media'
    bl_label = 'Remove Attachment'

    index: IntProperty(default=-1)

    def execute(self, context):
        state = context.scene.claude_blender_state
        if self.index < 0 or self.index >= len(state.attachments):
            return {'CANCELLED'}
        _remove_prepared(state.attachments[self.index])
        state.attachments.remove(self.index)
        return {'FINISHED'}


class CLAUDEBL_OT_clear_media(bpy.types.Operator):
    bl_idname = 'claude_blender.clear_media'
    bl_label = 'Remove All Attachments'

    def execute(self, context):
        state = context.scene.claude_blender_state
        for item in state.attachments:
            _remove_prepared(item)
        state.attachments.clear()
        return {'FINISHED'}


class CLAUDEBL_OT_use_history(bpy.types.Operator):
    bl_idname = 'claude_blender.use_history'
    bl_label = 'Use Prompt'

    index: IntProperty(default=-1)

    def execute(self, context):
        state = context.scene.claude_blender_state
        if self.index < 0 or self.index >= len(state.prompt_history):
            return {'CANCELLED'}
        state.prompt = state.prompt_history[self.index].text
        return {'FINISHED'}


class CLAUDEBL_OT_clear_history(bpy.types.Operator):
    bl_idname = 'claude_blender.clear_history'
    bl_label = 'Clear Prompt History'

    def execute(self, context):
        context.scene.claude_blender_state.prompt_history.clear()
        return {'FINISHED'}


classes = (
    CLAUDEBL_OT_run,
    CLAUDEBL_OT_stop,
    CLAUDEBL_OT_force_stop,
    CLAUDEBL_OT_new_chat,
    CLAUDEBL_OT_check,
    CLAUDEBL_OT_login,
    CLAUDEBL_OT_fix_mcp,
    CLAUDEBL_OT_add_media,
    CLAUDEBL_OT_remove_media,
    CLAUDEBL_OT_clear_media,
    CLAUDEBL_OT_use_history,
    CLAUDEBL_OT_clear_history,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
