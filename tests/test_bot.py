import asyncio
import csv
import importlib
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# Route bot.log into temp directory during test import so repo root stays clean
os.environ.setdefault("BOT_LOG_FILE", str(Path(tempfile.gettempdir()) / "epic_bot_test.log"))

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bot


def _install_fake_ctk():
    """Creates a minimal in-memory stub of customtkinter for headless GUI unit tests."""
    fake_ctk = types.ModuleType("customtkinter")
    fake_ctk.set_appearance_mode = lambda *a, **kw: None
    fake_ctk.set_default_color_theme = lambda *a, **kw: None

    class FakeFont:
        def __init__(self, *a, **kw):
            pass

    class FakeWidget:
        def __init__(self, master=None, **kw):
            self.master = master
            self.config = dict(kw)
            self._text = ""
            self._selected = False
            self._exists = True
            self._after_counter = 0
            self._after_jobs = {}
            self._protocols = {}

        def grid(self, *a, **kw):
            return None

        def pack(self, *a, **kw):
            return None

        def grid_columnconfigure(self, *a, **kw):
            return None

        def grid_rowconfigure(self, *a, **kw):
            return None

        def configure(self, **kw):
            self.config.update(kw)

        def insert(self, index, text):
            self._text += text

        def get(self):
            return self._selected if isinstance(self, (FakeCheckBox, FakeSwitch)) else self._text

        def see(self, *a, **kw):
            return None

        def select(self):
            self._selected = True

        def deselect(self):
            self._selected = False

        def title(self, *a, **kw):
            return None

        def geometry(self, *a, **kw):
            return None

        def protocol(self, name, fn):
            self._protocols[name] = fn

        def after(self, ms, fn):
            self._after_counter += 1
            job_id = f"job-{self._after_counter}"
            self._after_jobs[job_id] = fn
            return job_id

        def after_cancel(self, job_id):
            self._after_jobs.pop(job_id, None)

        def winfo_exists(self):
            return self._exists

        def destroy(self):
            self._exists = False

        def mainloop(self):
            return None

    class FakeCheckBox(FakeWidget):
        pass

    class FakeSwitch(FakeWidget):
        pass

    fake_ctk.CTk = FakeWidget
    fake_ctk.CTkFrame = FakeWidget
    fake_ctk.CTkLabel = FakeWidget
    fake_ctk.CTkEntry = FakeWidget
    fake_ctk.CTkCheckBox = FakeCheckBox
    fake_ctk.CTkSwitch = FakeSwitch
    fake_ctk.CTkButton = FakeWidget
    fake_ctk.CTkTextbox = FakeWidget
    fake_ctk.CTkFont = FakeFont
    return fake_ctk


def test_clean_title_preserves_words_and_strips_offer_hashes():
    assert bot.clean_title("Control Ultimate Edition") == "Control Ultimate Edition"
    assert bot.clean_title("Alan Wake Remastered") == "Alan Wake Remastered"
    assert bot.clean_title("Cyberpunk 2077") == "Cyberpunk 2077"
    assert bot.clean_title("  Some   Cool Game   ") == "Some Cool Game"
    assert bot.clean_title("Mystery Game a4f9c2b") == "Mystery Game"
    assert bot.clean_title("") == "Unknown Game"


def test_normalize_game_url_and_sanitize_filename():
    assert (
        bot.normalize_game_url("/en-US/p/death-stranding/?lang=en-US#top")
        == "https://store.epicgames.com/en-US/p/death-stranding"
    )
    assert (
        bot.normalize_game_url("https://store.epicgames.com/en-US/bundles/bioshock/")
        == "https://store.epicgames.com/en-US/bundles/bioshock"
    )
    safe = bot.sanitize_filename('Sid Meier\'s Civ VI: Anthology / "Test"?*')
    assert all(ch not in safe for ch in '<>:"/\\|?*')


def test_is_free_checkout_text():
    assert bot.is_free_checkout_text("Price $29.99\nSale Discount -$29.99\nTotal $0.00")
    assert bot.is_free_checkout_text("Total\n$0.00")
    assert bot.is_free_checkout_text("You Pay\nFree")
    assert bot.is_free_checkout_text("Total War: Warhammer III\n$29.99\nTotal\n$0.00")
    assert not bot.is_free_checkout_text("Total $19.99")
    assert not bot.is_free_checkout_text("Total\n$14.99")
    assert not bot.is_free_checkout_text("You Pay $0.99")
    assert not bot.is_free_checkout_text("Amount Due: 9.99 USD")


def test_reload_config_refreshes_all_fields(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "EPIC_EMAIL=  user@example.com  ",
                "EPIC_PASSWORD=' pass with spaces '",
                "EPIC_TOTP_SECRET=ABCD EFGH IJKL MNOP",
                "HEADLESS_MODE=false",
                "DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/YOUR_WEBHOOK_HERE",
                "BROWSER_DATA_DIR=./custom_browser",
                "GOOGLE_CREDENTIALS_FILE=custom_creds.json",
                "GOOGLE_SHEET_NAME=CustomSheet",
                "MAX_CONCURRENT_GAMES=invalid",
            ]
        ),
        encoding="utf-8",
    )

    bot.reload_config()
    assert bot.EPIC_EMAIL == "user@example.com"
    assert bot.EPIC_PASSWORD == " pass with spaces "
    assert bot.EPIC_TOTP_SECRET == "ABCDEFGHIJKLMNOP"
    assert bot.HEADLESS_MODE is False
    assert bot.DISCORD_WEBHOOK_URL is None
    assert bot.USER_DATA_DIR == "./custom_browser"
    assert bot.CREDENTIALS_FILE == "custom_creds.json"
    assert bot.SHEET_NAME == "CustomSheet"
    assert bot.MAX_CONCURRENT_GAMES == 2


