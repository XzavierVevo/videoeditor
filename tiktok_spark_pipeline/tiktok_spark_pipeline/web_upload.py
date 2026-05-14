"""Web upload via tiktok-uploader with post URL capture."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

import tiktok_uploader as tu
import tiktok_uploader.upload as tiktok_upload_mod
from playwright.sync_api import Page

from tiktok_uploader.upload import TikTokUploader

logger = logging.getLogger(__name__)


def _apply_tiktok_config(*, quit_on_end: bool, headless: bool) -> None:
    """Sync config on both `tiktok_uploader` and `tiktok_uploader.upload` (import-time binding)."""
    base = tu.config
    if hasattr(base, "model_copy"):
        new_cfg = base.model_copy(update={"quit_on_end": quit_on_end, "headless": headless})
    else:
        new_cfg = base.copy(update={"quit_on_end": quit_on_end, "headless": headless})
    tu.config = new_cfg
    tiktok_upload_mod.config = new_cfg


@dataclass
class UploadResult:
    path: str
    description: str
    success: bool
    post_url: str | None
    error: str | None = None


def extract_post_url_after_upload(page: Page, handle: str, timeout_s: float = 45.0) -> str | None:
    """
    Try page URL first, then DOM links, then profile first video.
    `handle` is without @.
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        url = page.url
        if "/video/" in url and "tiktok.com" in url:
            return url.split("?")[0]
        time.sleep(1.0)

    # Links on page
    try:
        loc = page.locator('a[href*="/video/"]')
        n = loc.count()
        for i in range(min(n, 20)):
            href = loc.nth(i).get_attribute("href") or ""
            if "tiktok.com" in href and "/video/" in href:
                return href.split("?")[0]
            if href.startswith("/@") or (href.startswith("/") and "/video/" in href):
                return ("https://www.tiktok.com" + href).split("?")[0]
    except Exception:
        pass

    # Profile grid — top video
    handle_clean = handle.lstrip("@")
    try:
        page.goto(
            f"https://www.tiktok.com/@{handle_clean}",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        time.sleep(3)
        loc = page.locator('a[href*="/video/"]')
        if loc.count() > 0:
            href = loc.first.get_attribute("href") or ""
            if href:
                if href.startswith("/"):
                    href = "https://www.tiktok.com" + href
                return href.split("?")[0]
    except Exception as e:
        logger.warning("Profile fallback for post URL failed: %s", e)

    return None


def upload_with_post_url(
    video_path: Path,
    description: str,
    cookies_path: Path,
    expected_handle: str,
    *,
    headless: bool = False,
    num_retries: int = 1,
) -> UploadResult:
    """
    Upload one video and return a stable TikTok post URL when possible.
    Sets tiktok_uploader.config.quit_on_end = False to inspect the page, then closes the browser.
    """
    path_str = str(video_path.resolve())
    if not video_path.is_file():
        return UploadResult(path_str, description, False, None, error="File not found")

    _apply_tiktok_config(quit_on_end=False, headless=headless)

    uploader = TikTokUploader(
        cookies=str(cookies_path.resolve()),
        browser="chrome",
        headless=headless,
    )
    try:
        ok = uploader.upload_video(
            path_str,
            description=description,
            num_retries=num_retries,
        )
        if not ok:
            return UploadResult(path_str, description, False, None, error="tiktok-uploader reported failure")

        page = uploader.page
        post_url = extract_post_url_after_upload(page, expected_handle)
        if not post_url:
            return UploadResult(
                path_str,
                description,
                True,
                None,
                error="Upload OK but post URL not captured; set manually or retry",
            )
        return UploadResult(path_str, description, True, post_url, error=None)
    except Exception as e:
        logger.exception("Upload failed")
        return UploadResult(path_str, description, False, None, error=str(e))
    finally:
        try:
            uploader.close()
        except Exception:
            pass
