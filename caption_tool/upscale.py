"""Real-ESRGAN ncnn-vulkan source-video upscaler with per-source disk cache.

Workflow per source video:

1. Probe source resolution. If the shorter side already meets the target,
   skip AI upscaling entirely (lanczos in the burn pass will handle the
   final resize).
2. Build a cache key from ``(canonical path, size, mtime, model, scale)``
   and look for ``<source.parent>/.upscaled/<stem>__<model>_x<scale>_<key>.mp4``.
3. On hit, return the cached path.
4. On miss, ensure the ``realesrgan-ncnn-vulkan`` binary is available
   (auto-downloading the official Windows release into
   ``<repo>/tools/realesrgan/`` if needed), then:

      a. Extract every frame of the source as PNG into a temp dir.
      b. Run the binary to upscale frames into a second temp dir.
      c. Re-encode the upscaled frames + original audio into the cache file
         (libx264 CRF 17, the same yuv420p / BT.709 tagging the burn pass
         emits, so downstream filters never have to debate the color
         matrix).

The function returns the cached upscaled path so callers can use it as the
new source for their existing render pipeline. All AI errors are surfaced
as :class:`UpscaleError`; callers are expected to fall back to the
original source on failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import IO, Any, Callable, List, Optional, Tuple


class UpscaleError(RuntimeError):
    """Raised when AI upscaling cannot be performed or fails."""


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TARGET_SHORT_SIDE = 1080
DEFAULT_MODEL = "realesrgan-x4plus"
DEFAULT_SCALE = 4

# Per-source cache directory created next to the source video.
CACHE_DIR_NAME = ".upscaled"

# Project-relative location for the auto-downloaded ncnn-vulkan binary.
TOOLS_SUBDIR = Path("tools") / "realesrgan"

# Official v0.2.5.0 Windows release of realesrgan-ncnn-vulkan
# (latest as of 2026; xinntao/Real-ESRGAN-ncnn-vulkan).
RELEASE_URL = (
    "https://github.com/xinntao/Real-ESRGAN/releases/download/"
    "v0.2.5.0/realesrgan-ncnn-vulkan-20220424-windows.zip"
)
EXE_NAMES = ("realesrgan-ncnn-vulkan.exe", "realesrgan-ncnn-vulkan")

# Models bundled with the v0.2.5.0 binary release.
KNOWN_MODELS = {
    "realesrgan-x4plus": 4,
    "realesrgan-x4plus-anime": 4,
    "realesrnet-x4plus": 4,
    "realesr-animevideov3": 4,
}


LogCb = Callable[[str], None]


def _noop_log(_msg: str) -> None:
    return None


# ---------------------------------------------------------------------------
# Resolution helpers
# ---------------------------------------------------------------------------


def needs_ai_upscale(width: int, height: int, target_short: int = TARGET_SHORT_SIDE) -> bool:
    """True when the source short side is below the AI target.

    AI upscaling for sources already at or above the target wastes time and
    disk - the burn pass's lanczos downscale is sufficient.
    """
    short = min(int(width), int(height))
    return short < int(target_short)


# ---------------------------------------------------------------------------
# Binary discovery / auto-download
# ---------------------------------------------------------------------------


def _which_realesrgan() -> Optional[Path]:
    for name in EXE_NAMES:
        p = shutil.which(name)
        if p:
            return Path(p)
    return None


def _find_in_dir(root: Path) -> Optional[Path]:
    if not root.is_dir():
        return None
    for name in EXE_NAMES:
        for hit in root.rglob(name):
            if hit.is_file():
                return hit
    return None


def find_realesrgan(project_root: Path, custom_path: Optional[str] = None) -> Optional[Path]:
    """Locate ``realesrgan-ncnn-vulkan`` without downloading.

    Lookup order: explicit ``custom_path`` -> system PATH -> tools dir.
    """
    if custom_path:
        p = Path(custom_path)
        if p.is_file():
            return p.resolve()
    on_path = _which_realesrgan()
    if on_path is not None:
        return on_path
    return _find_in_dir(project_root / TOOLS_SUBDIR)


def download_realesrgan(project_root: Path, log_cb: LogCb = _noop_log) -> Path:
    """Download and extract the official Windows release into ``tools/realesrgan/``."""
    if platform.system().lower() != "windows":
        raise UpscaleError(
            "Auto-download only supports Windows. Install realesrgan-ncnn-vulkan "
            "manually and ensure it is on PATH or under tools/realesrgan/."
        )
    tools_dir = project_root / TOOLS_SUBDIR
    tools_dir.mkdir(parents=True, exist_ok=True)
    zip_path = tools_dir / "realesrgan-ncnn-vulkan.zip"
    log_cb(f"Downloading Real-ESRGAN ncnn-vulkan (~45 MB) from {RELEASE_URL} ...")
    try:
        with urllib.request.urlopen(RELEASE_URL, timeout=120) as resp, open(zip_path, "wb") as out:
            shutil.copyfileobj(resp, out)
    except Exception as e:  # noqa: BLE001 - surface any network / IO error uniformly
        raise UpscaleError(f"Could not download Real-ESRGAN: {e}") from e
    log_cb("Extracting Real-ESRGAN archive ...")
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(tools_dir)
    except zipfile.BadZipFile as e:
        raise UpscaleError(f"Downloaded archive is not a valid zip: {e}") from e
    finally:
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass
    exe = _find_in_dir(tools_dir)
    if exe is None:
        raise UpscaleError(
            "Real-ESRGAN binary not found inside extracted archive. Try removing "
            f"{tools_dir} and retrying."
        )
    log_cb(f"Real-ESRGAN ready at {exe}")
    return exe


def ensure_realesrgan(
    project_root: Path,
    custom_path: Optional[str] = None,
    log_cb: LogCb = _noop_log,
) -> Path:
    """Return a usable path to the binary, downloading on first use if needed."""
    found = find_realesrgan(project_root, custom_path)
    if found is not None:
        return found
    return download_realesrgan(project_root, log_cb=log_cb)


# ---------------------------------------------------------------------------
# Cache key + path
# ---------------------------------------------------------------------------


def _cache_key(src: Path, model: str, scale: int) -> str:
    s = src.stat()
    raw = (
        f"{src.resolve().as_posix()}|{s.st_size}|{int(s.st_mtime)}|{model}|{scale}"
    ).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def cached_upscale_path(src: Path, model: str, scale: int) -> Path:
    """Deterministic cache filepath for the upscaled version of ``src``."""
    key = _cache_key(src, model, scale)
    safe_model = model.replace(os.sep, "_").replace("/", "_")
    return src.parent / CACHE_DIR_NAME / f"{src.stem}__{safe_model}_x{scale}_{key}.mp4"


# ---------------------------------------------------------------------------
# ffprobe helpers (small, local; avoids importing ffmpeg_jobs to keep the
# upscale module independent and easier to reuse).
# ---------------------------------------------------------------------------


def _ffprobe_streams(ffprobe_exe: str, video_path: Path) -> dict:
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
        raise UpscaleError(e.stderr or str(e)) from e
    return json.loads(proc.stdout)


def _video_fps(meta: dict) -> float:
    """Best-effort fps from ffprobe output. Falls back to 30."""
    for st in meta.get("streams") or []:
        if st.get("codec_type") != "video":
            continue
        for key in ("avg_frame_rate", "r_frame_rate"):
            v = st.get(key) or ""
            if "/" in v:
                num, den = v.split("/", 1)
                try:
                    n = float(num)
                    d = float(den)
                    if d > 0 and n > 0:
                        return n / d
                except ValueError:
                    continue
            else:
                try:
                    f = float(v)
                    if f > 0:
                        return f
                except ValueError:
                    continue
    return 30.0


def _has_audio_stream(meta: dict) -> bool:
    return any((st.get("codec_type") == "audio") for st in (meta.get("streams") or []))


# ---------------------------------------------------------------------------
# Subprocess runner with cancellation support
# ---------------------------------------------------------------------------


def _drain_stream(stream: "IO[str]", sink: List[str]) -> None:
    """Read a child-process pipe to EOF in 4 KB chunks.

    Run on a background thread so long-running children that print a lot
    to stderr (e.g. realesrgan-ncnn-vulkan emits per-frame progress lines)
    never block on a full OS pipe buffer. Without this, the child wedges
    on its next write and the parent's ``proc.poll()`` never returns.
    """
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            sink.append(chunk)
    except (OSError, ValueError):
        return
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _run(
    cmd: List[str],
    *,
    cancel_flag: Optional[Any] = None,
    err_label: str,
) -> None:
    proc: Optional[subprocess.Popen[str]] = None
    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []
    t_out: Optional[threading.Thread] = None
    t_err: Optional[threading.Thread] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.stdout is not None:
            t_out = threading.Thread(
                target=_drain_stream, args=(proc.stdout, stdout_chunks), daemon=True
            )
            t_out.start()
        if proc.stderr is not None:
            t_err = threading.Thread(
                target=_drain_stream, args=(proc.stderr, stderr_chunks), daemon=True
            )
            t_err.start()
        while proc.poll() is None:
            if cancel_flag is not None and cancel_flag.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                raise UpscaleError("Cancelled by user.")
            time.sleep(0.2)
        if t_out is not None:
            t_out.join(timeout=5)
        if t_err is not None:
            t_err.join(timeout=5)
        if proc.returncode != 0:
            stderr_msg = "".join(stderr_chunks).strip()
            stdout_msg = "".join(stdout_chunks).strip()
            tail = stderr_msg or stdout_msg or f"exited with code {proc.returncode}"
            # Limit error spam to the last ~1.5 KB - long stderr from
            # realesrgan can flood the GUI log.
            if len(tail) > 1500:
                tail = "...\n" + tail[-1500:]
            raise UpscaleError(f"{err_label} failed: {tail}")
    except UpscaleError:
        raise
    except Exception as e:  # noqa: BLE001
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        raise UpscaleError(f"{err_label} failed: {e}") from e


def _progress_watcher(
    target_dir: Path,
    total: int,
    log_cb: LogCb,
    stop_event: threading.Event,
    label: str,
    interval: float = 3.0,
    heartbeat: float = 30.0,
) -> None:
    """Poll ``target_dir`` for ``frame_*.png`` count and emit progress logs.

    Logs a line every time the count changes, and a heartbeat line if no
    new frames have been written in ``heartbeat`` seconds (so the user knows
    the GUI hasn't frozen even when Real-ESRGAN is grinding on a single
    large frame). Designed to be safe to call from a daemon thread - all
    errors (e.g. directory deleted mid-poll) are swallowed.
    """
    last_count = -1
    last_emit = time.monotonic()
    while not stop_event.is_set():
        try:
            count = sum(1 for _ in target_dir.glob("frame_*.png"))
        except OSError:
            count = last_count
        now = time.monotonic()
        if count != last_count:
            try:
                log_cb(f"{label}: {count} / {total} frames")
            except Exception:  # noqa: BLE001 - log callback errors must not kill the watcher
                pass
            last_count = count
            last_emit = now
        elif count > 0 and (now - last_emit) >= heartbeat:
            try:
                log_cb(
                    f"{label}: still {count} / {total} frames "
                    f"(no new output in {int(heartbeat)}s; Real-ESRGAN is processing)"
                )
            except Exception:  # noqa: BLE001
                pass
            last_emit = now
        if stop_event.wait(interval):
            break


def _stash_done_inputs(in_dir: Path, out_dir: Path, stash_dir: Path) -> int:
    """Move input frames whose upscaled twin already exists into ``stash_dir``.

    Lets a re-run of Real-ESRGAN process only the remaining frames - the
    binary has no built-in skip-existing flag and would otherwise reprocess
    everything from scratch.
    """
    stash_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for f in in_dir.glob("frame_*.png"):
        if (out_dir / f.name).is_file():
            target = stash_dir / f.name
            try:
                if target.exists():
                    target.unlink()
                shutil.move(str(f), str(target))
                moved += 1
            except OSError:
                continue
    return moved


def _restore_stash(stash_dir: Path, in_dir: Path) -> None:
    """Move every file from ``stash_dir`` back into ``in_dir``. Best-effort."""
    if not stash_dir.is_dir():
        return
    for f in stash_dir.glob("frame_*.png"):
        target = in_dir / f.name
        try:
            if target.exists():
                f.unlink()
            else:
                shutil.move(str(f), str(target))
        except OSError:
            continue
    try:
        stash_dir.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Core upscale routine
# ---------------------------------------------------------------------------


_X264_OUTPUT_TAGS = (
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
    "-map_chapters",
    "-1",
    "-map_metadata",
    "-1",
)


def _upscale_video(
    *,
    realesrgan_exe: Path,
    ffmpeg_exe: str,
    ffprobe_exe: str,
    src: Path,
    dst: Path,
    model: str,
    scale: int,
    key_hash: str,
    log_cb: LogCb,
    cancel_flag: Optional[Any],
) -> None:
    meta = _ffprobe_streams(ffprobe_exe, src)
    fps = _video_fps(meta)
    has_audio = _has_audio_stream(meta)

    # Deterministic per-source workdir lets an interrupted upscale resume
    # without losing already-processed frames - the same key_hash that
    # names the final cache file names the workdir.
    workdir = Path(tempfile.gettempdir()) / f"caption_upscale_{key_hash}"
    frames_in = workdir / "in"
    frames_out = workdir / "out"
    extract_marker = workdir / "_extracted.marker"
    stash_dir = workdir / "_done_stash"

    workdir.mkdir(parents=True, exist_ok=True)
    frames_in.mkdir(parents=True, exist_ok=True)
    frames_out.mkdir(parents=True, exist_ok=True)
    # Defensive: a stash left behind by a previously-killed process should
    # be merged back into in/ before we count anything.
    _restore_stash(stash_dir, frames_in)

    cleanup_on_success = False
    try:
        # ---- Frame extraction (skip if a complete extraction is on disk) ----
        existing_in = sum(1 for _ in frames_in.glob("frame_*.png"))
        if extract_marker.is_file() and existing_in > 0:
            log_cb(f"Reusing previously extracted frames ({existing_in} found).")
        else:
            for p in frames_in.glob("*.png"):
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                extract_marker.unlink()
            except OSError:
                pass
            log_cb("Extracting source frames for upscale ...")
            extract_cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-vsync",
                "0",
                str(frames_in / "frame_%08d.png"),
            ]
            _run(extract_cmd, cancel_flag=cancel_flag, err_label="ffmpeg (frame extract)")
            extract_marker.touch()

        frame_count = sum(1 for _ in frames_in.glob("frame_*.png"))
        if frame_count == 0:
            raise UpscaleError("No frames were extracted from the source video.")

        # ---- Upscale (skip frames whose output already exists on disk) ----
        already_done = sum(
            1 for f in frames_in.glob("frame_*.png") if (frames_out / f.name).is_file()
        )
        remaining = frame_count - already_done

        if remaining == 0:
            log_cb(
                f"All {frame_count} frames already upscaled in temp cache; "
                "skipping AI step."
            )
        else:
            if already_done > 0:
                log_cb(
                    f"Resuming upscale: {already_done} / {frame_count} frames "
                    f"already done; processing remaining {remaining} ..."
                )
            else:
                log_cb(
                    f"Upscaling {frame_count} frames with Real-ESRGAN model "
                    f"'{model}' at x{scale} (slow on first run; result is cached "
                    "to disk so future renders of this source are instant) ..."
                )

            stashed = (
                _stash_done_inputs(frames_in, frames_out, stash_dir)
                if already_done > 0
                else 0
            )

            stop_evt = threading.Event()
            watcher = threading.Thread(
                target=_progress_watcher,
                args=(frames_out, frame_count, log_cb, stop_evt, "Real-ESRGAN progress"),
                daemon=True,
            )
            watcher.start()
            try:
                upscale_cmd = [
                    str(realesrgan_exe),
                    "-i",
                    str(frames_in),
                    "-o",
                    str(frames_out),
                    "-n",
                    model,
                    "-s",
                    str(int(scale)),
                    "-f",
                    "png",
                ]
                _run(
                    upscale_cmd,
                    cancel_flag=cancel_flag,
                    err_label="realesrgan-ncnn-vulkan",
                )
            finally:
                stop_evt.set()
                watcher.join(timeout=5)
                if stashed > 0:
                    _restore_stash(stash_dir, frames_in)

        produced = sum(1 for _ in frames_out.glob("frame_*.png"))
        if produced == 0:
            raise UpscaleError("Real-ESRGAN produced no output frames.")
        if produced < frame_count:
            log_cb(
                f"Warning: Real-ESRGAN wrote {produced}/{frame_count} frames; "
                "encoding what is available."
            )

        # ---- Encode the cache video ----
        log_cb("Encoding upscaled cache video ...")
        dst.parent.mkdir(parents=True, exist_ok=True)
        encode_cmd: List[str] = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-framerate",
            f"{fps:.6f}",
            "-i",
            str(frames_out / "frame_%08d.png"),
        ]
        if has_audio:
            encode_cmd.extend(["-i", str(src)])
        encode_cmd.extend(
            [
                "-map",
                "0:v",
            ]
        )
        if has_audio:
            encode_cmd.extend(["-map", "1:a?", "-c:a", "copy"])
        encode_cmd.extend(
            [
                "-c:v",
                "libx264",
                "-crf",
                "17",
                "-preset",
                "medium",
            ]
        )
        encode_cmd.extend(_X264_OUTPUT_TAGS)
        encode_cmd.append(str(dst))
        _run(encode_cmd, cancel_flag=cancel_flag, err_label="ffmpeg (cache encode)")

        if not dst.is_file() or dst.stat().st_size == 0:
            raise UpscaleError("Cache file was not written.")
        cleanup_on_success = True
    except Exception:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        # Important: do NOT delete workdir on failure - keeping the
        # extracted/upscaled frames on disk lets the next run resume.
        raise
    finally:
        if cleanup_on_success:
            shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def get_or_create_upscaled(
    src: Path,
    *,
    project_root: Path,
    ffmpeg_exe: str,
    ffprobe_exe: str,
    src_width: int,
    src_height: int,
    model: str = DEFAULT_MODEL,
    scale: int = DEFAULT_SCALE,
    target_short: int = TARGET_SHORT_SIDE,
    realesrgan_path: Optional[str] = None,
    log_cb: LogCb = _noop_log,
    cancel_flag: Optional[Any] = None,
) -> Tuple[Path, bool]:
    """Return ``(path_to_use, used_ai_upscale)`` for ``src``.

    The boolean is True when the returned path is an AI-upscaled cache
    (either freshly built or reused). Callers should pass the returned
    path to the burn pipeline as the new source.

    Behavior:

    * If ``min(src_width, src_height) >= target_short``, no AI upscale is
      needed - returns ``(src, False)`` so the burn pass can lanczos-resize
      to the exact target.
    * Otherwise, builds (or reuses) a cached upscaled file at
      :func:`cached_upscale_path` and returns ``(cache_path, True)``.

    Raises :class:`UpscaleError` if AI upscaling is needed but cannot be
    completed - callers should catch this and fall back to ``src``.
    """
    if not needs_ai_upscale(src_width, src_height, target_short=target_short):
        return src, False

    if model not in KNOWN_MODELS:
        raise UpscaleError(
            f"Unknown Real-ESRGAN model '{model}'. Known: {sorted(KNOWN_MODELS)}"
        )

    key_hash = _cache_key(src, model, scale)
    cache_path = cached_upscale_path(src, model, scale)
    if cache_path.is_file() and cache_path.stat().st_size > 0:
        log_cb(f"Reusing cached upscale: {cache_path}")
        return cache_path, True

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise UpscaleError(
            f"Cannot create upscale cache directory '{cache_path.parent}': {e}"
        ) from e

    exe = ensure_realesrgan(project_root, custom_path=realesrgan_path, log_cb=log_cb)

    _upscale_video(
        realesrgan_exe=exe,
        ffmpeg_exe=ffmpeg_exe,
        ffprobe_exe=ffprobe_exe,
        src=src,
        dst=cache_path,
        model=model,
        scale=scale,
        key_hash=key_hash,
        log_cb=log_cb,
        cancel_flag=cancel_flag,
    )
    log_cb(f"Cached upscale written: {cache_path}")
    return cache_path, True
