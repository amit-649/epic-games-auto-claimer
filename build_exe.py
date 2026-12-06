import os
import shutil
import PyInstaller.__main__

# Clean previous build
if os.path.exists("dist"):
    shutil.rmtree("dist")
if os.path.exists("build"):
    shutil.rmtree("build")

print("🚧 Building Epic Games Bot...")

build_args = [
    "gui.py",
    "--name=EpicGamesBot",
    "--noconfirm",
    "--onedir",
    "--windowed",
    "--hidden-import=gspread",
    "--hidden-import=google.auth",
    "--hidden-import=google.oauth2.service_account",
    "--hidden-import=pyotp",
    "--collect-all=customtkinter",
]

if os.path.exists("file_version_info.txt"):
    build_args.append("--version-file=file_version_info.txt")

if os.path.exists("icon.ico"):
    build_args.append("--icon=icon.ico")

PyInstaller.__main__.run(build_args)

print("\n✅ Build Complete!")
