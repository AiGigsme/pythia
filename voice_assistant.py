"""
Nemotron 3 Voice Assistant — terminal version with diagnostics.

Fixes vs. original:
  - No recursive Streamlit launch (single process, no fighting over the mic)
  - Continuous listen loop, not a one-shot button
  - Real error messages instead of bare except: pass
  - Fuzzy wake word matching (handles "memotron", "nimitron", etc.)
  - Diagnostics on startup so you know mic + STT + LLM all work BEFORE
    you start trying to talk to it
  - TTS runs on main thread (pyttsx3 hates threads)

Run:
    python voice_assistant.py

Optional flags:
    --no-wake          Skip wake word, just listen and respond every time
    --list-mics        Show available microphones and exit
    --mic-index N      Use specific microphone by index
    --offline-stt      Use Vosk instead of Google (requires `pip install vosk`
                       and a model in ./vosk-model/)
"""

import argparse
import platform
import re
import subprocess
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path

import speech_recognition as sr
import pyttsx3
from langchain_ollama import ChatOllama


# ========================= CONFIG =========================
WAKE_WORD = "hey nemotron"
WAKE_WORD_THRESHOLD = 0.65   # fuzzy match threshold — lower = more permissive
MODEL_NAME = "nemotron-3-nano:30b"
LISTEN_TIMEOUT = 8           # seconds to wait for speech to start
PHRASE_TIME_LIMIT = 20       # max seconds of speech per turn
PAUSE_THRESHOLD = 1.5        # seconds of silence before assuming you're done

# Preferred macOS voices in order. Script picks the first one that exists.
# Premium/Enhanced voices first (need to be downloaded via System Settings →
# Accessibility → Spoken Content → Manage Voices), then standard fallbacks.
PREFERRED_VOICES = [
    "Ava",        # Premium — best quality if downloaded
    "Zoe",        # Premium
    "Serena",     # Premium (British)
    "Allison",    # Enhanced
    "Evan",       # Enhanced (male)
    "Tom",        # Enhanced (male)
    "Susan",      # Enhanced
    "Samantha",   # Standard fallback
    "Alex",
    "Karen",
    "Daniel",
    "Moira",
    "Tessa",
]

# System prompt — keeps Nemotron from writing essays for voice
DEFAULT_SYSTEM_PROMPT = (
    "You are a voice assistant. Your responses will be read aloud by a "
    "text-to-speech engine, so follow these rules strictly:\n"
    "- Reply in 1-3 short sentences unless the user explicitly asks for detail.\n"
    "- Never use markdown: no asterisks, headers, bullet points, tables, or code fences.\n"
    "- Never use emoji.\n"
    "- Speak in plain conversational English. Numbers like 'two plus two equals four', "
    "  not '2 + 2 = 4'.\n"
    "- If the user asks a yes/no or factual question, answer first, then stop. "
    "  Do not add caveats or extra context unless asked."
)

# System prompt for business assistant mode with grounding documents
BUSINESS_SYSTEM_PROMPT_TEMPLATE = (
    "You are a business operations voice assistant. You answer questions about "
    "the company's procedures, policies, and operational documents shown below. "
    "Your responses will be read aloud, so follow these rules:\n"
    "- Answer in 1-3 short sentences. Be direct.\n"
    "- Never use markdown, headers, bullets, asterisks, or emoji.\n"
    "- Speak in plain conversational English.\n"
    "- Base your answers on the documents below. If a question is not covered "
    "  in the documents, say 'That's not covered in the operating procedures, "
    "  but...' and then give a brief general answer.\n"
    "- If a question is ambiguous, ask one short clarifying question.\n"
    "- Maintain context from earlier in the conversation.\n"
    "\n"
    "=== COMPANY OPERATING DOCUMENTS ===\n"
    "{documents}\n"
    "=== END OF DOCUMENTS ==="
)