def test_init_sheets_resets_state_and_uses_google_auth(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(bot, "CSV_FILE", str(tmp_path / "claimed.csv"))
    monkeypatch.setattr(bot, "SHEET_URL", "")

    # First run: Lite mode
    bot.init_sheets()
    assert bot.LITE_MODE is True
    assert Path(bot.CSV_FILE).exists()

    # Second run: credentials + mocked gspread/google-auth should reset LITE_MODE to False
    creds_path = tmp_path / "creds.json"
    creds_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(creds_path))

    fake_sheet = MagicMock()
    fake_sheet.col_values.return_value = ["URL", "https://store.epicgames.com/en-US/p/game-a/?x=1"]
    fake_client = MagicMock()
    fake_client.open.return_value.sheet1 = fake_sheet
    fake_gspread = MagicMock()
    fake_gspread.authorize.return_value = fake_client
    fake_google_creds = MagicMock()

    monkeypatch.setattr(bot, "gspread", fake_gspread)
    monkeypatch.setattr(bot, "GoogleServiceAccountCredentials", fake_google_creds)

    bot.init_sheets()
    assert bot.LITE_MODE is False
    assert "https://store.epicgames.com/en-US/p/game-a" in bot.claimed_cache
    fake_google_creds.from_service_account_file.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_log_to_sheet_csv_is_thread_safe(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    csv_path = tmp_path / "claimed.csv"
    monkeypatch.setattr(bot, "CSV_FILE", str(csv_path))
    monkeypatch.setattr(bot, "LITE_MODE", True)
    monkeypatch.setattr(bot, "claimed_cache", set())
    bot.init_csv()

    await asyncio.gather(
        *[
            bot.log_to_sheet(f"Game {i}", f"https://store.epicgames.com/en-US/p/game-{i}", "Claimed")
            for i in range(12)
        ]
    )

    with open(csv_path, "r", encoding="utf-8") as f:
        rows = list(csv.reader(f))

    assert rows[0] == ["Game Name", "URL", "Timestamp", "Status"]
    assert len(rows) == 13
    assert len(bot.claimed_cache) == 12


@pytest.mark.asyncio
async def test_concurrent_login_lock_prevents_multiple_auto_logins(monkeypatch):
    login_calls = 0
    is_logged_in = False

    async def fake_attempt_login(page, context=None):
        nonlocal login_calls, is_logged_in
        login_calls += 1
        await asyncio.sleep(0.05)
        is_logged_in = True
        return True

    monkeypatch.setattr(bot, "attempt_auto_login", fake_attempt_login)
    monkeypatch.setattr(bot, "log_to_sheet", AsyncMock())
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())

    def make_page():
        page = MagicMock()
        page.url = "https://www.epicgames.com/id/login"

        async def goto(url, **kw):
            page.url = "https://www.epicgames.com/id/login" if not is_logged_in else url

        async def reload(**kw):
            if is_logged_in:
                page.url = "https://store.epicgames.com/en-US/p/game"

        page.goto = AsyncMock(side_effect=goto)
        page.reload = AsyncMock(side_effect=reload)
        page.wait_for_load_state = AsyncMock()
        page.close = AsyncMock()

        email_loc = MagicMock()
        email_loc.is_visible = AsyncMock(return_value=False)
        page.locator.return_value.first = email_loc

        cta = MagicMock()
        cta.wait_for = AsyncMock()
        cta.text_content = AsyncMock(return_value="In Library")
        cta.scroll_into_view_if_needed = AsyncMock()
        page.get_by_test_id.return_value = cta
        page.bring_to_front = AsyncMock()
        return page

    context = MagicMock()
    context.new_page = AsyncMock(side_effect=[make_page(), make_page(), make_page()])

    semaphore = asyncio.Semaphore(3)
    login_lock = asyncio.Lock()

    await asyncio.gather(
        bot.process_single_game(context, "https://store.epicgames.com/en-US/p/g1", "G1", semaphore, login_lock),
        bot.process_single_game(context, "https://store.epicgames.com/en-US/p/g2", "G2", semaphore, login_lock),
        bot.process_single_game(context, "https://store.epicgames.com/en-US/p/g3", "G3", semaphore, login_lock),
    )

    assert login_calls == 1


@pytest.mark.asyncio
async def test_process_single_game_waits_out_loading_and_aborts_paid_order(monkeypatch):
    logged = []

    async def fake_log(name, url, status="Claimed"):
        logged.append((name, url, status))

    monkeypatch.setattr(bot, "log_to_sheet", fake_log)
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())

    # Case 1: Loading -> In Library (must NOT click)
    page1 = MagicMock()
    page1.url = "https://store.epicgames.com/en-US/p/owned-game"
    page1.goto = AsyncMock()
    page1.wait_for_load_state = AsyncMock()
    page1.close = AsyncMock()
    page1.bring_to_front = AsyncMock()
    page1.locator.return_value.first.is_visible = AsyncMock(return_value=False)

    cta1 = MagicMock()
    cta1.wait_for = AsyncMock()
    cta1.text_content = AsyncMock(side_effect=["Loading", "In Library"])
    cta1.click = AsyncMock()
    cta1.scroll_into_view_if_needed = AsyncMock()
    page1.get_by_test_id.return_value = cta1

    # Case 2: Get -> Checkout shows non-free total -> must NOT click Place Order
    page2 = MagicMock()
    page2.url = "https://store.epicgames.com/en-US/p/paid-game"
    page2.goto = AsyncMock()
    page2.wait_for_load_state = AsyncMock()
    page2.close = AsyncMock()
    page2.bring_to_front = AsyncMock()
    page2.locator.return_value.first.is_visible = AsyncMock(return_value=False)

    cta2 = MagicMock()
    cta2.wait_for = AsyncMock()
    cta2.text_content = AsyncMock(return_value="Get")
    cta2.click = AsyncMock()
    cta2.scroll_into_view_if_needed = AsyncMock()
    page2.get_by_test_id.return_value = cta2

    place_order_btn = MagicMock()
    place_order_btn.wait_for = AsyncMock()
    place_order_btn.is_visible = AsyncMock(return_value=True)
    place_order_btn.is_enabled = AsyncMock(return_value=True)
    place_order_btn.scroll_into_view_if_needed = AsyncMock()
    place_order_btn.click = AsyncMock()

    body_loc = MagicMock()
    body_loc.inner_text = AsyncMock(return_value="Total $19.99")

    purchase_frame = MagicMock()
    purchase_frame.url = "https://www.epicgames.com/store/purchase?highlightColor=0078f2"

    def frame_locator(sel, **kw):
        if sel == "button":
            m = MagicMock()
            m.first = place_order_btn
            return m
        return body_loc

    purchase_frame.locator = frame_locator
    page2.frames = [purchase_frame]

    context = MagicMock()
    context.new_page = AsyncMock(side_effect=[page1, page2])

    sem = asyncio.Semaphore(2)
    await bot.process_single_game(context, page1.url, "Owned Game", sem)
    await bot.process_single_game(context, page2.url, "Paid Game", sem)

    cta1.click.assert_not_called()
    place_order_btn.click.assert_not_called()
    assert ("Owned Game", page1.url, "Already Owned") in logged
    assert ("Paid Game", page2.url, "Skipped - Non-free price") in logged


