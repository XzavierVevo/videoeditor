# TikTok Spark pipeline

Sequential **web upload** (Playwright via [`tiktok-uploader`](https://github.com/wkaisertexas/tiktok-uploader)) and **Android Appium** flow to enable **Spark / ad authorization** and read the **video code** from the clipboard.

**Risks:** TikTok may block or limit **emulators**, **automation**, and **cookie-based** sessions. Use a dedicated test account. This is a best-effort tool; UI selectors break when TikTok updates.

## 1. Automated installation (Windows)

From the **parent folder** of this directory (the repo root that contains `scripts/` and `tiktok_spark_pipeline/`):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1
```

Optional: also install Android Studio via winget (large download):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1 -InstallAndroidStudio
```

This script:

- Uses **winget** to install **Node.js LTS** and **Microsoft OpenJDK 17** (unless `-SkipWinget`).
- Creates **`..\.venv`**, runs **`pip install -e ./tiktok_spark_pipeline`**, **`playwright install chromium`**.
- Runs **`npm install`** and **`npx appium driver install uiautomator2`** inside `tiktok_spark_pipeline/` (uses **Appium 3** + **UiAutomator2** driver; see `package.json`).

Then:

```powershell
.\scripts\sanity_check.ps1
```

**Not scripted (one-time manual):** BIOS virtualization, Android Studio first-run wizard, **AVD** with **Google Play**, install **TikTok** on the emulator, log in, optional **emulator snapshot** after login.

Optional CLI-only SDK packages (if you maintain SDK without Studio UI):

```powershell
.\scripts\install_android_sdk.ps1
```

(requires `ANDROID_SDK_ROOT` / `ANDROID_HOME` and existing **cmdline-tools**)

## 2. Appium server

In a separate terminal, from `tiktok_spark_pipeline/`:

```powershell
npx appium
```

Start your **AVD** so `adb devices` lists it.

## 3. Configuration

1. Copy examples:

   - `examples/pipeline.example.yaml` → `pipeline.yaml` (place where you run commands, or pass `--config`).
   - `examples/locators.example.yaml` → `locators.yaml` (same folder as `pipeline.yaml` unless you change `locators_path`).
   - `examples/jobs.example.csv` → your jobs file.

2. Set **`expected_tiktok_handle`** (no `@`) to the same account on **web cookies** and **emulator TikTok**.

3. **Cookies (web):**

   ```powershell
   ..\.venv\Scripts\python.exe -m tiktok_spark_pipeline login-web --out secrets\tiktok_cookies.txt
   ```

   Or export Netscape `cookies.txt` from Chrome (include **`sessionid`** for `.tiktok.com`).

4. **Locators:** Replace every `REPLACE_ME_*` in `locators.yaml` using **Appium Inspector** while stepping through: Profile → open a video → **⋯** → **Ad settings** → enable authorization → **Generate / Copy**. See **Record / verify runbook** below.

## 4. Commands

Activate venv (or use full path to `.venv\Scripts\python.exe`):

```powershell
..\.venv\Scripts\Activate.ps1
python -m tiktok_spark_pipeline verify --config pipeline.yaml
python -m tiktok_spark_pipeline run --config pipeline.yaml --jobs jobs.csv
```

- **`verify`** — Web session matches `@handle`; Android profile matches (needs valid `locators.yaml` profile section).
- **`run`** — For each CSV row: upload → capture **post URL** → open post in app → run **`spark.steps`** → append **JSONL** state under `artifacts/state.jsonl`.
- **`--skip-verify`** — Skip preflight (not recommended).
- **`--headless-upload`** — Headless browser for upload (may be less reliable).

**Resume:** If the last line in state for a job has **`ok: false`** but includes **`post_url`**, the next **`run`** retries **Spark only** (no second upload).

## 5. Record / verify runbook (Appium Inspector)

1. Start **Appium** (`npx appium`) and **emulator**; confirm `adb devices`.
2. Open **Appium Inspector**; start a session with the same **capabilities** as `pipeline.yaml` (`appium` section): `platformName=Android`, `appium:automationName=UiAutomator2`, `appium:appPackage=com.zhiliaoapp.musically`, `appium:noReset=true`, `appium:udid=emulator-5554`.
3. On the device, perform **one full Spark path** manually while noting **XPath** or **accessibility id** for each tap.
4. Paste selectors into **`locators.yaml`** under `profile` and `spark.steps` (`click_xpath`, `click_accessibility_id`, `sleep`, `read_clipboard`).
5. Run **`verify`**, then **`run`** with a **single-row** jobs CSV.

## 6. Prerequisites checklist (short)

| Item | Automated by `setup_windows.ps1` |
|------|----------------------------------|
| Python 3.10+ on PATH | Partial (you install if missing) |
| Node, JDK 17 | Yes (winget) |
| venv, pip deps, Playwright Chromium | Yes |
| Appium 2 + UiAutomator2 driver | Yes |
| Android Studio / AVD / TikTok app / login | No |
| TikTok account + Spark eligibility | No |
| Filled `locators.yaml` | No |

## 7. Project layout

- `tiktok_spark_pipeline/` — Python package (CLI, upload wrapper, Appium helper).
- `examples/` — Sample `pipeline`, `jobs`, `locators`.
- `../scripts/setup_windows.ps1` — Primary installer.
- `../scripts/sanity_check.ps1` — Post-install checks.
