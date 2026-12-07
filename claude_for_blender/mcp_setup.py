"""Inspect and fix the Blender side of Blender MCP. Main thread only (uses bpy).

Claude for Blender talks to Blender through the "MCP for Blender" add-on
(ahujasid, `uvx mcp-for-blender`). Blender Lab's own "MCP" extension listens
on the same port 9876 with a different protocol: when it holds the port, the
MCP server gets answers it can't parse, stalls ~40 s per request and Claude
reports the server as failed. So the conflict is detected here, up front.
"""

import addon_utils
import bpy

from .bridge import blender_port_open, install_mcp_addon, BLENDER_MCP_PORT

MCP_FOR_BLENDER_NAME = "MCP for Blender"


def _enabled_modules():
    return set(bpy.context.preferences.addons.keys())


def find_mcp_for_blender():
    """Module name of the installed 'MCP for Blender' add-on, or None."""
    for mod in addon_utils.modules(refresh=False):
        try:
            if addon_utils.module_bl_info(mod).get("name") == MCP_FOR_BLENDER_NAME:
                return mod.__name__
        except Exception:
            continue
    return None


def blender_lab_mcp_modules():
    """Enabled Blender Lab 'MCP' extensions (module bl_ext.<repo>.mcp)."""
    return sorted(m for m in _enabled_modules() if m.startswith("bl_ext.") and m.endswith(".mcp"))


def applies_to(entry):
    """These checks only make sense when the configured server is MCP for Blender."""
    text = " ".join([str(entry.get("command") or "")] + [str(a) for a in entry.get("args") or []]).lower()
    return "mcp-for-blender" in text or "blender-mcp" in text or "blender_mcp" in text


def status():
    module = find_mcp_for_blender()
    return {
        "module": module,
        "enabled": bool(module) and module in _enabled_modules(),
        "lab": blender_lab_mcp_modules(),
        "listening": blender_port_open(),
    }


def problems(st=None):
    """Human-readable problems, most important first. Empty list = ready."""
    st = st or status()
    out = []
    if st["lab"]:
        out.append(
            f"Blender Lab 'MCP' extension is on and uses port {BLENDER_MCP_PORT} with another protocol. "
            "Click Fix Blender MCP to switch to 'MCP for Blender'."
        )
    if not st["module"]:
        out.append("'MCP for Blender' add-on is not installed for this Blender version. Click Fix Blender MCP.")
    elif not st["enabled"]:
        out.append("'MCP for Blender' add-on is installed but disabled. Click Fix Blender MCP.")
    elif not st["listening"]:
        out.append("'MCP for Blender' server is not running. Click Fix Blender MCP (or Connect in its panel).")
    return out


def fix(log):
    """Make 'MCP for Blender' the add-on serving port 9876. `log(str)` collects steps."""
    for module in blender_lab_mcp_modules():
        try:
            if hasattr(bpy.ops, "blmcp") and hasattr(bpy.ops.blmcp, "server_stop"):
                bpy.ops.blmcp.server_stop()
        except Exception:
            pass
        addon_utils.disable(module, default_set=True)
        log(f"Disabled Blender Lab MCP extension ({module}).")

    module = find_mcp_for_blender()
    if not module:
        addons_dir = bpy.utils.user_resource('SCRIPTS', path="addons", create=True)
        log(f"Installing 'MCP for Blender' into {addons_dir} (uvx mcp-for-blender install-addon)…")
        ok, output = install_mcp_addon(addons_dir)
        addon_utils.modules(refresh=True)
        module = find_mcp_for_blender()
        # Trust the file on disk over the exit code: the installer can fail
        # after copying (e.g. while printing its final message).
        if not module:
            tail = "\n".join(output.splitlines()[-6:])
            if ok:
                raise RuntimeError("Installed, but Blender can't find 'MCP for Blender'. Restart Blender and try again.\n" + tail)
            raise RuntimeError("Install failed:\n" + tail)
        log("Installed 'MCP for Blender'.")

    if module not in _enabled_modules():
        addon_utils.enable(module, default_set=True)
        log(f"Enabled 'MCP for Blender' ({module}).")

    if not blender_port_open():
        if hasattr(bpy.ops, "blendermcp") and hasattr(bpy.ops.blendermcp, "start_server"):
            bpy.ops.blendermcp.start_server()
        if blender_port_open(timeout=2.0):
            log(f"Started the 'MCP for Blender' server on port {BLENDER_MCP_PORT}.")
        else:
            log("The server did not start yet: open the 'MCP for Blender' sidebar tab and click Connect.")
    else:
        log(f"'MCP for Blender' server is listening on port {BLENDER_MCP_PORT}.")
    # Preferences are not force-saved: that would also store unrelated unsaved
    # changes. With auto-save off, Blender asks to save them on quit.
