"""Appium session + Spark authorization flow (locator-driven)."""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Any

import yaml
from appium import webdriver
from appium.options.android import UiAutomator2Options
from appium.webdriver.common.appiumby import AppiumBy

from tiktok_spark_pipeline.config_loader import AppiumSettings

logger = logging.getLogger(__name__)


def load_locators(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"locators file not found: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def open_tiktok_url_via_adb(url: str, udid: str | None, app_package: str) -> None:
    """Open a tiktok.com URL in the TikTok app using adb (more reliable than in-driver URL bar)."""
    cmd = ["adb"]
    if udid:
        cmd.extend(["-s", udid])
    cmd.extend(
        [
            "shell",
            "am",
            "start",
            "-W",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            url,
            "-p",
            app_package,
        ]
    )
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        logger.warning("adb am start stderr: %s", (r.stderr or r.stdout or "").strip())


def get_clipboard_plain(driver) -> str:
    try:
        out = driver.execute_script("mobile: getClipboard", {"contentType": "plaintext"})
        if isinstance(out, str):
            return out
        if isinstance(out, dict) and "text" in out:
            return str(out["text"])
    except Exception as e:
        logger.debug("getClipboard script failed: %s", e)
    try:
        fn = getattr(driver, "get_clipboard_text", None)
        if callable(fn):
            return fn() or ""
    except Exception:
        pass
    return ""


def build_driver(appium: AppiumSettings, server_url: str):
    options = UiAutomator2Options()
    options.platform_name = "Android"
    options.automation_name = "UiAutomator2"
    options.app_package = appium.app_package
    if appium.app_activity:
        options.app_activity = appium.app_activity
    options.no_reset = appium.no_reset
    if appium.udid:
        options.udid = appium.udid
    return webdriver.Remote(server_url, options=options)


def run_spark_steps(driver, locators: dict[str, Any]) -> str:
    """Execute declarative steps from locators['spark']['steps']; return clipboard text if captured."""
    spark = locators.get("spark") or {}
    steps: list[dict[str, Any]] = list(spark.get("steps") or [])
    if not steps:
        raise ValueError(
            "locators.yaml: add 'spark.steps' (see examples/locators.example.yaml). "
            "Record selectors with Appium Inspector."
        )

    last_clip = ""
    for i, step in enumerate(steps):
        stype = (step.get("type") or "").lower()
        if stype == "sleep":
            time.sleep(float(step.get("seconds", 1)))
        elif stype == "click_xpath":
            xp = step.get("xpath") or step.get("value")
            if not xp:
                raise ValueError(f"spark step {i}: click_xpath needs xpath")
            el = driver.find_element(AppiumBy.XPATH, xp)
            el.click()
        elif stype == "click_accessibility_id":
            aid = step.get("id") or step.get("value")
            el = driver.find_element(AppiumBy.ACCESSIBILITY_ID, aid)
            el.click()
        elif stype == "read_clipboard":
            time.sleep(float(step.get("wait_before", 0.5)))
            last_clip = get_clipboard_plain(driver).strip()
        else:
            raise ValueError(f"Unknown spark step type: {stype!r}")

    return last_clip


def authorize_and_get_code(
    post_url: str,
    appium: AppiumSettings,
    server_url: str,
    locators_path: Path,
    *,
    error_screenshot: Path | None = None,
) -> str:
    """Open post in TikTok app, run Spark UI steps, return code from clipboard."""
    locators = load_locators(locators_path)
    driver = build_driver(appium, server_url)
    try:
        open_tiktok_url_via_adb(post_url, appium.udid, appium.app_package)
        time.sleep(2.0)
        code = run_spark_steps(driver, locators)
        if not code:
            code = get_clipboard_plain(driver)
        return code or ""
    except Exception:
        if error_screenshot:
            try:
                save_screenshot(driver, error_screenshot)
            except Exception:
                pass
        raise
    finally:
        try:
            driver.quit()
        except Exception:
            pass


def save_screenshot(driver, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    driver.save_screenshot(str(path))