def test_gui_thread_safe_queue_and_auto_save(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake_ctk = _install_fake_ctk()
    monkeypatch.setitem(sys.modules, "customtkinter", fake_ctk)

    if "gui" in sys.modules:
        gui = importlib.reload(sys.modules["gui"])
    else:
        gui = importlib.import_module("gui")

    app = gui.EpicBotGUI()
    try:
        app.entry_email._text = "alice@example.com"
        app.entry_pass._text = "s3cret"
        app.entry_2fa._text = "JBSWY3DPEHPK3PXP"
        app.entry_webhook._text = ""
        app.switch_headless.select()

        # Console handler must be swapped out during GUI session to avoid duplicate logs
        assert bot.console_handler not in bot.logger.handlers
        assert app._gui_log_handler in bot.logger.handlers

        # Verify worker-thread stream writes go to queue without touching textbox directly
        app._stream.write("hello from worker\n")
        assert app.textbox_log._text == ""
        app._poll_ui_events()
        assert "hello from worker\n" in app.textbox_log._text

        # Verify start_bot_thread saves settings, prevents double launch, and runs bot.main_job cleanly
        ran = []

        async def fake_main_job():
            ran.append(True)
            await asyncio.sleep(0.05)
            print("inside main_job")

        monkeypatch.setattr(bot, "main_job", fake_main_job)
        app.start_bot_thread()
        app.start_bot_thread()  # Second click while running must be ignored

        # Wait briefly for worker thread to finish
        import time

        deadline = time.time() + 3
        while app._is_running and time.time() < deadline:
            app._poll_ui_events()
            time.sleep(0.01)

        assert ran == [True]
        assert app._is_running is False
        assert app.btn_start.config["state"] == "normal"
        assert (tmp_path / ".env").exists()
        assert os.environ["EPIC_EMAIL"] == "alice@example.com"
    finally:
        orig_out, orig_err = app._orig_stdout, app._orig_stderr
        app._on_close()
        assert sys.stdout is orig_out
        assert sys.stderr is orig_err
        assert bot.console_handler in bot.logger.handlers
        assert app._gui_log_handler not in bot.logger.handlers


def test_build_exe_and_ci_and_requirements_hygiene(tmp_path, monkeypatch):
    # requirements.txt must not depend on deprecated oauth2client
    reqs = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "oauth2client" not in reqs

    # CI workflow must not upload epic_session.json as an artifact and must use xvfb-run
    ci_yaml = (REPO_ROOT / ".github" / "workflows" / "claim_games.yml").read_text(encoding="utf-8")
    assert "epic_session.json" not in ci_yaml
    assert "xvfb-run" in ci_yaml

    # Docker and Render deployment configs exist and avoid hardcoded secrets
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "xvfb" in dockerfile
    assert "playwright install --with-deps chromium" in dockerfile

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "--daemon" in compose
    assert "xvfb-run" in compose

    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert 'schedule: "30 16 * * 4,5"' in render_yaml
    assert "type: cron" in render_yaml

    # run_bot.bat must use %~dp0 instead of hardcoded drive path
    bat = (REPO_ROOT / "run_bot.bat").read_text(encoding="utf-8")
    assert "%~dp0" in bat
    assert "D:\\P-Projects" not in bat

    # build_exe.py must not fail when file_version_info.txt is absent
    monkeypatch.chdir(tmp_path)
    captured_args = []
    fake_pyinstaller_main = types.SimpleNamespace(run=lambda args: captured_args.extend(args))
    fake_pyinstaller = types.ModuleType("PyInstaller")
    fake_pyinstaller.__main__ = fake_pyinstaller_main
    monkeypatch.setitem(sys.modules, "PyInstaller", fake_pyinstaller)
    monkeypatch.setitem(sys.modules, "PyInstaller.__main__", fake_pyinstaller_main)

    ns = {}
    exec((REPO_ROOT / "build_exe.py").read_text(encoding="utf-8"), ns)
    assert not any("--version-file=" in arg for arg in captured_args)
    assert "gui.py" in captured_args


@pytest.mark.asyncio
async def test_find_and_submit_otp_input_skips_checkbox_and_handles_split_boxes():
    # Fallback scan skips checkbox & email, selects numeric/text input
    checkbox = MagicMock()
    checkbox.get_attribute = AsyncMock(side_effect=lambda k: {"name": "remember", "type": "checkbox"}.get(k, ""))

    code_box = MagicMock()
    code_box.get_attribute = AsyncMock(side_effect=lambda k: {"name": "pin", "type": "text", "maxlength": "1"}.get(k, ""))

    all_inputs = MagicMock()
    all_inputs.count = AsyncMock(return_value=2)
    all_inputs.nth = lambda idx: [checkbox, code_box][idx]

    digit_boxes = [MagicMock() for _ in range(6)]
    for d in digit_boxes:
        d.fill = AsyncMock()
    digit_locator = MagicMock()
    digit_locator.count = AsyncMock(return_value=6)
    digit_locator.nth = lambda idx: digit_boxes[idx]

    continue_btn = MagicMock()
    continue_btn.is_visible = AsyncMock(return_value=True)
    continue_btn.click = AsyncMock()

    page = MagicMock()

    def locator(sel):
        if sel == "input:visible":
            return all_inputs
        if sel == "input[maxlength='1']:visible":
            return digit_locator
        if sel.startswith("button[type='submit']"):
            m = MagicMock()
            m.first = continue_btn
            return m
        empty = MagicMock()
        empty.count = AsyncMock(return_value=0)
        return empty

    page.locator = locator
    found = await bot._find_otp_input(page)
    assert found is code_box

    await bot._submit_otp_code(page, found, "123456")
    for idx, ch in enumerate("123456"):
        digit_boxes[idx].fill.assert_awaited_once_with(ch)
    continue_btn.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_single_game_claims_free_game_and_notifies(monkeypatch):
    logged = []
    notified = []

    async def fake_log(name, url, status="Claimed"):
        logged.append((name, url, status))

    async def fake_notify(context, name, url, status="Claimed"):
        notified.append((name, url, status))

    monkeypatch.setattr(bot, "log_to_sheet", fake_log)
    monkeypatch.setattr(bot, "send_discord_notification", fake_notify)
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())

    page = MagicMock()
    page.url = "https://store.epicgames.com/en-US/p/free-game"
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.close = AsyncMock()
    page.bring_to_front = AsyncMock()

    cta = MagicMock()
    cta.wait_for = AsyncMock()
    cta.text_content = AsyncMock(return_value="Get")
    cta.scroll_into_view_if_needed = AsyncMock()
    cta.click = AsyncMock()
    page.get_by_test_id.return_value = cta

    confirmation = MagicMock()
    confirmation.wait_for = AsyncMock()
    confirmation.or_.return_value = confirmation

    def page_locator(sel):
        if sel.startswith("text=Thanks"):
            return confirmation
        m = MagicMock()
        m.first.is_visible = AsyncMock(return_value=False)
        return m

    page.locator = page_locator

    place_order_btn = MagicMock()
    place_order_btn.wait_for = AsyncMock()
    place_order_btn.is_visible = AsyncMock(return_value=True)
    place_order_btn.is_enabled = AsyncMock(return_value=True)
    place_order_btn.scroll_into_view_if_needed = AsyncMock()
    place_order_btn.click = AsyncMock()

    body_loc = MagicMock()
    body_loc.inner_text = AsyncMock(return_value="Price $19.99\nSale Discount -$19.99\nTotal $0.00")

    purchase_frame = MagicMock()
    purchase_frame.url = "https://www.epicgames.com/store/purchase?highlightColor=0078f2"

    def frame_locator(sel, **kw):
        if sel == "button":
            m = MagicMock()
            m.first = place_order_btn
            return m
        return body_loc

    purchase_frame.locator = frame_locator
    page.frames = [purchase_frame]

    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)

    await bot.process_single_game(context, page.url, "Free Game", asyncio.Semaphore(1))

    place_order_btn.click.assert_awaited_once()
    assert logged == [("Free Game", page.url, "Claimed")]
    assert notified == [("Free Game", page.url, "Claimed")]


