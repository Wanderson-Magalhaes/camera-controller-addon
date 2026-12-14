###############################################################################
# Camera Controller - Custom Playback Audio
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Play the scene's Sequencer sound strips during the add-on's custom playback.

Custom playback advances the timeline with ``scene.frame_set()`` from a timer,
so Blender's own audio (which only runs with native ``animation_play``) stays
silent. This module rebuilds the audible part of the Sequencer as an
``aud.Sequence`` on Blender's current audio device and keeps it aligned with
the custom playback frame:

- the sequence is laid out relative to the frame where playback starts, so it
  starts at position 0 on the first playback tick;
- each tick compares the audio position with the playback frame and seeks only
  when they drift apart by more than ``DRIFT_TOLERANCE_SECONDS``;
- Blender's own "Mute Audio" toggle (``scene.use_audio``), the scene volume,
  strip/channel/meta mute, strip volume and pan are respected.

Not mirrored: animated strip volume, retimed (speed-changed) sound strips,
3D speaker objects and audio inside Scene strips.
"""
import os

import bpy

from .module_access import get_main_module
from .utils import debug_print

DRIFT_TOLERANCE_SECONDS = 0.1
WATCHDOG_INTERVAL_SECONDS = 0.1

_handle = None
_origin_frame = None
_fps = None
_owner_timer = None
_packed_cache = {}


def _aud():
    """Import Audaspace on first use: ``aud`` also loads numpy, so scenes
    without sound strips (and add-on registration) never pay for it."""
    try:
        import aud
    except ImportError:  # Blender built without Audaspace.
        return None
    return aud


def _first_attr(owner, names, default=None):
    """Read the first existing attribute; new names first to skip deprecation warnings."""
    for name in names:
        if hasattr(owner, name):
            return getattr(owner, name)
    return default


def _scene_fps(scene):
    fps_base = float(scene.render.fps_base) or 1.0
    return float(scene.render.fps) / fps_base


def _child_strips(owner):
    # Blender 4.4+ exposes ``strips``; 4.2/4.3 only ``sequences``.
    strips = _first_attr(owner, ("strips", "sequences"))
    return strips if strips is not None else ()


def _channel_muted(channels, index):
    try:
        return bool(channels[int(index)].mute)
    except Exception:
        return False


def _sound_file_path(sound):
    packed = getattr(sound, "packed_file", None)
    if packed is not None:
        key = sound.name_full if hasattr(sound, "name_full") else sound.name
        cached = _packed_cache.get(key)
        if cached and os.path.exists(cached):
            return cached
        extension = os.path.splitext(sound.filepath)[1] or ".wav"
        safe_name = "".join(ch if ch.isalnum() else "_" for ch in key)
        target = os.path.join(bpy.app.tempdir or os.getcwd(), f"bcc_audio_{safe_name}{extension}")
        with open(target, "wb") as handle:
            handle.write(packed.data)
        _packed_cache[key] = target
        return target

    path = bpy.path.abspath(sound.filepath, library=sound.library)
    return path if path and os.path.isfile(path) else None


def collect_sound_entries(scene, origin_frame):
    """Return audible sound strip spans relative to ``origin_frame``.

    Each entry is ``(file_path, begin_seconds, end_seconds, skip_seconds,
    volume, pan)``, matching the arguments Blender's own scene sequence uses.
    """
    editor = getattr(scene, "sequence_editor", None)
    if editor is None:
        return []

    fps = _scene_fps(scene)
    entries = []

    def walk(strips, channels, low, high):
        for strip in strips:
            if strip.mute or _channel_muted(channels, strip.channel):
                continue
            left = float(_first_attr(strip, ("left_handle", "frame_final_start")))
            right = float(_first_attr(strip, ("right_handle", "frame_final_end")))
            start = max(left, low)
            end = min(right, high)
            if end <= start:
                continue

            if strip.type == "META":
                walk(_child_strips(strip), getattr(strip, "channels", None), start, end)
                continue
            if strip.type != "SOUND" or getattr(strip, "sound", None) is None:
                continue
            if end <= origin_frame:
                continue

            content_start = float(_first_attr(strip, ("content_start", "frame_start")))
            trim_start = float(_first_attr(strip, ("content_trim_start", "animation_offset_start"), 0.0))
            sound_offset = float(getattr(strip, "sound_offset", 0.0))
            skip = (start - content_start + trim_start) / fps + sound_offset
            begin = (start - origin_frame) / fps
            if begin < 0.0:
                skip -= begin
                begin = 0.0

            path = _sound_file_path(strip.sound)
            if not path:
                debug_print(f"Playback audio: sound file not found for strip '{strip.name}'")
                continue
            entries.append((
                path,
                begin,
                (end - origin_frame) / fps,
                max(0.0, skip),
                float(getattr(strip, "volume", 1.0)),
                float(getattr(strip, "pan", 0.0)),
            ))

    walk(_child_strips(editor), getattr(editor, "channels", None), float("-inf"), float("inf"))
    return entries


def _build_sequence(aud, device, entries, fps):
    try:
        sequence = aud.Sequence(int(device.channels), float(device.rate), float(fps), False)
    except Exception:
        sequence = aud.Sequence()
        sequence.fps = float(fps)
    for path, begin, end, skip, volume, pan in entries:
        entry = sequence.add(aud.Sound(path), begin, end, skip)
        entry.setAnimationData(aud.AP_VOLUME, 0, [volume], False)
        if pan:
            entry.setAnimationData(aud.AP_PANNING, 0, [pan], False)
    return sequence


def is_playing():
    return _handle is not None


def start(scene, frame, owner_timer=None):
    """Start the Sequencer audio at ``frame``. Safe to call when there is none."""
    global _handle, _origin_frame, _fps, _owner_timer
    stop()
    if scene is None or not getattr(scene, "use_audio", True):
        return False
    try:
        fps = _scene_fps(scene)
        entries = collect_sound_entries(scene, float(frame))
        if not entries or fps <= 0.0:
            return False
        aud = _aud()
        if aud is None:
            return False
        device = aud.Device()
        handle = device.play(_build_sequence(aud, device, entries, fps))
        handle.volume = float(getattr(scene, "audio_volume", 1.0))
    except Exception as exc:
        debug_print(f"Playback audio could not start: {exc}")
        return False

    _handle = handle
    _origin_frame = float(frame)
    _fps = fps
    _owner_timer = owner_timer
    if not bpy.app.timers.is_registered(_watchdog):
        bpy.app.timers.register(_watchdog, first_interval=WATCHDOG_INTERVAL_SECONDS, persistent=True)
    debug_print(f"Playback audio started at frame {frame:.2f} with {len(entries)} strip(s)")
    return True


def sync(playback_frame):
    """Seek the audio back onto the playback frame when it drifts."""
    if _handle is None:
        return
    try:
        if _handle.status != _aud().STATUS_PLAYING:
            return
        expected = (float(playback_frame) - _origin_frame) / _fps
        if abs(_handle.position - expected) > DRIFT_TOLERANCE_SECONDS:
            _handle.position = max(0.0, expected)
    except Exception as exc:
        debug_print(f"Playback audio sync error: {exc}")
        stop()


def position_seconds():
    """Audio position relative to the playback start frame, or None."""
    try:
        return float(_handle.position) if _handle is not None else None
    except Exception:
        return None


def stop():
    global _handle, _origin_frame, _fps, _owner_timer
    handle = _handle
    _handle = None
    _origin_frame = None
    _fps = None
    _owner_timer = None
    if handle is not None:
        try:
            handle.stop()
        except Exception:
            pass
    if bpy.app.timers.is_registered(_watchdog):
        bpy.app.timers.unregister(_watchdog)


def _watchdog():
    """Stop the audio when custom playback ends through any path."""
    if _handle is None:
        return None
    main = get_main_module()
    playback_active = bool(main is not None and getattr(main, "custom_playback_active", False))
    timer_alive = _owner_timer is None or bpy.app.timers.is_registered(_owner_timer)
    if not playback_active or not timer_alive:
        stop()
        return None
    return WATCHDOG_INTERVAL_SECONDS
