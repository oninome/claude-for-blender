bl_info = {
    "name": "Claude for Blender",
    "author": "Gianluca Magurno",
    "version": (1, 2, 1),
    "blender": (5, 2, 0),
    "location": "View3D > Sidebar > Claude",
    "description": "Prompt Claude from inside Blender, using the Claude Desktop engine and Blender MCP",
    "category": "3D View",
}

import bpy
import importlib
import sys
from bpy.props import (
    StringProperty,
    BoolProperty,
    PointerProperty,
    FloatProperty,
    CollectionProperty,
    IntProperty,
)

# Blender can keep add-on submodules alive when a ZIP is updated in place.
# Reload the cached package modules; bridge first because operators imports it.
for _name in ("bridge", "media", "mcp_setup", "operators", "ui"):
    _full = f"{__package__}.{_name}"
    if _full in sys.modules:
        importlib.reload(sys.modules[_full])

from . import bridge, media, mcp_setup, operators, ui


class ClaudeForBlenderPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    claude_command: StringProperty(
        name="Claude engine",
        default="auto",
        description=(
            "'auto' uses the Claude Code engine bundled with Claude Desktop (found again after every "
            "Desktop update), then a standalone Claude Code CLI. A full path to claude.exe also works"
        ),
    )
    claude_model: StringProperty(
        name="Model",
        default="",
        description="Model alias or full name (e.g. sonnet, opus). Blank = Claude default",
    )
    workspace: StringProperty(
        name="Workspace",
        default="",
        subtype='DIR_PATH',
        description="Folder Claude runs in. Blank = Documents/Claude for Blender",
    )
    mcp_server_name: StringProperty(
        name="Blender MCP server name",
        default="blender",
        description="Name of the Blender MCP server in claude_desktop_config.json (default config: uvx mcp-for-blender)",
    )
    strict_mcp: BoolProperty(
        name="Load only the Blender MCP server",
        default=True,
        description="Other MCP servers configured in Claude are not started for prompts sent from Blender",
    )
    approve_blender_mcp: BoolProperty(
        name="Allow Blender MCP tools",
        default=True,
        description="Pre-approve tools of the Blender MCP server only. Everything else is always denied",
    )
    video_frames: IntProperty(
        name="Frames per video",
        default=8,
        min=1,
        max=20,
        description="Claude sees videos as this many evenly spaced frames. More frames = more detail and more usage",
    )
    extra_args: StringProperty(name="Extra arguments", default="", description="Advanced: arguments appended to the claude command")

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"Claude for Blender v{bridge.BUILD_VERSION}", icon='INFO')
        layout.prop(self, "claude_command")
        layout.prop(self, "claude_model")
        layout.prop(self, "workspace")
        layout.prop(self, "mcp_server_name")
        layout.prop(self, "strict_mcp")
        layout.prop(self, "approve_blender_mcp")
        layout.prop(self, "video_frames")
        layout.prop(self, "extra_args")


class ClaudeForBlenderHistoryItem(bpy.types.PropertyGroup):
    text: StringProperty(name="Prompt", default="")


class ClaudeForBlenderAttachment(bpy.types.PropertyGroup):
    name: StringProperty(name="Name", default="")
    source: StringProperty(name="Source file", default="")
    kind: StringProperty(name="Kind", default="IMAGE")  # IMAGE or VIDEO
    info: StringProperty(name="Info", default="")
    # Prepared JPEG files (one per image, several per video), "|"-separated,
    # with matching timestamps in seconds for video frames.
    files: StringProperty(name="Prepared files", default="")
    times: StringProperty(name="Frame times", default="")


class ClaudeForBlenderState(bpy.types.PropertyGroup):
    prompt: StringProperty(
        name="Prompt",
        default="Inspect the current Blender scene and describe it. Do not modify anything.",
    )
    output: StringProperty(name="Output", default="Ready")
    status: StringProperty(name="Status", default="Idle")
    running: BoolProperty(default=False)
    elapsed: FloatProperty(default=0.0)
    progress_phase: FloatProperty(default=0.0, min=0.0, max=1.0)
    progress_tick: IntProperty(default=0, min=0)
    approval_note: StringProperty(name="Approval", default="")
    show_history: BoolProperty(name="Recent prompts", default=False)
    prompt_history: CollectionProperty(type=ClaudeForBlenderHistoryItem)
    history_limit: IntProperty(default=8, min=1, max=20)
    attachments: CollectionProperty(type=ClaudeForBlenderAttachment)


classes = (ClaudeForBlenderPreferences, ClaudeForBlenderHistoryItem, ClaudeForBlenderAttachment, ClaudeForBlenderState)


def _reset_running_flags(*_args):
    # A running CLI process cannot survive an add-on reload, Blender restart or
    # file load. Clear only transient runtime flags; prompt history is kept.
    # A deferred reset must not cancel a prompt started in the meantime.
    if operators.is_busy():
        return None
    for scene in bpy.data.scenes:
        state = getattr(scene, "claude_blender_state", None)
        if state and state.running:
            state.running = False
            state.status = 'Stopped'
            state.approval_note = ''
    return None  # also used as a one-shot timer


@bpy.app.handlers.persistent
def _on_load_post(*_args):
    _reset_running_flags()


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    operators.register()
    ui.register()
    bpy.types.Scene.claude_blender_state = PointerProperty(type=ClaudeForBlenderState)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    # bpy.data is restricted while add-ons register at startup: defer the reset.
    try:
        _reset_running_flags()
    except AttributeError:
        bpy.app.timers.register(_reset_running_flags, first_interval=0.1)


def unregister():
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if hasattr(bpy.types.Scene, "claude_blender_state"):
        del bpy.types.Scene.claude_blender_state
    ui.unregister()
    operators.unregister()
    bridge.close_client()
    media.clear_media_dir()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
