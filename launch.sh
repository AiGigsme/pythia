#!/bin/bash
# ============================================================
# Voice Assistant Launcher
# ============================================================
# Activates the venv and starts the GUI.
# If the venv doesn't exist, runs the installer first.
#
# Usage:
#   ./launch.sh
# ============================================================

cd "$(dirname "$0")"

# If venv doesn't exist, offer to run installer
if [[ ! -d ".venv" ]]; then
    echo "⚠️  Virtual environment not found."
    echo ""
    read -p "Run the installer now? (Y/n) " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Nn]$ ]]; then
        if [[ "$OSTYPE" == "darwin"* ]]; then
            bash install.sh
        else
            python3 install.py
        fi
    else
        echo "Run install.sh or install.py first, then try again."
        exit 1
    fi
fi

# Activate venv
source .venv/bin/activate

# Verify Ollama is running
if ! curl -s http://localhost:11434/api/tags > /dev/null 2>&1; then
    echo "⚠️  Ollama doesn't appear to be running on localhost:11434."
    echo "   Start it with: ollama serve"
    echo "   Or open Ollama.app from Applications."
    echo ""
    read -p "Try to launch anyway? (y/N) " -n 1 -r
    echo
    [[ ! $REPLY =~ ^[Yy]$ ]] && exit 1
fi

# Launch the GUI
python voice_assistant_gui.py
