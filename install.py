#!/usr/bin/env python3
"""
Voice Assistant Installer (cross-platform)

Run from the project directory:
    python3 install.py

What this does:
    1. Verifies Python and Ollama are present
    2. Detects platform and installs system dependencies where possible
    3. Creates a Python virtual environment (.venv)
    4. Installs pip packages
    5. Pulls the default Ollama model if you want
    6. Creates folders for SOPs and transcripts
    7. Generates a launch script
    8. Optionally launches the GUI immediately

Tested on macOS, Linux (Ubuntu/Debian/Fedora), Windows (PowerShell).
"""

import argparse
import os
import platform
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

# ANSI color codes (no-op on Windows cmd, fine on PowerShell/Terminal)
class C:
    GREEN = "\033[0;32m"
    YELLOW = "\033[0;33m"
    RED = "\033[0;31m"
    BLUE = "\033[0;34m"
    BOLD = "\033[1m"
    NC = "\033[0m"

def header(msg):
    print()
    print(f"{C.BLUE}{'=' * 60}{C.NC}")
    print(f"{C.BLUE} {msg}{C.NC}")
    print(f"{C.BLUE}{'=' * 60}{C.NC}")

def ok(msg): print(f"{C.GREEN}✓{C.NC} {msg}")
def warn(msg): print(f"{C.YELLOW}⚠{C.NC} {msg}")
def err(msg): print(f"{C.RED}✗{C.NC} {msg}")
def step(msg): print(f"{C.BLUE}→{C.NC} {msg}")

PROJECT_ROOT = Path(__file__).resolve().parent
IS_MAC = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"
IS_WIN = platform.system() == "Windows"

DEFAULT_MODEL = "nemotron-3-nano:4b"

PIP_PACKAGES = [
    "SpeechRecognition",
    "pyttsx3",
    "langchain-ollama",
    "pyaudio",
    "requests",
]


# ============================================================
# Utility functions
# ============================================================
def run(cmd, check=True, capture=False, env=None):
    """Run a command, returning the CompletedProcess."""
    if isinstance(cmd, str):
        shell = True
    else:
        shell = False
    return subprocess.run(
        cmd, check=check, capture_output=capture, text=True, shell=shell, env=env,
    )

def which(name):
    return shutil.which(name)

def ask_yn(question, default=False):
    suffix = " (Y/n) " if default else " (y/N) "
    reply = input(question + suffix).strip().lower()
    if not reply:
        return default
    return reply.startswith("y")


# ============================================================
# Pre-flight checks
# ============================================================
def check_python():
    step("Checking Python...")
    if sys.version_info < (3, 9):
        err(f"Python 3.9+ required. You have {sys.version}")
        sys.exit(1)
    ok(f"Python {sys.version.split()[0]} OK")

def check_ollama():
    step("Checking Ollama...")
    if not which("ollama"):
        warn("Ollama not found in PATH.")
        print("Install from: https://ollama.com/download")
        if IS_MAC and which("brew"):
            if ask_yn("Install via Homebrew now?"):
                run(["brew", "install", "ollama"])
                ok("Ollama installed")
                warn("Start Ollama with: ollama serve  (or open Ollama.app)")
                return
        print("Then re-run this installer.")
        sys.exit(1)
    ok("Ollama found")

    # Check if it's actually running
    try:
        urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2)
        ok("Ollama is running")
    except Exception:
        warn("Ollama is installed but not running.")
        warn("Start it with: ollama serve  (or open Ollama.app)")


# ============================================================
# System dependencies
# ============================================================
def install_macos_deps():
    if not which("brew"):
        warn("Homebrew not found. System dependencies (portaudio, flac, tk) may need manual install.")
        warn("Get Homebrew from: https://brew.sh")
        return

    deps = ["portaudio", "flac"]
    for d in deps:
        step(f"Checking {d}...")
        result = run(["brew", "list", d], check=False, capture=True)
        if result.returncode == 0:
            ok(f"{d} already installed")
        else:
            run(["brew", "install", d])
            ok(f"{d} installed")

    # python-tk needs the matching Python minor version
    py_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    pkg = f"python-tk@{py_minor}"
    step(f"Checking {pkg}...")
    result = run(["brew", "list", pkg], check=False, capture=True)
    if result.returncode == 0:
        ok(f"{pkg} already installed")
    else:
        try:
            run(["brew", "install", pkg])
            ok(f"{pkg} installed")
        except subprocess.CalledProcessError:
            warn(f"{pkg} install failed — Tkinter GUI may not work")


