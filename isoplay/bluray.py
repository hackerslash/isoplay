"""Names of the optional decryption providers loaded by libbluray at runtime."""
import sys

LOADER_SUFFIX = {"darwin": ".dylib", "win32": ".dll"}.get(sys.platform, ".so.0")
_ABI_SUFFIX = {"darwin": ".0", "win32": "-0"}.get(sys.platform, "")
DECRYPTION_LIBS = {name: name + _ABI_SUFFIX + LOADER_SUFFIX for name in ("libaacs", "libbdplus")}

SEC_VIDEO, SEC_AUDIO = range(0x1B00, 0x1B20), range(0x1A00, 0x1A20)


def pip_graph(video_pid, full, audio_pid, tracks):
    """mpv's lavfi-complex for the picture-in-picture video and commentary audio a BD-J or HDMV program
    turned on (pids from the patched libmpv's isoplay-bluray-pip), or "" when plain playback does."""
    by_pid = {(t.get("type"), t.get("src-id")): t["id"] for t in tracks}
    sub_v = by_pid.get(("video", video_pid)) if video_pid > 0 else None
    sub_a = by_pid.get(("audio", audio_pid)) if audio_pid > 0 else None
    main_v = next((t for t in tracks if t.get("type") == "video" and t.get("src-id") not in SEC_VIDEO), None)
    audio = [t for t in tracks if t.get("type") == "audio" and t.get("src-id") not in SEC_AUDIO]
    main_a = next((t for t in audio if t.get("selected")), audio[0] if audio else None)
    if not main_v or not (sub_v or sub_a and main_a):
        return ""
    w, h = main_v.get("demux-w") or 1920, main_v.get("demux-h") or 1080
    parts = []
    if not sub_v:
        parts.append(f"[vid{main_v['id']}]null[vo]")
    elif full:
        parts.append(f"[vid{sub_v}]scale={w}:{h}[p]")
        parts.append(f"[vid{main_v['id']}][p]overlay=0:0:eof_action=pass[vo]")
    else:
        # ponytail: the playlist's PiP position metadata isn't in libbluray's public API, so the window sits
        # unscaled in the top-right corner; read the mpls pip_metadata extension if a disc needs it placed.
        parts.append(f"[vid{main_v['id']}][vid{sub_v}]overlay=W-w-W/20:H/20:eof_action=pass[vo]")
    if main_a and sub_a:
        parts.append(f"[aid{main_a['id']}][aid{sub_a}]amix=inputs=2:normalize=0:duration=first[ao]")
    elif main_a:
        parts.append(f"[aid{main_a['id']}]anull[ao]")
    return ";".join(parts)
