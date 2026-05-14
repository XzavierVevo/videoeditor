"""Tkinter GUI for bulk TikTok-style caption burning."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import traceback
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageTk
from tkinter import (
    BOTH,
    BOTTOM,
    DISABLED,
    END,
    HORIZONTAL,
    LEFT,
    NW,
    RIGHT,
    TOP,
    W,
    WORD,
    X,
    Y,
    BooleanVar,
    Button,
    Canvas,
    Checkbutton,
    DoubleVar,
    Entry,
    Frame,
    Label,
    LabelFrame,
    Listbox,
    Menu,
    OptionMenu,
    Radiobutton,
    Scale,
    Scrollbar,
    StringVar,
    Tk,
    Toplevel,
    filedialog,
    messagebox,
    scrolledtext,
)

from caption_tool.ass_builder import (
    build_ass_document,
    preferred_font_family_name,
    resolve_emoji_font_name,
)
from caption_tool.emoji_overlay import (
    build_line_placements,
    caption_has_emoji,
    emoji_font_file_from_bundle,
)
from caption_tool.ffmpeg_jobs import (
    FFmpegError,
    burn_subtitles_with_emoji_png_overlays_fallback_nvenc,
    burn_subtitles_with_fallback_nvenc,
    compute_target_resolution,
    ensure_unique_path,
    ffprobe_video_meta,
    find_executable,
    job_fonts_directory,
    output_filename_for_job,
    render_burned_preview_frame,
    write_temp_ass,
)
from caption_tool.upscale import (
    DEFAULT_MODEL as AI_UPSCALE_DEFAULT_MODEL,
    UpscaleError,
    get_or_create_upscaled,
)
from caption_tool.parse_captions import WorkflowMode, expand_jobs, split_non_empty_lines
from caption_tool.text_layout import (
    apply_font_size_boost,
    layout_caption,
    tiktok_green_zone_max_width_px,
    tiktok_green_zone_usable_height_px,
)


APP_TITLE = "TikTok-style caption burner"

# Default FFmpeg build (edit if you install elsewhere); overridden by saved paths file.
DEFAULT_FFMPEG_BIN = Path(
    r"C:\Users\Gibson\Downloads\ffmpeg-2026-04-30-git-cc3ca17127-full_build"
    r"\ffmpeg-2026-04-30-git-cc3ca17127-full_build\bin"
)
SETTINGS_CONFIG_NAME = ".caption_tool_settings.json"
LEGACY_PATHS_CONFIG_NAME = ".caption_tool_paths.json"

# FFmpeg / layout: matches CaptionApp first-run defaults (TikTok-style baseline).
TIKTOK_STYLE_LAYOUT_FALLBACK = {
    "bottom_margin_pct": 12.0,
    "preview_seconds": 0.0,
    "target_lines": 3,
    "font_size_boost_pct": 100.0,
    "vertical_spacing": 0.66,
    "stroke_size_frac": 0.105,
    "caption_vertical_up_px": 0.0,
    "use_nvenc": False,
}


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_ffmpeg_exe() -> str:
    return str(DEFAULT_FFMPEG_BIN / "ffmpeg.exe")


def default_ffprobe_exe() -> str:
    return str(DEFAULT_FFMPEG_BIN / "ffprobe.exe")


def settings_config_file() -> Path:
    return project_root() / SETTINGS_CONFIG_NAME


def load_settings() -> dict:
    p = settings_config_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    legacy = project_root() / LEGACY_PATHS_CONFIG_NAME
    if legacy.is_file():
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    return {}


def save_settings(settings: dict) -> None:
    try:
        settings_config_file().write_text(
            json.dumps(settings, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def default_fonts_dir() -> Path:
    return project_root() / "fonts"


def pick_font_file(fonts_dir: Path) -> Path:
    """Use first .ttf/.otf in fonts/, sorted."""
    candidates = sorted(fonts_dir.glob("*.ttf")) + sorted(fonts_dir.glob("*.otf"))
    if not candidates:
        raise FileNotFoundError(
            f"No .ttf or .otf font found in {fonts_dir}. "
            "Add TikTok Sans Semibold or Proxima Nova Semibold there."
        )
    return candidates[0]


def compose_ass_and_overlays(
    caption: str,
    vw: int,
    vh: int,
    end_dur: float,
    font_path: Path,
    font_ass_name: str,
    fonts_bundle: Path,
    *,
    margin_pct: float,
    target_lines: int,
    boost_pct: float,
    lh_layout: float,
    stroke_frac: float,
    vshift: int,
    base_fontsize_frac: float = 0.072,
) -> tuple[str, list[tuple[Path, int, int]], list[Path], bool]:
    """
    Same ASS / emoji-PNG pipeline as batch export. Returns
    (ass_document, overlay_tuples, temp_png_paths, use_png_emoji).
    """
    green_w = tiktok_green_zone_max_width_px(vw)
    green_h = tiktok_green_zone_usable_height_px(vh)
    max_lines_cap = max(target_lines, 6)
    lines, base_fs, _ = layout_caption(
        caption,
        font_path,
        vw,
        vh,
        max_width_px=green_w,
        base_fontsize_frac=base_fontsize_frac,
        max_lines=max_lines_cap,
        min_fontsize=24,
        max_block_height_px=green_h,
        line_height_factor=lh_layout,
        target_lines=target_lines,
        hard_floor_fontsize=14,
    )
    lines, fontsize, outline = apply_font_size_boost(
        caption,
        font_path,
        green_w,
        max_lines_cap,
        base_fs,
        boost_pct,
        min_fontsize=14,
    )
    margin_v = max(10, int(vh * margin_pct / 100.0))

    emoji_font_ass = resolve_emoji_font_name(fonts_bundle)
    emoji_path = emoji_font_file_from_bundle(fonts_bundle)
    use_png_emoji = emoji_path is not None and caption_has_emoji(caption)
    lh = lh_layout
    lh_png = lh_layout + 0.08

    if use_png_emoji:
        placements, overlay_list, temp_pngs = build_line_placements(
            lines,
            vw,
            vh,
            fontsize,
            lh_png,
            font_path,
            emoji_path,
            outline,
            stroke_frac,
            vshift,
        )
        ass_doc = build_ass_document(
            placements=placements,
            duration_seconds=end_dur,
            play_res_x=vw,
            play_res_y=vh,
            font_name=font_ass_name,
            fontsize=fontsize,
            outline=outline,
            margin_v=margin_v,
            line_height_factor=lh,
            emoji_font_name=emoji_font_ass,
            use_inline_colored_emoji_ass=False,
            vertical_shift_px=vshift,
        )
        overlay_tuples = [(o.png_path, o.x, o.y) for o in overlay_list]
    else:
        ass_doc = build_ass_document(
            dialogue_lines=lines,
            duration_seconds=end_dur,
            play_res_x=vw,
            play_res_y=vh,
            font_name=font_ass_name,
            fontsize=fontsize,
            outline=outline,
            margin_v=margin_v,
            line_height_factor=lh,
            emoji_font_name=emoji_font_ass,
            use_inline_colored_emoji_ass=True,
            vertical_shift_px=vshift,
        )
        overlay_tuples = []
        temp_pngs = []

    return ass_doc, overlay_tuples, temp_pngs, use_png_emoji


class CaptionApp(Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("920x640")
        self.minsize(800, 520)

        s = load_settings()
        self._saved_settings = s

        valid_modes = {m.value for m in WorkflowMode}
        wf_value = s.get("workflow") if s.get("workflow") in valid_modes else WorkflowMode.ONE_VIDEO_MANY_CAPTIONS.value
        self.workflow = StringVar(value=wf_value)
        self.single_video_path = StringVar(value=str(s.get("single_video_path", "")))
        self.output_dir = StringVar(value=str(s.get("output_dir", "")))
        self.ffmpeg_path = StringVar(
            value=str(s.get("ffmpeg_path") or default_ffmpeg_exe())
        )
        self.ffprobe_path = StringVar(
            value=str(s.get("ffprobe_path") or default_ffprobe_exe())
        )
        try:
            self.bottom_margin_pct = DoubleVar(value=float(s.get("bottom_margin_pct", 12.0)))
        except (TypeError, ValueError):
            self.bottom_margin_pct = DoubleVar(value=12.0)
        try:
            self.preview_seconds = DoubleVar(value=float(s.get("preview_seconds", 0.0)))
        except (TypeError, ValueError):
            self.preview_seconds = DoubleVar(value=0.0)
        try:
            tl = int(s.get("target_lines", 3))
        except (TypeError, ValueError):
            tl = 3
        self.target_lines = StringVar(value=str(max(1, min(6, tl))))
        try:
            fboost = float(s.get("font_size_boost_pct", 100.0))
        except (TypeError, ValueError):
            fboost = 100.0
        self.font_size_boost_pct = DoubleVar(value=max(50.0, min(200.0, fboost)))
        try:
            vspace = float(s.get("vertical_spacing", 0.66))
        except (TypeError, ValueError):
            vspace = 0.66
        self.vertical_spacing = DoubleVar(value=max(0.45, min(1.30, vspace)))
        try:
            stroke = float(s.get("stroke_size_frac", 0.105))
        except (TypeError, ValueError):
            stroke = 0.105
        self.stroke_size_frac = DoubleVar(value=max(0.04, min(0.18, stroke)))
        try:
            cup = int(round(float(s.get("caption_vertical_up_px", 0))))
        except (TypeError, ValueError):
            cup = 0
        self.caption_vertical_up_px = DoubleVar(value=float(max(0, min(400, cup))))
        self.use_nvenc = BooleanVar(value=bool(s.get("use_nvenc", False)))
        self.ai_upscale_enabled = BooleanVar(value=bool(s.get("ai_upscale_enabled", True)))
        self.ai_upscale_model = StringVar(
            value=str(s.get("ai_upscale_model") or AI_UPSCALE_DEFAULT_MODEL)
        )
        self.realesrgan_path = StringVar(value=str(s.get("realesrgan_path") or ""))
        self.dated_output_subfolder = BooleanVar(
            value=bool(s.get("dated_output_subfolder", True))
        )

        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None

        self._build_menu()
        self._build_body()
        self._restore_post_build_state(s)

        self.status(f"{APP_TITLE}. Fonts are not bundled — place .ttf/.otf in the fonts folder.")

    def _build_menu(self) -> None:
        menubar = Menu(self)
        help_menu = Menu(menubar, tearoff=0)
        help_menu.add_command(label="About fonts", command=self._about_fonts)
        menubar.add_cascade(label="Help", menu=help_menu)
        self.config(menu=menubar)

    def _restore_post_build_state(self, s: dict) -> None:
        videos = s.get("video_list") or []
        if isinstance(videos, list):
            for v in videos:
                if isinstance(v, str) and v.strip():
                    self.video_listbox.insert(END, v)
        captions = s.get("captions_text")
        if isinstance(captions, str) and captions:
            self.caption_text.delete("1.0", END)
            self.caption_text.insert("1.0", captions)
        geom = s.get("window_geometry")
        if isinstance(geom, str) and geom:
            try:
                self.geometry(geom)
            except Exception:
                pass

    def _collect_settings(self) -> dict:
        try:
            captions = self.caption_text.get("1.0", END)
        except Exception:
            captions = ""
        return {
            "workflow": self.workflow.get(),
            "single_video_path": self.single_video_path.get(),
            "output_dir": self.output_dir.get(),
            "ffmpeg_path": self.ffmpeg_path.get(),
            "ffprobe_path": self.ffprobe_path.get(),
            "bottom_margin_pct": float(self.bottom_margin_pct.get() or 0.0),
            "preview_seconds": float(self.preview_seconds.get() or 0.0),
            "target_lines": int(self.target_lines.get() or 3),
            "font_size_boost_pct": float(self.font_size_boost_pct.get() or 100.0),
            "vertical_spacing": float(self.vertical_spacing.get() or 0.66),
            "stroke_size_frac": float(self.stroke_size_frac.get() or 0.105),
            "caption_vertical_up_px": float(self.caption_vertical_up_px.get() or 0.0),
            "use_nvenc": bool(self.use_nvenc.get()),
            "ai_upscale_enabled": bool(self.ai_upscale_enabled.get()),
            "ai_upscale_model": str(self.ai_upscale_model.get() or AI_UPSCALE_DEFAULT_MODEL),
            "realesrgan_path": str(self.realesrgan_path.get() or ""),
            "dated_output_subfolder": bool(self.dated_output_subfolder.get()),
            "video_list": list(self.video_listbox.get(0, END)),
            "captions_text": captions.rstrip("\n"),
            "window_geometry": self.winfo_geometry(),
        }

    def _persist_settings(self) -> None:
        try:
            save_settings(self._collect_settings())
        except Exception:
            pass

    def _reset_layout_to_tiktok_defaults(self) -> None:
        d = TIKTOK_STYLE_LAYOUT_FALLBACK
        self.bottom_margin_pct.set(float(d["bottom_margin_pct"]))
        self.preview_seconds.set(float(d["preview_seconds"]))
        self.target_lines.set(str(int(d["target_lines"])))
        self.font_size_boost_pct.set(float(d["font_size_boost_pct"]))
        self.vertical_spacing.set(float(d["vertical_spacing"]))
        self.stroke_size_frac.set(float(d["stroke_size_frac"]))
        self.caption_vertical_up_px.set(float(d["caption_vertical_up_px"]))
        self.use_nvenc.set(bool(d["use_nvenc"]))
        self.status("Layout reset to TikTok-style defaults.")

    def _about_fonts(self) -> None:
        messagebox.showinfo(
            "Fonts",
            "This app does not ship TikTok Sans or Proxima Nova.\n\n"
            "Place your licensed Semibold .ttf or .otf in the project's fonts folder.\n"
            "The first font file found there is used for measurement and burn-in.",
        )

    def _build_body(self) -> None:
        pad = {"padx": 8, "pady": 4}

        wf = LabelFrame(self, text="Workflow")
        wf.pack(fill="x", **pad)
        Radiobutton(
            wf,
            text="One video — many captions (one caption per line → multiple output files)",
            variable=self.workflow,
            value=WorkflowMode.ONE_VIDEO_MANY_CAPTIONS.value,
        ).pack(anchor=W, padx=8, pady=2)
        Radiobutton(
            wf,
            text="Multiple videos — every video × every caption (cross-product)",
            variable=self.workflow,
            value=WorkflowMode.MANY_VIDEOS_ALL_CAPTIONS.value,
        ).pack(anchor=W, padx=8, pady=2)

        vid = LabelFrame(self, text="Videos")
        vid.pack(fill="both", expand=True, **pad)

        one_row = Frame(vid)
        one_row.pack(fill="x", padx=6, pady=4)
        Label(one_row, text="Video file:").pack(side=LEFT)
        Entry(one_row, textvariable=self.single_video_path, width=70).pack(side=LEFT, fill="x", expand=True, padx=4)
        Button(one_row, text="Browse…", command=self._browse_single_video).pack(side=LEFT)

        pair_frame = Frame(vid)
        pair_frame.pack(fill="both", expand=True, padx=6, pady=4)
        Label(
            pair_frame,
            text="Video list (each video is rendered with every caption line):",
        ).pack(anchor=W)
        lb_row = Frame(pair_frame)
        lb_row.pack(fill="both", expand=True)
        scroll = Scrollbar(lb_row)
        scroll.pack(side=RIGHT, fill=Y)
        self.video_listbox = Listbox(lb_row, height=6, yscrollcommand=scroll.set)
        self.video_listbox.pack(side=LEFT, fill="both", expand=True)
        scroll.config(command=self.video_listbox.yview)

        btns = Frame(pair_frame)
        btns.pack(fill="x", pady=4)
        Button(btns, text="Add videos…", command=self._browse_many_videos).pack(side=LEFT, padx=2)
        Button(btns, text="Remove selected", command=self._remove_selected_video).pack(side=LEFT, padx=2)
        Button(btns, text="Move up", command=lambda: self._move_video(-1)).pack(side=LEFT, padx=2)
        Button(btns, text="Move down", command=lambda: self._move_video(1)).pack(side=LEFT, padx=2)

        cap = LabelFrame(self, text="Captions (one caption per line; auto word-wrap)")
        cap.pack(fill="both", expand=True, **pad)
        self.caption_text = scrolledtext.ScrolledText(cap, height=10, wrap=WORD)
        self.caption_text.pack(fill="both", expand=True, padx=6, pady=6)

        out = LabelFrame(self, text="Output")
        out.pack(fill="x", **pad)
        orow = Frame(out)
        orow.pack(fill="x", padx=6, pady=4)
        Label(orow, text="Output folder:").pack(side=LEFT)
        Entry(orow, textvariable=self.output_dir, width=70).pack(side=LEFT, fill="x", expand=True, padx=4)
        Button(orow, text="Browse…", command=self._browse_output_dir).pack(side=LEFT)
        dated_row = Frame(out)
        dated_row.pack(fill="x", padx=6, pady=(0, 4))
        Checkbutton(
            dated_row,
            text=(
                "Create a dated subfolder for each run (YYYY-MM-DD_HH-MM-SS); "
                "off writes directly into the folder above"
            ),
            variable=self.dated_output_subfolder,
            anchor=W,
        ).pack(anchor=W)

        adv = LabelFrame(self, text="FFmpeg / layout")
        adv.pack(fill="x", **pad)
        grid = Frame(adv)
        grid.pack(fill="x", padx=6, pady=6)
        Label(grid, text="ffmpeg (optional):").grid(row=0, column=0, sticky=W)
        Entry(grid, textvariable=self.ffmpeg_path, width=62).grid(row=0, column=1, sticky="ew", padx=4)
        Button(grid, text="Browse…", command=lambda: self._browse_exe(self.ffmpeg_path)).grid(row=0, column=2)
        Label(grid, text="ffprobe (optional):").grid(row=1, column=0, sticky=W)
        Entry(grid, textvariable=self.ffprobe_path, width=62).grid(row=1, column=1, sticky="ew", padx=4)
        Button(grid, text="Browse…", command=lambda: self._browse_exe(self.ffprobe_path)).grid(row=1, column=2)
        Label(grid, text="Bottom margin % of height:").grid(row=2, column=0, sticky=W)
        Entry(grid, textvariable=self.bottom_margin_pct, width=8).grid(row=2, column=1, sticky=W, padx=4)
        Label(grid, text="Preview seconds (0 = full length):").grid(row=3, column=0, sticky=W)
        Entry(grid, textvariable=self.preview_seconds, width=8).grid(row=3, column=1, sticky=W, padx=4)
        Label(grid, text="Target caption lines:").grid(row=4, column=0, sticky=W)
        target_row = Frame(grid)
        target_row.grid(row=4, column=1, sticky=W, padx=4)
        OptionMenu(target_row, self.target_lines, "1", "2", "3", "4", "5", "6").pack(side=LEFT)
        Label(target_row, text="(fewer lines → bigger text, wider rows)").pack(side=LEFT, padx=6)
        Label(grid, text="Font size (relative):").grid(row=5, column=0, sticky=W)
        font_row = Frame(grid)
        font_row.grid(row=5, column=1, sticky="ew", padx=4)
        Scale(
            font_row,
            variable=self.font_size_boost_pct,
            from_=50,
            to=200,
            orient="horizontal",
            resolution=2,
            length=320,
            showvalue=True,
        ).pack(side=LEFT)
        Label(font_row, text="% (100 = layout size; lower/smaller, higher/larger)").pack(
            side=LEFT, padx=8
        )
        Label(grid, text="Move caption up:").grid(row=6, column=0, sticky=W)
        up_row = Frame(grid)
        up_row.grid(row=6, column=1, sticky="ew", padx=4)
        Scale(
            up_row,
            variable=self.caption_vertical_up_px,
            from_=0,
            to=400,
            orient=HORIZONTAL,
            resolution=2,
            length=320,
            showvalue=True,
        ).pack(side=LEFT)
        Label(up_row, text="px (raises entire block)").pack(side=LEFT, padx=8)
        Label(grid, text="Vertical line spacing:").grid(row=7, column=0, sticky=W)
        vs_row = Frame(grid)
        vs_row.grid(row=7, column=1, sticky="ew", padx=4)
        Scale(
            vs_row,
            variable=self.vertical_spacing,
            from_=0.45,
            to=1.30,
            orient=HORIZONTAL,
            resolution=0.01,
            length=320,
            showvalue=True,
        ).pack(side=LEFT)
        Label(vs_row, text="(lower = tighter rows)").pack(side=LEFT, padx=8)
        Label(grid, text="Stroke size:").grid(row=8, column=0, sticky=W)
        st_row = Frame(grid)
        st_row.grid(row=8, column=1, sticky="ew", padx=4)
        Scale(
            st_row,
            variable=self.stroke_size_frac,
            from_=0.04,
            to=0.18,
            orient=HORIZONTAL,
            resolution=0.005,
            length=320,
            showvalue=True,
        ).pack(side=LEFT)
        Label(st_row, text="(fraction of font size)").pack(side=LEFT, padx=8)
        reset_row = Frame(grid)
        reset_row.grid(row=9, column=0, columnspan=3, sticky=W, padx=4, pady=(2, 0))
        Button(
            reset_row,
            text="Reset layout to TikTok-style defaults",
            command=self._reset_layout_to_tiktok_defaults,
        ).pack(side=LEFT)
        nv = Checkbutton(grid, text="Prefer NVIDIA NVENC (fallback to libx264)", variable=self.use_nvenc)
        nv.grid(row=10, column=1, sticky=W, padx=4)
        ai = Checkbutton(
            grid,
            text="AI upscale sub-1080p sources to 1080p (Real-ESRGAN, cached per source)",
            variable=self.ai_upscale_enabled,
        )
        ai.grid(row=11, column=1, sticky=W, padx=4)
        grid.columnconfigure(1, weight=1)

        prog = Frame(self)
        prog.pack(fill="x", **pad)
        self.progress_label = Label(prog, text="Idle.")
        self.progress_label.pack(side=LEFT, padx=8)
        Button(prog, text="Start", command=self._start).pack(side=RIGHT, padx=4)
        Button(prog, text="Cancel", command=self._cancel).pack(side=RIGHT, padx=4)
        Button(prog, text="Preview", command=self._open_preview).pack(side=RIGHT, padx=4)

        log_f = LabelFrame(self, text="Log")
        log_f.pack(fill="both", expand=True, **pad)
        self.log_box = scrolledtext.ScrolledText(log_f, height=8, state=DISABLED)
        self.log_box.pack(fill="both", expand=True, padx=6, pady=6)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def log(self, msg: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert(END, msg + "\n")
        self.log_box.see(END)
        self.log_box.configure(state=DISABLED)

    def status(self, msg: str) -> None:
        self.progress_label.configure(text=msg)

    def _browse_single_video(self) -> None:
        p = filedialog.askopenfilename(
            title="Choose video",
            filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi"), ("All", "*.*")],
        )
        if p:
            self.single_video_path.set(p)

    def _browse_many_videos(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Choose videos",
            filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi"), ("All", "*.*")],
        )
        for p in paths:
            self.video_listbox.insert(END, p)

    def _browse_output_dir(self) -> None:
        d = filedialog.askdirectory(title="Output folder")
        if d:
            self.output_dir.set(d)

    def _browse_exe(self, var: StringVar) -> None:
        p = filedialog.askopenfilename(title="Executable", filetypes=[("Exe", "*.exe"), ("All", "*.*")])
        if p:
            var.set(p)

    def _remove_selected_video(self) -> None:
        sel = list(self.video_listbox.curselection())
        for i in reversed(sel):
            self.video_listbox.delete(i)

    def _move_video(self, delta: int) -> None:
        sel = self.video_listbox.curselection()
        if len(sel) != 1:
            return
        i = sel[0]
        j = i + delta
        if j < 0 or j >= self.video_listbox.size():
            return
        a = self.video_listbox.get(i)
        b = self.video_listbox.get(j)
        self.video_listbox.delete(i)
        self.video_listbox.insert(i, b)
        self.video_listbox.delete(j)
        self.video_listbox.insert(j, a)
        self.video_listbox.selection_clear(0, END)
        self.video_listbox.selection_set(j)

    def _gather_video_paths(self) -> list[str]:
        mode = WorkflowMode(self.workflow.get())
        if mode == WorkflowMode.ONE_VIDEO_MANY_CAPTIONS:
            p = self.single_video_path.get().strip()
            return [p] if p else []
        out = list(self.video_listbox.get(0, END))
        return [x for x in out if x.strip()]

    def _validate_before_run(self) -> tuple[WorkflowMode, list[str], list[str], Path]:
        mode = WorkflowMode(self.workflow.get())
        videos = self._gather_video_paths()
        raw = self.caption_text.get("1.0", END)
        captions = split_non_empty_lines(raw)

        if not self.output_dir.get().strip():
            raise ValueError("Choose an output folder.")
        out_dir = Path(self.output_dir.get().strip())
        if not out_dir.is_dir():
            raise ValueError(f"Output folder is not a directory: {out_dir}")

        fonts_dir = default_fonts_dir()
        pick_font_file(fonts_dir)

        if mode == WorkflowMode.ONE_VIDEO_MANY_CAPTIONS:
            if len(videos) != 1:
                raise ValueError("Select exactly one video file for this workflow.")
            if not captions:
                raise ValueError("Enter at least one caption line.")
        else:
            if not videos:
                raise ValueError("Add at least one video.")
            if not captions:
                raise ValueError("Enter at least one caption line.")

        return mode, videos, captions, fonts_dir

    def _start(self) -> None:
        if self._worker and self._worker.is_alive():
            messagebox.showwarning("Busy", "A job is already running.")
            return
        try:
            mode, videos, captions, _fonts_dir = self._validate_before_run()
        except ValueError as e:
            messagebox.showerror("Validation", str(e))
            return

        self._cancel_event.clear()
        self._persist_settings()
        self.log("")
        self.log("Starting batch…")

        def run() -> None:
            try:
                self._run_jobs(mode, videos, captions)
            except FFmpegError as e:
                self.after(0, lambda err=str(e): self.log(err))
                self.after(0, lambda err=str(e): messagebox.showerror("FFmpeg", err))
            except Exception as e:
                self.after(0, lambda: self.log(traceback.format_exc()))
                self.after(0, lambda err=str(e): messagebox.showerror("Error", err))
            finally:
                self.after(0, lambda: self.status("Idle."))

        self._worker = threading.Thread(target=run, daemon=True)
        self._worker.start()

    def _run_jobs(self, mode: WorkflowMode, videos: list[str], captions: list[str]) -> None:
        jobs = expand_jobs(mode, videos, captions)
        fonts_dir = default_fonts_dir()
        font_path = pick_font_file(fonts_dir)
        font_ass_name = preferred_font_family_name(font_path)

        ffmpeg_exe = find_executable(self.ffmpeg_path.get().strip() or None, ["ffmpeg"])
        ffprobe_exe = find_executable(self.ffprobe_path.get().strip() or None, ["ffprobe"])

        preview_val = float(self.preview_seconds.get())
        preview_seconds = preview_val if preview_val > 0 else None

        margin_pct = float(self.bottom_margin_pct.get())
        prefer_nvenc = bool(self.use_nvenc.get())
        try:
            target_lines = max(1, min(6, int(self.target_lines.get())))
        except (TypeError, ValueError):
            target_lines = 3
        try:
            boost_pct = float(self.font_size_boost_pct.get())
        except (TypeError, ValueError):
            boost_pct = 100.0
        boost_pct = max(50.0, min(200.0, boost_pct))
        base_fontsize_frac = 0.072

        base_out = Path(self.output_dir.get().strip())
        if bool(self.dated_output_subfolder.get()):
            stamp_dir = ensure_unique_path(
                base_out / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            )
            stamp_dir.mkdir(parents=True, exist_ok=True)
            effective_out = stamp_dir
        else:
            effective_out = base_out

        log_dir_msg = str(effective_out)
        self.after(0, lambda m=log_dir_msg: self.log(f"Output directory: {m}"))

        meta_cache: dict[str, tuple[float, int, int]] = {}
        # Per-source upscale resolution: ai_cache[orig_path] = (burn_src, w, h)
        ai_cache: dict[str, tuple[Path, int, int]] = {}
        ai_enabled = bool(self.ai_upscale_enabled.get())
        ai_model = (self.ai_upscale_model.get() or AI_UPSCALE_DEFAULT_MODEL).strip()
        ai_realesrgan = (self.realesrgan_path.get() or "").strip() or None
        proj_root = project_root()

        def _ai_log(msg: str) -> None:
            self.after(0, lambda m=msg: self.log(m))

        total = len(jobs)

        for ji, job in enumerate(jobs):
            if self._cancel_event.is_set():
                self.after(0, lambda: self.log("Stopped (cancelled)."))
                return

            idx_msg = f"Job {ji + 1} / {total}"
            self.after(0, lambda m=idx_msg: self.status(m))

            src = Path(job.video_path)
            key = str(src.resolve())
            if key not in meta_cache:
                dur, vw, vh = ffprobe_video_meta(ffprobe_exe, src)
                meta_cache[key] = (dur, vw, vh)
            duration_s, src_w, src_h = meta_cache[key]

            # AI upscale (cached): runs at most once per source video across
            # the entire batch. Sources at or above the target short side
            # are passed through untouched. On any AI failure we log and
            # fall back to the original source so renders still complete.
            burn_src = src
            burn_w, burn_h = src_w, src_h
            if ai_enabled:
                if key in ai_cache:
                    burn_src, burn_w, burn_h = ai_cache[key]
                else:
                    try:
                        ai_path, used_ai = get_or_create_upscaled(
                            src,
                            project_root=proj_root,
                            ffmpeg_exe=ffmpeg_exe,
                            ffprobe_exe=ffprobe_exe,
                            src_width=src_w,
                            src_height=src_h,
                            model=ai_model,
                            realesrgan_path=ai_realesrgan,
                            log_cb=_ai_log,
                            cancel_flag=self._cancel_event,
                        )
                        if used_ai:
                            _, burn_w, burn_h = ffprobe_video_meta(ffprobe_exe, ai_path)
                            burn_src = ai_path
                        ai_cache[key] = (burn_src, burn_w, burn_h)
                    except UpscaleError as ue:
                        if self._cancel_event.is_set():
                            self.after(0, lambda: self.log("Stopped (cancelled)."))
                            return
                        _ai_log(f"AI upscale unavailable ({ue}); falling back to lanczos only.")
                        ai_cache[key] = (src, src_w, src_h)

            # Force exact 1080 on the shorter side, preserving aspect ratio.
            # Layout / overlays are sized for the target so libass and PNG
            # overlays render crisply at the final resolution.
            vw, vh = compute_target_resolution(burn_w, burn_h)
            output_size = (vw, vh) if (vw, vh) != (burn_w, burn_h) else None

            try:
                lh_layout = max(0.45, min(1.30, float(self.vertical_spacing.get())))
            except (TypeError, ValueError):
                lh_layout = 0.66
            try:
                stroke_frac = max(0.04, min(0.18, float(self.stroke_size_frac.get())))
            except (TypeError, ValueError):
                stroke_frac = 0.105
            try:
                vshift = int(round(float(self.caption_vertical_up_px.get() or 0.0)))
            except (TypeError, ValueError):
                vshift = 0
            vshift = max(0, min(400, vshift))

            if preview_seconds is not None:
                end_dur = float(min(duration_s, preview_seconds))
            else:
                end_dur = duration_s

            fname = output_filename_for_job(job.index)
            dest = ensure_unique_path(effective_out / fname)

            with job_fonts_directory(font_path) as fonts_bundle:
                ass_doc, overlay_tuples, temp_pngs, use_png_emoji = compose_ass_and_overlays(
                    job.caption,
                    vw,
                    vh,
                    end_dur,
                    font_path,
                    font_ass_name,
                    fonts_bundle,
                    margin_pct=margin_pct,
                    target_lines=target_lines,
                    boost_pct=boost_pct,
                    lh_layout=lh_layout,
                    stroke_frac=stroke_frac,
                    vshift=vshift,
                    base_fontsize_frac=base_fontsize_frac,
                )

                ass_file = write_temp_ass(ass_doc)
                try:
                    if use_png_emoji and overlay_tuples:
                        burn_subtitles_with_emoji_png_overlays_fallback_nvenc(
                            ffmpeg_exe,
                            burn_src,
                            ass_file,
                            fonts_bundle,
                            dest,
                            overlay_tuples,
                            preview_seconds=preview_seconds,
                            prefer_nvenc=prefer_nvenc,
                            output_size=output_size,
                            cancel_flag=self._cancel_event,
                        )
                    else:
                        burn_subtitles_with_fallback_nvenc(
                            ffmpeg_exe,
                            burn_src,
                            ass_file,
                            fonts_bundle,
                            dest,
                            preview_seconds=preview_seconds,
                            prefer_nvenc=prefer_nvenc,
                            output_size=output_size,
                            cancel_flag=self._cancel_event,
                        )
                    msg = f"Wrote {dest}"
                    self.after(0, lambda m=msg: self.log(m))
                finally:
                    try:
                        ass_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    for tp in temp_pngs:
                        try:
                            tp.unlink(missing_ok=True)
                        except OSError:
                            pass

        self.after(0, lambda: self.log("All jobs finished."))

    def _gather_preview_inputs(self) -> tuple[Path, str]:
        """Return (video_path, caption_text) for preview, raising ValueError on issues."""
        mode = WorkflowMode(self.workflow.get())
        if mode == WorkflowMode.ONE_VIDEO_MANY_CAPTIONS:
            vp = self.single_video_path.get().strip()
            if not vp:
                raise ValueError("Choose a video file first.")
        else:
            vids = list(self.video_listbox.get(0, END))
            vids = [v for v in vids if v.strip()]
            if not vids:
                raise ValueError("Add at least one video to the list first.")
            vp = vids[0]
        path = Path(vp)
        if not path.is_file():
            raise ValueError(f"Video not found: {path}")
        captions = split_non_empty_lines(self.caption_text.get("1.0", END))
        if not captions:
            raise ValueError("Enter at least one caption line.")
        return path, captions[0]

    def _build_preview_image(self) -> Image.Image:
        """One decoded frame with subtitles burned in — same pipeline as export."""
        video_path, caption = self._gather_preview_inputs()
        fonts_dir = default_fonts_dir()
        font_path = pick_font_file(fonts_dir)
        font_ass_name = preferred_font_family_name(font_path)
        ffmpeg_exe = find_executable(self.ffmpeg_path.get().strip() or None, ["ffmpeg"])
        ffprobe_exe = find_executable(
            self.ffprobe_path.get().strip() or None, ["ffprobe"]
        )

        duration_s, vw, vh = ffprobe_video_meta(ffprobe_exe, video_path)
        sample_t = min(0.5, max(0.0, duration_s * 0.1))

        margin_pct = float(self.bottom_margin_pct.get())
        preview_val = float(self.preview_seconds.get())
        preview_seconds = preview_val if preview_val > 0 else None
        if preview_seconds is not None:
            end_dur = float(min(duration_s, preview_seconds))
        else:
            end_dur = duration_s

        try:
            target_lines = max(1, min(6, int(self.target_lines.get())))
        except (TypeError, ValueError):
            target_lines = 3
        try:
            boost_pct = float(self.font_size_boost_pct.get())
        except (TypeError, ValueError):
            boost_pct = 100.0
        boost_pct = max(50.0, min(200.0, boost_pct))
        try:
            lh_layout = max(0.45, min(1.30, float(self.vertical_spacing.get())))
        except (TypeError, ValueError):
            lh_layout = 0.66
        try:
            stroke_frac = max(0.04, min(0.18, float(self.stroke_size_frac.get())))
        except (TypeError, ValueError):
            stroke_frac = 0.105
        try:
            vshift = int(round(float(self.caption_vertical_up_px.get() or 0.0)))
        except (TypeError, ValueError):
            vshift = 0
        vshift = max(0, min(400, vshift))

        fd, png_name = tempfile.mkstemp(suffix=".png", prefix="caption_preview_burn_")
        os.close(fd)
        out_png = Path(png_name)

        with job_fonts_directory(font_path) as fonts_bundle:
            ass_doc, overlay_tuples, temp_pngs, use_png_emoji = compose_ass_and_overlays(
                caption,
                vw,
                vh,
                end_dur,
                font_path,
                font_ass_name,
                fonts_bundle,
                margin_pct=margin_pct,
                target_lines=target_lines,
                boost_pct=boost_pct,
                lh_layout=lh_layout,
                stroke_frac=stroke_frac,
                vshift=vshift,
                base_fontsize_frac=0.072,
            )
            ass_file = write_temp_ass(ass_doc)
            try:
                overlays_arg = (
                    overlay_tuples if use_png_emoji and overlay_tuples else None
                )
                render_burned_preview_frame(
                    ffmpeg_exe,
                    video_path,
                    ass_file,
                    fonts_bundle,
                    out_png,
                    sample_t,
                    overlays_arg,
                )
                with Image.open(out_png) as im:
                    frame = im.convert("RGBA").copy()
            finally:
                try:
                    ass_file.unlink(missing_ok=True)
                except OSError:
                    pass
                for tp in temp_pngs:
                    try:
                        tp.unlink(missing_ok=True)
                    except OSError:
                        pass
                try:
                    out_png.unlink(missing_ok=True)
                except OSError:
                    pass

        return frame

    def _open_preview(self) -> None:
        try:
            self.status("Rendering preview…")
            self.update_idletasks()
            preview = self._build_preview_image()
        except (ValueError, FFmpegError, FileNotFoundError) as e:
            self.status("Idle.")
            messagebox.showerror("Preview", str(e))
            return
        except Exception as e:
            self.status("Idle.")
            self.log(traceback.format_exc())
            messagebox.showerror("Preview", str(e))
            return

        self.status("Idle.")
        self._show_preview_window(preview)

    def _show_preview_window(self, image: Image.Image) -> None:
        win = Toplevel(self)
        win.title("Caption preview")
        win.transient(self)

        max_w = max(400, int(self.winfo_screenwidth() * 0.7))
        max_h = max(300, int(self.winfo_screenheight() * 0.75))
        disp = image.copy()
        if disp.width > max_w or disp.height > max_h:
            ratio = min(max_w / disp.width, max_h / disp.height)
            new_w = max(1, int(disp.width * ratio))
            new_h = max(1, int(disp.height * ratio))
            disp = disp.resize((new_w, new_h), Image.LANCZOS)

        win_w = min(disp.width + 30, max_w)
        win_h = min(disp.height + 80, max_h)
        win.geometry(f"{win_w}x{win_h}")

        frame = Frame(win)
        frame.pack(fill=BOTH, expand=True)

        canvas = Canvas(
            frame,
            background="#111111",
            highlightthickness=0,
            width=disp.width,
            height=disp.height,
        )
        vbar = Scrollbar(frame, orient="vertical", command=canvas.yview)
        hbar = Scrollbar(frame, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        vbar.pack(side=RIGHT, fill=Y)
        hbar.pack(side=BOTTOM, fill=X)
        canvas.pack(side=LEFT, fill=BOTH, expand=True)

        photo = ImageTk.PhotoImage(disp)
        canvas.create_image(0, 0, anchor=NW, image=photo)
        canvas.image = photo
        canvas.configure(scrollregion=(0, 0, disp.width, disp.height))

        def _scroll_y(evt):
            canvas.yview_scroll(int(-evt.delta / 60), "units")

        canvas.bind_all("<MouseWheel>", _scroll_y)

        btn = Button(win, text="Close", command=lambda: _close())
        btn.pack(side=TOP, pady=4)

        def _close():
            try:
                canvas.unbind_all("<MouseWheel>")
            except Exception:
                pass
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", _close)
        win.bind("<Escape>", lambda _e: _close())
        win.focus_set()

    def _cancel(self) -> None:
        self._cancel_event.set()
        self.status("Cancelling…")

    def _on_close(self) -> None:
        self._cancel_event.set()
        self._persist_settings()
        self.destroy()


def main() -> None:
    app = CaptionApp()
    app.mainloop()


if __name__ == "__main__":
    main()
