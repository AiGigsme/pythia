# Install & Troubleshooting Guide

This is the long-form companion to the README. It covers manual install, every dependency, and every error you're likely to hit.

## What you need before installing

### 1. Ollama

The app needs Ollama running on `localhost:11434`. If you don't have it:

- **macOS:** Download from [ollama.com](https://ollama.com) or run `brew install ollama`
- **Linux:** `curl -fsSL https://ollama.com/install.sh | sh`
- **Windows:** Download installer from [ollama.com](https://ollama.com)

Verify it's running:
```bash
curl http://localhost:11434/api/tags
```

You should get a JSON response listing your models. If not, start Ollama:
```bash
ollama serve
```
or open the Ollama desktop app.

### 2. At least one Ollama model

Pull a model:
```bash
ollama pull nemotron-3-nano:4b
```

Or any other model — the app discovers what you have automatically.

### 3. Python 3.9 or newer

Check:
```bash
python3 --version
```

On macOS with Homebrew Python, the version may be 3.12, 3.13, or 3.14. Any of these work, but **see the Tkinter note below** — Homebrew Python doesn't bundle Tkinter by default.

### 4. A working microphone

System mic, USB mic, AirPods — anything that shows up to macOS as an input device.

## One-command install

Pick the right one for your platform:

```bash
# macOS — uses Homebrew for system deps
bash install.sh

# Cross-platform — works everywhere
python3 install.py
```

Both scripts are idempotent — running them twice is safe. They check what's already installed.

### Install with auto-launch

```bash
python3 install.py --launch
```

Runs the full install then opens the GUI when done.

### Install without pulling the model

If you already have models or want to skip the download:

```bash
python3 install.py --skip-model
```

## Manual install (step by step)

If the installer scripts don't work or you want to understand what they do:

### Step 1: System dependencies

**macOS:**
```bash
brew install portaudio flac python-tk@3.12   # adjust @3.12 to match your Python
```

**Ubuntu/Debian:**
```bash
sudo apt update
sudo apt install portaudio19-dev python3-pyaudio python3-tk flac
```

**Fedora/RHEL:**
```bash
sudo dnf install portaudio-devel python3-pyaudio python3-tkinter flac
```

**Windows:**
- Use Python from [python.org](https://python.org) (NOT the Microsoft Store version — it's missing some pieces)
- For PyAudio: `pip install pipwin && pipwin install pyaudio`
- For FLAC: `choco install flac` or download from [xiph.org](https://xiph.org/flac/download.html)

### Step 2: Virtual environment

```bash
cd /path/to/project
python3 -m venv .venv
source .venv/bin/activate       # macOS/Linux
# OR
.venv\Scripts\activate          # Windows
```

### Step 3: Python packages

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

Or one by one:

```bash
pip install SpeechRecognition pyttsx3 langchain-ollama pyaudio requests
```

### Step 4: Folders

```bash
mkdir -p sops transcripts
```

Drop your `.md` SOP files into `sops/`. Auto-saved transcripts will go in `transcripts/` (or wherever you configure via the GUI).

### Step 5: Run

```bash
python voice_assistant_gui.py
```

## Troubleshooting by error

### `ModuleNotFoundError: No module named '_tkinter'`

Tkinter is missing. On Homebrew Python, install it separately:

```bash
# Find your Python version
python3 --version
# Output: e.g. Python 3.14.4

# Install matching tkinter
brew install python-tk@3.14
```

If brew complains about `python-tk@3.14`, try the previous minor version (`@3.13`, `@3.12`).

If you can't get python-tk to work, easiest fix is to switch to Python from python.org which bundles tkinter.

### `ModuleNotFoundError: No module named 'speech_recognition'`

Your virtual environment isn't activated. Run:

```bash
source .venv/bin/activate
```

Your prompt should now show `(.venv)` at the front.

### PyAudio install fails with `portaudio.h not found`

PortAudio is the C library PyAudio wraps. Install the dev headers:

**macOS:** `brew install portaudio`
**Ubuntu:** `sudo apt install portaudio19-dev`
**Fedora:** `sudo dnf install portaudio-devel`

Then re-run:
```bash
pip install pyaudio
```

### `subprocess.CalledProcessError: ...flac... not found`

The Google Speech recognizer encodes audio as FLAC before uploading. The `flac` command-line tool is missing:

**macOS:** `brew install flac`
**Ubuntu:** `sudo apt install flac`
**Fedora:** `sudo dnf install flac`
**Windows:** `choco install flac` or manual download

### Mic doesn't pick up speech (silence, silence, silence)

Check macOS microphone permission:

1. **System Settings → Privacy & Security → Microphone**
2. Make sure your terminal app (Terminal, iTerm, VS Code, etc.) is enabled
3. If it's not in the list, the first run of the GUI should prompt you — accept it

Also check the system mic input level:

1. **System Settings → Sound → Input**
2. Speak — the level meter should jump
3. If your input device is wrong (Speakers selected as input, etc.), fix it here

In the app, also try lowering the energy threshold. Edit `voice_assistant_gui.py`:

```python
ENERGY_THRESHOLD = 250    # change to 150 or 100 if mic is quiet
```

### Mic cuts you off mid-sentence

Raise the pause threshold. In `voice_assistant_gui.py`:

```python
PAUSE_THRESHOLD = 2.2     # try 2.5 or 3.0 if it's still too aggressive
```

### "Sorry, I had a problem thinking" — LLM error

The model isn't responding. Check:

1. Is Ollama running? `curl http://localhost:11434/api/tags`
2. Is the model installed? `ollama list`
3. Is there enough RAM? Big models need a lot. Try a smaller one.
4. Is it a cloud model? Cloud models (anything with `:cloud` in the name) need authentication. The app marks them with `[cloud]` and won't auto-select them, but if you picked one manually, that's the issue.

### Ava/premium voice not available

If the GUI shows "Using voice: Samantha" instead of Ava (or another premium voice you downloaded):

1. **System Settings → Accessibility → Spoken Content → System voice → Manage Voices**
2. Find Ava under English (US) — make sure it's downloaded (download button visible? click it)
3. After download, check the voice is visible to the `say` command:
   ```bash
   say -v "?" | grep -i ava
   ```
4. If Ava shows up there, restart the GUI and it should pick her up

### Routing picks the wrong document

The router LLM uses each file's `## ROUTING` description to decide. If a question keeps routing to the wrong file, edit the wrong file's routing description to be more specific (or less inclusive).

For example, if "phone number" routes to `operations.md` but should route to `faq.md`, expand the FAQ description to mention phone/email/contact:

```markdown
## ROUTING
General questions, contact info (phone, email, customer portal),
facility visits, warranty, and miscellaneous policies.
```

### Empty replies from the model

Some smaller models occasionally return empty strings. The app currently accepts these. If it happens consistently with a specific model, switch models — that model is probably not a good fit for your prompt setup.

### Conversation history feels stale

Each model switch (with "Yes" to clear) gives you a fresh history. Manual Clear button works too. The history depth is controlled by:

```python
MAX_HISTORY_TURNS = 6     # last 6 user+assistant pairs
```

## Going fully offline

By default, speech-to-text uses Google's free API (cloud). To run 100% locally, install Vosk:

```bash
pip install vosk
```

Download a model from [alphacephei.com/vosk/models](https://alphacephei.com/vosk/models) and unzip it in your project folder. Then in the CLI version (`voice_assistant.py`), use the `--offline-stt` flag.

The GUI version doesn't have an offline-STT toggle yet — let me know if you want that added.

## Updating

To update Python packages later:

```bash
source .venv/bin/activate
pip install --upgrade -r requirements.txt
```

To update the model:

```bash
ollama pull nemotron-3-nano:4b
```

To update Ollama itself:

```bash
brew upgrade ollama        # macOS
# or download fresh from ollama.com
```

## Uninstalling

The app is self-contained in its project folder. To remove:

```bash
rm -rf .venv sops transcripts
rm ~/.voice_assistant_config.json     # Optional: remove saved preferences
```

System dependencies (PortAudio, FLAC, Tk) can be left installed — they don't take much space and may be needed by other apps.
