"""
Nemotron Voice Assistant — GUI Edition

A native desktop window with:
- Model picker (auto-detects Ollama models 2-5GB)
- Mode picker (plain / single doc / routing folder)
- Voice + text input
- Conversation history view
- Voice and mic controls

Run:
    python voice_assistant_gui.py

Dependencies (same as terminal version):
    pip install SpeechRecognition pyttsx3 langchain-ollama pyaudio requests
    brew install flac portaudio
"""

import json
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import requests
import speech_recognition as sr
from langchain_ollama import ChatOllama

# Optional tools module — if available, enables calendar/email/reminders
try:
    import assistant_tools
    TOOLS_AVAILABLE = True
except ImportError:
    TOOLS_AVAILABLE = False


# ============================================================
# CONFIG
# ============================================================
DEFAULT_OLLAMA_HOST = "http://localhost:11434"
WAKE_WORD = "hey nemotron"
WAKE_WORD_THRESHOLD = 0.65
PAUSE_THRESHOLD = 2.2          # seconds of silence before assuming you're done
LISTEN_TIMEOUT = 8
PHRASE_TIME_LIMIT = 25
MAX_HISTORY_TURNS = 6
ENERGY_THRESHOLD = 250         # mic sensitivity; lower = picks up quieter speech
POST_SPEECH_DELAY = 0.4        # seconds between TTS finishing and mic reopening

# Persistent config — remembers user's chosen save folder across sessions
CONFIG_PATH = Path.home() / ".voice_assistant_config.json"
DEFAULT_TRANSCRIPT_FOLDER = Path.cwd() / "transcripts"

# Preferred startup model — first match in the installed models wins
DEFAULT_MODEL_PREFERENCES = [
    "nemotron-3-nano:4b",
    "nemotron-3-nano",
    "phi4-mini",
    "llama3.2:3b",
    "qwen2.5:3b",
    "mistral",
]

# Substrings in model names that indicate cloud/remote models — skip these
# because they require auth and will error on a plain invoke.
CLOUD_MODEL_MARKERS = [":cloud", "/cloud", "-cloud"]

PREFERRED_VOICES = [
    "Ava", "Zoe", "Serena", "Allison", "Evan", "Tom", "Susan",
    "Samantha", "Alex", "Karen", "Daniel",
]

IS_MACOS = platform.system() == "Darwin"

DEFAULT_SYSTEM_PROMPT = (
    "You are a voice assistant. Your responses will be read aloud by a "
    "text-to-speech engine, so follow these rules strictly:\n"
    "- Reply in 1-3 short sentences unless the user explicitly asks for detail.\n"
    "- Never use markdown: no asterisks, headers, bullet points, tables, or code fences.\n"
    "- Never use emoji.\n"
    "- Speak in plain conversational English.\n"
    "- Answer the question, then stop."
)

BUSINESS_SYSTEM_PROMPT_TEMPLATE = (
    "You are a business operations voice assistant. Answer questions based on "
    "the documents below. Your responses will be read aloud, so:\n"
    "- Reply in 1-3 short sentences. Be direct.\n"
    "- Never use markdown, headers, bullets, asterisks, or emoji.\n"
    "- Speak in plain conversational English.\n"
    "- Base answers on the documents. If a question isn't covered, say "
    "  'That's not covered in the documents, but...' and answer briefly.\n"
    "- If ambiguous, ask one short clarifying question.\n"
    "\n=== DOCUMENTS ===\n{documents}\n=== END ===")

# Stricter variant used during fallback retries: we are checking additional
# docs to see if any contain the answer, so the model must NOT improvise —
# it must either find the answer here or say plainly that it's not present.
BUSINESS_STRICT_SYSTEM_PROMPT_TEMPLATE = (
    "You are a business operations voice assistant. Answer ONLY from the "
    "document below. Your response will be read aloud, so:\n"
    "- Reply in 1-3 short sentences. Be direct.\n"
    "- Never use markdown, headers, bullets, asterisks, or emoji.\n"
    "- Speak in plain conversational English.\n"
    "- If the document contains the answer, give it directly.\n"
    "- If the document does NOT contain the answer, reply with EXACTLY: "
    "  'Not in this document.' Do not guess. Do not ask clarifying "
    "  questions. Do not say 'which company' or 'please specify' or "
    "  'I need more information' — just say 'Not in this document.'\n"
    "- Treat the document as the only company/context that exists. If "
    "  the question mentions 'the company', it refers to whatever company "
    "  is described in the document.\n"
    "\n=== DOCUMENT ===\n{documents}\n=== END ===")


# Prompt used to generate one summary entry per SOP file. Keeps the
# entry short but content-rich: actual topics and key facts, not just
# the file's general purpose. The router LLM then matches on these.
SUMMARY_GEN_PROMPT_TEMPLATE = (
    "You are summarizing a single business document so a router can "
    "decide whether a customer question should be answered from this "
    "document. Write 2-4 short sentences listing the SPECIFIC TOPICS "
    "and KEY FACTS this document covers — not the document's general "
    "purpose. Mention concrete things: question topics, named entities, "
    "policy names, numeric specifics. Do NOT use markdown, bullets, "
    "headers, or quote the document. Plain prose only.\n"
    "\nFilename: {filename}\n"
    "\n=== DOCUMENT ===\n{content}\n=== END ===\n"
    "\nWrite the summary now (2-4 sentences):"
)


# System prompt for the per-query summary-router call. Returns a
# filename or NONE — same contract as the old route_query but the
# router sees the rich SUMMARY.md instead of one-line descriptions.
SUMMARY_ROUTER_PROMPT_TEMPLATE = (
    "You are a document router. Given a user question and a set of "
    "document summaries, return ONLY the filename of the document most "
    "likely to contain the answer.\n"
    "\nRules:\n"
    "- Return ONLY the filename (e.g. 'faq.md') or NONE.\n"
    "- No explanation. No quotes. Just the filename.\n"
    "- Pick the most specific match. If unsure between two, pick faq.md.\n"
    "- Return NONE only if NO summary mentions the topic.\n"
    "\nDocument summaries:\n{summaries}\n"
    "\n{history_context}"
    "Question: {query}\n"
    "\nFilename:"
)

ROUTER_PROMPT_TEMPLATE = (
    "You are a document router. Given a user question and a list of documents "
    "with topics, return ONLY the filename of the most relevant document. "
    "If none are relevant, return NONE.\n\n"
    "Rules:\n- Return ONLY the filename or NONE.\n"
    "- No explanation.\n- Pick the most specific match.\n\n"
    "Documents:\n{manifest}\n\n{history_context}"
    "Question: {query}\n\nFilename:"
)


