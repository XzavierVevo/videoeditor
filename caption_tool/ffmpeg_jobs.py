"""FFprobe helpers, FFmpeg burn-in, output paths, optional NVENC and preview."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class FFmpegError(RuntimeError):
    """Raised when ffmpeg/ffprobe fails."""


def find_executable(preferred: Optional[str], names: List[str]) -> str:
    """Resolve ffmpeg or ffprobe: explicit path if valid, else shutil.which."""
    if preferred:
        p = Path(preferred)
        if p.is_file():
            return str(p.resolve())
        raise FileNotFoundError(f"Executable not found: {preferred}")
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    raise FileNotFoundError(
        f"Could not find {' / '.join(names)} on PATH. Install FFmpeg or set the path in the app."
    )


def escape_subtitles_filter_path(path: Path) -> str:
    """
    Escape path for FFmpeg subtitles filter on Windows (drive colon).
    Use posix path; escape first ':' as \\: (e.g. C\\:/Users/...).
    """
    s = path.resolve().as_posix()
    if len(s) >= 2 and s[1] == ":":
        s = s[:1] + "\\:" + s[2:]
    return s


@contextmanager
def job_fonts_directory(caption_font: Path):
    """
    Temp directory with the caption font plus a color emoji font for libass/FFmpeg.
    Without emoji.ttf in fontsdir, emoji often render as monochrome stroked glyphs.

    Lookup order for the emoji font:
      1. ``<fonts dir>/emoji/AppleColorEmoji.ttf`` — bundled Apple-style replacement.
      2. Windows system Segoe UI Emoji.
      3. Linux Noto Color Emoji.
    """
    tmp = Path(tempfile.mkdtemp(prefix="caption_fonts_"))
    try:
        shutil.copy2(caption_font, tmp / caption_font.name)
        copied_emoji = False
        bundled_apple = caption_font.parent / "emoji" / "AppleColorEmoji.ttf"
        if bundled_apple.is_file():
            shutil.copy2(bundled_apple, tmp / "AppleColorEmoji.ttf")
            copied_emoji = True
        if not copied_emoji:
            windir = os.environ.get("WINDIR", r"C:\Windows")
            for emoji_name in ("seguiemj.ttf", "SegoeUIEmoji.ttf"):
                src = Path(windir) / "Fonts" / emoji_name
                if src.is_file():
                    shutil.copy2(src, tmp / emoji_name)
                    copied_emoji = True
                    break
        if not copied_emoji:
            noto = Path("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")
            if noto.is_file():
                shutil.copy2(noto, tmp / "NotoColorEmoji.ttf")
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ensure_unique_path(path: Path) -> Path:
    """If path exists, append _2, _3, ... before suffix."""
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    n = 2
    while True:
        cand = parent / f"{stem}_{n}{suffix}"
        if not cand.exists():
            return cand
        n += 1


# All renders are forced to exactly this number of pixels on the shorter
# side, preserving aspect ratio. Sources below this resolution are first
# upscaled (typically via the AI upscaler in caption_tool.upscale) and
# then lanczos-resized down to the exact target by the burn pass; sources
# above are downscaled directly.
TARGET_OUTPUT_SHORT_SIDE = 1080

# Legacy alias - older code paths referenced this constant.
MIN_OUTPUT_SHORT_SIDE = TARGET_OUTPUT_SHORT_SIDE

# Do not copy tags/chapters from the source into rendered MP4s.
_FFMPEG_STRIP_OUTPUT_METADATA = ("-map_chapters", "-1", "-map_metadata", "-1")

# Standard limited-range BT.709 tagging plus a forced 4:2:0 Y'CbCr pixel
# format. Combined with `format=yuv420p` in the filter chain, this guarantees
# the rendered MP4 is a vanilla H.264 stream that every player decodes with
# the correct color matrix - even when the source is tagged GBR / yuvj420p
# / full range, which would otherwise make libx264 produce a gbrp High 4:4:4
# stream that decodes with green/magenta chroma shift in most players.
_FFMPEG_OUTPUT_COLOR_TAGS = (
    "-pix_fmt",
    "yuv420p",
    "-color_range",
    "tv",
    "-colorspace",
    "bt709",
    "-color_primaries",
    "bt709",
    "-color_trc",
    "bt709",
)


def compute_target_resolution(
    width: int, height: int, target_short: int = TARGET_OUTPUT_SHORT_SIDE
) -> Tuple[int, int]:
    """Resize (width, height) so the shorter side is exactly ``target_short``.

    Aspect ratio is preserved. Output dimensions are always even (H.264 yuv420p
    requires even width/height). Both upscaling and downscaling are performed
    as needed - the burn pass uses lanczos which gives a clean result in
    either direction.
    """
    w = max(1, int(width))
    h = max(1, int(height))
    short = min(w, h)
    if short == target_short:
        new_w, new_h = w, h
    else:
        factor = float(target_short) / float(short)
        new_w = int(round(w * factor))
        new_h = int(round(h * factor))
    if new_w % 2:
        new_w += 1
    if new_h % 2:
        new_h += 1
    return new_w, new_h


# Legacy alias kept so older imports continue to work.
compute_min_resolution_target = compute_target_resolution


def ffprobe_video_meta(ffprobe_exe: str, video_path: Path) -> Tuple[float, int, int]:
    """Return duration_seconds, width, height."""
    cmd = [
        ffprobe_exe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as e:
        raise FFmpegError(e.stderr or str(e)) from e

    data: Dict[str, Any] = json.loads(proc.stdout)
    fmt = data.get("format") or {}
    duration_s = float(fmt.get("duration") or 0.0)

    width, height = 1280, 720
    for stream in data.get("streams") or []:
        if stream.get("codec_type") == "video":
            width = int(stream.get("width") or width)
            height = int(stream.get("height") or height)
            break

    if duration_s <= 0:
        raise FFmpegError("Could not read video duration (ffprobe returned 0).")
    return duration_s, width, height


def extract_video_frame(
    ffmpeg_exe: str, video_path: Path, t_seconds: float = 0.5
) -> Path:
    """Extract a single frame from video_path at t_seconds. Returns temp PNG path."""
    fd, name = tempfile.mkstemp(suffix=".png", prefix="caption_preview_")
    os.close(fd)
    out = Path(name)
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        str(max(0.0, float(t_seconds))),
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-update",
        "1",
        str(out),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as e:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        raise FFmpegError(e.stderr or str(e)) from e
    _ = proc
    if not out.is_file() or out.stat().st_size == 0:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        raise FFmpegError("ffmpeg produced no preview frame.")
    return out


def render_burned_preview_frame(
    ffmpeg_exe: str,
    input_video: Path,
    ass_path: Path,
    fonts_dir: Path,
    output_png: Path,
    t_seconds: float,
    overlays: Optional[List[Tuple[Path, int, int]]] = None,
) -> None:
    """
    Decode one video frame at t_seconds and apply the same subtitles / PNG-overlay
    pipeline as burn_subtitles / burn_subtitles_with_emoji_png_overlays, writing PNG.

    Seek style matches extract_video_frame (-ss before -i) so preview time matches
    prior Pillow-based previews.
    """
    ov = overlays or []
    ss = str(max(0.0, float(t_seconds)))
    if not ov:
        ass_esc = escape_subtitles_filter_path(ass_path)
        fonts_esc = escape_subtitles_filter_path(fonts_dir)
        vf = f"subtitles='{ass_esc}':fontsdir='{fonts_esc}'"
        cmd: List[str] = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            ss,
            "-i",
            str(input_video),
            "-vf",
            vf,
            "-frames:v",
            "1",
            str(output_png),
        ]
    else:
        ass_esc = escape_subtitles_filter_path(ass_path)
        fonts_esc = escape_subtitles_filter_path(fonts_dir)
        fc_first = f"[0:v]subtitles='{ass_esc}':fontsdir='{fonts_esc}'[s0]"
        cur = "[s0]"
        parts: List[str] = [fc_first]
        for i, (_png, ox, oy) in enumerate(ov):
            inp = i + 1
            out_tag = f"[em{i}]" if i < len(ov) - 1 else "[outvv]"
            parts.append(
                f"{cur}[{inp}:v]overlay={ox}:{oy}:format=auto:shortest=1{out_tag}"
            )
            cur = out_tag
        fc = ";".join(parts)
        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            ss,
            "-i",
            str(input_video),
        ]
        for png, _, _ in ov:
            cmd.extend(["-loop", "1", "-i", str(png)])
        cmd.extend(
            [
                "-filter_complex",
                fc,
                "-frames:v",
                "1",
                "-map",
                "[outvv]",
                str(output_png),
            ]
        )
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as e:
        try:
            output_png.unlink(missing_ok=True)
        except OSError:
            pass
        raise FFmpegError((e.stderr or "").strip() or str(e)) from e
    _ = proc
    if not output_png.is_file() or output_png.stat().st_size == 0:
        try:
            output_png.unlink(missing_ok=True)
        except OSError:
            pass
        raise FFmpegError("ffmpeg produced no preview image.")


def output_filename_for_job(batch_index: int) -> str:
    """Return ``1.mp4``, ``2.mp4``, … in batch render order (no directory)."""
    return f"{int(batch_index) + 1}.mp4"


def burn_subtitles(
    ffmpeg_exe: str,
    input_video: Path,
    ass_path: Path,
    fonts_dir: Path,
    output_video: Path,
    *,
    preview_seconds: Optional[float] = None,
    use_nvenc: bool = False,
    output_size: Optional[Tuple[int, int]] = None,
    cancel_flag: Optional[Any] = None,
) -> None:
    """Burn ASS subtitles; optional limit output duration (preview).

    When ``output_size`` is provided, a ``scale=W:H`` filter is prepended so
    libass renders directly at the output resolution (no upscale blur).
    """
    ass_esc = escape_subtitles_filter_path(ass_path)
    fonts_esc = escape_subtitles_filter_path(fonts_dir)
    vf_parts: List[str] = []
    if output_size is not None:
        ow, oh = output_size
        vf_parts.append(f"scale={int(ow)}:{int(oh)}:flags=lanczos")
    vf_parts.append(f"subtitles='{ass_esc}':fontsdir='{fonts_esc}'")
    # Force standard 4:2:0 Y'CbCr; some sources are tagged as GBR/full-range
    # (e.g. pix_fmt yuvj420p + colorspace gbr), which would otherwise cause
    # libx264 to emit a gbrp / High 4:4:4 stream that most players decode
    # with the wrong matrix (visible green/magenta chroma shift).
    vf_parts.append("format=yuv420p")
    vf = ",".join(vf_parts)

    cmd: List[str] = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(input_video),
    ]
    if preview_seconds is not None and preview_seconds > 0:
        cmd.extend(["-t", str(preview_seconds)])

    cmd.extend(["-vf", vf, "-c:a", "copy"])

    if use_nvenc:
        cmd.extend(["-c:v", "h264_nvenc", "-cq", "19", "-preset", "p4"])
    else:
        cmd.extend(["-c:v", "libx264", "-crf", "18", "-preset", "medium"])

    cmd.extend(_FFMPEG_OUTPUT_COLOR_TAGS)
    cmd.extend(_FFMPEG_STRIP_OUTPUT_METADATA)
    cmd.append(str(output_video))

    proc: Optional[subprocess.Popen[str]] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stderr is not None
        while proc.poll() is None:
            if cancel_flag is not None and cancel_flag.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                raise FFmpegError("Cancelled by user.")
            time.sleep(0.12)
        _, stderr = proc.communicate()
        if proc.returncode != 0:
            msg = (stderr or "").strip() or f"ffmpeg exited with code {proc.returncode}"
            raise FFmpegError(msg)
    except FFmpegError:
        if output_video.exists():
            try:
                output_video.unlink()
            except OSError:
                pass
        raise
    except Exception as e:
        if proc and proc.poll() is None:
            proc.kill()
        if output_video.exists():
            try:
                output_video.unlink()
            except OSError:
                pass
        raise FFmpegError(str(e)) from e


def burn_subtitles_with_emoji_png_overlays(
    ffmpeg_exe: str,
    input_video: Path,
    ass_path: Path,
    fonts_dir: Path,
    output_video: Path,
    overlays: List[Tuple[Path, int, int]],
    *,
    preview_seconds: Optional[float] = None,
    use_nvenc: bool = False,
    output_size: Optional[Tuple[int, int]] = None,
    cancel_flag: Optional[Any] = None,
) -> None:
    """Burn ASS then composite color-emoji PNGs (one encode pass).

    The optional ``output_size`` upscales the source before subtitles render so
    captions stay crisp at the target resolution. Overlay coordinates must
    already be in the target coordinate space.
    """
    if not overlays:
        burn_subtitles(
            ffmpeg_exe,
            input_video,
            ass_path,
            fonts_dir,
            output_video,
            preview_seconds=preview_seconds,
            use_nvenc=use_nvenc,
            output_size=output_size,
            cancel_flag=cancel_flag,
        )
        return

    ass_esc = escape_subtitles_filter_path(ass_path)
    fonts_esc = escape_subtitles_filter_path(fonts_dir)
    pre_parts: List[str] = []
    if output_size is not None:
        ow, oh = output_size
        pre_parts.append(f"scale={int(ow)}:{int(oh)}:flags=lanczos")
    pre_parts.append(f"subtitles='{ass_esc}':fontsdir='{fonts_esc}'")
    fc_first = f"[0:v]{','.join(pre_parts)}[s0]"
    cur = "[s0]"
    parts = [fc_first]
    # Last overlay writes to a pre-format tag so we can append the final
    # format=yuv420p step (see burn_subtitles for rationale).
    last_overlay_tag = "[ov_pre]"
    for i, (_png, ox, oy) in enumerate(overlays):
        inp = i + 1
        out_tag = f"[em{i}]" if i < len(overlays) - 1 else last_overlay_tag
        parts.append(f"{cur}[{inp}:v]overlay={ox}:{oy}:format=auto:shortest=1{out_tag}")
        cur = out_tag
    parts.append(f"{last_overlay_tag}format=yuv420p[outvv]")
    fc = ";".join(parts)

    cmd: List[str] = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
    ]
    if preview_seconds is not None and preview_seconds > 0:
        cmd.extend(["-t", str(preview_seconds)])
    cmd.extend(["-i", str(input_video)])
    for png, _, _ in overlays:
        cmd.extend(["-loop", "1", "-i", str(png)])
    cmd.extend(
        [
            "-filter_complex",
            fc,
            "-map",
            "[outvv]",
            "-map",
            "0:a?",
            "-c:a",
            "copy",
        ]
    )

    if use_nvenc:
        cmd.extend(["-c:v", "h264_nvenc", "-cq", "19", "-preset", "p4"])
    else:
        cmd.extend(["-c:v", "libx264", "-crf", "18", "-preset", "medium"])

    cmd.extend(_FFMPEG_OUTPUT_COLOR_TAGS)
    cmd.extend(_FFMPEG_STRIP_OUTPUT_METADATA)
    cmd.append(str(output_video))

    proc: Optional[subprocess.Popen[str]] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stderr is not None
        while proc.poll() is None:
            if cancel_flag is not None and cancel_flag.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                raise FFmpegError("Cancelled by user.")
            time.sleep(0.12)
        _, stderr = proc.communicate()
        if proc.returncode != 0:
            msg = (stderr or "").strip() or f"ffmpeg exited with code {proc.returncode}"
            raise FFmpegError(msg)
    except FFmpegError:
        if output_video.exists():
            try:
                output_video.unlink()
            except OSError:
                pass
        raise
    except Exception as e:
        if proc and proc.poll() is None:
            proc.kill()
        if output_video.exists():
            try:
                output_video.unlink()
            except OSError:
                pass
        raise FFmpegError(str(e)) from e


def burn_subtitles_with_emoji_png_overlays_fallback_nvenc(
    ffmpeg_exe: str,
    input_video: Path,
    ass_path: Path,
    fonts_dir: Path,
    output_video: Path,
    overlays: List[Tuple[Path, int, int]],
    *,
    preview_seconds: Optional[float] = None,
    prefer_nvenc: bool = False,
    output_size: Optional[Tuple[int, int]] = None,
    cancel_flag: Optional[Any] = None,
) -> None:
    """PNG emoji overlays; try NVENC first when requested."""
    if prefer_nvenc:
        try:
            burn_subtitles_with_emoji_png_overlays(
                ffmpeg_exe,
                input_video,
                ass_path,
                fonts_dir,
                output_video,
                overlays,
                preview_seconds=preview_seconds,
                use_nvenc=True,
                output_size=output_size,
                cancel_flag=cancel_flag,
            )
            return
        except FFmpegError as e:
            if "Cancelled" in str(e):
                raise
            if output_video.exists():
                try:
                    output_video.unlink()
                except OSError:
                    pass
    burn_subtitles_with_emoji_png_overlays(
        ffmpeg_exe,
        input_video,
        ass_path,
        fonts_dir,
        output_video,
        overlays,
        preview_seconds=preview_seconds,
        use_nvenc=False,
        output_size=output_size,
        cancel_flag=cancel_flag,
    )


def burn_subtitles_with_fallback_nvenc(
    ffmpeg_exe: str,
    input_video: Path,
    ass_path: Path,
    fonts_dir: Path,
    output_video: Path,
    *,
    preview_seconds: Optional[float] = None,
    prefer_nvenc: bool = False,
    output_size: Optional[Tuple[int, int]] = None,
    cancel_flag: Optional[Any] = None,
) -> None:
    """Try NVENC if requested; on failure retry libx264 once."""
    if prefer_nvenc:
        try:
            burn_subtitles(
                ffmpeg_exe,
                input_video,
                ass_path,
                fonts_dir,
                output_video,
                preview_seconds=preview_seconds,
                use_nvenc=True,
                output_size=output_size,
                cancel_flag=cancel_flag,
            )
            return
        except FFmpegError as e:
            if "Cancelled" in str(e):
                raise
            if output_video.exists():
                try:
                    output_video.unlink()
                except OSError:
                    pass
    burn_subtitles(
        ffmpeg_exe,
        input_video,
        ass_path,
        fonts_dir,
        output_video,
        preview_seconds=preview_seconds,
        use_nvenc=False,
        output_size=output_size,
        cancel_flag=cancel_flag,
    )


def write_temp_ass(content: str) -> Path:
    fd, name = tempfile.mkstemp(suffix=".ass", text=True)
    path = Path(name)
    try:
        path.write_text(content, encoding="utf-8-sig")
    finally:
        import os

        os.close(fd)
    return path
