import re
import bpy
from .bridge import BUILD_VERSION


def fmt_time(seconds):
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _clean_markdown(text):
    """Light display cleanup only; the stored/model output remains unchanged."""
    text = text or ""
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = text.replace("`", "")
    return text


def wrapped_lines(text, width=86, max_lines=36):
    """Word-wrap Blender labels while preserving simple bullets and paragraphs."""
    text = _clean_markdown(text)
    out = []
    truncated = False
    previous_blank = False

    for raw in text.splitlines() or [""]:
        raw = raw.rstrip()
        if not raw.strip():
            if not previous_blank and out:
                out.append("")
            previous_blank = True
            if len(out) >= max_lines:
                truncated = True
                break
            continue
        previous_blank = False

        stripped = raw.strip()
        prefix = ""
        continuation = ""
        if stripped.startswith("- ") or stripped.startswith("* "):
            stripped = stripped[2:].strip()
            prefix = "• "
            continuation = "  "

        words = stripped.split()
        if not words:
            continue
        line = prefix + words[0]
        for word in words[1:]:
            if len(line) + 1 + len(word) <= width:
                line += " " + word
            else:
                out.append(line)
                if len(out) >= max_lines:
                    truncated = True
                    break
                line = continuation + word
        if truncated:
            break
        out.append(line)
        if len(out) >= max_lines:
            truncated = True
            break

    if truncated:
        if out:
            out[-1] = out[-1].rstrip() + " …"
        else:
            out = ["…"]
    return out


def compact_prompt(text, limit=72):
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def activity_bar_text(elapsed, running):
    """Centered label for the native Blender progress bar."""
    if running:
        return f"Elapsed: {fmt_time(elapsed)}"
    return "Ready" if elapsed <= 0 else f"Last: {fmt_time(elapsed)}"