def test_daemon_schedule_calculation():
    from datetime import datetime, timezone

    # Wednesday Dec 2, 2026 12:00 UTC -> next thu,fri 16:30 is Thu Dec 3 16:30 UTC
    now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    nxt = bot.compute_next_run_utc(now, days_str="thu,fri", time_utc_str="16:30")
    assert nxt == datetime(2026, 12, 3, 16, 30, tzinfo=timezone.utc)

    # Friday-only schedule on Friday after 16:30 UTC -> next Friday
    now_after = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)
    nxt_fri = bot.compute_next_run_utc(now_after, days_str="fri", time_utc_str="16:30")
    assert nxt_fri == datetime(2026, 12, 11, 16, 30, tzinfo=timezone.utc)

    # December daily schedule -> next day at 16:30 UTC
    nxt_daily = bot.compute_next_run_utc(now, days_str="daily", time_utc_str="16:30")
    assert nxt_daily == datetime(2026, 12, 2, 16, 30, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_find_purchase_frame_and_iframe_confirmation(monkeypatch):
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())

    # Purchase iframe without 'highlightColor' param must still be found
    frame = MagicMock()
    frame.url = "https://store.epicgames.com/purchase"
    frame_confirm = MagicMock()
    frame_confirm.is_visible = AsyncMock(return_value=True)
    frame.get_by_text.return_value.first = frame_confirm

    page = MagicMock()
    page.main_frame = MagicMock()
    page.frames = [page.main_frame, frame]
    page_confirm = MagicMock()
    page_confirm.wait_for = AsyncMock(side_effect=TimeoutError("not on parent page"))
    page_confirm.or_.return_value = page_confirm
    page.locator.return_value = page_confirm

    found_frame = await bot._find_purchase_frame(page)
    assert found_frame is frame

    place_order_btn = MagicMock()
    place_order_btn.is_visible = AsyncMock(return_value=False)
    assert await bot._wait_for_order_confirmation(page, found_frame, place_order_btn, "Test") is True