# Phrases that signal "the model couldn't find the answer in this doc."
# Matched case-insensitive against the start of the reply (after stripping).
# Conservative list — must be unambiguous misses, not real answers that
# happen to contain similar words.
MISS_PHRASES = (
    # Strict-prompt response (preferred path)
    "not in this document",
    # Soft refusals from the original prompt
    "not covered in the documents",
    "that's not covered",
    "that is not covered",
    # Direct "no info" admissions
    "i don't have that information",
    "i do not have that information",
    "i don't see that",
    "i do not see that",
    "the document doesn't",
    "the document does not",
    "the documents don't",
    "the documents do not",
    # Clarifying-question deflections — small models do this when stumped.
    # Phrased to avoid matching real answers that happen to ask one
    # question. We only match when the reply STARTS with these.
    "i can't provide",
    "i cannot provide",
    "i'm not sure",
    "i am not sure",
    "could you specify",
    "could you tell me",
    "please specify",
    "please clarify",
    "please tell me",
    "to provide an accurate",
    "to give you an accurate",
    "to answer accurately",
    "which company",
    "what company",
    "i need more information",
    "i need additional information",
    "i would need",
    "i'd need",
    "i currently only have",
    "i only have",
    "if you provide",
    "if you upload",
    "if you share",
)


def reply_looks_like_miss(reply: str) -> bool:
    """
    Return True if `reply` looks like the model couldn't find an answer
    in the supplied document(s). Used to drive fallback to other docs.

    Triggers on:
      - empty / whitespace-only reply
      - reply starting with one of the MISS_PHRASES (case-insensitive)
    """
    if not reply or not reply.strip():
        return True
    lowered = reply.strip().lower()
    return any(lowered.startswith(p) for p in MISS_PHRASES)


# ============================================================
# CONFIG PERSISTENCE
# ============================================================
def load_config():
    """Load persistent config (save folder, etc.) from ~/.voice_assistant_config.json."""
    if not CONFIG_PATH.exists():
        return {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"⚠️  Could not read config: {e}")
        return {}


def save_config(config):
    """Persist config to disk."""
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    except Exception as e:
        print(f"⚠️  Could not save config: {e}")


def get_save_folder():
    """Get the current save folder, creating it if needed."""
    config = load_config()
    folder_str = config.get("transcript_folder")
    if folder_str:
        folder = Path(folder_str)
    else:
        folder = DEFAULT_TRANSCRIPT_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def set_save_folder(path):
    """Persist the user's chosen save folder."""
    config = load_config()
    config["transcript_folder"] = str(path)
    save_config(config)


# ============================================================
# OLLAMA MODEL DISCOVERY
# ============================================================
def get_ollama_models(max_gb=None):
    """Query Ollama for installed models. If max_gb is None, return all."""
    try:
        r = requests.get(f"{DEFAULT_OLLAMA_HOST}/api/tags", timeout=3)
        r.raise_for_status()
        data = r.json()
        models = []
        for m in data.get("models", []):
            size_bytes = m.get("size", 0)
            size_gb = size_bytes / (1024 ** 3)
            if max_gb is not None and size_gb > max_gb:
                continue
            models.append({
                "name": m["name"],
                "size_gb": size_gb,
                "size_str": f"{size_gb:.1f}GB" if size_gb >= 1 else f"{size_gb*1024:.0f}MB",
            })
        models.sort(key=lambda x: x["size_gb"])
        return models
    except Exception as e:
        print(f"⚠️  Could not query Ollama API: {e}")
        try:
            result = subprocess.run(
                ["ollama", "list"], capture_output=True, text=True, check=True
            )
            models = []
            for line in result.stdout.splitlines()[1:]:
                parts = line.split()
                if len(parts) < 3:
                    continue
                name = parts[0]
                size_idx = 2
                try:
                    size_val = float(parts[size_idx])
                    unit = parts[size_idx + 1] if size_idx + 1 < len(parts) else "GB"
                    size_gb = size_val if "GB" in unit else size_val / 1024
                    if max_gb is not None and size_gb > max_gb:
                        continue
                    models.append({
                        "name": name,
                        "size_gb": size_gb,
                        "size_str": f"{size_gb:.1f}GB" if size_gb >= 1 else f"{size_gb*1024:.0f}MB",
                    })
                except (ValueError, IndexError):
                    continue
            models.sort(key=lambda x: x["size_gb"])
            return models
        except Exception as e2:
            print(f"⚠️  Ollama list also failed: {e2}")
            return []


# ============================================================
# TTS (macOS say command, with pyttsx3 fallback)
# ============================================================
class MacSayTTS:
    def __init__(self, voice=None, rate=185):
        self.voice = voice
        self.rate = rate
        self._proc = None

    def speak(self, text):
        cmd = ["say", "-r", str(self.rate)]
        if self.voice:
            cmd += ["-v", self.voice]
        cmd.append(text)
        try:
            self._proc = subprocess.Popen(cmd)
            self._proc.wait()
        except Exception as e:
            print(f"⚠️  say failed: {e}")

    def stop(self):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


def list_mac_voices():
    try:
        result = subprocess.run(
            ["say", "-v", "?"], capture_output=True, text=True, check=True
        )
        names = []
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts:
                names.append(parts[0])
        return names
    except Exception:
        return []


def init_tts(preferred_voice=None):
    if IS_MACOS:
        available = list_mac_voices()
        chosen = preferred_voice
        if not chosen or chosen not in available:
            for pref in PREFERRED_VOICES:
                for name in available:
                    if pref.lower() == name.lower() or pref.lower() in name.lower():
                        chosen = name
                        break
                if chosen:
                    break
        return MacSayTTS(voice=chosen, rate=185), chosen
    else:
        # pyttsx3 fallback for non-Mac
        try:
            import pyttsx3
            engine = pyttsx3.init()
            engine.setProperty("rate", 175)

            class PyttsxWrapper:
                def speak(self, text):
                    engine.say(text)
                    engine.runAndWait()
                def stop(self):
                    engine.stop()
            return PyttsxWrapper(), "default"
        except Exception as e:
            print(f"⚠️  TTS init failed: {e}")
            return None, None


