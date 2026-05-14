"""Word-wrap caption text using Pillow font metrics; optional shrink-to-fit."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

from PIL import ImageFont

# Horizontal caption band (reference UI width 540px). Insets scale to output width.
# Narrow padding so wrapped lines use a wide central band (~85% of frame),
# matching the user-drawn safe rectangle that spans most of the frame width.
TIKTOK_REF_WIDTH_PX = 540
TIKTOK_GREEN_LEFT_PAD = 20
TIKTOK_GREEN_RIGHT_PAD = 60

# Vertical band for centered captions (reference 960px tall): keeps blocks clear of
# top chrome and bottom caption / engagement UI when scaling to any output height.
TIKTOK_REF_HEIGHT_PX = 960
TIKTOK_GREEN_TOP_PAD = 72
TIKTOK_GREEN_BOTTOM_PAD = 240


def tiktok_green_zone_max_width_px(video_width: int) -> float:
    """Max caption line width inside the green safe zone (scaled to output resolution)."""
    lw = float(video_width) * (TIKTOK_GREEN_LEFT_PAD / TIKTOK_REF_WIDTH_PX)
    rw = float(video_width) * (TIKTOK_GREEN_RIGHT_PAD / TIKTOK_REF_WIDTH_PX)
    return max(32.0, float(video_width) - lw - rw)


def tiktok_green_zone_usable_height_px(video_height: int) -> float:
    """Inner vertical span matching safe-zone padding (scaled from reference height)."""
    top = float(video_height) * (TIKTOK_GREEN_TOP_PAD / TIKTOK_REF_HEIGHT_PX)
    bot = float(video_height) * (TIKTOK_GREEN_BOTTOM_PAD / TIKTOK_REF_HEIGHT_PX)
    return max(80.0, float(video_height) - top - bot)


def _line_width(font: ImageFont.FreeTypeFont, s: str) -> float:
    if hasattr(font, "getlength"):
        return float(font.getlength(s))
    bbox = font.getbbox(s)
    return float(bbox[2] - bbox[0])


def _split_long_word(font: ImageFont.FreeTypeFont, word: str, max_width_px: float) -> List[str]:
    """Break a single word across lines when it exceeds max width."""
    out: List[str] = []
    chunk = ""
    for ch in word:
        trial = chunk + ch
        if _line_width(font, trial) <= max_width_px:
            chunk = trial
        else:
            if chunk:
                out.append(chunk)
            chunk = ch
    if chunk:
        out.append(chunk)
    return out or [word]


def wrap_caption_to_lines(
    caption: str,
    font_path: Path,
    fontsize: float,
    max_width_px: float,
) -> List[str]:
    """Greedy word-wrap; returns list of lines (no ASS escaping yet)."""
    font = ImageFont.truetype(str(font_path), size=int(round(fontsize)))
    words: List[str] = []
    for raw in caption.replace("\r\n", "\n").replace("\r", "\n").split():
        if raw:
            words.append(raw)
    if not words:
        return []

    lines: List[str] = []
    current: List[str] = []

    for word in words:
        candidate = word if not current else " ".join(current + [word])
        if _line_width(font, candidate) <= max_width_px:
            current.append(word)
            continue

        if current:
            lines.append(" ".join(current))
            current = []

        if _line_width(font, word) <= max_width_px:
            current.append(word)
            continue

        parts = _split_long_word(font, word, max_width_px)
        for i, part in enumerate(parts):
            if i < len(parts) - 1:
                lines.append(part)
            else:
                current = [part]

    if current:
        lines.append(" ".join(current))

    return [ln for ln in lines if ln]


def _balance_wrap(
    caption: str,
    font_path: Path,
    fontsize: float,
    max_width_px: float,
) -> List[str]:
    """
    Pick the smallest target width that still produces the same line count as the
    greedy wrap. Result: lines have more even widths (TikTok-like balanced wrap)
    instead of one long line plus a short orphan.
    """
    greedy = wrap_caption_to_lines(caption, font_path, fontsize, max_width_px)
    if len(greedy) <= 1:
        return greedy
    target_lines = len(greedy)
    lo, hi = 1.0, max_width_px
    best = greedy
    for _ in range(20):
        mid = (lo + hi) / 2.0
        attempt = wrap_caption_to_lines(caption, font_path, fontsize, mid)
        if attempt and len(attempt) <= target_lines:
            best = attempt
            hi = mid
        else:
            lo = mid
    return best


def layout_caption(
    caption: str,
    font_path: Path,
    video_width: int,
    video_height: int,
    width_fraction: float = 0.88,
    base_fontsize_frac: float = 0.07,
    max_lines: int = 6,
    min_fontsize: int = 18,
    max_width_px: Optional[float] = None,
    max_block_height_px: Optional[float] = None,
    line_height_factor: float = 0.78,
    balance_line_lengths: bool = False,
    target_lines: Optional[int] = None,
    hard_floor_fontsize: int = 12,
) -> Tuple[List[str], int, int]:
    """
    Pick fontsize so wrapped output minimizes line count and fills the available
    width (more characters per line).

    When target_lines is set, the algorithm prefers a fontsize that wraps to
    exactly target_lines rows. If no fontsize >= min_fontsize achieves it, the
    sweep continues down to hard_floor_fontsize and forces it to fit.

    Score is (line_score, -avg_line_width_fraction, -fontsize):
      - line_score: distance from target (or raw line count when no target)
      - then prefer wider lines
      - then prefer larger fontsize

    balance_line_lengths=True restores the legacy narrow-column wrap.
    """
    if max_width_px is not None:
        max_text_width = max(32.0, float(max_width_px))
    else:
        max_text_width = max(32.0, float(video_width) * width_fraction)
    base = max(float(min_fontsize), float(video_height) * base_fontsize_frac)
    block_cap = float(max_block_height_px) if max_block_height_px is not None else None
    hard_floor = max(8, min(int(hard_floor_fontsize), int(min_fontsize)))

    def wrap_at_width(fs: float) -> List[str]:
        if balance_line_lengths:
            return _balance_wrap(caption, font_path, fs, max_text_width)
        return wrap_caption_to_lines(caption, font_path, fs, max_text_width)

    def avg_fill(lines: List[str], fs: float) -> float:
        if not lines:
            return 0.0
        font = ImageFont.truetype(str(font_path), size=int(round(fs)))
        widths = [_line_width(font, ln) for ln in lines]
        return sum(widths) / (len(widths) * max_text_width)

    def score_lines(n: int) -> int:
        if target_lines is None:
            return n
        if n == target_lines:
            return 0
        if n < target_lines:
            return 1 + (target_lines - n)
        return 10 + (n - target_lines)

    primary_candidates: List[Tuple[Tuple[int, float, float], int, List[str]]] = []
    floor_candidates: List[Tuple[Tuple[int, float, float], int, List[str]]] = []
    fs = base
    seen: set[int] = set()
    while fs >= float(hard_floor):
        ifs = int(round(fs))
        if ifs not in seen:
            seen.add(ifs)
            lines = wrap_at_width(ifs)
            row_h = float(ifs) * line_height_factor
            block_h = row_h * float(len(lines)) if lines else 0.0
            within_lines = len(lines) > 0 and len(lines) <= max_lines
            within_block = block_cap is None or block_h <= block_cap
            if within_lines and within_block:
                fill = avg_fill(lines, ifs)
                key = (score_lines(len(lines)), -fill, -float(ifs))
                if ifs >= int(min_fontsize):
                    primary_candidates.append((key, ifs, lines))
                else:
                    floor_candidates.append((key, ifs, lines))
        fs *= 0.96

    pool = primary_candidates or floor_candidates
    if pool:
        pool.sort(key=lambda t: t[0])
        _, chosen_fs, chosen_lines = pool[0]
        outline = max(1, int(round(chosen_fs * 0.055)))
        return chosen_lines, chosen_fs, outline

    lines = wrap_at_width(float(hard_floor))
    truncated = lines[:max_lines]
    outline = max(1, int(round(hard_floor * 0.055)))
    return truncated, hard_floor, outline


def apply_font_size_boost(
    caption: str,
    font_path: Path,
    max_width_px: float,
    max_lines: int,
    base_fontsize: int,
    boost_pct: float,
    min_fontsize: int = 14,
) -> Tuple[List[str], int, int]:
    """
    Scale the fontsize chosen by layout_caption and re-wrap. Lets a UI slider
    change visible size even when target line count would otherwise pin fontsize.
    """
    boost_pct = max(50.0, min(200.0, float(boost_pct)))
    max_w = max(32.0, float(max_width_px))
    new_fs = max(min_fontsize, int(round(float(base_fontsize) * (boost_pct / 100.0))))
    lines = wrap_caption_to_lines(caption, font_path, new_fs, max_w)
    while len(lines) > max_lines and new_fs > min_fontsize:
        new_fs -= 1
        lines = wrap_caption_to_lines(caption, font_path, new_fs, max_w)
    outline = max(1, int(round(new_fs * 0.055)))
    return lines, new_fs, outline
