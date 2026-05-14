"""Build UTF-8 SSA/ASS subtitle files for FFmpeg burn-in."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from fontTools.ttLib import TTFont

try:
    import emoji as _emoji_mod
except ImportError:
    _emoji_mod = None

# Render emoji glyphs at the caption fontsize so they visually match cap height
# (Apple's bitmaps include ~10% transparent padding inside the em-square, so 1.0
# lands at roughly the same visible height as the Latin caps).
EMOJI_GLYPH_SCALE = 1.0
EMOJI_ASS_SCALE_PCT = max(10, min(100, int(round(EMOJI_GLYPH_SCALE * 100))))


def preferred_font_family_name(font_path: Path) -> str:
    """Family / full name from the font file for ASS Style Fontname."""
    tt = TTFont(str(font_path))
    names = tt["name"]
    for name_id in (4, 1, 6):
        for record in names.names:
            if record.nameID == name_id:
                try:
                    return record.toUnicode()
                except Exception:
                    continue
    return font_path.stem


def escape_ass_plain_line(line: str) -> str:
    """Escape user text for ASS Dialogue body (before \\N join)."""
    # Commas break ASS field parsing; use fullwidth comma for display.
    line = line.replace(",", "\uff0c")
    return (
        line.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
    )


def escape_ass_minimal(line: str) -> str:
    """Escape for ASS without comma substitution (emoji / symbols)."""
    return (
        line.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
    )


def resolve_emoji_font_name(fonts_bundle: Path) -> str:
    """PostScript/family name from bundled color font (Apple replacement / Segoe / Noto)."""
    for fname in (
        "AppleColorEmoji.ttf",
        "seguiemj.ttf",
        "SegoeUIEmoji.ttf",
        "NotoColorEmoji.ttf",
    ):
        p = fonts_bundle / fname
        if p.is_file():
            return preferred_font_family_name(p)
    return "Segoe UI Emoji"


def _extend_emoji_span_end(text: str, end: int) -> int:
    """
    Include VS15/VS16 immediately after a matched emoji.

    ``emoji.emoji_list`` often ends the span before U+FE0F (emoji presentation).
    Leaving that codepoint as a separate latin segment breaks PNG overlay layout and
    can duplicate glyphs (selector drawn by ASS plus emoji PNG, or wrong widths).
    """
    while end < len(text) and text[end] in ("\ufe0f", "\ufe0e"):
        end += 1
    return end


def split_emoji_runs(text: str) -> List[Tuple[str, bool]]:
    """Split into (segment, is_color_emoji) using the ``emoji`` package."""
    if not text:
        return []
    if _emoji_mod is None:
        return [(text, False)]
    found = _emoji_mod.emoji_list(text)
    if not found:
        return [(text, False)]
    found.sort(key=lambda x: x["match_start"])
    out: List[Tuple[str, bool]] = []
    pos = 0
    for it in found:
        s, e = int(it["match_start"]), int(it["match_end"])
        e = _extend_emoji_span_end(text, e)
        if s < 0 or e > len(text) or s >= e:
            continue
        if pos < s:
            out.append((text[pos:s], False))
        out.append((text[s:e], True))
        pos = e
    if pos < len(text):
        out.append((text[pos:], False))
    return out


def format_dialogue_line_with_emoji(line: str) -> str:
    """
    Latin uses Dialogue style (TikTokCaption). Emoji spans use separate style EmojiColor
    (Segoe/Noto color font, outline 0) — more reliable than inline \\fn with some libass builds.
    """
    parts: List[str] = []
    for segment, is_emoji in split_emoji_runs(line):
        if not segment:
            continue
        if is_emoji:
            esc = escape_ass_minimal(segment)
            p = EMOJI_ASS_SCALE_PCT
            parts.append(f"{{\\rEmojiColor\\fscx{p}\\fscy{p}}}{esc}{{\\rTikTokCaption}}")
        else:
            parts.append(escape_ass_plain_line(segment))
    return "".join(parts)


def format_ass_timestamp(seconds: float) -> str:
    """H:MM:SS.cc for ASS."""
    if seconds < 0:
        seconds = 0
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return f"{hours}:{minutes:02d}:{secs:06.3f}"


@dataclass
class TextPlacement:
    """One ASS dialogue event positioned at (cx, cy) with \\an5 (middle-center)."""

    text: str
    cx: int
    cy: int
    inline_emoji_styling: bool = False


def compute_row_geometry(
    play_res_y: int, fontsize: int, line_height_factor: float, n_lines: int
) -> Tuple[int, int]:
    """Return (cy_top, line_height) for vertically centered caption stack."""
    line_height = max(1, int(round(fontsize * line_height_factor)))
    n = max(1, n_lines)
    block_height = line_height * n
    cy_top = max(line_height // 2, (play_res_y - block_height) // 2 + line_height // 2)
    return cy_top, line_height


def build_ass_document(
    *,
    dialogue_lines: Optional[List[str]] = None,
    placements: Optional[Sequence[TextPlacement]] = None,
    duration_seconds: float,
    play_res_x: int,
    play_res_y: int,
    font_name: str,
    fontsize: int,
    outline: int,
    margin_v: int,
    line_height_factor: float = 0.78,
    emoji_font_name: str = "Segoe UI Emoji",
    letter_spacing: int = 0,
    pos_x_per_line: Optional[List[int]] = None,
    use_inline_colored_emoji_ass: bool = True,
    vertical_shift_px: int = 0,
) -> str:
    """
    Either pass `placements` (each with its own cx/cy/text) or `dialogue_lines`
    plus optional pos_x_per_line for the legacy "one event per visual row,
    auto-centered vertically" mode. `placements` takes priority.

    Captions are anchored to the exact screen center; margin_v is unused.
    """
    _ = margin_v
    start = format_ass_timestamp(0.0)
    end = format_ass_timestamp(duration_seconds)

    if placements is None:
        if dialogue_lines is None:
            dialogue_lines = []
        cy_top, line_height = compute_row_geometry(
            play_res_y, fontsize, line_height_factor, len(dialogue_lines)
        )
        cx = play_res_x // 2
        placements = [
            TextPlacement(
                text=line,
                cx=pos_x_per_line[i] if pos_x_per_line is not None else cx,
                cy=cy_top + i * line_height,
                inline_emoji_styling=use_inline_colored_emoji_ass,
            )
            for i, line in enumerate(dialogue_lines)
        ]

    events: List[str] = []
    needs_emoji_style = use_inline_colored_emoji_ass or any(
        p.inline_emoji_styling for p in placements
    )
    for p in placements:
        if p.inline_emoji_styling:
            text = format_dialogue_line_with_emoji(p.text)
        else:
            text = escape_ass_plain_line(p.text)
        cy = int(p.cy) - int(vertical_shift_px)
        # \\an5 = middle-center anchor. \\q2 disables libass auto-wrap (we already wrapped).
        # \\fsp only if letter_spacing != 0 (that widens gaps between letters, not line width).
        pos_tags = f"{{\\an5\\pos({p.cx},{cy})\\q2"
        if letter_spacing != 0:
            pos_tags += f"\\fsp{letter_spacing}"
        pos_tags += "}"
        positioned = f"{pos_tags}{text}"
        events.append(f"Dialogue: 0,{start},{end},TikTokCaption,,0,0,0,,{positioned}")

    events_block = "\n".join(events)

    # BorderStyle 1 = outline + shadow; PrimaryColour white, OutlineColour black (AABBGGRR).
    ass = f"""[Script Info]
Title: CaptionBurn
ScriptType: v4.00+
WrapStyle: 2
ScaledBorderAndShadow: yes
PlayResX: {play_res_x}
PlayResY: {play_res_y}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TikTokCaption,{font_name},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{outline},0,5,0,0,0,1{f"\nStyle: EmojiColor,{emoji_font_name},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1" if needs_emoji_style else ""}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
{events_block}
"""
    return ass