# Router prompt — decides which doc to load for a given query
ROUTER_PROMPT_TEMPLATE = (
    "You are a document router. Given a user question and a list of available "
    "documents with their topics, return ONLY the filename of the single most "
    "relevant document. If no document is relevant, return NONE.\n"
    "\n"
    "Rules:\n"
    "- Return ONLY the filename or NONE. No explanation, no punctuation.\n"
    "- Pick the most specific match.\n"
    "- Consider the conversation context if provided.\n"
    "\n"
    "Available documents:\n"
    "{manifest}\n"
    "\n"
    "{history_context}"
    "User question: {query}\n"
    "\n"
    "Filename:"
)

# Conversation memory — keep last N turns so follow-up questions work
MAX_HISTORY_TURNS = 6  # 6 turns = 12 messages (user + assistant pairs)


# ========================= TTS =========================
IS_MACOS = platform.system() == "Darwin"


class MacSayTTS:
    """Uses macOS `say` command — bulletproof on Mac, no pyttsx3 weirdness."""

    def __init__(self, voice: str | None = None, rate: int = 185):
        self.voice = voice
        self.rate = rate

    def speak(self, text: str):
        cmd = ["say", "-r", str(self.rate)]
        if self.voice:
            cmd += ["-v", self.voice]
        cmd.append(text)
        try:
            subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as e:
            print(f"⚠️  say command failed: {e}")
        except FileNotFoundError:
            print("⚠️  'say' command not found (are you on macOS?)")


class PyttsxTTS:
    """Cross-platform fallback for non-Mac systems."""

    def __init__(self, voice_name: str | None = None, rate: int = 175):
        self.engine = pyttsx3.init()
        voices = self.engine.getProperty("voices")
        chosen = None
        if voice_name:
            for v in voices:
                if voice_name.lower() in v.name.lower():
                    chosen = v
                    break
        if chosen:
            self.engine.setProperty("voice", chosen.id)
        self.engine.setProperty("rate", rate)
        self.engine.setProperty("volume", 1.0)

    def speak(self, text: str):
        try:
            self.engine.say(text)
            self.engine.runAndWait()
            self.engine.stop()
        except Exception as e:
            print(f"⚠️  TTS playback error: {e}")


def list_mac_voices() -> list[str]:
    """Get list of voices available to the `say` command."""
    try:
        result = subprocess.run(
            ["say", "-v", "?"], capture_output=True, text=True, check=True
        )
        # Each line: "VoiceName    en_US    # Sample sentence"
        names = []
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts:
                names.append(parts[0])
        return names
    except Exception:
        return []


def init_tts():
    if IS_MACOS:
        available = list_mac_voices()
        chosen = None
        for pref in PREFERRED_VOICES:
            for name in available:
                if pref.lower() == name.lower() or pref.lower() in name.lower():
                    chosen = name
                    break
            if chosen:
                break

        if chosen:
            print(f"   Using voice: {chosen} (via macOS say)")
        else:
            print("   Using voice: system default (via macOS say)")
        return MacSayTTS(voice=chosen, rate=185)
    else:
        # Linux/Windows fallback
        chosen = None
        try:
            engine = pyttsx3.init()
            voices = engine.getProperty("voices")
            for pref in PREFERRED_VOICES:
                for v in voices:
                    if pref.lower() in v.name.lower():
                        chosen = pref
                        break
                if chosen:
                    break
            print(f"   Using voice: {chosen or 'default'} (via pyttsx3)")
        except Exception as e:
            print(f"   pyttsx3 init failed: {e}")
        return PyttsxTTS(voice_name=chosen)


