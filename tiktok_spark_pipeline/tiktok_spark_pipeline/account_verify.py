"""Verify web cookies and Android app show the same @handle."""

from __future__ import annotations

import re
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from tiktok_spark_pipeline.cookies_util import parse_netscape_cookies


def normalize_handle(h: str) -> str:
    return h.strip().lstrip("@").lower()


def verify_web_handle(cookies_path: Path, expected_handle: str) -> None:
    """Use Playwright + cookies to confirm we can see the expected profile as logged-in user."""
    if not cookies_path.is_file():
        raise FileNotFoundError(f"Cookies file not found: {cookies_path}")
    expected = normalize_handle(expected_handle)
    cookies = parse_netscape_cookies(cookies_path)
    if not cookies:
        raise ValueError("No valid cookies parsed from cookies file")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        tiktok = [c for c in cookies if "tiktok" in c.get("domain", "")]
        if not tiktok:
            tiktok = cookies
        context.add_cookies(tiktok)
        page = context.new_page()
        page.goto(f"https://www.tiktok.com/@{expected}", wait_until="domcontentloaded", timeout=60000)
        time.sleep(2)
        url = page.url.lower()
        body = ""
        try:
            body = page.inner_text("body", timeout=10000).lower()
        except Exception:
            pass
        browser.close()

    if "couldn" in body and "find" in body:
        raise RuntimeError(
            f"Web session: profile @{expected} not found — check cookies or handle spelling."
        )
    if f"@{expected}" not in url and "/@" in url:
        # redirected to another profile
        m = re.search(r"@([a-z0-9_.]+)", url, re.I)
        if m and normalize_handle(m.group(1)) != expected:
            raise RuntimeError(
                f"Web session URL suggests a different profile than expected @{expected}."
            )

    # Soft pass: TikTok may not put handle in URL; body should not be a hard error page
    if "log in" in body and "sign up" in body and "for you" in body:
        raise RuntimeError(
            "Web session appears logged out (For You / login hints). Refresh cookies.txt."
        )


def verify_app_handle(driver, expected_handle: str, locators: dict) -> None:
    """Read @handle from TikTok profile screen via UiAutomator locators."""
    from appium.webdriver.common.appiumby import AppiumBy

    expected = normalize_handle(expected_handle)
    profile = locators.get("profile") or {}
    tab_xpath = profile.get("profile_tab_xpath")
    handle_xpath = profile.get("handle_xpath")

    if tab_xpath:
        el = driver.find_element(AppiumBy.XPATH, tab_xpath)
        el.click()
        time.sleep(1.5)

    if not handle_xpath:
        raise ValueError("locators.yaml: profile.handle_xpath is required for app verify")

    el = driver.find_element(AppiumBy.XPATH, handle_xpath)
    text = (el.text or el.get_attribute("content-desc") or "").strip()
    m = re.search(r"@?([a-z0-9_.]+)", text, re.I)
    found = normalize_handle(m.group(1)) if m else normalize_handle(text)
    if found != expected:
        raise RuntimeError(
            f"Emulator TikTok profile shows @{found}, expected @{expected}. Log into the same account as web cookies."
        )