def install_linux_deps():
    """Detect package manager and install."""
    if which("apt"):
        step("Detected apt (Debian/Ubuntu)")
        warn("These commands need sudo. Run them yourself if this script can't:")
        cmds = [
            "sudo apt update",
            "sudo apt install -y portaudio19-dev python3-pyaudio python3-tk flac",
        ]
        for c in cmds:
            print(f"  {c}")
        if ask_yn("Run these now?"):
            for c in cmds:
                run(c, check=False)
    elif which("dnf"):
        step("Detected dnf (Fedora/RHEL)")
        cmds = [
            "sudo dnf install -y portaudio-devel python3-pyaudio python3-tkinter flac",
        ]
        for c in cmds:
            print(f"  {c}")
        if ask_yn("Run these now?"):
            for c in cmds:
                run(c, check=False)
    else:
        warn("Unknown Linux package manager. Install these manually:")
        warn("  - portaudio (development headers)")
        warn("  - python3-tk")
        warn("  - flac")


def install_windows_deps():
    warn("On Windows, ensure you have:")
    warn("  - Python from python.org (NOT Microsoft Store version)")
    warn("    The python.org installer includes Tkinter by default.")
    warn("  - PyAudio: pip handles it usually; if it fails:")
    warn("    pip install pipwin && pipwin install pyaudio")
    warn("  - flac: download from https://xiph.org/flac/download.html")
    warn("    or use chocolatey: choco install flac")


# ============================================================
# Virtual environment + pip
# ============================================================
def create_venv():
    venv_path = PROJECT_ROOT / ".venv"
    if venv_path.exists():
        ok("Virtual environment already exists")
        return venv_path
    step("Creating virtual environment...")
    run([sys.executable, "-m", "venv", str(venv_path)])
    ok(f"Virtual environment created at {venv_path}")
    return venv_path


def venv_python(venv_path):
    """Return the path to the venv's Python executable."""
    if IS_WIN:
        return venv_path / "Scripts" / "python.exe"
    return venv_path / "bin" / "python"


def install_pip_packages(venv_path):
    py = venv_python(venv_path)
    if not py.exists():
        err(f"Venv Python not found at {py}")
        sys.exit(1)

    step("Upgrading pip...")
    run([str(py), "-m", "pip", "install", "--upgrade", "pip"])

    requirements = PROJECT_ROOT / "requirements.txt"
    if requirements.exists():
        step("Installing from requirements.txt...")
        run([str(py), "-m", "pip", "install", "-r", str(requirements)])
    else:
        step("Installing packages...")
        run([str(py), "-m", "pip", "install"] + PIP_PACKAGES)
    ok("Python packages installed")


# ============================================================
# Ollama model
# ============================================================
def pull_default_model():
    step(f"Checking for {DEFAULT_MODEL}...")
    result = run(["ollama", "list"], check=False, capture=True)
    if result.returncode == 0 and DEFAULT_MODEL in result.stdout:
        ok(f"{DEFAULT_MODEL} already installed")
        return
    warn(f"{DEFAULT_MODEL} not found.")
    if ask_yn(f"Pull {DEFAULT_MODEL} now? (~2.8GB)"):
        run(["ollama", "pull", DEFAULT_MODEL])
        ok(f"{DEFAULT_MODEL} pulled")
    else:
        warn(f"Skipping. The app will use whatever models you have.")
        warn(f"Pull manually later with: ollama pull {DEFAULT_MODEL}")


