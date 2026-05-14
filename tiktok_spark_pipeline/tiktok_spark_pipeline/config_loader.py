"""Load pipeline.yaml into a typed settings object."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class AppiumSettings:
    server_url: str = "http://127.0.0.1:4723"
    udid: str | None = None
    app_package: str = "com.zhiliaoapp.musically"
    app_activity: str | None = None
    no_reset: bool = True


@dataclass
class SparkSettings:
    authorization_days_option: str | None = None  # e.g. text "30 days" for UI tap


@dataclass
class PipelineConfig:
    expected_tiktok_handle: str
    cookies_path: Path
    locators_path: Path
    appium: AppiumSettings = field(default_factory=AppiumSettings)
    spark: SparkSettings = field(default_factory=SparkSettings)
    upload_retries: int = 1
    appium_retries: int = 1
    state_path: Path | None = None
    artifacts_dir: Path = field(default_factory=lambda: Path("artifacts"))

    @staticmethod
    def load(path: Path, base_dir: Path | None = None) -> PipelineConfig:
        base = base_dir or path.parent
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        handle = (raw.get("expected_tiktok_handle") or "").strip().lstrip("@")
        if not handle:
            raise ValueError("pipeline.yaml: expected_tiktok_handle is required")
        cookies = Path(raw.get("cookies_path", "secrets/tiktok_cookies.txt"))
        if not cookies.is_absolute():
            cookies = (base / cookies).resolve()
        loc = Path(raw.get("locators_path", "locators.yaml"))
        if not loc.is_absolute():
            loc = (base / loc).resolve()
        ap = raw.get("appium") or {}
        appium = AppiumSettings(
            server_url=str(ap.get("server_url", "http://127.0.0.1:4723")),
            udid=ap.get("udid"),
            app_package=str(ap.get("app_package", "com.zhiliaoapp.musically")),
            app_activity=ap.get("app_activity"),
            no_reset=bool(ap.get("no_reset", True)),
        )
        sp = raw.get("spark") or {}
        spark = SparkSettings(
            authorization_days_option=sp.get("authorization_days_option"),
        )
        art = Path(raw.get("artifacts_dir", "artifacts"))
        if not art.is_absolute():
            art = (base / art).resolve()
        st = raw.get("state_path")
        state_path = Path(st) if st else art / "state.jsonl"
        if state_path and not state_path.is_absolute():
            state_path = (base / state_path).resolve()

        return PipelineConfig(
            expected_tiktok_handle=handle,
            cookies_path=cookies,
            locators_path=loc,
            appium=appium,
            spark=spark,
            upload_retries=int(raw.get("upload_retries", 1)),
            appium_retries=int(raw.get("appium_retries", 1)),
            state_path=state_path,
            artifacts_dir=art,
        )
