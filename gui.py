import asyncio
import logging
import os
import queue
import subprocess
import sys
import threading
import webbrowser

import customtkinter as ctk
from dotenv import load_dotenv, set_key

# Import bot logic
import bot

# --- THEME CONFIGURATION (Epic Games Style) ---
ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("dark-blue")  # Overridden below with custom colors

# Colors
COLOR_BG = "#121212"          # Main Window Background
COLOR_SIDEBAR = "#202020"     # Sidebar Background
COLOR_ACCENT = "#0078F2"      # Epic Blue
COLOR_ACCENT_HOVER = "#005CB8"
COLOR_TEXT_ENTRY = "#2A2A2A"  # Darker gray for input fields
COLOR_TEXT_WHITE = "#F5F5F5"
COLOR_TEXT_GRAY = "#9E9E9E"


class QueueStream:
    """Thread-safe stream wrapper that forwards writes to a UI queue."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, ui_queue: queue.Queue):
        self.ui_queue = ui_queue

    def write(self, string: str):
        if string:
            self.ui_queue.put(("log", string))

    def flush(self):
        pass

    def isatty(self) -> bool:
        return False


class EpicBotGUI(ctk.CTk):
    def __init__(self):
        super().__init__()

        # --- WINDOW SETUP ---
        self.title("Epic Games Claimer")
        self.geometry("950x650")
        self.configure(fg_color=COLOR_BG)

        # Load current settings
        cwd_env = os.path.join(os.getcwd(), ".env")
        if os.path.exists(cwd_env):
            load_dotenv(dotenv_path=cwd_env)
        else:
            load_dotenv()

        self._ui_queue: queue.Queue = queue.Queue()
        self._is_running = False
        self._poll_job_id = None
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr

        # Grid Layout
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # =================================================
        # SIDEBAR (Settings & Controls)
        # =================================================
        self.sidebar = ctk.CTkFrame(self, width=300, corner_radius=0, fg_color=COLOR_SIDEBAR)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_rowconfigure(10, weight=0)

        # Header
        self.logo_label = ctk.CTkLabel(
            self.sidebar,
            text="EPIC BOT",
            font=ctk.CTkFont(family="Segoe UI", size=24, weight="bold"),
            text_color=COLOR_TEXT_WHITE,
        )
        self.logo_label.grid(row=0, column=0, padx=20, pady=(30, 20), sticky="w")

        # --- INPUT FIELDS ---
        self.create_label("Epic Email", 1)
        self.entry_email = self.create_entry(os.getenv("EPIC_EMAIL", ""), 2)

        self.create_label("Epic Password", 3)

        # Password Frame for toggle
        self.pass_frame = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        self.pass_frame.grid(row=4, column=0, padx=20, pady=0, sticky="ew")

        self.entry_pass = ctk.CTkEntry(
            self.pass_frame,
            placeholder_text="Password",
            show="*",
            fg_color=COLOR_TEXT_ENTRY,
            border_width=0,
            height=35,
            text_color="white",
        )
        self.entry_pass.pack(side="left", fill="x", expand=True)
        self.entry_pass.insert(0, os.getenv("EPIC_PASSWORD", ""))

        # Show Pass Checkbox
        self.check_show_pass = ctk.CTkCheckBox(
            self.pass_frame,
            text="Show",
            width=50,
            command=self.toggle_password,
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_GRAY,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
        )
        self.check_show_pass.pack(side="right", padx=(10, 0))

        self.create_label("2FA Secret (Optional)", 5)
        self.entry_2fa = self.create_entry(os.getenv("EPIC_TOTP_SECRET", ""), 6)

        self.create_label("Discord Webhook", 7)
        self.entry_webhook = self.create_entry(os.getenv("DISCORD_WEBHOOK_URL", ""), 8)

        # Headless Switch
        self.switch_headless = ctk.CTkSwitch(
            self.sidebar,
            text="Headless Mode",
            font=ctk.CTkFont(size=12, weight="bold"),
            progress_color=COLOR_ACCENT,
            button_hover_color=COLOR_ACCENT_HOVER,
            text_color=COLOR_TEXT_WHITE,
        )
        self.switch_headless.grid(row=9, column=0, padx=20, pady=20, sticky="w")
        if os.getenv("HEADLESS_MODE", bot._default_headless_mode()).lower() == "true":
            self.switch_headless.select()

        # Auto-Login Switch (Off = use manual permanent browser login only; On = auto-type email/pass if signed out)
        self.switch_autologin = ctk.CTkSwitch(
            self.sidebar,
            text="Auto-Login if Signed Out",
            font=ctk.CTkFont(size=12, weight="bold"),
            progress_color=COLOR_ACCENT,
            button_hover_color=COLOR_ACCENT_HOVER,
            text_color=COLOR_TEXT_WHITE,
        )
        self.switch_autologin.grid(row=10, column=0, padx=20, pady=(0, 12), sticky="w")
        if os.getenv("AUTO_LOGIN", "true").lower() == "true":
            self.switch_autologin.select()

        # --- BUTTONS ---
        self.btn_browser_login = ctk.CTkButton(
            self.sidebar,
            text="SIGN IN IN BROWSER",
            command=self.open_browser_login,
            fg_color="#2E7D32",
            hover_color="#1B5E20",
            height=38,
            font=ctk.CTkFont(weight="bold"),
        )
        self.btn_browser_login.grid(row=11, column=0, padx=20, pady=(5, 8), sticky="ew")

        self.btn_save = ctk.CTkButton(
            self.sidebar,
            text="SAVE SETTINGS",
            command=self.save_settings,
            fg_color="#333333",
            hover_color="#444444",
            height=38,
            font=ctk.CTkFont(weight="bold"),
        )
        self.btn_save.grid(row=12, column=0, padx=20, pady=(0, 8), sticky="ew")

        self.btn_start = ctk.CTkButton(
            self.sidebar,
            text="LAUNCH BOT",
            command=self.start_bot_thread,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            height=48,
            font=ctk.CTkFont(size=15, weight="bold"),
        )
        self.btn_start.grid(row=13, column=0, padx=20, pady=(0, 15), sticky="ew")

        # --- FOOTER ---
        self.footer_label = ctk.CTkLabel(
            self.sidebar,
            text="Made by Amit with 🩵",
            font=ctk.CTkFont(size=11),
            text_color=COLOR_TEXT_GRAY,
        )
        self.footer_label.grid(row=14, column=0, padx=20, pady=(0, 15))

        # =================================================
        # MAIN AREA (Logs & Report)
        # =================================================
        self.main_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.main_frame.grid(row=0, column=1, sticky="nsew", padx=20, pady=20)
        self.main_frame.grid_rowconfigure(1, weight=1)
        self.main_frame.grid_columnconfigure(0, weight=1)

        # Top Bar in Main Area
        self.top_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.top_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        ctk.CTkLabel(
            self.top_frame,
            text="SYSTEM LOGS",
            font=ctk.CTkFont(family="Consolas", size=14, weight="bold"),
            text_color=COLOR_TEXT_GRAY,
        ).pack(side="left")

        # Report Error Button
        self.btn_report = ctk.CTkButton(
            self.top_frame,
            text="⚠️ Report Issue",
            command=self.report_issue,
            width=100,
            height=25,
            fg_color="#D83C3E",  # Epic Error Red
            hover_color="#B32D2F",
            font=ctk.CTkFont(size=11),
        )
        self.btn_report.pack(side="right")

        # Log Box (Terminal Style)
        self.textbox_log = ctk.CTkTextbox(
            self.main_frame,
            font=("Consolas", 12),
            fg_color="#000000",
            text_color="#00FF00",
            corner_radius=5,
        )
        self.textbox_log.grid(row=1, column=0, sticky="nsew")
        self.textbox_log.configure(state="disabled")

        # Route stdout, stderr, and bot logger safely via queue
        self._stream = QueueStream(self._ui_queue)
        sys.stdout = self._stream
        sys.stderr = self._stream

        if getattr(bot, "console_handler", None) in bot.logger.handlers:
            bot.logger.removeHandler(bot.console_handler)

        self._gui_log_handler = logging.StreamHandler(self._stream)
        self._gui_log_handler.setFormatter(logging.Formatter("%(asctime)s - %(message)s"))
        bot.logger.addHandler(self._gui_log_handler)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_ui_events()

    # --- UI QUEUE POLLING (MAIN THREAD ONLY) ---
    def _poll_ui_events(self):
        log_chunks = []
        finished = False

        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "log":
                log_chunks.append(payload)
            elif kind == "done":
                finished = True

        if log_chunks and self.winfo_exists():
            self.textbox_log.configure(state="normal")
            self.textbox_log.insert("end", "".join(log_chunks))
            self.textbox_log.see("end")
            self.textbox_log.configure(state="disabled")

        if finished and self.winfo_exists():
            self._is_running = False
            self.btn_start.configure(
                state="normal", text="LAUNCH BOT", fg_color=COLOR_ACCENT
            )

        if self.winfo_exists():
            self._poll_job_id = self.after(50, self._poll_ui_events)

    def _on_close(self):
        if self._poll_job_id is not None:
            try:
                self.after_cancel(self._poll_job_id)
            except Exception:
                pass
            self._poll_job_id = None

        if self._gui_log_handler in bot.logger.handlers:
            bot.logger.removeHandler(self._gui_log_handler)
        if (
            getattr(bot, "console_handler", None) is not None
            and bot.console_handler not in bot.logger.handlers
        ):
            bot.logger.addHandler(bot.console_handler)

        sys.stdout = self._orig_stdout
        sys.stderr = self._orig_stderr
        self.destroy()

    # --- HELPER FUNCTIONS ---
    def create_label(self, text, row):
        label = ctk.CTkLabel(
            self.sidebar,
            text=text,
            anchor="w",
            text_color=COLOR_TEXT_GRAY,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        label.grid(row=row, column=0, padx=20, pady=(10, 0), sticky="w")

    def create_entry(self, default_val, row):
        entry = ctk.CTkEntry(
            self.sidebar,
            fg_color=COLOR_TEXT_ENTRY,
            border_width=0,
            height=35,
            text_color="white",
        )
        entry.grid(row=row, column=0, padx=20, pady=(5, 0), sticky="ew")
        entry.insert(0, default_val)
        return entry

    def toggle_password(self):
        if self.check_show_pass.get() == 1:
            self.entry_pass.configure(show="")
        else:
            self.entry_pass.configure(show="*")

    def save_settings(self, log_confirmation: bool = True):
        settings = {
            "EPIC_EMAIL": self.entry_email.get().strip(),
            "EPIC_PASSWORD": self.entry_pass.get(),
            "EPIC_TOTP_SECRET": self.entry_2fa.get().strip(),
            "DISCORD_WEBHOOK_URL": self.entry_webhook.get().strip(),
            "HEADLESS_MODE": str(self.switch_headless.get() == 1).lower(),
            "AUTO_LOGIN": str(self.switch_autologin.get() == 1).lower(),
        }
        try:
            for key, value in settings.items():
                set_key(".env", key, value)
                os.environ[key] = value
            if log_confirmation:
                print("✅ Settings Saved to .env")
        except Exception as e:
            print(f"❌ Failed to save settings: {e}")

    def open_browser_login(self):
        auth_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auth.py")
        print("🦁 Opening clean browser window for one-time manual Epic login...")
        print("   Sign in normally, wait 5s on the Store page, then close that browser window.")
        subprocess.Popen([sys.executable, auth_script])

    def report_issue(self):
        github_issues_url = "https://github.com/amit-649/epic-games-auto-claimer/issues/new"
        print(f"🔗 Opening Report Page: {github_issues_url}")
        webbrowser.open(github_issues_url)

    def start_bot_thread(self):
        if self._is_running:
            return
        self._is_running = True
        self.save_settings(log_confirmation=False)
        self.btn_start.configure(state="disabled", text="RUNNING...", fg_color="#333333")
        thread = threading.Thread(target=self.run_bot, daemon=True)
        thread.start()

    def run_bot(self):
        loop = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(bot.main_job())
        except Exception as e:
            self._ui_queue.put(("log", f"CRITICAL ERROR: {e}\n"))
        finally:
            if loop is not None:
                try:
                    loop.close()
                except Exception:
                    pass
            self._ui_queue.put(("done", None))


if __name__ == "__main__":
    app = EpicBotGUI()
    app.mainloop()
