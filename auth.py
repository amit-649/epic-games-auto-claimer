import argparse
import base64
import json
import os
import subprocess
import sys
import time
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

import bot

cwd_env = os.path.join(os.getcwd(), ".env")
if os.path.exists(cwd_env):
    load_dotenv(dotenv_path=cwd_env)
else:
    load_dotenv()

# Folder to store persistent browser data
USER_DATA_DIR = os.getenv("BROWSER_DATA_DIR", "./epic_browser_data")
os.makedirs(USER_DATA_DIR, exist_ok=True)


def _save_normalized_cookies(raw_data, output_path: str = "epic_session.json") -> int:
    cookies = bot.normalize_cookies(raw_data)
    if not cookies:
        raise ValueError("No valid cookies found in the provided JSON data.")

    epic_cookies = [
        c for c in cookies if "epicgames.com" in (c.get("domain") or c.get("url") or "").lower()
    ]
    to_save = epic_cookies or cookies

    state = {"cookies": to_save, "origins": []}
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

    print(f"✅ Imported {len(to_save)} cookies into '{output_path}'.")
    b64 = base64.b64encode(json.dumps(state).encode("utf-8")).decode("ascii")
    print(f"ℹ️ Base64 length: {len(b64)} chars. Copy for GitHub/Render with:")
    print('   [Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path "epic_session.json").Path)) | Set-Clipboard')
    return len(to_save)


def import_cookies_from_file(source_path: str, output_path: str = "epic_session.json") -> int:
    """Converts Cookie-Editor / browser cookie JSON file into Playwright epic_session.json."""
    if not os.path.exists(source_path):
        raise FileNotFoundError(f"Cookie file not found: {source_path}")

    with open(source_path, "r", encoding="utf-8") as f:
        raw_data = json.load(f)

    return _save_normalized_cookies(raw_data, output_path=output_path)


def _read_clipboard_text() -> str:
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    try:
        return root.clipboard_get()
    finally:
        root.destroy()


def import_cookies_from_clipboard(output_path: str = "epic_session.json") -> int:
    """Reads Cookie-Editor JSON from the system clipboard and saves epic_session.json."""
    raw_text = _read_clipboard_text().strip()
    if not raw_text:
        raise ValueError("Clipboard is empty. Click Export -> JSON in Brave first.")
    raw_data = json.loads(raw_text)
    return _save_normalized_cookies(raw_data, output_path=output_path)


def _resolve_native_browser_executable() -> str | None:
    """Resolves a local Chrome or Brave binary to launch natively without automation flags."""
    chosen_channel, executable_path = bot.resolve_browser_launch(is_ci=False)
    if executable_path and os.path.exists(executable_path):
        return executable_path
    if chosen_channel == "chrome":
        return bot.find_chrome_executable()
    return bot.find_brave_executable() or bot.find_chrome_executable()


def _export_profile_session_snapshot(profile_dir: str, output_path: str = "epic_session.json") -> bool:
    """Exports epic_session.json from an already-signed-in persistent profile after browser closes."""
    exe = _resolve_native_browser_executable()
    try:
        with sync_playwright() as p:
            kwargs = {
                "user_data_dir": profile_dir,
                "headless": True,
                "ignore_default_args": ["--enable-automation"],
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if exe:
                kwargs["executable_path"] = exe
            ctx = p.chromium.launch_persistent_context(**kwargs)
            try:
                cookies = ctx.cookies("https://store.epicgames.com")
                if bot.has_active_epic_session(cookies):
                    ctx.storage_state(path=output_path)
                    return True
                return False
            finally:
                ctx.close()
    except Exception:
        return False


def login_and_save_state(wait_close: bool = True):
    """Launches a normal browser on the persistent profile so the user can sign in once cleanly."""
    profile_abs = os.path.abspath(USER_DATA_DIR)
    native_exe = _resolve_native_browser_executable()

    if native_exe:
        print(f"Launching Normal Browser ({native_exe}, profile={profile_abs})...")
        print("\n------------------------------------------------")
        print("1. Sign in normally in the browser window that just opened.")
        print("   (Google Login, Epic Email/Pass, 2FA — no automation flags are active.)")
        print("2. Once you see the Epic Store logged in, wait ~5 seconds.")
        print("3. Simply CLOSE that browser window when done — your session is saved permanently.")
        print("------------------------------------------------\n")

        cmd = [
            native_exe,
            f"--user-data-dir={profile_abs}",
            "--no-first-run",
            "https://www.epicgames.com/id/login",
        ]
        proc = subprocess.Popen(cmd)
        if wait_close:
            proc.wait()
            time.sleep(1)
            if _export_profile_session_snapshot(profile_abs):
                print("✅ Permanent browser session active in profile AND saved to 'epic_session.json'.")
            else:
                print("✅ Browser closed. Persistent profile data saved in './epic_browser_data'.")
        return

    # Fallback if neither Chrome nor Brave binary was found locally
    with sync_playwright() as p:
        print(f"Launching Playwright Chromium (profile={profile_abs})...")
        browser = p.chromium.launch_persistent_context(
            user_data_dir=profile_abs,
            headless=False,
            ignore_default_args=["--enable-automation"],
            args=[
                "--disable-blink-features=AutomationControlled",
                "--window-position=80,60",
                "--window-size=1280,860",
                "--no-first-run",
            ],
        )
        try:
            page = browser.pages[0] if browser.pages else browser.new_page()
            page.goto("https://www.epicgames.com/id/login", wait_until="domcontentloaded", timeout=60000)
            try:
                input("Press ENTER here after you have successfully logged in...")
            except EOFError:
                return
            cookies = browser.cookies("https://store.epicgames.com")
            if bot.has_active_epic_session(cookies):
                browser.storage_state(path="epic_session.json")
                print("✅ Session saved to 'epic_session.json' and persistent folder.")
        finally:
            try:
                browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Epic Games Auth Helper")
    parser.add_argument(
        "--import-cookies",
        metavar="FILE",
        help="Import Epic cookies exported as JSON file from Brave/Chrome into epic_session.json",
    )
    parser.add_argument(
        "--import-clipboard",
        action="store_true",
        help="Import Epic cookies JSON directly from clipboard (after clicking Export -> JSON in Brave)",
    )
    args = parser.parse_args()

    try:
        if args.import_clipboard:
            import_cookies_from_clipboard()
        elif args.import_cookies:
            import_cookies_from_file(args.import_cookies)
        else:
            login_and_save_state(wait_close=True)
    except FileNotFoundError as exc:
        print(f"❌ {exc}")
        print("💡 If you exported cookies to your clipboard (e.g. Cookie-Editor -> Export -> JSON), run:")
        print("   python auth.py --import-clipboard")
        print("   Or save the JSON file first (or pass its full path, e.g. Downloads\\cookies.json).")
        sys.exit(1)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"❌ Invalid cookie JSON: {exc}")
        sys.exit(1)
