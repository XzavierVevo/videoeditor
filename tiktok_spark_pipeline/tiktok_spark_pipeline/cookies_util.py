"""Netscape cookies.txt read/write for Playwright and tiktok-uploader."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any


def parse_netscape_cookies(path: Path) -> list[dict[str, Any]]:
    """Parse Netscape cookies.txt into Playwright-compatible cookie dicts."""
    rows: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, cookie_path, secure, expires, name, value = parts[:7]
        try:
            exp = int(float(expires))
        except ValueError:
            exp = 0
        if exp > 0 and exp < int(time.time()):
            continue
        row: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain.lstrip("."),
            "path": cookie_path or "/",
        }
        if secure.upper() == "TRUE":
            row["secure"] = True
        if exp > 0:
            row["expires"] = exp
        rows.append(row)
    return rows


def write_netscape_cookies(path: Path, cookies: list[dict[str, Any]]) -> None:
    """Write Playwright-style cookies to Netscape cookies.txt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Netscape HTTP Cookie File",
        "# https://curl.haxx.se/rfc/cookie_spec.html",
        "",
    ]
    now = int(time.time())
    for c in cookies:
        domain = c.get("domain", ".tiktok.com")
        if not domain.startswith("."):
            domain = "." + domain.lstrip(".")
        include_sub = "TRUE"
        cookie_path = c.get("path", "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = int(c.get("expires", now + 86400 * 365))
        if exp < now:
            exp = now + 86400 * 365
        name = c["name"]
        value = c.get("value", "")
        lines.append(
            f"{domain}\t{include_sub}\t{cookie_path}\t{secure}\t{exp}\t{name}\t{value}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
