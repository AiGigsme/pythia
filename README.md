# Local Voice Assistant

A desktop voice assistant that runs entirely on your machine via Ollama. Talk to it, type to it, ground it in your business documents, switch between models on the fly. Built for testing local LLMs against real-world question-answering tasks.

![Mode](https://img.shields.io/badge/mode-local--first-green)
![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-blue)
![License](https://img.shields.io/badge/license-MIT-blue)

## What it does

- **Voice in, voice out.** Speak a question, hear the answer through high-quality local TTS.
- **Document grounding.** Point it at a folder of `.md` SOPs and ask questions specific to your business.
- **Smart routing.** When you have multiple documents, an LLM router picks the most relevant one per query.
- **Model switching.** Test any Ollama model from a dropdown — see which size and family work best for your use case.
- **Transcript export.** Auto-saves your conversation history as JSON for systematic comparison.
- **Conversation memory.** Follow-up questions work — "what about for senior reps?" remembers what you were just discussing.
- **No cloud dependencies.** Everything (model, TTS, doc grounding) runs locally. The only network call is Google Speech Recognition for STT, which is replaceable.

## Quick start

### Prerequisites

- **macOS, Linux, or Windows** (macOS gets the best out-of-box voices)
- **Python 3.9+**
- **[Ollama](https://ollama.com)** installed and running
- **A microphone** (built-in is fine)

### Install (one command)

**macOS:**
```bash
bash install.sh
```

**Linux/Windows or any platform:**
```bash
python3 install.py
```

The installer will:
1. Verify Python and Ollama are installed
2. Install system dependencies (PortAudio, FLAC, Tk)
3. Create a Python virtual environment in `.venv/`
4. Install Python packages
5. Offer to pull the default model (`nemotron-3-nano:4b`, ~2.8GB)
6. Set up sample SOPs and transcript folders
7. Generate a `launch.sh` (or `launch.bat`) script

### Launch

After install completes:

```bash
./launch.sh
```

A desktop window opens. Pick a model, pick a mode, start asking questions.

To launch the GUI immediately after install:

```bash
python3 install.py --launch
```

## Usage

### Three modes

**Plain mode** — Just chat with the model. No grounding documents.

**Single Doc mode** — Load one `.md` or `.txt` file as grounding context. Best for one-page reference material that fits in the model's context window.

**Routing Folder mode** — Point at a folder of `.md` files. The router LLM picks the most relevant doc per query. Best for multiple operational documents covering different topics.

### Setting up your own SOPs

Create markdown files in the `sops/` folder. Each file should have a routing description at the top so the router knows what topic the file covers:

```markdown
# Pricing Policies

## ROUTING
Pricing, discounts, quotes, payment terms, surcharges, and rush order fees.

## Standard Pricing
...
```

The `## ROUTING` section is just one line describing what topics belong to this file. The router uses it to decide which file to consult per question.

### Voice vs. text

You can mix both freely. Type a question, get a voice reply. Speak a question, get a voice reply. Click the 🎤 button to toggle continuous listening.

### Transcripts

Every exchange is logged. Click **💾 Export** to save manually as JSON, plain text, or CSV. When you switch models or clear the conversation, the app auto-saves the previous transcript to your configured save folder.

To change the save folder, click **📂 Save folder...**.

### Model switching

The dropdown lists all your installed Ollama models. Toggle **≤5GB only** to filter to small models. Switching models mid-conversation prompts you to either:

- **Clear conversation** — recommended for systematic testing (each model gets a fresh slate)
- **Keep conversation** — for casual continuous use

When you clear, the previous transcript auto-saves first.

## Recommended models

For business document Q&A:

| Model | Size | Notes |
|-------|------|-------|
| `nemotron-3-nano:4b` | 2.8GB | **Default.** Conservative, follows instructions tightly. |
| `phi4-mini` | 2.5GB | Strong reasoning. Slightly more verbose. |
| `llama3.2:3b` | 2.0GB | Fast. Reliable instruction following. |
| `qwen2.5:3b` | 2.0GB | Good at structured tasks. |
| `mistral` | 4.4GB | General purpose. |
| `olmo-3:7b-instruct` | 4.5GB | More verbose; sometimes hallucinates rather than declining. |

## Configuration

The script keeps a small config file at `~/.voice_assistant_config.json` that remembers your transcript save folder.

Key settings inside `voice_assistant_gui.py` (top of file):

```python
WAKE_WORD = "hey nemotron"        # Wake word phrase
PAUSE_THRESHOLD = 2.2             # Seconds of silence before turn ends
ENERGY_THRESHOLD = 250            # Mic sensitivity (lower = more sensitive)
MAX_HISTORY_TURNS = 6             # Conversation memory depth
```

If the assistant cuts you off mid-sentence, raise `PAUSE_THRESHOLD`.
If it misses quiet speech, lower `ENERGY_THRESHOLD`.

## Troubleshooting

See `INSTALL.md` for detailed troubleshooting steps. Most common issues:

- **"No module named tkinter"** → `brew install python-tk@<your-version>`
- **PyAudio install fails** → `brew install portaudio` then re-run pip install
- **Mic doesn't work on Mac** → System Settings → Privacy → Microphone → enable for Terminal
- **Speech transcription crashes** → `brew install flac`
- **Ollama errors** → Make sure `ollama serve` is running

## Architecture

```
voice_assistant_gui.py    # The main app (Tkinter GUI)
voice_assistant.py        # Original CLI version (still works)
sops/                     # Your business documents
  ├── pricing.md
  ├── operations.md
  └── ...
transcripts/              # Auto-saved conversation logs
.venv/                    # Python virtual environment
```

The GUI architecture:

```
┌─────────────────────────────────────────┐
│ Microphone  →  Google STT  →  Wake word │
│                                  ↓       │
│                              Router LLM │
│                                  ↓       │
│                          Load doc + history
│                                  ↓       │
│                              Reply LLM  │
│                                  ↓       │
│                         Strip markdown  │
│                                  ↓       │
│                       macOS `say` / TTS │
└─────────────────────────────────────────┘
```

The router and reply use the same model. The router is just a focused prompt that returns a filename.

## Privacy

- **Audio capture, STT, model inference, TTS** all happen locally except STT.
- **Speech-to-text uses Google's free API** by default. To go fully offline, install Vosk and use the `--offline-stt` flag in the CLI version.
- **No telemetry** is sent anywhere.
- **Your transcripts** stay in the folder you configured.

## License

MIT