def test_resolve_browser_launch_prefers_brave_locally_and_chromium_in_ci(tmp_path, monkeypatch):
    fake_brave = tmp_path / "brave.exe"
    fake_brave.write_text("", encoding="utf-8")

    monkeypatch.delenv("BROWSER_CHANNEL", raising=False)
    monkeypatch.delenv("BROWSER_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(bot, "find_brave_executable", lambda: str(fake_brave))

    # Local auto-detection uses Brave when installed
    assert bot.resolve_browser_launch(is_ci=False) == (None, str(fake_brave))
    # CI defaults to Playwright Chromium
    assert bot.resolve_browser_launch(is_ci=True) == (None, None)

    monkeypatch.setenv("BROWSER_CHANNEL", "brave")
    assert bot.resolve_browser_launch(is_ci=True) == (None, str(fake_brave))

    monkeypatch.setenv("BROWSER_CHANNEL", "chromium")
    assert bot.resolve_browser_launch(is_ci=False) == (None, None)

    custom_bin = tmp_path / "custom.exe"
    custom_bin.write_text("", encoding="utf-8")
    monkeypatch.setenv("BROWSER_EXECUTABLE_PATH", str(custom_bin))
    assert bot.resolve_browser_launch(is_ci=False) == (None, str(custom_bin))


def test_normalize_cookies_and_auth_import(tmp_path, monkeypatch):
    import json
    import auth

    monkeypatch.chdir(tmp_path)
    raw_export = [
        {
            "name": "__Host-epicSID",
            "value": "abc123",
            "domain": ".epicgames.com",
            "path": "/",
            "expirationDate": 1893456000.5,
            "httpOnly": True,
            "secure": False,
            "sameSite": "no_restriction",
            "storeId": "0",
            "hostOnly": False,
        },
        {
            "name": "EPIC_LOCALE",
            "value": "en-US",
            "domain": ".store.epicgames.com",
            "sameSite": "unspecified",
            "session": True,
        },
        {
            "name": "unrelated_cookie",
            "value": "xyz",
            "domain": ".example.com",
        },
    ]
    export_file = tmp_path / "brave_cookies.json"
    export_file.write_text(json.dumps(raw_export), encoding="utf-8")

    count = auth.import_cookies_from_file(str(export_file), output_path=str(tmp_path / "epic_session.json"))
    assert count == 2

    # Clipboard import should normalize and save identically
    clip_out = tmp_path / "epic_session_clip.json"
    monkeypatch.setattr(auth, "_read_clipboard_text", lambda: json.dumps(raw_export))
    assert auth.import_cookies_from_clipboard(output_path=str(clip_out)) == 2
    assert len(bot.load_session_cookies(str(clip_out))) == 2

    loaded = bot.load_session_cookies(str(tmp_path / "epic_session.json"))
    assert len(loaded) == 2
    assert loaded[0]["sameSite"] == "None"
    assert loaded[0]["secure"] is True
    assert loaded[0]["expires"] == 1893456000.5
    assert "storeId" not in loaded[0]
    assert "sameSite" not in loaded[1]


@pytest.mark.asyncio
async def test_playwright_accepts_normalized_cookie_editor_export():
    from playwright.async_api import async_playwright

    normalized = bot.normalize_cookies([
        {
            "name": "__Secure-epic",
            "value": "token123",
            "domain": ".epicgames.com",
            "path": "/",
            "expirationDate": 1893456000,
            "httpOnly": True,
            "secure": False,
            "sameSite": "no_restriction",
            "storeId": "0",
        }
    ])

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            ctx = await browser.new_context()
            await ctx.add_cookies(normalized)
            stored = await ctx.cookies("https://store.epicgames.com")
            assert any(c["name"] == "__Secure-epic" and c["value"] == "token123" for c in stored)
        finally:
            await browser.close()


def test_decode_secret_bytes_and_bot_challenge_detection(tmp_path, monkeypatch):
    import base64

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(bot, "CSV_FILE", str(tmp_path / "claimed.csv"))
    monkeypatch.setattr(bot, "SHEET_URL", "")

    # Invalid base64 must NOT leave behind an empty 0-byte epic_session.json
    monkeypatch.setenv("EPIC_SESSION_BASE64", "not-valid-base64-!!!")
    bot.init_sheets()
    assert not (tmp_path / "epic_session.json").exists()

    # Valid base64 with BOM/whitespace restores cleanly
    payload = b'{"cookies":[{"name":"a","value":"1","domain":".epicgames.com"}]}'
    monkeypatch.setenv("EPIC_SESSION_BASE64", "\ufeff " + base64.b64encode(payload).decode("ascii") + "\n")
    bot.init_sheets()
    assert (tmp_path / "epic_session.json").read_bytes() == payload

    assert bot.is_bot_challenge_page("Just a moment...", "https://store.epicgames.com/en-US/free-games")
    assert bot.is_bot_challenge_page("Attention Required! | Cloudflare")
    assert not bot.is_bot_challenge_page("Free Games Every Week - Epic Games Store", "https://store.epicgames.com/en-US/free-games")


def test_has_active_epic_session():
    now = 1_700_000_000.0
    assert bot.has_active_epic_session(
        [{"name": "EPIC_SSO", "expires": now + 3600}], now_ts=now
    )
    assert bot.has_active_epic_session(
        [{"name": "EPIC_AUTH_1234", "expires": -1}], now_ts=now
    )
    assert not bot.has_active_epic_session(
        [{"name": "EPIC_SSO", "expires": now - 10}], now_ts=now
    )
    assert not bot.has_active_epic_session(
        [{"name": "cf_clearance", "expires": now + 3600}], now_ts=now
    )


@pytest.mark.asyncio
async def test_main_job_alerts_and_returns_false_on_post_discovery_challenge(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEADLESS_MODE", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BROWSER_DATA_DIR", str(tmp_path / "browser_data"))
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(bot, "CSV_FILE", str(tmp_path / "claimed.csv"))

    # On Windows/macOS local desktop without CI env, HEADLESS_MODE defaults to False
    bot.reload_config()
    if os.name == "nt" or sys.platform == "darwin":
        assert bot.HEADLESS_MODE is False

    page = MagicMock()
    page.url = "https://store.epicgames.com/en-US/free-games"
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    # Initial title before Turnstile swaps it, then post-discovery Cloudflare title
    page.title = AsyncMock(side_effect=["Epic Games Store", "Just a moment..."])
    page.screenshot = AsyncMock()
    page.locator.return_value.first.is_visible = AsyncMock(return_value=False)
    sign_in_loc = MagicMock()
    sign_in_loc.or_.return_value.first.is_visible = AsyncMock(return_value=False)
    page.get_by_role.return_value = sign_in_loc

    context = MagicMock()
    context.cookies = AsyncMock(return_value=[])
    context.pages = [page]
    context.storage_state = AsyncMock()
    context.close = AsyncMock()

    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(return_value=context)
    playwright_obj = MagicMock()
    playwright_obj.chromium = chromium

    class FakePW:
        async def __aenter__(self):
            return playwright_obj

        async def __aexit__(self, exc_type, exc, tb):
            return False

    alerts = []

    async def fake_alert(ctx, title, msg, color=15548997):
        alerts.append((title, msg))

    monkeypatch.setattr(bot, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(bot, "_dismiss_interstitials", AsyncMock())
    monkeypatch.setattr(bot, "_discover_free_now_games", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot, "send_discord_alert", fake_alert)

    ok = await bot.main_job()
    assert ok is False
    assert len(alerts) == 1
    assert "Anti-Bot Gate" in alerts[0][0]
    page.screenshot.assert_awaited_with(path="debug_challenge_blocked.png")


@pytest.mark.asyncio
async def test_attempt_auto_login_navigates_to_login_page_when_click_does_not_leave_store(monkeypatch):
    monkeypatch.setattr(bot, "EPIC_EMAIL", "user@example.com")
    monkeypatch.setattr(bot, "EPIC_PASSWORD", "secret")
    monkeypatch.setattr(bot, "EPIC_TOTP_SECRET", "")
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())

    page = MagicMock()
    page.url = "https://store.epicgames.com/free-games?lang=en-US"
    page.wait_for_load_state = AsyncMock()
    page.wait_for_function = AsyncMock()
    page.title = AsyncMock(return_value="Sign in to Your Epic Games account")

    async def goto(url, **kw):
        page.url = url

    page.goto = AsyncMock(side_effect=goto)

    sign_in = MagicMock()
    sign_in.is_visible = AsyncMock(return_value=True)
    sign_in.click = AsyncMock()  # Click does not navigate off store page
    page.get_by_role.return_value.or_.return_value.first = sign_in

    login_choice = MagicMock()
    login_choice.is_visible = AsyncMock(return_value=False)
    login_choice.or_.return_value.wait_for = AsyncMock()

    email_input = MagicMock()
    email_input.wait_for = AsyncMock()
    email_input.is_visible = AsyncMock(return_value=True)
    email_input.bounding_box = AsyncMock(return_value={"x": 404, "y": 210, "width": 463, "height": 48})
    email_input.fill = AsyncMock()
    email_input.press = AsyncMock()

    pass_input = MagicMock()
    pass_input.wait_for = AsyncMock()
    pass_input.is_visible = AsyncMock(return_value=True)
    pass_input.bounding_box = AsyncMock(
        side_effect=[
            {"x": -9595, "y": 286, "width": 40, "height": 48},
            {"x": 404, "y": 286, "width": 463, "height": 48},
        ]
    )
    pass_input.fill = AsyncMock()

    async def pass_enter(key):
        page.url = "https://store.epicgames.com/en-US/free-games"

    pass_input.press = AsyncMock(side_effect=pass_enter)

    hidden_hcaptcha = MagicMock()
    hidden_hcaptcha.is_visible = AsyncMock(return_value=False)
    hidden_hcaptcha.bounding_box = AsyncMock(return_value={"x": 489, "y": 299, "width": 300, "height": 150})

    empty_loc = MagicMock()
    empty_loc.count = AsyncMock(return_value=0)
    empty_loc.is_visible = AsyncMock(return_value=False)

    def locator(sel):
        if sel == "#login-with-epic":
            m = MagicMock()
            m.first = login_choice
            return m
        if sel.startswith("input[name='email']"):
            m = MagicMock()
            m.first = email_input
            return m
        if sel.startswith("input[name='password']"):
            m = MagicMock()
            m.first = pass_input
            return m
        if "arkose" in sel or "hcaptcha" in sel:
            m = MagicMock()
            m.all = AsyncMock(return_value=[hidden_hcaptcha])
            return m
        return empty_loc

    page.locator = locator

    ok = await bot.attempt_auto_login(page)
    assert ok is True
    assert page.goto.await_count == 1
    assert "/id/login" in page.goto.call_args.args[0]
    email_input.fill.assert_awaited_once_with("user@example.com")
    pass_input.fill.assert_awaited_once_with("secret")


@pytest.mark.asyncio
async def test_has_visible_captcha_ignores_hidden_and_flags_visible_challenge():
    hidden = MagicMock()
    hidden.is_visible = AsyncMock(return_value=False)
    hidden.bounding_box = AsyncMock(return_value={"x": 100, "y": 100, "width": 300, "height": 150})

    visible = MagicMock()
    visible.is_visible = AsyncMock(return_value=True)
    visible.bounding_box = AsyncMock(return_value={"x": 100, "y": 100, "width": 300, "height": 250})

    page_hidden = MagicMock()
    page_hidden.locator.return_value.all = AsyncMock(return_value=[hidden])
    assert await bot._has_visible_captcha(page_hidden) is False

    page_visible = MagicMock()
    page_visible.locator.return_value.all = AsyncMock(return_value=[hidden, visible])
    assert await bot._has_visible_captcha(page_visible) is True


@pytest.mark.asyncio
async def test_main_job_respects_auto_login_false_and_never_clobbers_session(tmp_path, monkeypatch):
    import json

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUTO_LOGIN", "false")
    monkeypatch.delenv("EPIC_SESSION_BASE64", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BROWSER_DATA_DIR", str(tmp_path / "browser_data"))
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(bot, "CSV_FILE", str(tmp_path / "claimed.csv"))

    # Pre-existing expired epic_session.json must NOT be injected locally nor overwritten on failed run
    stale_payload = {"cookies": [{"name": "EPIC_SSO", "value": "old", "domain": ".epicgames.com", "expires": 100}]}
    session_file = tmp_path / "epic_session.json"
    session_file.write_text(json.dumps(stale_payload), encoding="utf-8")

    page = MagicMock()
    page.url = "https://store.epicgames.com/en-US/free-games"
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.title = AsyncMock(return_value="Free Games Every Week - Epic Games Store")
    sign_in_loc = MagicMock()
    sign_in_loc.or_.return_value.first.is_visible = AsyncMock(return_value=True)
    page.get_by_role.return_value = sign_in_loc

    context = MagicMock()
    context.cookies = AsyncMock(return_value=[])
    context.add_cookies = AsyncMock()
    context.pages = [page]
    context.storage_state = AsyncMock()
    context.close = AsyncMock()

    launch_calls = []

    async def fake_launch(**kwargs):
        launch_calls.append(kwargs)
        return context

    playwright_obj = MagicMock()
    playwright_obj.chromium.launch_persistent_context = fake_launch

    class FakePW:
        async def __aenter__(self):
            return playwright_obj

        async def __aexit__(self, exc_type, exc, tb):
            return False

    auto_login_mock = AsyncMock()
    monkeypatch.setattr(bot, "async_playwright", lambda: FakePW())
    monkeypatch.setattr(bot, "_dismiss_interstitials", AsyncMock())
    monkeypatch.setattr(bot, "attempt_auto_login", auto_login_mock)
    monkeypatch.setattr(bot, "send_discord_alert", AsyncMock())

    ok = await bot.main_job()
    assert ok is False
    auto_login_mock.assert_not_awaited()
    context.add_cookies.assert_not_awaited()
    context.storage_state.assert_not_awaited()
    assert "--enable-automation" in launch_calls[0]["ignore_default_args"]
    if not sys.platform.startswith("linux"):
        assert "--no-sandbox" not in launch_calls[0]["args"]


def test_extract_google_sheet_id_and_open_by_key(tmp_path, monkeypatch):
    assert (
        bot.extract_google_sheet_id(
            "https://docs.google.com/spreadsheets/d/1ycSzG0UeNkb61jDMhm3KCWTfh6QMRVeB8XpyFWF1hEg/edit?usp=sharing"
        )
        == "1ycSzG0UeNkb61jDMhm3KCWTfh6QMRVeB8XpyFWF1hEg"
    )
    assert bot.extract_google_sheet_id("EpicGamesLog") is None

    monkeypatch.chdir(tmp_path)
    creds_path = tmp_path / "creds.json"
    creds_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(creds_path))
    monkeypatch.setattr(
        bot,
        "SHEET_URL",
        "https://docs.google.com/spreadsheets/d/1ycSzG0UeNkb61jDMhm3KCWTfh6QMRVeB8XpyFWF1hEg/edit",
    )

    fake_sheet = MagicMock()
    fake_sheet.col_values.return_value = ["URL"]
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.sheet1 = fake_sheet
    fake_gspread = MagicMock()
    fake_gspread.authorize.return_value = fake_client
    fake_google_creds = MagicMock()

    monkeypatch.setattr(bot, "gspread", fake_gspread)
    monkeypatch.setattr(bot, "GoogleServiceAccountCredentials", fake_google_creds)

    bot.init_sheets()
    fake_client.open_by_key.assert_called_once_with("1ycSzG0UeNkb61jDMhm3KCWTfh6QMRVeB8XpyFWF1hEg")
    assert bot.LITE_MODE is False


@pytest.mark.asyncio
async def test_discover_free_now_games_handles_concatenated_dom_text():
    from playwright.async_api import async_playwright

    html = """
    <html><body>
      <a href="/p/skull-and-bones--deluxe-edition">
        <div><span>FREE NOW</span></div>
        <h6>Skull and Bones Deluxe Edition</h6>
        <span>Free Now - Dec 17 at 09:30 PM</span>
      </a>
      <a href="/p/mystery-game">
        <div><span>Mystery Game</span></div>
        <h6>Mystery Game</h6>
      </a>
    </body></html>
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(html)
            games = await bot._discover_free_now_games(page)
            assert games == [
                {
                    "title": "Skull and Bones Deluxe Edition",
                    "url": "https://store.epicgames.com/p/skull-and-bones--deluxe-edition",
                }
            ]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_find_purchase_cta_button_without_testid():
    from playwright.async_api import async_playwright

    html = """
    <html><body>
      <main><button>Add to Cart</button></main>
      <aside><button>Get</button></aside>
    </body></html>
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(html)
            btn = await bot._find_purchase_cta_button(page, timeout_ms=4000)
            assert (await btn.text_content()).strip() == "Get"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_process_single_game_stops_cleanly_on_checkout_captcha(monkeypatch):
    logged = []
    alerts = []

    async def fake_log(name, url, status="Claimed"):
        logged.append((name, url, status))

    async def fake_alert(ctx, title, msg, color=15548997):
        alerts.append((title, msg))

    monkeypatch.setattr(bot, "log_to_sheet", fake_log)
    monkeypatch.setattr(bot, "send_discord_alert", fake_alert)
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(bot, "_has_visible_captcha", AsyncMock(return_value=True))
    monkeypatch.setattr(bot, "CAPTCHA_WAIT_SECONDS", 0)

    page = MagicMock()
    page.url = "https://store.epicgames.com/en-US/p/captcha-game"
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.screenshot = AsyncMock()
    page.close = AsyncMock()
    page.bring_to_front = AsyncMock()
    page.frames = []
    page.locator.return_value.first.is_visible = AsyncMock(return_value=False)

    cta = MagicMock()
    cta.wait_for = AsyncMock()
    cta.text_content = AsyncMock(return_value="Get")
    cta.scroll_into_view_if_needed = AsyncMock()
    cta.click = AsyncMock()
    page.get_by_test_id.return_value = cta

    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)

    await bot.process_single_game(context, page.url, "Captcha Game", asyncio.Semaphore(1))

    assert logged == [("Captcha Game", page.url, "Blocked - Checkout CAPTCHA")]
    assert len(alerts) == 1
    assert "Checkout CAPTCHA" in alerts[0][0]