# ============================================================
# Folders
# ============================================================
def setup_folders():
    sops = PROJECT_ROOT / "sops"
    transcripts = PROJECT_ROOT / "transcripts"

    if not sops.exists():
        sops.mkdir()
        sample_dir = PROJECT_ROOT / "sample_data"
        if sample_dir.exists():
            for f in sample_dir.glob("*.md"):
                shutil.copy(f, sops / f.name)
            ok(f"Sample SOPs copied to {sops}")
        else:
            warn(f"sops/ folder created but empty. Add .md files to it.")
    else:
        ok("sops/ folder already exists")

    transcripts.mkdir(exist_ok=True)
    ok("transcripts/ folder ready")


# ============================================================
# Launch script
# ============================================================
def create_launch_script():
    if IS_WIN:
        path = PROJECT_ROOT / "launch.bat"
        content = """@echo off
cd /d "%~dp0"
if not exist ".venv" (
    echo Virtual environment not found. Run install.py first.
    pause
    exit /b 1
)
call .venv\\Scripts\\activate.bat
python voice_assistant_gui.py
"""
    else:
        path = PROJECT_ROOT / "launch.sh"
        content = """#!/bin/bash
cd "$(dirname "$0")"

if [[ ! -d ".venv" ]]; then
    echo "Virtual environment not found. Run install.sh or install.py first."
    exit 1
fi
source .venv/bin/activate

# Check Ollama is running
if ! curl -s http://localhost:11434/api/tags > /dev/null 2>&1; then
    echo "⚠️  Ollama doesn't appear to be running."
    echo "   Start it with: ollama serve"
    read -p "Try to launch anyway? (y/N) " -n 1 -r
    echo
    [[ ! $REPLY =~ ^[Yy]$ ]] && exit 1
fi

python voice_assistant_gui.py
"""
    path.write_text(content)
    if not IS_WIN:
        os.chmod(path, 0o755)
    ok(f"Launch script created: {path.name}")
    return path


# ============================================================
# Main flow
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="Voice Assistant Installer")
    parser.add_argument("--skip-system-deps", action="store_true",
                       help="Skip system dependency install (brew/apt)")
    parser.add_argument("--skip-model", action="store_true",
                       help="Don't pull the Ollama model")
    parser.add_argument("--launch", action="store_true",
                       help="Launch the GUI after install completes")
    args = parser.parse_args()

    header("Voice Assistant Installer")
    print(f"Platform: {platform.system()} {platform.release()}")
    print(f"Python:   {sys.version.split()[0]}")
    print(f"Project:  {PROJECT_ROOT}")

    # Pre-flight
    check_python()
    check_ollama()

    # System deps
    if not args.skip_system_deps:
        header("System dependencies")
        if IS_MAC:
            install_macos_deps()
        elif IS_LINUX:
            install_linux_deps()
        elif IS_WIN:
            install_windows_deps()

    # Python venv + packages
    header("Python environment")
    venv = create_venv()
    install_pip_packages(venv)

    # Ollama model
    if not args.skip_model:
        header("Ollama model")
        pull_default_model()

    # Folders
    header("Folders and sample data")
    setup_folders()

    # Launch script
    header("Launch script")
    launch_path = create_launch_script()

    # Done
    header("Installation complete!")
    print()
    print("Start the voice assistant with:")
    print()
    if IS_WIN:
        print(f"    {C.GREEN}launch.bat{C.NC}")
    else:
        print(f"    {C.GREEN}./launch.sh{C.NC}")
    print()
    print("Or manually:")
    if IS_WIN:
        print("    .venv\\Scripts\\activate")
    else:
        print("    source .venv/bin/activate")
    print("    python voice_assistant_gui.py")
    print()

    if IS_MAC:
        warn("First run: macOS will ask for microphone permission. Allow it.")

    if args.launch:
        print()
        step("Launching GUI...")
        py = venv_python(venv)
        os.execv(str(py), [str(py), str(PROJECT_ROOT / "voice_assistant_gui.py")])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        warn("Install cancelled")
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        print()
        err(f"Command failed: {e.cmd}")
        err(f"Exit code: {e.returncode}")
        sys.exit(1)
