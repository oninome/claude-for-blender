"""Turn user images and videos into JPEG files Claude can read. Main thread only (uses bpy).

Claude reads images, not video, so a video becomes a few evenly spaced frames.
Everything is done with Blender itself (image loading, and the Video Sequencer
for frames) so no ffmpeg or Python packages are needed.
"""

import os
import shutil
import tempfile
import uuid

import bpy

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga", ".tif", ".tiff", ".exr", ".hdr", ".gif")
VIDEO_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpg", ".mpeg", ".ogv", ".wmv", ".flv")
FILTER_GLOB = ";".join("*" + e for e in IMAGE_EXTS + VIDEO_EXTS)

IMAGE_MAX_SIDE = 1568  # larger images are downscaled by the API anyway
FRAME_MAX_SIDE = 1024
JPEG_QUALITY = 85
GIF_MAX_BYTES = 3 * 1024 * 1024


def media_dir():
    path = os.path.join(tempfile.gettempdir(), "claude_for_blender", "media")
    os.makedirs(path, exist_ok=True)
    return path


def clear_media_dir():
    shutil.rmtree(os.path.join(tempfile.gettempdir(), "claude_for_blender", "media"), ignore_errors=True)


def kind_of(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTS:
        return "IMAGE"
    if ext in VIDEO_EXTS:
        return "VIDEO"
    return None


def _out_path(suffix=".jpg"):
    return os.path.join(media_dir(), uuid.uuid4().hex + suffix)


def _fit(width, height, max_side):
    scale = min(1.0, float(max_side) / max(width, height, 1))
    return max(1, round(width * scale)), max(1, round(height * scale))


def prepare_image(path):
    """Return (prepared_file, info). Downscales and re-encodes as JPEG via Blender."""
    if path.lower().endswith(".gif"):
        # Blender can't read GIF; the API accepts it as is (first frame only).
        if os.path.getsize(path) > GIF_MAX_BYTES:
            raise ValueError("GIF is too large (max 3 MB).")
        out = _out_path(".gif")
        shutil.copyfile(path, out)
        return out, "image"
    img = bpy.data.images.load(path, check_existing=False)
    try:
        width, height = img.size
        if not width or not height:
            raise ValueError(f"Blender could not read the image: {os.path.basename(path)}")
        new_w, new_h = _fit(width, height, IMAGE_MAX_SIDE)
        if (new_w, new_h) != (width, height):
            img.scale(new_w, new_h)
        out = _out_path(".jpg")
        img.file_format = 'JPEG'
        img.save(filepath=out, quality=JPEG_QUALITY)
        return out, f"image {new_w}x{new_h}"
    finally:
        bpy.data.images.remove(img)


def _enum_ids(owner, prop):
    return [i.identifier for i in owner.bl_rna.properties[prop].enum_items]


def _raw_name(names):
    for wanted in ("Non-Color", "Raw", "Utility - Raw"):
        if wanted in names:
            return wanted
    return next((n for n in names if "raw" in n.lower()), None)


def _passthrough_color(scene, strip):
    """Make the frame bytes equal the video bytes, whatever OCIO config is active.

    Tagging the strip, the sequencer and the view as raw data skips every
    colour conversion. Without this, custom OCIO configs (e.g. ACES set through
    the OCIO environment variable) wash the frames out.
    """
    try:
        raw = _raw_name(_enum_ids(strip.colorspace_settings, "name"))
        if raw:
            strip.colorspace_settings.name = raw
            scene.sequencer_colorspace_settings.name = raw
        views = _enum_ids(scene.view_settings, "view_transform")
        for name in ("Raw", "Standard"):
            if name in views:
                scene.view_settings.view_transform = name
                break
        scene.view_settings.look = 'None'
        scene.view_settings.exposure = 0.0
        scene.view_settings.gamma = 1.0
    except Exception:
        pass  # best effort: frames are still usable with a colour shift


def prepare_video(path, frame_count=8):
    """Return (list of (frame_file, seconds), info). Uses a temporary scene and the sequencer."""
    clip = bpy.data.movieclips.load(path, check_existing=False)
    try:
        width, height = clip.size
        total = int(clip.frame_duration)
        fps = float(clip.fps or 24.0)
    finally:
        bpy.data.movieclips.remove(clip)
    if not width or not height or total <= 0:
        raise ValueError(f"Blender could not read the video: {os.path.basename(path)}")

    frame_count = max(1, min(int(frame_count), total))
    # Evenly spaced, centred in each segment so the first and last frames (often black) are avoided.
    frames = sorted({1 + int((i + 0.5) * total / frame_count) for i in range(frame_count)})
    frames = [min(max(f, 1), total) for f in frames]

    out_w, out_h = _fit(width, height, FRAME_MAX_SIDE)
    scene = bpy.data.scenes.new("ClaudeForBlender_frames")
    try:
        render = scene.render
        render.resolution_x, render.resolution_y, render.resolution_percentage = out_w, out_h, 100
        render.use_sequencer = True
        render.use_compositing = False
        render.use_stamp = False
        render.image_settings.file_format = 'JPEG'
        render.image_settings.quality = JPEG_QUALITY
        render.image_settings.color_mode = 'RGB'
        editor = scene.sequence_editor_create()
        # Blender 4.4+ names it `strips`; an empty collection is falsy, so test the attribute.
        strips = editor.strips if hasattr(editor, "strips") else editor.sequences
        strip = strips.new_movie(name="video", filepath=path, channel=1, frame_start=1)
        try:
            strip.fit_method = 'FIT'
        except Exception:
            pass
        _passthrough_color(scene, strip)
        scene.frame_start, scene.frame_end = 1, max(total, 1)

        results = []
        for frame in frames:
            out = _out_path(".jpg")
            scene.frame_current = frame
            render.filepath = out
            # render(scene=...) renders the frame of the *context* scene, so
            # override the context instead; the user's scene is never touched.
            with bpy.context.temp_override(scene=scene):
                bpy.ops.render.render(write_still=True)
            if not os.path.isfile(out):
                raise RuntimeError("Blender did not write the video frame.")
            results.append((out, (frame - 1) / fps))
    finally:
        bpy.data.scenes.remove(scene)

    duration = total / fps
    return results, f"video {duration:.1f}s, {len(results)} frames"
