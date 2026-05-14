"""CLI: verify, run pipeline, login-web (cookie capture)."""

from __future__ import annotations

import csv
import json
import logging
import sys
from pathlib import Path

import click

from tiktok_spark_pipeline.account_verify import verify_app_handle, verify_web_handle
from tiktok_spark_pipeline.appium_spark import authorize_and_get_code, build_driver
from tiktok_spark_pipeline.appium_spark import load_locators as load_loc_yaml
from tiktok_spark_pipeline.config_loader import PipelineConfig
from tiktok_spark_pipeline.cookies_util import write_netscape_cookies
from tiktok_spark_pipeline.web_upload import upload_with_post_url

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger("tiktok_spark_pipeline")


def load_completed_jobs(state_path: Path | None) -> set[int]:
    done: set[int] = set()
    if not state_path or not state_path.is_file():
        return done
    for line in state_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if row.get("ok") and row.get("job_index") is not None:
                done.add(int(row["job_index"]))
        except json.JSONDecodeError:
            continue
    return done


def load_last_state_rows(state_path: Path | None) -> dict[int, dict]:
    """Latest JSONL record per job_index (for resume)."""
    last: dict[int, dict] = {}
    if not state_path or not state_path.is_file():
        return last
    for line in state_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            idx = row.get("job_index")
            if idx is not None:
                last[int(idx)] = row
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return last


