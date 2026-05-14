"""Color emoji via Pillow PNG + FFmpeg overlay (libass rarely renders COLR glyphs correctly).

Layout is *visible-width based*: latin segments use their stripped advance,
emoji segments use the rendered PNG bbox width. Whitespace between segments
collapses to exactly one inter-segment gap (default = one space character),
which makes spacing predictable regardless of trailing whitespace or color
emoji side-bearings.
"""

from __future__ import annotations

import functools
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from caption_tool.ass_builder import (
    EMOJI_GLYPH_SCALE,
    TextPlacement,
    compute_row_geometry,
    split_emoji_runs,
)

EMOJI_GAP_SPACES = 1.0
PNG_STROKE_FONTSIZE_FRAC = 0.105
PNG_LINE_BASELINE_PAD = 1


def _png_stroke_width(
    fontsize: int, outline: int, stroke_frac: Optional[float] = None
) -> int:
    """Stroke that scales with fontsize so larger text gets a thicker outline."""
    frac = PNG_STROKE_FONTSIZE_FRAC if stroke_frac is None else float(stroke_frac)
    by_fontsize = int(round(fontsize * frac))
    return max(1, max(int(outline), by_fontsize))


def _emoji_render_size(caption_fontsize: int) -> int:
    return max(8, int(round(caption_fontsize * EMOJI_GLYPH_SCALE)))


class EmojiOverlay(NamedTuple):
    png_path: Path
    x: int
    y: int


class _RenderedLine(NamedTuple):
    png_path: Path
    width: int
    height: int
    baseline: int


@dataclass
class _LinePiece:
    kind: str
    text: str
    vw: float
    png_path: Optional[Path] = None
    pw: int = 0
    ph: int = 0


def _latin_visible_width(stripped: str, caption_font: Path, fontsize: int) -> float:
    if not stripped:
        return 0.0
    font = ImageFont.truetype(str(caption_font), size=int(round(fontsize)))
    return float(font.getlength(stripped))


def _space_width(caption_font: Path, fontsize: int) -> float:
    font = ImageFont.truetype(str(caption_font), size=int(round(fontsize)))
    return float(font.getlength(" "))


def line_width_full(line: str, caption_font: Path, emoji_font: Path, fontsize: int) -> float:
    """Total visible width of a line: stripped latin + 1-space gaps + visible emoji glyphs."""
    pieces, total = _build_line_pieces(line, caption_font, emoji_font, fontsize)
    _ = pieces
    return total


def line_width_latin_only(line: str, caption_font: Path, fontsize: int) -> float:
    """Sum of stripped latin segment widths (no inter-segment gaps, no emoji)."""
    w = 0.0
    for seg, is_e in split_emoji_runs(line):
        if is_e or not seg:
            continue
        w += _latin_visible_width(seg.strip(), caption_font, fontsize)
    return w


def strip_emojis_keep_spaces(line: str) -> str:
    """Replace each emoji with a single space, collapse runs, trim ends."""
    try:
        import emoji as emoji_mod
    except ImportError:
        return line
    t = emoji_mod.replace_emoji(line, replace=" ")
    return re.sub(r" +", " ", t).strip()


def centered_row_geometry(
    play_res_y: int,
    fontsize: int,
    line_height_factor: float,
    n_lines: int,
) -> Tuple[int, int]:
    return compute_row_geometry(play_res_y, fontsize, line_height_factor, n_lines)


@functools.lru_cache(maxsize=8)
def _font_bitmap_strikes(font_path: str) -> Tuple[int, ...]:
    """PPEM sizes available in CBLC/sbix bitmap strikes. Empty for vector-only fonts."""
    try:
        from fontTools.ttLib import TTFont

        tt = TTFont(font_path, lazy=True)
        sizes: List[int] = []
        if "CBLC" in tt:
            for st in tt["CBLC"].strikes:
                bs = st.bitmapSizeTable
                ppem = max(int(bs.ppemY), int(bs.ppemX))
                if ppem > 0:
                    sizes.append(ppem)
        if "sbix" in tt:
            for st in tt["sbix"].strikes.values():
                if int(st.ppem) > 0:
                    sizes.append(int(st.ppem))
        tt.close()
        return tuple(sorted(set(sizes)))
    except Exception:
        return ()


