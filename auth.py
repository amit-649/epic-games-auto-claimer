import argparse
import base64
import json
import os
import sys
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


def login_and_save_state():
    with sync_playwright() as p:
        chosen_channel, executable_path = bot.resolve_browser_launch(is_ci=False)
        target_label = executable_path or chosen_channel or "chromium"

        print(
            f"Launching Browser ({target_label}, "
            f"profile={os.path.abspath(USER_DATA_DIR)})..."
        )

        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--window-position=80,60",
            "--window-size=1280,860",
            "--no-first-run",
        ]

        launch_kwargs = {
            "user_data_dir": USER_DATA_DIR,
            "headless": False,
            "args": launch_args,
        }
        if executable_path:
            launch_kwargs["executable_path"] = executable_path
        elif chosen_channel:
            launch_kwargs["channel"] = chosen_channel

        try:
            browser = p.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as e:
            if not chosen_channel and not executable_path:
                print(f"❌ Failed to launch Playwright Chromium: {e}")
                raise
            print(f"⚠️ Browser target failed ({e}); falling back to Playwright Chromium...")
            launch_kwargs.pop("channel", None)
            launch_kwargs.pop("executable_path", None)
            browser = p.chromium.launch_persistent_context(**launch_kwargs)

        try:
            page = browser.pages[0] if browser.pages else browser.new_page()
            page.bring_to_front()

            print("Navigating to Epic Games Login...")
            page.goto(
                "https://www.epicgames.com/id/login",
                wait_until="domcontentloaded",
                timeout=60000,
            )
            page.bring_to_front()

            print("\n------------------------------------------------")
            print("1. Log in manually in the browser window that just opened.")
            print("2. If Google Login fails, use 'Sign in with Epic Games' (Email/Pass).")
            print("3. Once you are redirected to the STORE HOME PAGE, wait 10 seconds.")
            print("4. Then press ENTER in this terminal to save and exit.")
            print("------------------------------------------------\n")

            try:
                input("Press ENTER here after you have successfully logged in...")
            except EOFError:
                print("❌ Terminal input is non-interactive (EOF). Run `python auth.py` in an interactive terminal.")
                return

            if "id/login" in page.url:
                print(f"⚠️ Warning: Current page is still {page.url} (login may not be complete yet).")

            browser.storage_state(path="epic_session.json")
            print("✅ Session saved to 'epic_session.json' and persistent folder.")
        except Exception as e:
            print(f"❌ Error during manual login: {e}")
            raise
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
            login_and_save_state()
    except FileNotFoundError as exc:
        print(f"❌ {exc}")
        print("💡 If you exported cookies to your clipboard (e.g. Cookie-Editor -> Export -> JSON), run:")
        print("   python auth.py --import-clipboard")
        print("   Or save the JSON file first (or pass its full path, e.g. Downloads\\cookies.json).")
        sys.exit(1)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"❌ Invalid cookie JSON: {exc}")
        sys.exit(1)
