"""Parse caption textarea into non-empty lines and validate job modes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import List


class WorkflowMode(str, Enum):
    ONE_VIDEO_MANY_CAPTIONS = "one_video_many"
    # Cross-product: every video in the list rendered with every caption line.
    # Value kept as "paired" so previously-saved settings still load.
    MANY_VIDEOS_ALL_CAPTIONS = "paired"


def normalize_inner_newlines(text: str) -> str:
    """Collapse embedded newlines into spaces for one logical caption line."""
    return " ".join(line.strip() for line in text.splitlines() if line.strip())


def split_non_empty_lines(text: str) -> List[str]:
    """Return stripped non-empty lines (each line is one caption)."""
    out: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line:
            out.append(line)
    return out


@dataclass(frozen=True)
class CaptionJob:
    """Single encode job: one source video, one caption string, output index for naming."""

    video_path: str
    caption: str
    index: int
    caption_index: int = 0


def expand_jobs(
    mode: WorkflowMode,
    video_paths: List[str],
    caption_lines: List[str],
) -> List[CaptionJob]:
    """
    Build flat job list.
    - ONE_VIDEO_MANY_CAPTIONS: exactly one video path; M caption lines -> M jobs (same source).
    - MANY_VIDEOS_ALL_CAPTIONS: N videos x M captions -> N*M jobs (cross-product).
    """
    if mode == WorkflowMode.ONE_VIDEO_MANY_CAPTIONS:
        if len(video_paths) != 1:
            raise ValueError("One-video mode requires exactly one video file.")
        if not caption_lines:
            raise ValueError("Enter at least one caption line.")
        src = video_paths[0]
        return [
            CaptionJob(video_path=src, caption=cap, index=i, caption_index=i)
            for i, cap in enumerate(caption_lines)
        ]

    if mode == WorkflowMode.MANY_VIDEOS_ALL_CAPTIONS:
        if not video_paths:
            raise ValueError("Add at least one video.")
        if not caption_lines:
            raise ValueError("Enter at least one caption line.")
        jobs: List[CaptionJob] = []
        gi = 0
        for vp in video_paths:
            for ci, cap in enumerate(caption_lines):
                jobs.append(
                    CaptionJob(video_path=vp, caption=cap, index=gi, caption_index=ci)
                )
                gi += 1
        return jobs

    raise ValueError(f"Unknown mode: {mode}")