def append_state(state_path: Path, record: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _run_preflight_verify(cfg: PipelineConfig) -> None:
    click.echo(f"Verifying web session for @{cfg.expected_tiktok_handle}...")
    verify_web_handle(cfg.cookies_path, cfg.expected_tiktok_handle)
    click.echo("Web OK.")
    click.echo(f"Verifying Android app profile for @{cfg.expected_tiktok_handle}...")
    loc0 = load_loc_yaml(cfg.locators_path)
    drv = build_driver(cfg.appium, cfg.appium.server_url)
    try:
        verify_app_handle(drv, cfg.expected_tiktok_handle, loc0)
    finally:
        try:
            drv.quit()
        except Exception:
            pass
    click.echo("Android OK.")


@click.group()
def main() -> None:
    """TikTok sequential upload + Spark authorization pipeline."""


@main.command("verify")
@click.option("--config", "config_path", type=click.Path(path_type=Path), default="pipeline.yaml")
@click.option("--skip-app", is_flag=True, help="Only verify web cookies / handle.")
@click.option("--skip-web", is_flag=True, help="Only verify Android profile handle.")
def verify_cmd(config_path: Path, skip_app: bool, skip_web: bool) -> None:
    """Confirm web session and emulator TikTok match expected_tiktok_handle."""
    cfg = PipelineConfig.load(config_path.resolve())
    handle = cfg.expected_tiktok_handle
    if not skip_web:
        click.echo(f"Verifying web session for @{handle}...")
        verify_web_handle(cfg.cookies_path, handle)
        click.echo("Web OK.")
    if not skip_app:
        click.echo(f"Verifying Android app profile for @{handle}...")
        locators = load_loc_yaml(cfg.locators_path)
        driver = build_driver(cfg.appium, cfg.appium.server_url)
        try:
            verify_app_handle(driver, handle, locators)
        finally:
            try:
                driver.quit()
            except Exception:
                pass
        click.echo("Android OK.")
    click.echo("All requested checks passed.")


@main.command("login-web")
@click.option("--out", "out_path", type=click.Path(path_type=Path), default="secrets/tiktok_cookies.txt")
@click.option("--timeout", default=600, type=int, help="Seconds to wait for manual login.")
def login_web_cmd(out_path: Path, timeout: int) -> None:
    """Open Chromium; log into TikTok manually; save Netscape cookies.txt."""
    from playwright.sync_api import sync_playwright

    out_path = out_path.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    click.echo("Opening browser — log into TikTok, then return here.")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto("https://www.tiktok.com/login", wait_until="domcontentloaded", timeout=60000)
        click.echo(f"You have {timeout}s. Press Enter here when fully logged in...")
        try:
            import threading

            evt = threading.Event()

            def wait_enter() -> None:
                try:
                    input()
                except EOFError:
                    pass
                evt.set()

            t = threading.Thread(target=wait_enter, daemon=True)
            t.start()
            if not evt.wait(timeout=timeout):
                click.echo("Timeout waiting for Enter.", err=True)
        except EOFError:
            pass
        cookies = context.cookies()
        browser.close()
    write_netscape_cookies(out_path, cookies)
    click.echo(f"Wrote {out_path}")


@main.command("run")
@click.option("--config", "config_path", type=click.Path(path_type=Path), default="pipeline.yaml")
@click.option("--jobs", "jobs_path", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--skip-verify", is_flag=True)
@click.option("--headless-upload", is_flag=True, default=False)
def run_cmd(
    config_path: Path,
    jobs_path: Path,
    skip_verify: bool,
    headless_upload: bool,
) -> None:
    """Process jobs sequentially: upload (web) then Spark (Appium)."""
    cfg = PipelineConfig.load(config_path.resolve())
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)
    state_path = cfg.state_path or (cfg.artifacts_dir / "state.jsonl")
    completed = load_completed_jobs(state_path)
    last_rows = load_last_state_rows(state_path)

    if not skip_verify:
        _run_preflight_verify(cfg)

    jobs: list[dict[str, str]] = []
    with jobs_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            jobs.append({k.strip().lower(): (v or "").strip() for k, v in row.items()})

    if not jobs:
        click.echo("No jobs in CSV.", err=True)
        sys.exit(1)

    for idx, job in enumerate(jobs):
        if idx in completed:
            click.echo(f"Skipping completed job {idx}.")
            continue
        path = job.get("path") or job.get("video") or job.get("file")
        desc = job.get("description") or job.get("desc") or job.get("caption") or ""
        if not path:
            logger.error("Job %s: missing path column", idx)
            append_state(
                state_path,
                {
                    "job_index": idx,
                    "path": path,
                    "ok": False,
                    "error": "missing path",
                },
            )
            continue

        vp = Path(path)
        if not vp.is_file():
            logger.error("Job %s: file not found %s", idx, vp)
            append_state(
                state_path,
                {"job_index": idx, "path": str(vp), "ok": False, "error": "file not found"},
            )
            continue

        prev = last_rows.get(idx)
        post_url: str | None = None
        if prev and not prev.get("ok") and prev.get("post_url"):
            post_url = str(prev["post_url"])
        if post_url:
            click.echo(f"Job {idx}: resuming Spark only for {post_url}")
        else:
            click.echo(f"Job {idx}: uploading {vp.name}...")
            up = upload_with_post_url(
                vp,
                desc,
                cfg.cookies_path,
                cfg.expected_tiktok_handle,
                headless=headless_upload,
                num_retries=cfg.upload_retries,
            )
            if not up.success:
                logger.error("Upload failed: %s", up.error)
                append_state(
                    state_path,
                    {
                        "job_index": idx,
                        "path": str(vp),
                        "ok": False,
                        "error": up.error,
                    },
                )
                continue

            post_url = up.post_url
            if not post_url:
                logger.error("No post URL: %s", up.error)
                append_state(
                    state_path,
                    {
                        "job_index": idx,
                        "path": str(vp),
                        "ok": False,
                        "error": up.error or "no post_url",
                    },
                )
                continue

        click.echo(f"Post URL: {post_url}")
        spark_code = ""
        err_spark = None
        shot = cfg.artifacts_dir / f"spark_error_job_{idx}_attempt.png"
        for attempt in range(max(1, cfg.appium_retries)):
            try:
                spark_code = authorize_and_get_code(
                    post_url,
                    cfg.appium,
                    cfg.appium.server_url,
                    cfg.locators_path,
                    error_screenshot=shot,
                )
                if spark_code:
                    break
            except Exception as e:
                err_spark = str(e)
                logger.warning("Spark attempt %s failed: %s", attempt + 1, e)

        record = {
            "job_index": idx,
            "path": str(vp),
            "description": desc,
            "post_url": post_url,
            "spark_code": spark_code,
            "ok": bool(spark_code),
            "error": None if spark_code else (err_spark or "empty spark code"),
        }
        append_state(state_path, record)
        if not spark_code:
            click.echo(
                f"Job {idx}: Spark step did not produce a code — check locators.yaml",
                err=True,
            )
        else:
            click.echo(f"Job {idx}: Spark code captured.")

    click.echo("Done.")


def main_entry() -> None:
    main()