def strip_for_speech(text):
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"^\s*\|.*\|\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\|?[-:\s|]+\|?\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"^#+\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"_([^_]+)_", r"\1", text)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[^\x00-\x7F]+", " ", text)
    text = re.sub(r"\n{2,}", ". ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


# ============================================================
# DOCUMENT LOADING + ROUTING
# ============================================================
def load_documents_concat(path):
    """Load single file or directory of files into one big string."""
    p = Path(path)
    if not p.exists():
        return None
    contents = []
    if p.is_file():
        contents.append(f"--- FILE: {p.name} ---\n{p.read_text(encoding='utf-8')}")
    else:
        files = sorted(list(p.glob("*.txt")) + list(p.glob("*.md")))
        for f in files:
            try:
                contents.append(f"--- FILE: {f.name} ---\n{f.read_text(encoding='utf-8')}")
            except Exception:
                pass
    return "\n\n".join(contents) if contents else None


def build_routing_manifest(directory):
    d = Path(directory)
    if not d.is_dir():
        return {}
    files = sorted(list(d.glob("*.txt")) + list(d.glob("*.md")))
    manifest = {}
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue
        m = re.search(
            r"^##\s+ROUTING(?:\s+DESCRIPTION)?\s*\n+(.+?)(?=\n##|\Z)",
            text, re.MULTILINE | re.DOTALL,
        )
        if m:
            description = m.group(1).strip().split("\n")[0]
        else:
            description = ""
            for line in text.splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    description = line[:200]
                    break
            if not description:
                description = f"Document about {f.stem}"
        manifest[f.name] = {"path": f, "description": description}
    return manifest


def route_query(llm, query, manifest, history):
    if not manifest:
        return None
    manifest_str = "\n".join(
        f"- {n}: {info['description']}" for n, info in manifest.items()
    )
    history_context = ""
    if history:
        recent = history[-4:]
        lines = []
        for role, content in recent:
            label = "User" if role == "human" else "Assistant"
            lines.append(f"{label}: {content[:150]}")
        history_context = "Recent:\n" + "\n".join(lines) + "\n\n"
    prompt = ROUTER_PROMPT_TEMPLATE.format(
        manifest=manifest_str,
        history_context=history_context,
        query=query,
    )
    try:
        resp = llm.invoke(prompt)
        choice = resp.content.strip().split("\n")[0].strip().rstrip(".,!?;:")
        if choice.upper() == "NONE":
            return None
        if choice in manifest:
            return choice
        for name in manifest:
            if name.lower() in choice.lower() or choice.lower() in name.lower():
                return name
        return None
    except Exception as e:
        print(f"Router error: {e}")
        return None


# ============================================================
# SUMMARY DOC: per-folder rich topic index
# ============================================================
# Strategy:
#   - Look for SUMMARY.md in the folder. If present, use as-is.
#   - Otherwise, generate one entry per .md/.txt SOP via an LLM call,
#     concatenate, write to disk, and use.
# The summary doc is the FIRST thing the per-query router sees. It
# replaces the one-line ROUTING descriptions with multi-sentence
# topic+key-fact summaries that route much more accurately.

SUMMARY_FILENAME = "SUMMARY.md"


def _generate_one_summary(llm, filename: str, content: str) -> str:
    """Generate a 2-4 sentence summary for a single document."""
    prompt = SUMMARY_GEN_PROMPT_TEMPLATE.format(
        filename=filename, content=content
    )
    try:
        resp = llm.invoke(prompt)
        text = resp.content.strip()
        # Clean: collapse whitespace, strip any markdown the model added.
        text = re.sub(r"\s+", " ", text)
        text = re.sub(r"^[#*\-]+\s*", "", text)
        return text
    except Exception as e:
        print(f"Summary generation error for {filename}: {e}")
        return f"Document: {filename} (summary generation failed)"


def ensure_summary_doc(directory, manifest, llm) -> dict:
    """
    Return {filename: summary_text, ...} for each document.

    Behavior:
      1. If `<directory>/SUMMARY.md` exists, parse it and return.
      2. Otherwise, generate summaries via LLM, write SUMMARY.md, return.

    SUMMARY.md format (one block per file):
        ## faq.md
        Sentences about what faq.md covers.

        ## operations.md
        Sentences about what operations.md covers.

    The function never raises — on failure it falls back to the
    one-line descriptions already in `manifest` so routing still works.
    """
    d = Path(directory)
    summary_path = d / SUMMARY_FILENAME
    summaries = {}

    # Try to read an existing SUMMARY.md
    if summary_path.exists():
        try:
            text = summary_path.read_text(encoding="utf-8")
            blocks = re.split(r"^##\s+", text, flags=re.MULTILINE)
            for block in blocks:
                block = block.strip()
                if not block:
                    continue
                lines = block.split("\n", 1)
                filename = lines[0].strip()
                body = lines[1].strip() if len(lines) > 1 else ""
                if filename in manifest and body:
                    summaries[filename] = body
        except Exception as e:
            print(f"SUMMARY.md parse error: {e}")

    # Fill in any missing entries by generating them
    missing = [name for name in manifest if name not in summaries]
    if missing:
        for name in missing:
            try:
                content = manifest[name]["path"].read_text(encoding="utf-8")
                summaries[name] = _generate_one_summary(llm, name, content)
            except Exception as e:
                print(f"Generation failed for {name}: {e}")
                # Fallback: use the one-line description from manifest
                summaries[name] = manifest[name].get(
                    "description", f"Document: {name}"
                )

        # Persist for next session
        try:
            lines = []
            for name in sorted(summaries.keys()):
                lines.append(f"## {name}")
                lines.append(summaries[name])
                lines.append("")
            summary_path.write_text("\n".join(lines), encoding="utf-8")
        except Exception as e:
            print(f"Could not write SUMMARY.md: {e}")

    return summaries


def route_via_summary(llm, query, summaries, history):
    """
    Pick a doc by feeding the summary text (not one-line descriptions)
    to the LLM. Returns a filename or None.
    """
    if not summaries:
        return None
    summaries_str = "\n\n".join(
        f"## {name}\n{text}" for name, text in summaries.items()
    )
    history_context = ""
    if history:
        recent = history[-4:]
        lines = []
        for role, content in recent:
            label = "User" if role == "human" else "Assistant"
            lines.append(f"{label}: {content[:150]}")
        history_context = "Recent:\n" + "\n".join(lines) + "\n\n"
    prompt = SUMMARY_ROUTER_PROMPT_TEMPLATE.format(
        summaries=summaries_str,
        history_context=history_context,
        query=query,
    )
    try:
        resp = llm.invoke(prompt)
        choice = resp.content.strip().split("\n")[0].strip().rstrip(".,!?;:'\"")
        # Strip leading "Filename:" or "**" if model added prefix
        choice = re.sub(r"^(filename|answer)\s*:\s*", "", choice, flags=re.IGNORECASE)
        choice = choice.strip("*`'\" ")
        if not choice or choice.upper() == "NONE":
            return None
        if choice in summaries:
            return choice
        # Fuzzy match: model returned 'faq' instead of 'faq.md'
        for name in summaries:
            if name.lower() == choice.lower():
                return name
            if name.lower().split(".")[0] == choice.lower():
                return name
        return None
    except Exception as e:
        print(f"Summary router error: {e}")
        return None


def contains_wake_word(text, wake=WAKE_WORD):
    if not text:
        return False, ""
    if wake in text:
        return True, text.split(wake, 1)[1].strip()
    words = text.split()
    wake_words = wake.split()
    n = len(wake_words)
    for i in range(len(words) - n + 1):
        window = " ".join(words[i : i + n])
        score = SequenceMatcher(None, window, wake).ratio()
        if score >= WAKE_WORD_THRESHOLD:
            return True, " ".join(words[i + n :]).strip()
    return False, ""


# ============================================================
# GUI APPLICATION
# ============================================================
class VoiceAssistantApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Nemotron Voice Assistant")
        self.root.geometry("900x700")

        # State
        self.llm = None
        self.tts = None
        self.recognizer = sr.Recognizer()
        self.recognizer.pause_threshold = PAUSE_THRESHOLD
        self.recognizer.energy_threshold = ENERGY_THRESHOLD
        self.recognizer.dynamic_energy_threshold = False  # locked; auto-adjust drifts up
        self.recognizer.non_speaking_duration = 0.5  # how much silence to allow inside a phrase
        self.history = []
        self.routing_manifest = None
        self.routing_summaries = {}
        self.static_docs = None
        self.current_doc_name = None
        self.current_doc_content = None
        self.is_listening = False
        self.listen_thread = None
        self.stop_listening_flag = threading.Event()
        self.message_queue = queue.Queue()

        # Session log — full record of every exchange for export
        self.session_log = []
        self.session_started_at = datetime.now().isoformat()
        self.current_model_name = None
        self.current_mode = "Plain"
        self.current_doc_path = None

        # Pending email draft state — used for the confirmation flow
        # When non-None, next user message is interpreted as confirm/edit/cancel
        self.pending_draft = None

        self._build_ui()
        self._load_models()
        self._init_tts()

        # Show where transcripts will save
        save_folder = get_save_folder()
        self._add_system_msg(f"Transcripts auto-save to: {save_folder}")

        # Process messages from background threads
        self.root.after(100, self._process_queue)

    # -------- UI Construction --------
    def _build_ui(self):
        # Top frame: model and mode controls
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="Model:").grid(row=0, column=0, sticky="w", padx=(0, 5))
        self.model_var = tk.StringVar()
        self.model_combo = ttk.Combobox(top, textvariable=self.model_var, width=35, state="readonly")
        self.model_combo.grid(row=0, column=1, padx=(0, 5))
        self.model_combo.bind("<<ComboboxSelected>>", lambda e: self._on_model_change())

        ttk.Button(top, text="↻", width=3, command=self._load_models).grid(row=0, column=2, padx=(0, 5))

        # Filter checkbox — limit model list to small models, or show all
        self.filter_small_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="≤5GB only", variable=self.filter_small_var,
                        command=self._load_models).grid(row=0, column=3, padx=(0, 10))

        ttk.Label(top, text="Mode:").grid(row=0, column=4, sticky="w", padx=(0, 5))
        self.mode_var = tk.StringVar(value="Plain")
        mode_combo = ttk.Combobox(top, textvariable=self.mode_var, width=12, state="readonly",
                                    values=["Plain", "Single Doc", "Routing Folder"])
        mode_combo.grid(row=0, column=5, padx=(0, 10))
        mode_combo.bind("<<ComboboxSelected>>", lambda e: self._on_mode_change())

        ttk.Button(top, text="📁 Browse...", command=self._browse_doc_path).grid(row=0, column=6)

        # Doc path display
        path_frame = ttk.Frame(self.root, padding=(10, 0, 10, 5))
        path_frame.pack(fill="x")
        ttk.Label(path_frame, text="Docs:").pack(side="left", padx=(0, 5))
        self.path_var = tk.StringVar(value="(none)")
        ttk.Label(path_frame, textvariable=self.path_var, foreground="#666").pack(side="left", fill="x", expand=True)

        # Voice + wake word controls
        voice_frame = ttk.Frame(self.root, padding=(10, 0, 10, 5))
        voice_frame.pack(fill="x")
        ttk.Label(voice_frame, text="Voice:").pack(side="left", padx=(0, 5))
        self.voice_var = tk.StringVar()
        self.voice_combo = ttk.Combobox(voice_frame, textvariable=self.voice_var, width=15, state="readonly")
        self.voice_combo.pack(side="left", padx=(0, 15))
        if IS_MACOS:
            voices = list_mac_voices()
            self.voice_combo["values"] = voices
            for pref in PREFERRED_VOICES:
                if pref in voices:
                    self.voice_var.set(pref)
                    break
        self.voice_combo.bind("<<ComboboxSelected>>", lambda e: self._init_tts())

        self.wake_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(voice_frame, text=f"Use wake word: '{WAKE_WORD}'",
                        variable=self.wake_var).pack(side="left", padx=(0, 15))

        # Tools toggle — enables email/calendar/reminders/etc. via macOS apps
        self.tools_var = tk.BooleanVar(value=False)
        tools_cb = ttk.Checkbutton(
            voice_frame,
            text="🛠 Personal tools (mail, calendar, reminders)",
            variable=self.tools_var,
        )
        tools_cb.pack(side="left")
        if not TOOLS_AVAILABLE:
            tools_cb.configure(state="disabled")
            ttk.Label(voice_frame, text="(assistant_tools.py not found)",
                     foreground="#888").pack(side="left", padx=(5, 0))
        else:
            # Inbox enable button — disabled by default to protect against
            # huge-mailbox AppleScript timeouts. User clicks to test + enable.
            self.inbox_btn = ttk.Button(
                voice_frame,
                text="📬 Inbox: OFF",
                width=14,
                command=self._toggle_inbox,
            )
            self.inbox_btn.pack(side="left", padx=(15, 0))

        # Main conversation area
        conv_frame = ttk.Frame(self.root, padding=10)
        conv_frame.pack(fill="both", expand=True)
        self.conv_text = tk.Text(conv_frame, wrap="word", state="disabled",
                                  font=("Helvetica", 12), padx=10, pady=10,
                                  background="#f8f8f8")
        scrollbar = ttk.Scrollbar(conv_frame, command=self.conv_text.yview)
        self.conv_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.conv_text.pack(side="left", fill="both", expand=True)

        # Tags for styling messages
        self.conv_text.tag_configure("user", foreground="#0066cc", font=("Helvetica", 12, "bold"))
        self.conv_text.tag_configure("assistant", foreground="#000000", font=("Helvetica", 12))
        self.conv_text.tag_configure("system", foreground="#888888", font=("Helvetica", 10, "italic"))
        self.conv_text.tag_configure("route", foreground="#ff8800", font=("Helvetica", 10, "italic"))

        # Input area
        input_frame = ttk.Frame(self.root, padding=10)
        input_frame.pack(fill="x")

        self.input_entry = ttk.Entry(input_frame, font=("Helvetica", 12))
        self.input_entry.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.input_entry.bind("<Return>", lambda e: self._send_text())
        ttk.Button(input_frame, text="Send", command=self._send_text).pack(side="left", padx=(0, 5))

        self.listen_btn = ttk.Button(input_frame, text="🎤 Start Listening",
                                       command=self._toggle_listening)
        self.listen_btn.pack(side="left", padx=(0, 5))

        ttk.Button(input_frame, text="Clear", command=self._clear_conversation).pack(side="left", padx=(0, 5))
        ttk.Button(input_frame, text="💾 Export", command=self._export_menu).pack(side="left", padx=(0, 5))
        ttk.Button(input_frame, text="📂 Save folder...", command=self._choose_save_folder).pack(side="left")

        # Status bar
        self.status_var = tk.StringVar(value="Ready")
        status = ttk.Label(self.root, textvariable=self.status_var, relief="sunken",
                          anchor="w", padding=(10, 5))
        status.pack(fill="x", side="bottom")

    # -------- Model Management --------
    def _load_models(self):
        self.status_var.set("Querying Ollama...")
        self.root.update()
        max_gb = 5.0 if self.filter_small_var.get() else None
        models = get_ollama_models(max_gb=max_gb)
        if not models:
            messagebox.showerror(
                "No models",
                "Couldn't find any Ollama models. Is Ollama running?\n\n"
                "Try `ollama list` in a terminal to confirm.",
            )
            self.status_var.set("No models found")
            return

        # Build labels with [cloud] marker for cloud models so the user can see them
        labels = []
        self._model_map = {}
        for m in models:
            is_cloud = any(marker in m["name"].lower() for marker in CLOUD_MODEL_MARKERS)
            label = f"{m['name']} ({m['size_str']})"
            if is_cloud:
                label += " [cloud]"
            labels.append(label)
            self._model_map[label] = m["name"]

        self.model_combo["values"] = labels

        # Preserve current selection if it's still in the list
        current = self.model_var.get()
        if current and current in labels:
            pass  # keep what was selected
        else:
            # First boot: pick the preferred default model
            default_label = self._pick_default_label(labels, models)
            if default_label:
                self.model_var.set(default_label)
                self._on_model_change()

        filter_note = " (≤5GB)" if self.filter_small_var.get() else ""
        self.status_var.set(f"Found {len(models)} models{filter_note}")

    def _pick_default_label(self, labels, models):
        """Pick the best default model from preferences, skipping cloud models."""
        # Filter out cloud models from auto-selection candidates
        local_models = [
            (label, m) for label, m in zip(labels, models)
            if not any(marker in m["name"].lower() for marker in CLOUD_MODEL_MARKERS)
        ]
        if not local_models:
            return labels[0] if labels else None

        # Try each preference in order
        for pref in DEFAULT_MODEL_PREFERENCES:
            for label, m in local_models:
                if pref.lower() == m["name"].lower() or pref.lower() in m["name"].lower():
                    return label

        # No preference matched — return first non-cloud model
        return local_models[0][0]

    def _on_model_change(self):
        label = self.model_var.get()
        if not label:
            return
        # Strip [cloud] suffix and parse name
        clean_label = label.replace(" [cloud]", "")
        model_name = self._model_map.get(label) or self._model_map.get(clean_label)
        if not model_name:
            model_name = clean_label.split(" (")[0]

        # If switching from one working model to another with conversation in progress,
        # ask whether to clear history. This keeps tests clean.
        is_switching = (
            self.current_model_name is not None
            and self.current_model_name != model_name
            and len(self.history) > 0
        )
        clear_history = False
        if is_switching:
            choice = messagebox.askyesnocancel(
                "Switching model",
                f"Switch from {self.current_model_name} to {model_name}?\n\n"
                f"Yes = Clear conversation (recommended for testing)\n"
                f"No = Keep conversation history (continues mid-chat)\n"
                f"Cancel = Don't switch",
            )
            if choice is None:
                # Restore the previous selection and bail
                for label_check, name in self._model_map.items():
                    if name == self.current_model_name:
                        self.model_var.set(label_check)
                        break
                return
            clear_history = choice  # True = clear, False = keep

        self.status_var.set(f"Loading {model_name}...")
        self.root.update()
        try:
            self.llm = ChatOllama(model=model_name, temperature=0.7, num_ctx=8192)
            self.llm.invoke("hi")
            self.current_model_name = model_name
            self.status_var.set(f"Model ready: {model_name}")

            if clear_history:
                # Auto-save the transcript before clearing so the comparison
                # data isn't lost
                saved_path = self._auto_save_json()
                self.history.clear()
                self.session_log.clear()
                self.session_started_at = datetime.now().isoformat()
                self.current_doc_name = None
                self.current_doc_content = None
                if saved_path:
                    self._add_system_msg(f"Auto-saved → {saved_path.name}")
                self._add_system_msg(f"Switched to {model_name} — conversation cleared")
            else:
                self._add_system_msg(f"Switched to {model_name}")
        except Exception as e:
            messagebox.showerror(
                "Model load failed",
                f"Could not load {model_name}:\n{e}\n\n"
                "If this is a cloud model, it may require authentication. "
                "Try selecting a local model instead.",
            )
            self.status_var.set("Model load failed")

    # -------- Mode Management --------
    def _on_mode_change(self):
        mode = self.mode_var.get()
        self.current_mode = mode
        if mode == "Plain":
            self.path_var.set("(none — answering from training data)")
            self.routing_manifest = None
            self.routing_summaries = {}
            self.static_docs = None
            self.current_doc_path = None
        elif mode in ("Single Doc", "Routing Folder"):
            self._browse_doc_path()

    def _browse_doc_path(self):
        mode = self.mode_var.get()
        if mode == "Single Doc":
            path = filedialog.askopenfilename(
                title="Select document",
                filetypes=[("Markdown/Text", "*.md *.txt"), ("All files", "*.*")],
            )
            if path:
                self.static_docs = load_documents_concat(path)
                self.routing_manifest = None
                self.routing_summaries = {}
                self.current_doc_path = path
                self.path_var.set(path)
                self._add_system_msg(f"Loaded: {Path(path).name}")
        elif mode == "Routing Folder":
            path = filedialog.askdirectory(title="Select folder of documents")
            if path:
                self.routing_manifest = build_routing_manifest(path)
                self.static_docs = None
                self.current_doc_path = path

                # Build / load the rich SUMMARY.md (key step for per-query routing)
                self._add_system_msg("Loading document summaries...")
                try:
                    self.routing_summaries = ensure_summary_doc(
                        path, self.routing_manifest, self.llm
                    )
                except Exception as e:
                    self._add_system_msg(f"Summary generation failed: {e}")
                    self.routing_summaries = {}

                self.path_var.set(f"{path} ({len(self.routing_manifest)} docs)")
                doc_list = ", ".join(self.routing_manifest.keys())
                self._add_system_msg(f"Routing across: {doc_list}")
                if self.routing_summaries:
                    self._add_system_msg(
                        f"Summary ready ({len(self.routing_summaries)} entries)"
                    )
        else:
            messagebox.showinfo("Plain mode", "Switch to 'Single Doc' or 'Routing Folder' first.")

    # -------- TTS --------
    def _init_tts(self):
        preferred = self.voice_var.get() if self.voice_var.get() else None
        self.tts, voice_used = init_tts(preferred_voice=preferred)
        if voice_used and not self.voice_var.get():
            self.voice_var.set(voice_used)

    def _speak_async(self, text):
        """Speak in a thread so GUI doesn't freeze."""
        def run():
            clean = strip_for_speech(text)
            if clean and self.tts:
                self.tts.speak(clean)
                # Give the audio pipeline a beat to settle before mic reopens
                time.sleep(POST_SPEECH_DELAY)
        threading.Thread(target=run, daemon=True).start()

    # -------- Conversation Display --------
    def _add_user_msg(self, text):
        self._append(f"You: ", "user")
        self._append(f"{text}\n\n", "assistant")

    def _add_assistant_msg(self, text):
        self._append(f"Assistant: ", "user")
        self._append(f"{text}\n\n", "assistant")

    def _add_system_msg(self, text):
        self._append(f"— {text}\n", "system")

    def _add_route_msg(self, text):
        self._append(f"  → {text}\n", "route")

    def _append(self, text, tag):
        self.conv_text.configure(state="normal")
        self.conv_text.insert("end", text, tag)
        self.conv_text.configure(state="disabled")
        self.conv_text.see("end")

    def _clear_conversation(self):
        if self.session_log:
            confirm = messagebox.askyesnocancel(
                "Clear conversation",
                f"You have {len(self.session_log)} exchanges in this session.\n\n"
                f"Yes = Auto-save then clear (saves to your save folder)\n"
                f"No = Clear without saving (data is lost)\n"
                f"Cancel = Don't clear",
            )
            if confirm is None:
                return
            if confirm is True:
                saved_path = self._auto_save_json()
                if saved_path:
                    self._add_system_msg(f"Auto-saved → {saved_path.name}")

        self.conv_text.configure(state="normal")
        self.conv_text.delete("1.0", "end")
        self.conv_text.configure(state="disabled")
        self.history.clear()
        self.session_log.clear()
        self.session_started_at = datetime.now().isoformat()
        self.current_doc_name = None
        self.current_doc_content = None
        self.pending_draft = None  # discard any in-progress email draft
        self._add_system_msg("Conversation cleared")

    # -------- Export --------
    def _export_menu(self):
        """Show a small popup with format choices."""
        if not self.session_log:
            messagebox.showinfo("Nothing to export", "No exchanges yet in this session.")
            return
        win = tk.Toplevel(self.root)
        win.title("Export transcript")
        win.geometry("320x180")
        win.transient(self.root)
        win.grab_set()

        ttk.Label(win, text=f"{len(self.session_log)} exchanges to export",
                  font=("Helvetica", 11, "bold")).pack(pady=(15, 10))

        ttk.Button(win, text="📄 JSON (full data + metadata)",
                  command=lambda: [win.destroy(), self._export_json()]).pack(fill="x", padx=20, pady=3)
        ttk.Button(win, text="📝 Plain text (readable transcript)",
                  command=lambda: [win.destroy(), self._export_txt()]).pack(fill="x", padx=20, pady=3)
        ttk.Button(win, text="📊 CSV (rows for spreadsheet)",
                  command=lambda: [win.destroy(), self._export_csv()]).pack(fill="x", padx=20, pady=3)
        ttk.Button(win, text="Cancel", command=win.destroy).pack(pady=(10, 5))

    def _default_filename(self, ext):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        model_slug = (self.current_model_name or "unknown").replace(":", "-").replace("/", "-")
        return f"transcript_{model_slug}_{ts}.{ext}"

    def _auto_save_json(self):
        """Save transcript to the configured folder without prompting. Returns path or None."""
        if not self.session_log:
            return None
        folder = get_save_folder()
        path = folder / self._default_filename("json")
        payload = {
            "session_started_at": self.session_started_at,
            "exported_at": datetime.now().isoformat(),
            "model": self.current_model_name,
            "mode": self.current_mode,
            "doc_path": self.current_doc_path,
            "exchange_count": len(self.session_log),
            "exchanges": self.session_log,
        }
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
            return path
        except Exception as e:
            messagebox.showerror("Auto-save failed", f"Could not save transcript:\n{e}")
            return None

    def _choose_save_folder(self):
        """Let user pick a new default save folder."""
        current = get_save_folder()
        path = filedialog.askdirectory(
            title="Choose folder for auto-saved transcripts",
            initialdir=str(current),
        )
        if path:
            set_save_folder(path)
            self._add_system_msg(f"Save folder set: {path}")

    def _export_json(self):
        """Manual export with file dialog (Save As...). Returns True if saved."""
        path = filedialog.asksaveasfilename(
            title="Save transcript as JSON",
            defaultextension=".json",
            initialfile=self._default_filename("json"),
            initialdir=str(get_save_folder()),
            filetypes=[("JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return False
        payload = {
            "session_started_at": self.session_started_at,
            "exported_at": datetime.now().isoformat(),
            "model": self.current_model_name,
            "mode": self.current_mode,
            "doc_path": self.current_doc_path,
            "exchange_count": len(self.session_log),
            "exchanges": self.session_log,
        }
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
            self._add_system_msg(f"Exported {len(self.session_log)} exchanges → {Path(path).name}")
            return True
        except Exception as e:
            messagebox.showerror("Export failed", str(e))
            return False

    def _export_txt(self):
        """Human-readable plain text transcript."""
        path = filedialog.asksaveasfilename(
            title="Save transcript as text",
            defaultextension=".txt",
            initialfile=self._default_filename("txt"),
            initialdir=str(get_save_folder()),
            filetypes=[("Text", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return False
        try:
            lines = []
            lines.append(f"Voice Assistant Transcript")
            lines.append(f"=" * 50)
            lines.append(f"Session started: {self.session_started_at}")
            lines.append(f"Exported: {datetime.now().isoformat()}")
            lines.append(f"Model: {self.current_model_name}")
            lines.append(f"Mode: {self.current_mode}")
            if self.current_doc_path:
                lines.append(f"Docs: {self.current_doc_path}")
            lines.append(f"Exchanges: {len(self.session_log)}")
            lines.append(f"=" * 50)
            lines.append("")
            for i, ex in enumerate(self.session_log, 1):
                lines.append(f"[{i}] {ex.get('timestamp', '')}")
                if ex.get("routed_doc"):
                    lines.append(f"  → routed to: {ex['routed_doc']}")
                chain = ex.get("routed_doc_chain")
                if chain and len(chain) > 1:
                    # Show the chain only when there was actual fallback,
                    # i.e. more than one doc was checked.
                    chain_str = " → ".join(
                        f"{c['doc']}{'✓' if c.get('hit') else '✗'}" for c in chain
                    )
                    lines.append(f"  → fallback chain: {chain_str}")
                if ex.get("response_time_ms"):
                    lines.append(f"  → response time: {ex['response_time_ms']}ms")
                lines.append(f"  USER: {ex.get('user_query', '')}")
                if "error" in ex:
                    lines.append(f"  ERROR: {ex['error']}")
                else:
                    lines.append(f"  ASSISTANT: {ex.get('assistant_reply', '')}")
                lines.append("")
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            self._add_system_msg(f"Exported → {Path(path).name}")
            return True
        except Exception as e:
            messagebox.showerror("Export failed", str(e))
            return False

    def _export_csv(self):
        """CSV for analysis in spreadsheets."""
        import csv
        path = filedialog.asksaveasfilename(
            title="Save transcript as CSV",
            defaultextension=".csv",
            initialfile=self._default_filename("csv"),
            initialdir=str(get_save_folder()),
            filetypes=[("CSV", "*.csv"), ("All files", "*.*")],
        )
        if not path:
            return False
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                fieldnames = [
                    "timestamp", "model", "mode", "input_method", "routed_doc",
                    "user_query", "assistant_reply", "response_time_ms", "error",
                ]
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                for ex in self.session_log:
                    writer.writerow(ex)
            self._add_system_msg(f"Exported → {Path(path).name}")
            return True
        except Exception as e:
            messagebox.showerror("Export failed", str(e))
            return False

    # -------- Query Handling --------
    def _send_text(self):
        query = self.input_entry.get().strip()
        if not query:
            return
        self.input_entry.delete(0, "end")
        self._handle_query(query)

    def _handle_query(self, query):
        if not self.llm:
            messagebox.showwarning("No model", "Select a model first.")
            return
        self._add_user_msg(query)
        self.status_var.set("Thinking...")
        # Run LLM in background thread
        threading.Thread(target=self._process_query_thread, args=(query,), daemon=True).start()

    def _process_query_thread(self, query):
        try:
            timestamp = datetime.now().isoformat()
            routed_doc = None
            tool_used = None
            input_method = "voice" if self.is_listening else "text"

            # ===== PENDING EMAIL DRAFT — confirmation flow =====
            # If there's a pending draft, interpret this query as confirm/edit/cancel
            if self.pending_draft is not None and TOOLS_AVAILABLE:
                action = assistant_tools.classify_confirmation(query)
                self.message_queue.put(("route", f"📧 Email confirmation: {action}"))

                if action == "confirm":
                    # Send the draft
                    draft = self.pending_draft
                    result = assistant_tools.send_drafted_email(
                        to=draft["to"],
                        subject=draft["subject"],
                        body=draft["body"],
                    )
                    reply = result["message"]
                    self.pending_draft = None
                    tool_used = "send_drafted_email"
                elif action == "cancel":
                    reply = "Cancelled. The email was not sent."
                    self.pending_draft = None
                    tool_used = "cancel_draft"
                else:  # edit
                    # Apply the edit instruction
                    updated = assistant_tools.apply_edit_to_draft(
                        self.llm, self.pending_draft, query,
                    )
                    self.pending_draft = {
                        "to": updated["to"],
                        "subject": updated["subject"],
                        "body": updated["body"],
                    }
                    reply = updated["message"]
                    tool_used = "edit_draft"

                self.history.append(("human", query))
                self.history.append(("ai", reply))
                if len(self.history) > MAX_HISTORY_TURNS * 2:
                    self.history = self.history[-MAX_HISTORY_TURNS * 2:]

                self.session_log.append({
                    "timestamp": timestamp,
                    "input_method": input_method,
                    "model": self.current_model_name,
                    "mode": self.current_mode,
                    "tool_used": tool_used,
                    "user_query": query,
                    "assistant_reply": reply,
                })

                self.message_queue.put(("reply", reply))
                return

            # ===== TOOL ROUTING =====
            # If tools are enabled, try to route to a tool first
            if self.tools_var.get() and TOOLS_AVAILABLE:
                tool_decision = assistant_tools.route_to_tool(self.llm, query)
                if tool_decision:
                    tool_name = tool_decision["tool"]
                    tool_args = tool_decision["args"]
                    self.message_queue.put(("route", f"🛠 Tool: {tool_name}({tool_args})"))
                    tool_used = tool_name

                    t_start = time.time()
                    tool_result = assistant_tools.execute_tool(tool_name, tool_args)
                    elapsed_ms = int((time.time() - t_start) * 1000)

                    # If this is an email draft, save the pending state
                    if tool_name == "send_email" and tool_result.get("is_draft"):
                        self.pending_draft = {
                            "to": tool_result["to"],
                            "subject": tool_result["subject"],
                            "body": tool_result["body"],
                        }

                    reply = assistant_tools.format_tool_result_for_speech(tool_name, tool_result)

                    self.history.append(("human", query))
                    self.history.append(("ai", reply))
                    if len(self.history) > MAX_HISTORY_TURNS * 2:
                        self.history = self.history[-MAX_HISTORY_TURNS * 2:]

                    self.session_log.append({
                        "timestamp": timestamp,
                        "input_method": input_method,
                        "model": self.current_model_name,
                        "mode": self.current_mode,
                        "tool_used": tool_name,
                        "tool_args": tool_args,
                        "tool_success": tool_result.get("success"),
                        "user_query": query,
                        "assistant_reply": reply,
                        "response_time_ms": elapsed_ms,
                    })

                    self.message_queue.put(("reply", reply))
                    return

            # ===== DOC ROUTING / NORMAL Q&A =====
            # In Routing Folder mode, the new flow is:
            #   1. Ask LLM (with SUMMARY.md) which doc has the answer.
            #   2. If pick is a real doc, load it and answer (loose prompt).
            #   3. If pick is NONE and faq.md exists, use faq.md as safety net.
            #   4. If pick is faq.md directly, no extra safety-net step needed.
            #   5. If nothing yields anything, honest "not covered."
            # We log the summary check + the final content doc so the chain
            # is auditable in the transcript.
            routed_doc_chain = []
            elapsed_ms = 0
            reply = None

            if self.routing_manifest:
                all_docs = list(self.routing_manifest.keys())
                faq_name = next(
                    (n for n in all_docs if n.lower() in ("faq.md", "faq.txt", "faq")),
                    None,
                )

                # Step 1: summary lookup
                t_start = time.time()
                if self.routing_summaries:
                    chosen = route_via_summary(
                        self.llm, query, self.routing_summaries, self.history
                    )
                else:
                    # SUMMARY.md couldn't be built — fall back to old router
                    chosen = route_query(
                        self.llm, query, self.routing_manifest, self.history
                    )
                summary_elapsed = int((time.time() - t_start) * 1000)
                routed_doc_chain.append({
                    "doc": SUMMARY_FILENAME,
                    "picked": chosen,
                    "ms": summary_elapsed,
                })

                # Step 2: decide which doc to actually consult
                if chosen and chosen in self.routing_manifest:
                    final_doc = chosen
                    if chosen == faq_name:
                        self.message_queue.put((
                            "route",
                            f"Summary → {chosen} (FAQ direct hit)",
                        ))
                    else:
                        self.message_queue.put((
                            "route", f"Summary → {chosen}"
                        ))
                elif faq_name:
                    # Summary didn't pick a doc; fall back to faq.md
                    final_doc = faq_name
                    self.message_queue.put((
                        "route",
                        f"Summary → NONE, trying {faq_name} as safety net",
                    ))
                else:
                    # No faq.md exists; nothing to consult
                    final_doc = None
                    self.message_queue.put((
                        "route", "Summary → NONE, no FAQ available"
                    ))

                # Step 3: answer from the chosen doc (or honest "not covered")
                if final_doc:
                    info = self.routing_manifest[final_doc]
                    content = info["path"].read_text(encoding="utf-8")
                    doc_block = f"--- FILE: {final_doc} ---\n{content}"
                    system_prompt = BUSINESS_SYSTEM_PROMPT_TEMPLATE.format(
                        documents=doc_block
                    )
                    messages = [("system", system_prompt)]
                    messages.extend(self.history)
                    messages.append(("human", query))

                    t_start = time.time()
                    response = self.llm.invoke(messages)
                    answer_elapsed = int((time.time() - t_start) * 1000)
                    reply = response.content.strip()

                    routed_doc_chain.append({
                        "doc": final_doc,
                        "ms": answer_elapsed,
                    })
                    elapsed_ms = summary_elapsed + answer_elapsed
                    routed_doc = final_doc
                    self.current_doc_name = final_doc
                    self.current_doc_content = content
                else:
                    reply = "That's not covered in the documents."
                    elapsed_ms = summary_elapsed
                    routed_doc = None
                    self.current_doc_name = None
                    self.current_doc_content = None

            else:
                # Plain mode or Single Doc mode — original single-pass behavior
                if self.static_docs:
                    system_prompt = BUSINESS_SYSTEM_PROMPT_TEMPLATE.format(
                        documents=self.static_docs
                    )
                else:
                    system_prompt = DEFAULT_SYSTEM_PROMPT

                messages = [("system", system_prompt)]
                messages.extend(self.history)
                messages.append(("human", query))

                t_start = time.time()
                response = self.llm.invoke(messages)
                elapsed_ms = int((time.time() - t_start) * 1000)
                reply = response.content.strip()

            self.history.append(("human", query))
            self.history.append(("ai", reply))
            if len(self.history) > MAX_HISTORY_TURNS * 2:
                self.history = self.history[-MAX_HISTORY_TURNS * 2:]

            # Record full exchange to session log
            self.session_log.append({
                "timestamp": timestamp,
                "input_method": input_method,
                "model": self.current_model_name,
                "mode": self.current_mode,
                "doc_path": self.current_doc_path,
                "routed_doc": routed_doc,
                "routed_doc_chain": routed_doc_chain or None,
                "user_query": query,
                "assistant_reply": reply,
                "response_time_ms": elapsed_ms,
            })

            self.message_queue.put(("reply", reply))
        except Exception as e:
            self.session_log.append({
                "timestamp": datetime.now().isoformat(),
                "model": self.current_model_name,
                "user_query": query,
                "error": str(e),
            })
            self.message_queue.put(("error", str(e)))

    # -------- Voice Listening --------
    def _toggle_inbox(self):
        """Toggle inbox reading. When turning on, runs a probe to verify Mail responds."""
        if not TOOLS_AVAILABLE:
            return

        if assistant_tools.is_inbox_enabled():
            # Currently on — turn off
            assistant_tools.set_inbox_enabled(False)
            self.inbox_btn.configure(text="📬 Inbox: OFF")
            self._add_system_msg("Inbox reading disabled.")
            return

        # Currently off — try to enable. Run a quick probe first.
        self._add_system_msg("Testing inbox access (this may take up to 60 seconds)...")
        self.status_var.set("Testing Mail.app response...")
        self.root.update()

        # Probe in a thread so the UI doesn't freeze
        def probe():
            try:
                # First: list accounts (fast on responsive Mail)
                accts = assistant_tools.list_mail_accounts()
                if not accts.get("success"):
                    self.message_queue.put((
                        "inbox_probe_result",
                        {
                            "ok": False,
                            "reason": "Mail.app didn't respond when listing accounts. "
                                     "It may still be syncing. Try again later.",
                        },
                    ))
                    return

                accounts = accts.get("accounts", [])
                if not accounts:
                    self.message_queue.put((
                        "inbox_probe_result",
                        {"ok": False, "reason": "No mail accounts found."},
                    ))
                    return

                # Second: enable the flag temporarily and try a small read
                assistant_tools.set_inbox_enabled(True)
                test_result = assistant_tools.read_inbox(
                    count=1, unread_only=False, account_name=accounts[0]
                )
                if test_result.get("success"):
                    self.message_queue.put((
                        "inbox_probe_result",
                        {
                            "ok": True,
                            "accounts": accounts,
                            "msg_count": len(test_result.get("messages", [])),
                        },
                    ))
                else:
                    # Test failed — turn the flag back off
                    assistant_tools.set_inbox_enabled(False)
                    self.message_queue.put((
                        "inbox_probe_result",
                        {
                            "ok": False,
                            "reason": test_result.get("message", "Unknown error"),
                        },
                    ))
            except Exception as e:
                assistant_tools.set_inbox_enabled(False)
                self.message_queue.put((
                    "inbox_probe_result",
                    {"ok": False, "reason": str(e)},
                ))

        threading.Thread(target=probe, daemon=True).start()

    def _toggle_listening(self):
        if self.is_listening:
            self.stop_listening_flag.set()
            self.is_listening = False
            self.listen_btn.configure(text="🎤 Start Listening")
            self.status_var.set("Stopped listening")
        else:
            self.stop_listening_flag.clear()
            self.is_listening = True
            self.listen_btn.configure(text="⏸ Stop Listening")
            self.listen_thread = threading.Thread(target=self._listen_loop, daemon=True)
            self.listen_thread.start()

    def _listen_loop(self):
        while not self.stop_listening_flag.is_set():
            self.message_queue.put(("status", "🎤 Listening..."))
            try:
                with sr.Microphone() as source:
                    audio = self.recognizer.listen(
                        source, timeout=LISTEN_TIMEOUT,
                        phrase_time_limit=PHRASE_TIME_LIMIT,
                    )
            except sr.WaitTimeoutError:
                continue
            except Exception as e:
                self.message_queue.put(("error", f"Mic error: {e}"))
                break

            if self.stop_listening_flag.is_set():
                break

            self.message_queue.put(("status", "Transcribing..."))
            try:
                text = self.recognizer.recognize_google(audio).lower()
            except sr.UnknownValueError:
                continue
            except Exception as e:
                self.message_queue.put(("error", f"STT error: {e}"))
                continue

            if self.wake_var.get():
                matched, query = contains_wake_word(text)
                if not matched:
                    continue
                if not query:
                    self.message_queue.put(("status", "Wake word heard — say your question"))
                    continue
            else:
                query = text

            self.message_queue.put(("query", query))

    # -------- Queue Processor --------
    def _process_queue(self):
        try:
            while True:
                msg_type, content = self.message_queue.get_nowait()
                if msg_type == "status":
                    self.status_var.set(content)
                elif msg_type == "query":
                    self._handle_query(content)
                elif msg_type == "reply":
                    self._add_assistant_msg(content)
                    self.status_var.set("Ready")
                    self._speak_async(content)
                elif msg_type == "route":
                    self._add_route_msg(content)
                elif msg_type == "error":
                    self._add_system_msg(f"Error: {content}")
                    self.status_var.set("Error — see conversation")
                elif msg_type == "inbox_probe_result":
                    if content["ok"]:
                        # Probe succeeded — flag is already on, just update UI
                        self.inbox_btn.configure(text="📬 Inbox: ON")
                        accts = ", ".join(content.get("accounts", []))
                        self._add_system_msg(
                            f"✓ Inbox enabled. Accounts available: {accts}"
                        )
                        self.status_var.set("Inbox ready")
                    else:
                        # Probe failed — flag is already off, just inform user
                        self.inbox_btn.configure(text="📬 Inbox: OFF")
                        self._add_system_msg(
                            f"✗ Inbox not ready: {content['reason']}"
                        )
                        self.status_var.set("Inbox unavailable")
        except queue.Empty:
            pass
        self.root.after(100, self._process_queue)


def main():
    root = tk.Tk()
    app = VoiceAssistantApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