class CLAUDEBL_PT_panel(bpy.types.Panel):
    bl_label = "Claude for Blender"
    bl_idname = "CLAUDEBL_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Claude'

    def draw(self, context):
        layout = self.layout
        state = context.scene.claude_blender_state
        pref = context.preferences.addons[__package__].preferences

        header = layout.row()
        header.label(text=f"Claude + Blender MCP  •  v{BUILD_VERSION}", icon='LIGHT')

        # Setup first: users can verify Claude Desktop and sign-in before writing a prompt.
        setup = layout.row(align=True)
        setup.operator("claude_blender.check", text="Check Setup", icon='CHECKMARK')
        setup.operator("claude_blender.login", text="Sign in to Claude", icon='USER')
        fix = layout.row(align=True)
        fix.enabled = not state.running
        fix.operator("claude_blender.fix_mcp", text="Fix Blender MCP", icon='TOOL_SETTINGS')

        prompt_box = layout.box()
        prompt_box.label(text="Prompt")
        prompt_input = prompt_box.column(align=True)
        prompt_input.scale_y = 1.35
        prompt_input.prop(state, "prompt", text="")

        # Attachments travel with the next prompt only.
        attach = prompt_box.column(align=True)
        attach_row = attach.row(align=True)
        attach_row.enabled = not state.running
        attach_row.operator("claude_blender.add_media", text="Attach image / video", icon='FILE_IMAGE')
        if state.attachments:
            attach_row.operator("claude_blender.clear_media", text="", icon='TRASH')
            for index, item in enumerate(state.attachments):
                row = attach.box().row(align=True)
                row.label(text=compact_prompt(item.name, 40), icon='FILE_MOVIE' if item.kind == "VIDEO" else 'IMAGE_DATA')
                row.label(text=item.info)
                remove = row.row(align=True)
                remove.enabled = not state.running
                op = remove.operator("claude_blender.remove_media", text="", icon='X')
                op.index = index

        prompt_preview = prompt_box.box()
        prompt_preview.label(text="Prompt preview", icon='ALIGN_JUSTIFY')
        for line in wrapped_lines(state.prompt, width=84, max_lines=8):
            if line:
                prompt_preview.label(text=line)
            else:
                prompt_preview.separator(factor=0.3)

        row = layout.row(align=True)
        run = row.row(align=True)
        run.enabled = not state.running
        run.operator("claude_blender.run", text="Ask Claude", icon='PLAY')
        stop = row.row(align=True)
        stop.enabled = state.running and not state.status.startswith('Stopping') and not state.status.startswith('Force stopping')
        stop.operator("claude_blender.stop", text="Stop", icon='CANCEL')
        if state.running and (state.status.startswith('Stopping') or state.status.startswith('Force stopping')):
            force = row.row(align=True)
            force.enabled = not state.status.startswith('Force stopping')
            force.operator("claude_blender.force_stop", text="Force Stop", icon='CANCEL')
        new_chat = row.row(align=True)
        new_chat.enabled = (not state.running) or state.status.startswith('Stopping') or state.status.startswith('Force stopping')
        new_chat.operator("claude_blender.new_chat", text="New Chat", icon='FILE_REFRESH')

        # Indeterminate activity: the bar carries the elapsed label, the thin
        # runner below loops so it shows activity without faking completion.
        activity = layout.column(align=True)
        activity.scale_y = 1.15
        activity.progress(
            factor=1.0 if state.running else 0.0,
            type='BAR',
            text=activity_bar_text(state.elapsed, state.running),
        )
        runner = activity.row(align=True)
        runner.scale_y = 0.32
        runner.progress(
            factor=state.progress_phase if state.running else 0.0,
            type='BAR',
            text="",
        )

        hist_head = layout.row(align=True)
        hist_head.prop(
            state,
            "show_history",
            text=f"Recent prompts ({len(state.prompt_history)})",
            icon='TRIA_DOWN' if state.show_history else 'TRIA_RIGHT',
            emboss=False,
        )
        if state.show_history:
            hist_box = layout.box()
            if not state.prompt_history:
                hist_box.label(text="No prompt history yet.", icon='INFO')
            else:
                start = max(0, len(state.prompt_history) - 5)
                for index in range(len(state.prompt_history) - 1, start - 1, -1):
                    row = hist_box.row(align=True)
                    op = row.operator("claude_blender.use_history", text="", icon='LOOP_BACK')
                    op.index = index
                    row.label(text=compact_prompt(state.prompt_history[index].text))
                hist_box.operator("claude_blender.clear_history", text="Clear history", icon='TRASH')

        box = layout.box()
        box.label(text=f"Status: {state.status}")
        if state.running:
            box.label(text="Working", icon='TIME')
        elif state.elapsed > 0:
            if state.status == 'Done':
                box.label(text=f"Completed in {fmt_time(state.elapsed)}", icon='CHECKMARK')
            elif state.status == 'Stopped':
                box.label(text=f"Stopped after {fmt_time(state.elapsed)}", icon='CANCEL')
            elif state.status == 'Error':
                box.label(text=f"Failed after {fmt_time(state.elapsed)}", icon='ERROR')
            else:
                box.label(text=f"Elapsed {fmt_time(state.elapsed)}", icon='TIME')

        if state.approval_note:
            approval = box.box()
            for i, line in enumerate(wrapped_lines(state.approval_note, width=84, max_lines=4)):
                approval.label(text=line, icon='LOCKED' if i == 0 else 'NONE')

        result = box.box()
        result.label(text="Result", icon='TEXT')
        for line in wrapped_lines(state.output, width=88, max_lines=36):
            if line:
                result.label(text=line)
            else:
                result.separator(factor=0.35)

        note = layout.box()
        if pref.approve_blender_mcp:
            note.label(text="Only Blender MCP tools are allowed", icon='LOCKED')
        else:
            note.label(text="No tool pre-approved: Blender calls will be denied", icon='UNLOCKED')
        note.label(text="Files, shell and web tools are disabled")
        layout.label(text="Settings: Preferences > Add-ons > Claude for Blender")


classes = (CLAUDEBL_PT_panel,)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