def _open_emoji_font(
    font_path: Path, fontsize: int
) -> Tuple[ImageFont.FreeTypeFont, float]:
    """Open a color emoji font at ``fontsize``, falling back to the nearest bitmap strike.

    Returns (font, scale) where ``scale`` converts pixels rendered at the loaded
    size to pixels at the requested size. ``scale`` is 1.0 for scalable fonts.
    """
    target = max(1, int(round(fontsize)))
    try:
        return ImageFont.truetype(str(font_path), size=target), 1.0
    except OSError:
        strikes = _font_bitmap_strikes(str(font_path))
        if not strikes:
            raise
        # Prefer the smallest strike >= target (best quality when downscaling),
        # otherwise the largest available strike.
        usable = [s for s in strikes if s >= target] or [strikes[-1]]
        chosen = usable[0]
        return ImageFont.truetype(str(font_path), size=chosen), target / float(chosen)


def render_emoji_png(char_seq: str, emoji_font_path: Path, fontsize: int) -> Tuple[Path, int, int]:
    """Rasterize one emoji sequence with embedded color tables. Returns (png_path, w, h)."""
    font, scale = _open_emoji_font(emoji_font_path, fontsize)
    bbox = font.getbbox(char_seq)
    tw = max(1, bbox[2] - bbox[0])
    th = max(1, bbox[3] - bbox[1])
    pad = max(6, int(font.size * 0.15))
    img = Image.new("RGBA", (tw + 2 * pad, th + 2 * pad), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    ox = pad - bbox[0]
    oy = pad - bbox[1]
    try:
        draw.text((ox, oy), char_seq, font=font, embedded_color=True)
    except TypeError:
        draw.text((ox, oy), char_seq, font=font)
    bbox_img = img.getbbox()
    if bbox_img:
        img = img.crop(bbox_img)
    if scale != 1.0:
        new_w = max(1, int(round(img.width * scale)))
        new_h = max(1, int(round(img.height * scale)))
        img = img.resize((new_w, new_h), Image.LANCZOS)
    fd, name = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    out = Path(name)
    img.save(out, format="PNG")
    return out, img.width, img.height


def _font_metrics_for_row(
    caption_font: Path, fontsize: int, stroke_width: int
) -> Tuple[int, int, int]:
    """Stable (ascent, descent, slot_height) for a row, independent of glyph content."""
    font = ImageFont.truetype(str(caption_font), size=int(round(fontsize)))
    asc, desc = font.getmetrics()
    asc = int(asc) + stroke_width + PNG_LINE_BASELINE_PAD
    desc = int(desc) + stroke_width + PNG_LINE_BASELINE_PAD
    return asc, desc, asc + desc


def render_mixed_line_png(
    line: str,
    caption_font: Path,
    emoji_font: Path,
    fontsize: int,
    outline: int,
    temps_sink: Optional[List[Path]] = None,
    stroke_frac: Optional[float] = None,
) -> Tuple[Path, int, int, int]:
    """Render a whole row using a fixed-height canvas with a stable baseline.

    Returns (png_path, width, height, baseline_y_in_png) so all rows can be
    aligned baseline-to-baseline regardless of which glyphs they contain.
    """
    local_temps: List[Path] = []
    emoji_temps = temps_sink if temps_sink is not None else local_temps
    pieces, total = _build_line_pieces(
        line,
        caption_font,
        emoji_font,
        fontsize,
        render_emojis=True,
        temps_sink=emoji_temps,
    )
    font = ImageFont.truetype(str(caption_font), size=int(round(fontsize)))
    stroke_width = _png_stroke_width(fontsize, outline, stroke_frac)
    side_pad = max(4, stroke_width * 2)
    ascent, descent, slot_height = _font_metrics_for_row(
        caption_font, fontsize, stroke_width
    )

    extra_for_stroke = stroke_width * 2 * sum(
        1 for p in pieces if p.kind == "latin"
    )
    img_w = max(1, int(round(total)) + extra_for_stroke + 2 * side_pad)
    img_h = slot_height
    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    baseline_y = ascent
    x = float(side_pad)

    prev_kind: Optional[str] = None
    for p in pieces:
        if p.kind in ("latin", "emoji") and prev_kind in ("latin", "emoji"):
            x += stroke_width
        if p.kind == "latin":
            bbox = draw.textbbox(
                (0, 0), p.text, font=font, stroke_width=stroke_width, anchor="ls"
            )
            draw.text(
                (x - bbox[0], baseline_y),
                p.text,
                font=font,
                anchor="ls",
                fill=(255, 255, 255, 255),
                stroke_width=stroke_width,
                stroke_fill=(0, 0, 0, 255),
            )
            x += p.vw + stroke_width
            prev_kind = "latin"
        elif p.kind == "emoji" and p.png_path is not None:
            emoji_img = Image.open(p.png_path).convert("RGBA")
            y = int(round(baseline_y - emoji_img.height * 0.85))
            img.alpha_composite(emoji_img, (int(round(x)), y))
            emoji_img.close()
            x += p.vw
            prev_kind = "emoji"
        else:
            x += p.vw

    fd, name = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    out = Path(name)
    img.save(out, format="PNG")
    if temps_sink is None:
        for temp in local_temps:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
    return out, img.width, img.height, baseline_y


def emoji_font_file_from_bundle(bundle: Path) -> Optional[Path]:
    for fname in (
        "AppleColorEmoji.ttf",
        "seguiemj.ttf",
        "SegoeUIEmoji.ttf",
        "NotoColorEmoji.ttf",
    ):
        p = bundle / fname
        if p.is_file():
            return p
    return None


def _build_line_pieces(
    line: str,
    caption_font: Path,
    emoji_font: Path,
    fontsize: int,
    *,
    render_emojis: bool = False,
    temps_sink: Optional[List[Path]] = None,
) -> Tuple[List[_LinePiece], float]:
    """
    Tokenize a line into ordered pieces with explicit widths and inter-piece gaps.
    Whitespace inside latin segments collapses to one gap. Leading and trailing
    whitespace on the whole line is dropped. When render_emojis is True, emoji
    PNGs are rendered eagerly so visible widths come from the actual bbox.
    """
    space_w = _space_width(caption_font, fontsize)
    gap_w = max(0.0, EMOJI_GAP_SPACES) * space_w

    pieces: List[_LinePiece] = []
    pending_gap = False

    for seg, is_e in split_emoji_runs(line):
        if not seg:
            continue
        if is_e:
            es = _emoji_render_size(fontsize)
            if render_emojis:
                png, pw, ph = render_emoji_png(seg, emoji_font, es)
                if temps_sink is not None:
                    temps_sink.append(png)
                vw = float(pw)
            else:
                emo_font, scale = _open_emoji_font(emoji_font, es)
                bbox = emo_font.getbbox(seg)
                raw_w = max(1, bbox[2] - bbox[0])
                raw_h = max(1, bbox[3] - bbox[1])
                pw = max(1, int(round(raw_w * scale)))
                ph = max(1, int(round(raw_h * scale)))
                vw = float(pw)
                png = None
            if pieces and pending_gap and gap_w > 0:
                pieces.append(_LinePiece(kind="gap", text="", vw=gap_w))
            pieces.append(
                _LinePiece(kind="emoji", text=seg, vw=vw, png_path=png, pw=int(pw), ph=int(ph))
            )
            pending_gap = False
        else:
            stripped = seg.strip()
            had_leading = seg != seg.lstrip()
            had_trailing = seg != seg.rstrip()
            if stripped:
                if pieces and (had_leading or pending_gap) and gap_w > 0:
                    pieces.append(_LinePiece(kind="gap", text="", vw=gap_w))
                vw = _latin_visible_width(stripped, caption_font, fontsize)
                pieces.append(_LinePiece(kind="latin", text=stripped, vw=vw))
                pending_gap = had_trailing
            else:
                pending_gap = True

    total = sum(p.vw for p in pieces)
    return pieces, total


def ass_pos_x_for_latin(
    cx: int,
    line_full: str,
    line_latin: str,
    caption_font: Path,
    emoji_font: Path,
    fontsize: int,
) -> int:
    """Legacy single-event Latin position (kept for callers that don't use placements)."""
    _ = line_latin
    pieces, total = _build_line_pieces(line_full, caption_font, emoji_font, fontsize)
    if not pieces:
        return cx
    left_edge = cx - total / 2.0
    accum = 0.0
    latin_centers: List[float] = []
    latin_widths: List[float] = []
    for p in pieces:
        if p.kind == "latin":
            latin_centers.append(left_edge + accum + p.vw / 2.0)
            latin_widths.append(p.vw)
        accum += p.vw
    if not latin_centers:
        return cx
    return int(round(sum(latin_centers) / len(latin_centers)))


def build_line_placements(
    lines_full: List[str],
    play_res_x: int,
    play_res_y: int,
    fontsize: int,
    line_height_factor: float,
    caption_font: Path,
    emoji_font: Path,
    outline: int = 1,
    stroke_frac: Optional[float] = None,
    vertical_shift_px: int = 0,
) -> Tuple[List[TextPlacement], List[EmojiOverlay], List[Path]]:
    """
    For each visual line, return:
      - whole-line PNG overlays for every row,
      - temporary PNG file paths that need cleanup after burn.

    This path is used only for captions that contain emoji. Rendering every row
    through Pillow keeps text size consistent instead of mixing ASS rows with PNG rows.
    Inter-piece spacing is exactly EMOJI_GAP_SPACES * one_space wide, regardless
    of how many whitespace characters were in the source.
    """
    cx = play_res_x // 2
    placements: List[TextPlacement] = []
    overlays: List[EmojiOverlay] = []
    temps: List[Path] = []
    rendered_lines: List[_RenderedLine] = []

    for line in lines_full:
        if not line.strip():
            continue
        png, pw, ph, baseline = render_mixed_line_png(
            line,
            caption_font,
            emoji_font,
            fontsize,
            outline,
            temps_sink=temps,
            stroke_frac=stroke_frac,
        )
        temps.append(png)
        rendered_lines.append(
            _RenderedLine(png_path=png, width=pw, height=ph, baseline=baseline)
        )

    if not rendered_lines:
        return placements, overlays, temps

    stroke_width = _png_stroke_width(fontsize, outline, stroke_frac)
    _, _, slot_height = _font_metrics_for_row(caption_font, fontsize, stroke_width)
    line_height = max(1, int(round(slot_height * line_height_factor)))
    n = len(rendered_lines)
    block_height = line_height * n
    cy_top = max(line_height // 2, (play_res_y - block_height) // 2 + line_height // 2)

    vs = int(vertical_shift_px)
    for i, line in enumerate(rendered_lines):
        cy = cy_top + i * line_height
        overlays.append(
            EmojiOverlay(
                png_path=line.png_path,
                x=int(round(cx - line.width / 2.0)),
                y=int(round(cy - line.height / 2.0 - vs)),
            )
        )

    return placements, overlays, temps


def build_emoji_overlays(
    lines_full: List[str],
    play_res_x: int,
    play_res_y: int,
    fontsize: int,
    line_height_factor: float,
    caption_font: Path,
    emoji_font: Path,
    outline: int = 1,
) -> Tuple[List[EmojiOverlay], List[Path]]:
    """Backwards-compatible wrapper returning only emoji overlays + temp paths."""
    _, overlays, temps = build_line_placements(
        lines_full, play_res_x, play_res_y, fontsize,
        line_height_factor, caption_font, emoji_font, outline,
    )
    return overlays, temps


def caption_has_emoji(text: str) -> bool:
    try:
        import emoji as emoji_mod
    except ImportError:
        return False
    return bool(emoji_mod.emoji_list(text))
