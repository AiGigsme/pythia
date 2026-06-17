#!/bin/bash
# ============================================================
# Voice Assistant Installer (macOS)
# ============================================================
# One-command install. Run from the project directory:
#   bash install.sh
#
# What this does:
#   1. Verifies Homebrew, Python, and Ollama are present
#   2. Installs system deps (portaudio, flac, python-tk)
#   3. Creates a Python virtual environment (.venv)
#   4. Installs pip packages
#   5. Pulls the default Ollama model if not present
#   6. Creates a sample SOPs folder for testing
#   7. Generates a launch.sh script
# ============================================================

set -e  # exit on any error

# Colors for output
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m'  # No Color

print_header() {
    echo ""
    echo -e "${BLUE}============================================================${NC}"
    echo -e "${BLUE} $1${NC}"
    echo -e "${BLUE}============================================================${NC}"
}

print_ok() {
    echo -e "${GREEN}✓${NC} $1"
}

print_warn() {
    echo -e "${YELLOW}⚠${NC} $1"
}

print_err() {
    echo -e "${RED}✗${NC} $1"
}

print_step() {
    echo -e "${BLUE}→${NC} $1"
}

# ============================================================
# Pre-flight checks
# ============================================================
print_header "Voice Assistant Installer"

if [[ "$OSTYPE" != "darwin"* ]]; then
    print_warn "This installer is designed for macOS."
    print_warn "On Linux/Windows, use install.py instead:"
    print_warn "    python3 install.py"
    exit 1
fi

# Check for Homebrew
print_step "Checking for Homebrew..."
if ! command -v brew &> /dev/null; then
    print_err "Homebrew not found."
    echo "Install it from: https://brew.sh"
    echo "Then re-run this script."
    exit 1
fi
print_ok "Homebrew found"

# Check for Python 3
print_step "Checking for Python 3..."
if ! command -v python3 &> /dev/null; then
    print_err "Python 3 not found."
    echo "Install with: brew install python@3.12"
    exit 1
fi
PYTHON_VERSION=$(python3 --version | awk '{print $2}')
print_ok "Python $PYTHON_VERSION found"

# Check for Ollama
print_step "Checking for Ollama..."
if ! command -v ollama &> /dev/null; then
    print_warn "Ollama not found."
    echo ""
    read -p "Install Ollama now via Homebrew? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        brew install ollama
        print_ok "Ollama installed"
        echo ""
        print_warn "Start Ollama in another terminal with: ollama serve"
        print_warn "Or open Ollama.app from Applications."
    else
        print_err "Ollama is required. Install from https://ollama.com and re-run."
        exit 1
    fi
else
    print_ok "Ollama found"
fi

# ============================================================
# Install system dependencies via Homebrew
# ============================================================
print_header "Installing system dependencies"

brew_install_if_missing() {
    if brew list "$1" &> /dev/null; then
        print_ok "$1 already installed"
    else
        print_step "Installing $1..."
        brew install "$1"
        print_ok "$1 installed"
    fi
}

brew_install_if_missing portaudio
brew_install_if_missing flac

# python-tk needs to match the Python version
PY_MINOR=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
print_step "Installing python-tk@${PY_MINOR}..."
if brew list "python-tk@${PY_MINOR}" &> /dev/null; then
    print_ok "python-tk@${PY_MINOR} already installed"
else
    brew install "python-tk@${PY_MINOR}" || print_warn "python-tk install failed — GUI may not work"
fi

# ============================================================
# Create virtual environment
# ============================================================
print_header "Setting up Python environment"

if [[ -d ".venv" ]]; then
    print_ok "Virtual environment already exists"
else
    print_step "Creating virtual environment..."
    python3 -m venv .venv
    print_ok "Virtual environment created at .venv/"
fi

# Activate the venv for the rest of the install
source .venv/bin/activate

# ============================================================
# Install pip packages
# ============================================================
print_header "Installing Python packages"

if [[ -f "requirements.txt" ]]; then
    print_step "Installing from requirements.txt..."
    pip install --upgrade pip
    pip install -r requirements.txt
else
    print_step "Installing default packages..."
    pip install --upgrade pip
    pip install \
        SpeechRecognition \
        pyttsx3 \
        langchain-ollama \
        pyaudio \
        requests
fi
print_ok "Python packages installed"

# ============================================================
# Pull default Ollama model
# ============================================================
print_header "Setting up Ollama model"

DEFAULT_MODEL="nemotron-3-nano:4b"

print_step "Checking for $DEFAULT_MODEL..."
if ollama list 2>/dev/null | grep -q "$DEFAULT_MODEL"; then
    print_ok "$DEFAULT_MODEL already installed"
else
    print_warn "$DEFAULT_MODEL not found."
    read -p "Pull it now? (~2.8GB download) (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        ollama pull "$DEFAULT_MODEL" || print_warn "Pull failed — install manually later with: ollama pull $DEFAULT_MODEL"
    else
        print_warn "Skipping. The app will use whatever models are available."
    fi
fi

# ============================================================
# Create sample SOPs directory
# ============================================================
print_header "Setting up sample documents"

if [[ ! -d "sops" ]]; then
    print_step "Creating sample sops/ folder..."
    mkdir -p sops
    if [[ -f "sample_data/pricing.md" ]]; then
        cp sample_data/*.md sops/ 2>/dev/null
        print_ok "Sample SOPs copied to sops/"
    else
        print_warn "No sample_data/ folder found. Create your own .md files in sops/"
    fi
else
    print_ok "sops/ folder already exists"
fi

# Create transcripts folder for auto-saves
mkdir -p transcripts
print_ok "transcripts/ folder ready"

# ============================================================
# Generate launch script
# ============================================================
print_header "Creating launch script"

cat > launch.sh <<'EOF'
#!/bin/bash
# Launch the Voice Assistant GUI
# Usage: bash launch.sh  OR  ./launch.sh

cd "$(dirname "$0")"

# Activate venv
if [[ ! -d ".venv" ]]; then
    echo "Virtual environment not found. Run install.sh first."
    exit 1
fi
source .venv/bin/activate

# Verify Ollama is running
if ! curl -s http://localhost:11434/api/tags > /dev/null 2>&1; then
    echo "⚠️  Ollama doesn't appear to be running."
    echo "   Start it with: ollama serve"
    echo "   Or open Ollama.app from Applications."
    echo ""
    read -p "Try to launch anyway? (y/N) " -n 1 -r
    echo
    [[ ! $REPLY =~ ^[Yy]$ ]] && exit 1
fi

# Launch the GUI
python voice_assistant_gui.py
EOF

chmod +x launch.sh
print_ok "launch.sh created and made executable"

# ============================================================
# Done
# ============================================================
print_header "Installation complete!"

echo ""
echo "To start the voice assistant:"
echo ""
echo -e "    ${GREEN}./launch.sh${NC}"
echo ""
echo "Or manually:"
echo ""
echo "    source .venv/bin/activate"
echo "    python voice_assistant_gui.py"
echo ""
echo "First time you run it, macOS will ask for microphone permission."
echo "Make sure to allow it, otherwise the voice features won't work."
echo ""
echo "See README.md for usage details."
echo ""