def strip_for_speech(text: str) -> str:
    """Strip markdown and other TTS-unfriendly formatting."""
    # Remove code fences and inline code
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # Remove markdown tables (rough — drops any line with multiple pipes)
    text = re.sub(r"^\s*\|.*\|\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\|?[-:\s|]+\|?\s*$", "", text, flags=re.MULTILINE)
    # Headers — strip the # marks
    text = re.sub(r"^#+\s*", "", text, flags=re.MULTILINE)
    # Bold/italic — strip the asterisks and underscores
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"_([^_]+)_", r"\1", text)
    # Bullet points
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    # Strip emoji and most non-ASCII symbols (keep basic punctuation)
    text = re.sub(r"[^\x00-\x7F]+", " ", text)
    # Collapse whitespace
    text = re.sub(r"\n{2,}", ". ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def speak(tts, text: str):
    print(f"🤖 Nemotron: {text}")
    clean = strip_for_speech(text)
    if not clean:
        return
    tts.speak(clean)
    time.sleep(0.2)  # let audio device settle before reopening mic


# ========================= STT =========================
def list_microphones():
    print("\nAvailable microphones:")
    for i, name in enumerate(sr.Microphone.list_microphone_names()):
        print(f"  [{i}] {name}")
    print()


def listen(recognizer, mic_index=None, use_offline=False, calibrate=False) -> str | None:
    """Returns transcribed text, or None on failure (with reason printed)."""
    try:
        mic = sr.Microphone(device_index=mic_index)
    except Exception as e:
        print(f"❌ Could not open microphone: {e}")
        return None

    with mic as source:
        print("🎤 Listening...", end=" ", flush=True)
        if calibrate:
            try:
                recognizer.adjust_for_ambient_noise(source, duration=0.4)
            except Exception as e:
                print(f"\n⚠️  Ambient noise calibration failed: {e}")

        try:
            audio = recognizer.listen(
                source,
                timeout=LISTEN_TIMEOUT,
                phrase_time_limit=PHRASE_TIME_LIMIT,
            )
        except sr.WaitTimeoutError:
            print("(silence)")
            return None
        except Exception as e:
            print(f"\n❌ listen() failed: {e}")
            return None

    print("transcribing...", end=" ", flush=True)
    try:
        if use_offline:
            text = recognizer.recognize_vosk(audio).lower()
        else:
            text = recognizer.recognize_google(audio).lower()
        print(f'heard: "{text}"')
        return text
    except sr.UnknownValueError:
        print("(couldn't understand audio)")
        return None
    except sr.RequestError as e:
        print(f"\n❌ Speech recognition service error: {e}")
        print("   (Google STT requires internet. Try --offline-stt with Vosk.)")
        return None
    except FileNotFoundError as e:
        print(f"\n❌ Missing system tool: {e}")
        print("   If 'flac' is missing, run: brew install flac")
        return None
    except Exception as e:
        print(f"\n❌ Unexpected transcription error: {type(e).__name__}: {e}")
        return None


# ========================= WAKE WORD =========================
def contains_wake_word(text: str, wake: str = WAKE_WORD) -> tuple[bool, str]:
    """
    Fuzzy wake word match. Returns (matched, query_after_wake_word).
    Handles common mishearings of 'nemotron'.
    """
    if not text:
        return False, ""

    # Direct match — fast path
    if wake in text:
        query = text.split(wake, 1)[1].strip()
        return True, query

    # Fuzzy match — split text into windows and compare
    words = text.split()
    wake_words = wake.split()
    n = len(wake_words)

    for i in range(len(words) - n + 1):
        window = " ".join(words[i : i + n])
        score = SequenceMatcher(None, window, wake).ratio()
        if score >= WAKE_WORD_THRESHOLD:
            query = " ".join(words[i + n :]).strip()
            print(f"   (fuzzy wake match: '{window}' ~ '{wake}', score={score:.2f})")
            return True, query

    return False, ""


# ========================= LLM =========================
def load_documents(doc_path: str | None, doc_dir: str | None) -> str | None:
    """Load grounding document(s) for business assistant mode (stuff-all mode)."""
    if not doc_path and not doc_dir:
        return None

    contents = []

    if doc_path:
        p = Path(doc_path)
        if not p.exists():
            print(f"❌ Document not found: {doc_path}")
            sys.exit(1)
        try:
            text = p.read_text(encoding="utf-8")
            contents.append(f"--- FILE: {p.name} ---\n{text}")
            print(f"   Loaded {p.name} ({len(text):,} chars)")
        except Exception as e:
            print(f"❌ Failed to read {doc_path}: {e}")
            sys.exit(1)

    if doc_dir:
        d = Path(doc_dir)
        if not d.is_dir():
            print(f"❌ Directory not found: {doc_dir}")
            sys.exit(1)
        files = sorted(list(d.glob("*.txt")) + list(d.glob("*.md")))
        if not files:
            print(f"⚠️  No .txt or .md files in {doc_dir}")
        for f in files:
            try:
                text = f.read_text(encoding="utf-8")
                contents.append(f"--- FILE: {f.name} ---\n{text}")
                print(f"   Loaded {f.name} ({len(text):,} chars)")
            except Exception as e:
                print(f"⚠️  Skipped {f.name}: {e}")

    combined = "\n\n".join(contents)
    approx_tokens = len(combined) // 4
    if approx_tokens > 6000:
        print(f"⚠️  Documents are ~{approx_tokens:,} tokens. May exceed context window.")
        print(f"   Consider switching to --route-dir for routing-based loading.")
    return combined


def build_routing_manifest(route_dir: str) -> dict:
    """
    Scan a directory for documents and build a router manifest.

    Each doc can specify its routing description in two ways:
    1. A '## ROUTING' section at the top with a one-line description
    2. The first paragraph (used if no ROUTING section)

    Filename (without extension) is used as the topic key.
    """
    d = Path(route_dir)
    if not d.is_dir():
        print(f"❌ Routing directory not found: {route_dir}")
        sys.exit(1)

    files = sorted(list(d.glob("*.txt")) + list(d.glob("*.md")))
    if not files:
        print(f"❌ No .txt or .md files in {route_dir}")
        sys.exit(1)

    manifest = {}
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except Exception as e:
            print(f"⚠️  Skipped {f.name}: {e}")
            continue

        # Look for explicit "## ROUTING" or "## ROUTING DESCRIPTION" section
        routing_match = re.search(
            r"^##\s+ROUTING(?:\s+DESCRIPTION)?\s*\n+(.+?)(?=\n##|\Z)",
            text,
            re.MULTILINE | re.DOTALL,
        )
        if routing_match:
            description = routing_match.group(1).strip().split("\n")[0]
        else:
            # Fall back to first non-empty, non-heading line
            description = ""
            for line in text.splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    description = line[:200]
                    break
            if not description:
                description = f"Document about {f.stem}"

        manifest[f.name] = {
            "path": f,
            "description": description,
            "size": len(text),
        }
        print(f"   Registered {f.name}: {description[:80]}...")

    return manifest


def route_query(llm, query: str, manifest: dict, history: list) -> str | None:
    """Use LLM to pick the best document for a query. Returns filename or None."""
    manifest_str = "\n".join(
        f"- {name}: {info['description']}"
        for name, info in manifest.items()
    )

    history_context = ""
    if history:
        # Include last 2 turns for context
        recent = history[-4:]  # 2 user+ai pairs
        history_lines = []
        for role, content in recent:
            label = "User" if role == "human" else "Assistant"
            history_lines.append(f"{label}: {content[:150]}")
        history_context = "Recent conversation:\n" + "\n".join(history_lines) + "\n\n"

    prompt = ROUTER_PROMPT_TEMPLATE.format(
        manifest=manifest_str,
        history_context=history_context,
        query=query,
    )

    try:
        response = llm.invoke(prompt)
        choice = response.content.strip().split("\n")[0].strip()
        # Clean trailing punctuation
        choice = choice.rstrip(".,!?;:")
        if choice.upper() == "NONE":
            return None
        if choice in manifest:
            return choice
        # Try fuzzy match if exact filename didn't return
        for name in manifest:
            if name.lower() in choice.lower() or choice.lower() in name.lower():
                return name
        print(f"   ⚠️  Router returned unknown: '{choice}'")
        return None
    except Exception as e:
        print(f"   ⚠️  Router error: {e}")
        return None


def get_response(llm, prompt: str, system_prompt: str, history: list) -> str:
    """Generate response using full conversation history for context."""
    try:
        messages = [("system", system_prompt)]
        messages.extend(history)
        messages.append(("human", prompt))
        response = llm.invoke(messages)
        return response.content.strip()
    except Exception as e:
        print(f"❌ LLM error: {e}")
        return "Sorry, I had a problem thinking. Check the terminal for details."


# ========================= STARTUP DIAGNOSTICS =========================
def run_diagnostics(mic_index, use_offline):
    print("=" * 60)
    print("Startup diagnostics")
    print("=" * 60)

    # 1. Microphone
    try:
        mics = sr.Microphone.list_microphone_names()
        if mic_index is not None:
            print(f"✅ Mic [{mic_index}]: {mics[mic_index]}")
        else:
            print(f"✅ Default mic available ({len(mics)} mics total)")
    except Exception as e:
        print(f"❌ Microphone check failed: {e}")
        return False

    # 2. TTS
    try:
        tts = init_tts()
        if IS_MACOS:
            voices = list_mac_voices()
            print(f"✅ TTS initialized ({len(voices)} voices available via say)")
        else:
            print(f"✅ TTS initialized")
    except Exception as e:
        print(f"❌ TTS init failed: {e}")
        return False

    # 3. LLM
    try:
        print(f"   Connecting to Ollama / {MODEL_NAME}...", end=" ", flush=True)
        llm = ChatOllama(model=MODEL_NAME, temperature=0.75, num_ctx=8192)
        test = llm.invoke("Say 'ready' in one word.")
        print(f"✅ LLM responded: {test.content.strip()[:50]}")
    except Exception as e:
        print(f"\n❌ LLM connection failed: {e}")
        print(f"   Is Ollama running? Try: ollama run {MODEL_NAME}")
        return False

    # 4. STT (only test online; offline doesn't have a ping)
    if not use_offline:
        try:
            import urllib.request
            urllib.request.urlopen("https://www.google.com", timeout=3)
            print("✅ Internet OK (Google STT will work)")
        except Exception:
            print("⚠️  No internet — Google STT will fail. Use --offline-stt.")

    print("=" * 60)
    print()
    return True


# ========================= MAIN LOOP =========================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-wake", action="store_true", help="Skip wake word")
    parser.add_argument("--list-mics", action="store_true")
    parser.add_argument("--mic-index", type=int, default=None)
    parser.add_argument("--offline-stt", action="store_true")
    parser.add_argument(
        "--doc",
        type=str,
        default=None,
        help="Path to a single document (.txt/.md) to use as grounding knowledge",
    )
    parser.add_argument(
        "--doc-dir",
        type=str,
        default=None,
        help="Path to a directory of .txt/.md docs — loads ALL files at once (context stuffing)",
    )
    parser.add_argument(
        "--route-dir",
        type=str,
        default=None,
        help="Path to a directory of .txt/.md docs — uses LLM router to pick relevant doc per query",
    )
    args = parser.parse_args()

    if args.list_mics:
        list_microphones()
        return

    if not run_diagnostics(args.mic_index, args.offline_stt):
        print("\nDiagnostics failed. Fix the above before continuing.")
        sys.exit(1)

    tts = init_tts()
    recognizer = sr.Recognizer()
    recognizer.pause_threshold = PAUSE_THRESHOLD
    recognizer.energy_threshold = 300   # bump up if it triggers on background noise
    recognizer.dynamic_energy_threshold = True   # auto-adjust to room noise

    llm = ChatOllama(model=MODEL_NAME, temperature=0.75, num_ctx=8192)

    # Determine assistant mode
    routing_manifest = None
    static_docs = None

    if args.route_dir:
        print(f"🧭 Building routing manifest from {args.route_dir}...")
        routing_manifest = build_routing_manifest(args.route_dir)
        print(f"📚 Router mode active — {len(routing_manifest)} documents indexed.")
    elif args.doc or args.doc_dir:
        static_docs = load_documents(args.doc, args.doc_dir)
        print(f"📚 Business assistant mode active (context stuffing).")

    # Conversation history — keeps track of recent turns for follow-up context
    history: list = []
    # Cache of currently loaded routed doc (so follow-ups in same topic skip re-routing)
    current_doc_name: str | None = None
    current_doc_content: str | None = None

    if args.no_wake:
        print("🟢 Ready (no wake word — just speak)")
    else:
        print(f"🟢 Ready. Wake word: '{WAKE_WORD}'")

    # Loud, unmistakable mode banner so you know if docs are loaded
    print()
    if routing_manifest:
        print(f"  ╔══════════════════════════════════════════╗")
        print(f"  ║  MODE: ROUTING ({len(routing_manifest)} docs indexed)        ║")
        print(f"  ╚══════════════════════════════════════════╝")
    elif static_docs:
        print(f"  ╔══════════════════════════════════════════╗")
        print(f"  ║  MODE: CONTEXT-STUFFED DOCS              ║")
        print(f"  ╚══════════════════════════════════════════╝")
    else:
        print(f"  ╔══════════════════════════════════════════╗")
        print(f"  ║  MODE: PLAIN (NO DOCS LOADED)            ║")
        print(f"  ║  Nemotron will answer from training data ║")
        print(f"  ║  Use --doc, --doc-dir, or --route-dir    ║")
        print(f"  ║  to load business documents.             ║")
        print(f"  ╚══════════════════════════════════════════╝")
    print()

    speak(tts, "Ready.")

    while True:
        try:
            text = listen(recognizer, args.mic_index, args.offline_stt)
            if not text:
                continue

            if args.no_wake:
                query = text
            else:
                matched, query = contains_wake_word(text)
                if not matched:
                    continue

            if not query:
                speak(tts, "Yes?")
                text = listen(recognizer, args.mic_index, args.offline_stt)
                if not text:
                    continue
                query = text

            # Voice commands
            if query.lower().strip() in ("clear memory", "forget everything", "reset conversation"):
                history.clear()
                current_doc_name = None
                current_doc_content = None
                speak(tts, "Conversation cleared.")
                continue

            print(f"💬 Query: {query}")

            # Build the system prompt for this turn
            if routing_manifest:
                # Routing mode: pick the right doc, then load it
                chosen = route_query(llm, query, routing_manifest, history)
                if chosen and chosen != current_doc_name:
                    print(f"   📂 Routed to: {chosen}")
                    info = routing_manifest[chosen]
                    current_doc_content = info["path"].read_text(encoding="utf-8")
                    current_doc_name = chosen
                elif chosen:
                    print(f"   📂 Reusing cached: {chosen}")
                else:
                    print(f"   📂 No relevant doc — answering from general knowledge")
                    current_doc_name = None
                    current_doc_content = None

                if current_doc_content:
                    doc_block = f"--- FILE: {current_doc_name} ---\n{current_doc_content}"
                    system_prompt = BUSINESS_SYSTEM_PROMPT_TEMPLATE.format(documents=doc_block)
                else:
                    system_prompt = DEFAULT_SYSTEM_PROMPT
            elif static_docs:
                system_prompt = BUSINESS_SYSTEM_PROMPT_TEMPLATE.format(documents=static_docs)
            else:
                system_prompt = DEFAULT_SYSTEM_PROMPT

            reply = get_response(llm, query, system_prompt, history)

            history.append(("human", query))
            history.append(("ai", reply))
            if len(history) > MAX_HISTORY_TURNS * 2:
                history = history[-MAX_HISTORY_TURNS * 2:]

            speak(tts, reply)

        except KeyboardInterrupt:
            print("\n👋 Shutting down.")
            break


if __name__ == "__main__":
    main()