@pytest.mark.asyncio
async def test_init_sheets_and_csv_ignore_blocked_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    csv_path = tmp_path / "claimed.csv"
    csv_path.write_text(
        "Game Name,URL,Timestamp,Status\n"
        "Claimed Game,https://store.epicgames.com/p/good-game,2026-12-10,Claimed\n"
        "Blocked Game,https://store.epicgames.com/p/retry-game,2026-12-11,Blocked - Checkout CAPTCHA\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(bot, "CSV_FILE", str(csv_path))
    monkeypatch.setattr(bot, "SHEET_URL", "")
    bot.init_sheets()
    assert "https://store.epicgames.com/p/good-game" in bot.claimed_cache
    assert "https://store.epicgames.com/p/retry-game" not in bot.claimed_cache

    # Sheets mode with get_all_values also skips Blocked/Failed rows
    creds_path = tmp_path / "creds.json"
    creds_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(bot, "CREDENTIALS_FILE", str(creds_path))
    fake_sheet = MagicMock()
    fake_sheet.get_all_values.return_value = [
        ["Game Name", "URL", "Timestamp", "Status"],
        ["Claimed Game", "https://store.epicgames.com/p/good-game", "2026-12-10", "Claimed"],
        ["Blocked Game", "https://store.epicgames.com/p/retry-game", "2026-12-11", "Blocked - Checkout CAPTCHA"],
    ]
    fake_client = MagicMock()
    fake_client.open.return_value.sheet1 = fake_sheet
    fake_gspread = MagicMock()
    fake_gspread.authorize.return_value = fake_client
    monkeypatch.setattr(bot, "gspread", fake_gspread)
    monkeypatch.setattr(bot, "GoogleServiceAccountCredentials", MagicMock())
    bot.init_sheets()
    assert "https://store.epicgames.com/p/good-game" in bot.claimed_cache
    assert "https://store.epicgames.com/p/retry-game" not in bot.claimed_cache


@pytest.mark.asyncio
async def test_headed_local_checkout_waits_for_human_captcha_completion(monkeypatch):
    logged = []

    async def fake_log(name, url, status="Claimed"):
        logged.append((name, url, status))

    monkeypatch.setattr(bot, "log_to_sheet", fake_log)
    monkeypatch.setattr(bot, "send_discord_notification", AsyncMock())
    monkeypatch.setattr(bot, "HEADLESS_MODE", False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(bot, "CAPTCHA_WAIT_SECONDS", 5)
    monkeypatch.setattr(bot.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(bot, "_has_visible_captcha", AsyncMock(return_value=True))

    purchase_frame = MagicMock()
    place_order_btn = MagicMock()
    place_order_btn.wait_for = AsyncMock()
    place_order_btn.is_visible = AsyncMock(return_value=True)
    place_order_btn.is_enabled = AsyncMock(return_value=True)
    place_order_btn.scroll_into_view_if_needed = AsyncMock()
    place_order_btn.click = AsyncMock()
    body_loc = MagicMock()
    body_loc.inner_text = AsyncMock(return_value="Total $0.00")

    def frame_locator(sel, **kw):
        if sel == "button":
            m = MagicMock()
            m.first = place_order_btn
            return m
        return body_loc

    purchase_frame.locator = frame_locator

    # Simulate: first 2 polls show no purchase_frame yet (human solving CAPTCHA), 3rd poll yields purchase_frame!
    monkeypatch.setattr(
        bot,
        "_find_purchase_frame",
        AsyncMock(side_effect=[None, None, purchase_frame]),
    )
    monkeypatch.setattr(bot, "_wait_for_order_confirmation", AsyncMock(return_value=True))

    page = MagicMock()
    page.url = "https://store.epicgames.com/en-US/p/human-verified-game"
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.close = AsyncMock()
    page.bring_to_front = AsyncMock()
    page.locator.return_value.first.is_visible = AsyncMock(return_value=False)

    cta = MagicMock()
    cta.wait_for = AsyncMock()
    cta.text_content = AsyncMock(return_value="Get")
    cta.scroll_into_view_if_needed = AsyncMock()
    cta.click = AsyncMock()
    page.get_by_test_id.return_value = cta

    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)

    await bot.process_single_game(context, page.url, "Human Verified Game", asyncio.Semaphore(1))
    place_order_btn.click.assert_awaited_once()
    assert logged == [("Human Verified Game", page.url, "Claimed")]


@pytest.mark.asyncio
async def test_redesigned_add_to_library_checkout_and_inr_free_check(monkeypatch):
    from playwright.async_api import async_playwright

    # Redesigned free modal text with INR ₹0.00 + 'over 18' disclaimer must pass
    assert bot.is_free_checkout_text(
        "Skull and Bones Deluxe Edition\n₹0.00\n"
        "This is free. Add it to your library to get started.\n"
        "Add to library\nBy selecting 'Add to library', you certify that you are over 18."
    )
    # Non-free standalone modal without 'Total' label must abort
    assert not bot.is_free_checkout_text("Paid Game\n₹1,649.00\nContinue")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <html><body>
                  <iframe id="checkout-frame" srcdoc="
                    <html><body>
                      <div>Skull and Bones Deluxe Edition</div>
                      <div>₹0.00</div>
                      <div>This is free. Add it to your library to get started.</div>
                      <button id='confirm-btn'>Add to library</button>
                      <div id='confirm-msg' style='display:none'>Added to your library</div>
                      <script>
                        document.getElementById('confirm-btn').addEventListener('click', () => {
                          document.getElementById('confirm-btn').style.display = 'none';
                          document.getElementById('confirm-msg').style.display = 'block';
                        });
                      </script>
                    </body></html>
                  "></iframe>
                </body></html>
                """
            )
            frame = await bot._find_purchase_frame(page)
            assert frame is not None
            btn = frame.locator(
                "button",
                has_text=bot.re.compile(r"^\s*(place\s+order|add\s+to\s+library)\s*$", bot.re.I),
            ).first
            await btn.click()
            assert await bot._wait_for_order_confirmation(page, frame, btn, "Skull and Bones") is True
        finally:
            await browser.close()


