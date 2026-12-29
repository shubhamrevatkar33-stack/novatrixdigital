import io
import os
import re
import json
import time
import wave
import base64
import struct
import platform
import threading
import webbrowser
import subprocess
import urllib.parse
from collections import deque
from datetime import datetime

import requests
import psutil
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS

import sys
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
UI_DIR = os.path.join(BUNDLE_DIR, "ui")
INTRUDER_DIR = os.path.join(APP_DIR, "intruder_photos")
SCREENSHOT_DIR = os.path.join(APP_DIR, "screenshots")

os.makedirs(INTRUDER_DIR, exist_ok=True)
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

app = Flask(__name__, static_folder=UI_DIR)
CORS(app)

IS_WIN = platform.system() == "Windows"

# Persistent HTTP keep-alive session for fast Gemini calls
HTTP = requests.Session()
HTTP.headers.update({"Content-Type": "application/json"})

# Thread-safe live event queue for HUD polling
EVENT_LOCK = threading.Lock()
EVENT_QUEUE = deque(maxlen=40)
STATE_LOCK = threading.Lock()

RUNTIME = {
    "clap_enabled": True,
    "clap_status": "OFF",
    "bg_listen_enabled": False,
    "bg_listen_status": "OFF",
    "away_armed": False,
    "away_arming": False,
    "away_alarm": True,
    "away_autolock": True,
    "away_last_alert": "",
    "away_photo_count": 0,
}

VOICE_MAP = {
    "LISA": "Kore",
    "JARVIS": "Charon",
    "VENOM": "Fenrir",
}


def push_event(kind, payload=None):
    with EVENT_LOCK:
        EVENT_QUEUE.append({
            "id": int(time.time() * 1000),
            "kind": kind,
            "payload": payload or {},
            "time": datetime.now().strftime("%I:%M:%S %p"),
        })


def load_config():
    defaults = {
        "gemini_api_key": "",
        "persona": "MAYA",
        "theme": "CYAN",
        "chat_model": "gemini-3.5-flash-lite",
        "tts_enabled": True,
        "clap_enabled": True,
        "bg_listen_enabled": False,
        "away_alarm": True,
        "away_autolock": True,
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                defaults.update(data)
        except Exception:
            pass
    return defaults


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ─────────────────────────────────────────────────────────────
# GEMINI TTS (SAME VOICE ENGINE AS MOBILE JARVIS & LISA)
# ─────────────────────────────────────────────────────────────
def pcm_to_wav_bytes(pcm_bytes, sample_rate=24000, channels=1, sample_width=2):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def synthesize_gemini_tts(text, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return None, "NO_KEY"
    clean_text = re.sub(r"[*_`#]+", "", str(text)).strip()[:240]
    if not clean_text:
        return None, "EMPTY"

    persona = cfg.get("persona", "LISA").upper()
    voice_name = VOICE_MAP.get(persona, "Kore")
    tts_models = [
        "gemini-3.8-flash-lite-tts",
        "gemini-3.8-flash-tts",
        "gemini-3.1-flash-tts-preview",
    ]
    for model in tts_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        payload = {
            "contents": [{"parts": [{"text": clean_text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                    }
                },
            },
        }
        try:
            r = HTTP.post(url, json=payload, timeout=10)
            if r.status_code == 200:
                data = r.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                for p in parts:
                    inline = p.get("inlineData") or p.get("inline_data")
                    if inline and inline.get("data"):
                        raw = base64.b64decode(inline["data"])
                        mime = (inline.get("mimeType") or inline.get("mime_type") or "").lower()
                        if "wav" in mime:
                            wav_bytes = raw
                        else:
                            sr = 24000
                            m_sr = re.search(r"rate=(\d+)", mime)
                            if m_sr:
                                sr = int(m_sr.group(1))
                            wav_bytes = pcm_to_wav_bytes(raw, sample_rate=sr)
                        return {
                            "audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
                            "mime": "audio/wav",
                            "model": model,
                            "voice": voice_name,
                        }, None
        except Exception:
            continue
    return None, "TTS_UNAVAILABLE"



# ═════════════════════════════════════════════════════════════
# v3.0 MAYA HUD — NEURAL VOICE, AUTOMATION & SINGLE-SPEAKER
# ═════════════════════════════════════════════════════════════
import asyncio
import urllib.parse
import shutil
import threading as _v3_threading

DATA_DIR = os.path.dirname(CONFIG_PATH) if "CONFIG_PATH" in globals() else os.getcwd()
CONTACTS_PATH = os.path.join(DATA_DIR, "contacts.json")
SHORTCUTS_PATH = os.path.join(DATA_DIR, "shortcuts.json")

EDGE_VOICE_MAP = {
    "LISA": {"voice": "hi-IN-SwaraNeural", "rate": "+6%", "pitch": "+2Hz", "label": "Swara (Maya Hindi)"},
    "JARVIS": {"voice": "en-IN-PrabhatNeural", "rate": "+6%", "pitch": "-2Hz", "label": "Prabhat (Jarvis)"},
    "VENOM": {"voice": "hi-IN-MadhurNeural", "rate": "-6%", "pitch": "-20Hz", "label": "Madhur Deep (Venom)"},
}
GEMINI_VOICE_MAP = {
    "LISA": "Aoede",
    "JARVIS": "Charon",
    "VENOM": "Fenrir",
}
THEME_FOR_PERSONA = {
    "LISA": "MAYA",
    "JARVIS": "GOLD",
    "VENOM": "VENOM",
}

SPEAKER_LOCK = _v3_threading.Lock()
SPEAKER_SEQ = 0
FAST_CACHE = {"chat_model": None, "tts_model": None}
CHAT_HISTORY = []  # last 6 user/model turns
ACTIVE_REMINDERS = []
NET_PREV = {"t": time.time(), "sent": 0, "recv": 0}
try:
    _nc = psutil.net_io_counters()
    NET_PREV["sent"], NET_PREV["recv"] = _nc.bytes_sent, _nc.bytes_recv
except Exception:
    pass


def next_speaker_seq():
    global SPEAKER_SEQ
    with SPEAKER_LOCK:
        SPEAKER_SEQ += 1
        return SPEAKER_SEQ


def is_latest_speaker(seq):
    with SPEAKER_LOCK:
        return seq == SPEAKER_SEQ


def load_json_dict(path, defaults):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(defaults, f, indent=2, ensure_ascii=False)
    except Exception:
        pass
    return dict(defaults)


def save_json_dict(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


DEFAULT_SHORTCUTS = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com/shubhamrevatkar33-stack",
    "itch": "https://itch.io/dashboard",
    "gmail": "https://mail.google.com",
    "whatsapp": "https://web.whatsapp.com",
    "website": "https://shubhamrevatkar33-stack.github.io/novatrix-dig/",
}


def load_contacts():
    return load_json_dict(CONTACTS_PATH, {})


def load_shortcuts():
    return load_json_dict(SHORTCUTS_PATH, DEFAULT_SHORTCUTS)


def synthesize_edge_tts(text, persona, custom_voice=None):
    """Fast, free, crystal-clear neural voice (hi-IN-SwaraNeural sounds like Maya AI)."""
    try:
        import edge_tts
    except Exception as e:
        return None, f"EDGE_MISSING:{e}"

    clean = re.sub(r"[*_`#]+", "", str(text)).strip()[:320]
    if not clean:
        return None, "EMPTY"

    prof = EDGE_VOICE_MAP.get(persona, EDGE_VOICE_MAP["LISA"])
    voice = custom_voice or prof["voice"]
    rate = prof["rate"]
    pitch = prof["pitch"]

    async def _run():
        communicate = edge_tts.Communicate(clean, voice, rate=rate, pitch=pitch)
        chunks = bytearray()
        async for msg in communicate.stream():
            if msg.get("type") == "audio":
                chunks.extend(msg.get("data", b""))
        return bytes(chunks)

    try:
        loop = asyncio.new_event_loop()
        try:
            mp3_bytes = loop.run_until_complete(_run())
        finally:
            loop.close()
        if mp3_bytes:
            return {
                "audio_b64": base64.b64encode(mp3_bytes).decode("ascii"),
                "mime": "audio/mpeg",
                "engine": "edge",
                "voice": voice,
                "persona": persona,
            }, None
    except Exception as e:
        return None, f"EDGE_ERR:{e}"
    return None, "EDGE_EMPTY"


def synthesize_smart_tts(text, cfg, req_seq=None):
    """Guaranteed sweet female Maya-like voice + single-speaker mutex."""
    if req_seq is not None and not is_latest_speaker(req_seq):
        return None, "SUPERSEDED"

    persona = cfg.get("persona", "LISA").upper()
    engine = str(cfg.get("voice_engine", "auto")).lower()
    custom_edge = cfg.get("edge_voice") or None

    # Mode 1: Pure Edge Neural (fastest, Maya-like Hindi girl voice)
    if engine == "edge":
        return synthesize_edge_tts(text, persona, custom_edge)

    # Mode 2: Auto — try Edge Neural first for LISA if no key, or Gemini if key + user wants gemini
    if engine == "gemini":
        res, err = synthesize_gemini_tts_v3(text, cfg)
        if res:
            return res, None
        return synthesize_edge_tts(text, persona, custom_edge)

    # AUTO (Recommended): Instant Edge Neural for blazing fast response & zero quota errors;
    # if user specifically selects a Gemini voice in settings, try Gemini first with Edge fallback.
    if cfg.get("prefer_gemini_voice") and cfg.get("gemini_api_key", "").strip():
        res, _ = synthesize_gemini_tts_v3(text, cfg)
        if res:
            return res, None
    res, err = synthesize_edge_tts(text, persona, custom_edge)
    if res:
        return res, None
    return synthesize_gemini_tts_v3(text, cfg)


def synthesize_gemini_tts_v3(text, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return None, "NO_KEY"
    clean_text = re.sub(r"[*_`#]+", "", str(text)).strip()[:260]
    if not clean_text:
        return None, "EMPTY"

    persona = cfg.get("persona", "LISA").upper()
    voice_name = cfg.get("gemini_voice") or GEMINI_VOICE_MAP.get(persona, "Aoede")
    candidates = [
        FAST_CACHE.get("tts_model"),
        "gemini-2.5-flash-preview-tts",
        "gemini-3.8-flash-lite-tts",
        "gemini-3.8-flash-tts",
        "gemini-3.1-flash-tts-preview",
    ]
    seen = set()
    for model in candidates:
        if not model or model in seen:
            continue
        seen.add(model)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        payload = {
            "contents": [{"parts": [{"text": clean_text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                    }
                },
            },
        }
        try:
            r = HTTP.post(url, json=payload, timeout=5.5)
            if r.status_code == 200:
                data = r.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                for p in parts:
                    inline = p.get("inlineData") or p.get("inline_data")
                    if inline and inline.get("data"):
                        FAST_CACHE["tts_model"] = model
                        raw = base64.b64decode(inline["data"])
                        mime = (inline.get("mimeType") or inline.get("mime_type") or "").lower()
                        if "wav" in mime:
                            wav_bytes = raw
                        else:
                            sr = 24000
                            m_sr = re.search(r"rate=(\d+)", mime)
                            if m_sr:
                                sr = int(m_sr.group(1))
                            wav_bytes = pcm_to_wav_bytes(raw, sample_rate=sr)
                        return {
                            "audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
                            "mime": "audio/wav",
                            "engine": "gemini",
                            "model": model,
                            "voice": voice_name,
                            "persona": persona,
                        }, None
        except Exception:
            continue
    return None, "TTS_UNAVAILABLE"


def normalize_phone_digits(raw):
    digits = re.sub(r"\D+", "", str(raw))
    if len(digits) == 10:
        digits = "91" + digits
    return digits


def resolve_contact_phone(name_or_num):
    raw = str(name_or_num).strip()
    digits = normalize_phone_digits(raw)
    if len(digits) >= 10 and sum(c.isdigit() for c in raw) >= 8:
        return raw, digits
    contacts = load_contacts()
    low = raw.lower()
    # exact then partial match
    for cname, cphone in contacts.items():
        if cname.lower() == low:
            return cname, normalize_phone_digits(cphone)
    for cname, cphone in contacts.items():
        if low in cname.lower() or cname.lower() in low:
            return cname, normalize_phone_digits(cphone)
    return None, None


def send_whatsapp_message(target, message, auto_send=True):
    cname, digits = resolve_contact_phone(target)
    if not digits:
        return (
            f"Contact '{target}' nahi mila. Settings → Contacts mein naam aur number save kar do, "
            f"ya seedha number bol do!"
        ), {"whatsapp": "missing_contact"}

    encoded = urllib.parse.quote(message.strip())
    url = f"https://web.whatsapp.com/send?phone={digits}&text={encoded}"
    webbrowser.open(url)

    if auto_send and IS_WIN:
        def _auto_press_enter():
            try:
                import pyautogui
                time.sleep(8.5)
                pyautogui.press("enter")
                push_event("toast", {"text": f"WhatsApp message sent to {cname}!"})
            except Exception:
                pass
        _v3_threading.Thread(target=_auto_press_enter, daemon=True).start()
        return f"{cname} ko WhatsApp message khol diya hai — 8 second mein automatically send ho jayega!", {
            "whatsapp": "auto_sending", "contact": cname, "url": url
        }
    return f"{cname} ke liye WhatsApp Web ready hai — bas Enter dabao aur send ho jayega!", {
        "whatsapp": "opened", "contact": cname, "url": url
    }


def type_text_on_pc(text):
    if not text:
        return "Kya type karun boss?"
    if not IS_WIN:
        return f"Demo mode: would type '{text}'."
    try:
        import pyautogui
        import pyperclip
        pyperclip.copy(text)
        time.sleep(0.15)
        pyautogui.hotkey("ctrl", "v")
        return f"Type kar diya: {text}"
    except Exception:
        try:
            import pyautogui
            pyautogui.write(text, interval=0.02)
            return f"Type kar diya: {text}"
        except Exception as e:
            return f"Type karne mein dikkat aayi: {e}"


def organize_downloads_folder():
    dl = os.path.join(os.path.expanduser("~"), "Downloads")
    if not os.path.isdir(dl):
        return "Downloads folder nahi mila."
    buckets = {
        "Images": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"},
        "Videos": {".mp4", ".mkv", ".mov", ".avi", ".webm"},
        "Audio": {".mp3", ".wav", ".m4a", ".ogg", ".flac"},
        "APKs": {".apk", ".aab"},
        "ZIPs": {".zip", ".rar", ".7z", ".tar", ".gz"},
        "PDFs": {".pdf"},
        "Documents": {".doc", ".docx", ".txt", ".xls", ".xlsx", ".csv", ".ppt", ".pptx"},
        "Code": {".py", ".js", ".html", ".css", ".json", ".java", ".kt", ".ts"},
    }
    moved = 0
    for entry in os.listdir(dl):
        src = os.path.join(dl, entry)
        if not os.path.isfile(src):
            continue
        ext = os.path.splitext(entry)[1].lower()
        folder = "Other"
        for bname, exts in buckets.items():
            if ext in exts:
                folder = bname
                break
        dest_dir = os.path.join(dl, folder)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, entry)
        if os.path.exists(dest):
            stem, e = os.path.splitext(entry)
            dest = os.path.join(dest_dir, f"{stem}_{int(time.time())}{e}")
        try:
            shutil.move(src, dest)
            moved += 1
        except Exception:
            pass
    return f"Downloads clean ho gaya! {moved} files ko smart folders mein sort kar diya."


def analyze_screen_vision(question, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return "Screen Vision ke liye Settings mein Gemini API key daal do boss!"
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
        img.thumbnail((1024, 1024))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=78)
        img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        return f"Screenshot capture nahi ho paaya: {e}"

    persona = cfg.get("persona", "LISA").upper()
    prompt = question.strip() or "Is screen pe kya dikh raha hai? Short aur clear Hinglish mein 2 lines mein batao."
    models = [FAST_CACHE.get("chat_model"), "gemini-2.5-flash", "gemini-3.6-flash", "gemini-2.5-flash-lite"]
    seen = set()
    for m in models:
        if not m or m in seen:
            continue
        seen.add(m)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}"
        payload = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"text": f"Persona: {persona}. Reply in 1-2 short natural Hinglish sentences. {prompt}"},
                    {"inlineData": {"mimeType": "image/jpeg", "data": img_b64}},
                ],
            }],
            "generationConfig": {"temperature": 0.4, "maxOutputTokens": 150},
        }
        try:
            r = HTTP.post(url, json=payload, timeout=10)
            if r.status_code == 200:
                j = r.json()
                parts = j.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                out = " ".join(p.get("text", "") for p in parts).strip()
                if out:
                    return out
        except Exception:
            continue
    return "Abhi screen read nahi ho paaya, ek second baad dobara try karo."


def schedule_reminder(seconds, label):
    due = time.time() + max(1, int(seconds))
    item = {"id": int(due * 1000), "label": label, "due_str": datetime.fromtimestamp(due).strftime("%I:%M:%S %p")}
    ACTIVE_REMINDERS.append(item)

    def _wait():
        time.sleep(max(1, int(seconds)))
        try:
            ACTIVE_REMINDERS[:] = [r for r in ACTIVE_REMINDERS if r["id"] != item["id"]]
        except Exception:
            pass
        push_event("speak", {"text": f"Reminder boss! {label}."})

    _v3_threading.Thread(target=_wait, daemon=True).start()
    return item


def handle_v3_commands(text, cfg):
    """High-speed one-command router for WhatsApp, Chrome, Vision, Modes, Organizer, Reminders."""
    raw = text.strip()
    low = raw.lower()
    actions = {}

    # 1. Instant Persona Switch (ONLY ONE AI active at a time!)
    if any(k in low for k in ("lisa mode", "maya mode", "switch to lisa", "switch to maya", "ladki voice", "maya bano")):
        cfg["persona"] = "LISA"
        cfg["theme"] = "MAYA"
        save_config(cfg)
        actions["persona"] = "LISA"
        actions["theme"] = "MAYA"
        return "Haanji boss! Main LISA aa gayi hoon — bolo, kya help karun?", actions

    if any(k in low for k in ("jarvis mode", "switch to jarvis", "gold mode", "friday mode")):
        cfg["persona"] = "JARVIS"
        cfg["theme"] = "GOLD"
        save_config(cfg)
        actions["persona"] = "JARVIS"
        actions["theme"] = "GOLD"
        return "JARVIS online boss. Systems ready — command dijiye.", actions

    if any(k in low for k in ("venom mode", "danger mode", "switch to venom", "red mode")):
        cfg["persona"] = "VENOM"
        cfg["theme"] = "VENOM"
        save_config(cfg)
        actions["persona"] = "VENOM"
        actions["theme"] = "VENOM"
        return "VENOM active hai. Bolo kisko khatam karna hai.", actions

    # 2. Automatic WhatsApp Messaging
    # Patterns:
    # "whatsapp pe rahul ko message bhejo main aa raha hoon"
    # "send whatsapp to rahul: hello"
    # "whatsapp rahul hi bro"
    m_wa = re.search(
        r"(?:whatsapp\s*(?:pe|par|to|msg|message)?\s*)([a-zA-Z0-9 +\-]{2,25}?)\s*(?:ko\s*(?:msg|message)?\s*(?:bhejo|send karo|likho|bol do)|[:\-])\s*(.+)",
        raw,
        flags=re.IGNORECASE,
    )
    if not m_wa:
        m_wa = re.search(
            r"(?:send\s+(?:a\s+)?(?:whatsapp|msg|message)\s+to\s+)([a-zA-Z0-9 +\-]{2,25}?)\s*(?:saying|that|:|-)\s*(.+)",
            raw,
            flags=re.IGNORECASE,
        )
    if m_wa:
        target = m_wa.group(1).strip()
        msg_body = m_wa.group(2).strip().strip('"').strip("'")
        reply, wa_act = send_whatsapp_message(target, msg_body, auto_send=bool(cfg.get("whatsapp_auto_send", True)))
        actions.update(wa_act)
        return reply, actions

    # 3. Direct URL / Chrome Shortcuts
    m_url = re.search(r"(https?://\S+|www\.\S+)", raw, flags=re.IGNORECASE)
    if m_url and any(w in low for w in ("open", "kholo", "khol", "chrome", "browse", "link", "site")):
        u = m_url.group(1)
        if not u.startswith("http"):
            u = "https://" + u
        webbrowser.open(u)
        return f"Chrome mein link khol diya boss: {u}", {"open_url": u}

    # Check custom saved shortcuts
    if any(w in low for w in ("kholo", "khol", "open")):
        shortcuts = load_shortcuts()
        for name, url in shortcuts.items():
            if re.search(rf"\b{re.escape(name.lower())}\b", low):
                webbrowser.open(url)
                return f"{name.title()} khol diya boss!", {"open_url": url}

    # Direct Google Search
    m_g = re.search(r"(?:google\s*(?:pe|par)?\s*(?:search\s*(?:karo|kar)?)?\s*)(.+)", raw, flags=re.IGNORECASE)
    if m_g and "search" in low:
        q = re.sub(r"\b(search|karo|kar|please|pe|par)\b", "", m_g.group(1), flags=re.IGNORECASE).strip()
        if q:
            u = f"https://www.google.com/search?q={urllib.parse.quote(q)}"
            webbrowser.open(u)
            return f"Google pe '{q}' search kar diya!", {"open_url": u}

    # Generic "search <X>" fallback -> Google search
    m_s = re.match(r"^(?:search|dhundo|find on web)\s+(.+)$", raw, flags=re.IGNORECASE)
    if m_s:
        q = m_s.group(1).strip()
        u = f"https://www.google.com/search?q={urllib.parse.quote(q)}"
        webbrowser.open(u)
        return f"Google pe '{q}' search kar diya boss!", {"open_url": u}

    # Browser Tab & Scroll Controls
    if IS_WIN:
        try:
            import pyautogui
            if any(k in low for k in ("new tab", "naya tab")):
                pyautogui.hotkey("ctrl", "t")
                return "Naya tab khol diya!", {}
            if any(k in low for k in ("close tab", "tab band")):
                pyautogui.hotkey("ctrl", "w")
                return "Tab band kar diya!", {}
            if any(k in low for k in ("next tab", "agla tab")):
                pyautogui.hotkey("ctrl", "tab")
                return "Next tab pe aa gayi!", {}
            if any(k in low for k in ("refresh", "reload")):
                pyautogui.hotkey("ctrl", "r")
                return "Page refresh kar diya!", {}
            if any(k in low for k in ("scroll down", "neeche scroll", "niche scroll")):
                pyautogui.scroll(-650)
                return "Neeche scroll kar diya!", {}
            if any(k in low for k in ("scroll up", "upar scroll")):
                pyautogui.scroll(650)
                return "Upar scroll kar diya!", {}
            if any(k in low for k in ("switch window", "alt tab")):
                pyautogui.hotkey("alt", "tab")
                return "Window switch kar di!", {}
            if any(k in low for k in ("save file", "ctrl s")):
                pyautogui.hotkey("ctrl", "s")
                return "Save command bhej diya!", {}
            if any(k in low for k in ("copy", "copy karo")) and len(low) < 16:
                pyautogui.hotkey("ctrl", "c")
                return "Copy kar liya!", {}
            if any(k in low for k in ("paste", "paste karo")) and len(low) < 16:
                pyautogui.hotkey("ctrl", "v")
                return "Paste kar diya!", {}
        except Exception:
            pass

    # 4. Auto Typing / Dictation
    m_type = re.match(r"^(?:type karo|type|likho)\s*[:\-]?\s+(.+)$", raw, flags=re.IGNORECASE)
    if m_type:
        return type_text_on_pc(m_type.group(1).strip()), {"typed": True}

    # 5. Live Screen Vision
    if any(k in low for k in ("screen pe kya", "screen dekho", "what is on screen", "ye error", "read screen", "screen explain")):
        return analyze_screen_vision(raw, cfg), {"vision": True}

    # 6. Auto Downloads Folder Organizer
    if any(k in low for k in ("downloads clean", "folder organize", "sort downloads", "downloads saaf")):
        return organize_downloads_folder(), {"organized": True}

    # 7. Voice Reminders / Timers
    m_rem = re.search(r"(\d+)\s*(sec|second|seconds|min|minute|minutes|hour|hours|ghanta|ghante)\s*(?:baad|ka timer|mein|me)?\s*(.*)", raw, flags=re.IGNORECASE)
    if m_rem and any(k in low for k in ("remind", "yaad", "timer", "alarm")):
        num = int(m_rem.group(1))
        unit = m_rem.group(2).lower()
        mult = 1 if "sec" in unit else (3600 if ("hour" in unit or "ghant" in unit) else 60)
        label = m_rem.group(3).strip() or "Time up!"
        label = re.sub(r"(yaad dilana|remind me|timer|lagao|laga do|bata dena)$", "", label, flags=re.IGNORECASE).strip() or "Timer complete!"
        item = schedule_reminder(num * mult, label)
        return f"Done! {item['due_str']} pe yaad dila dungi: {label}.", {"reminder": item}

    # 8. Routine Modes
    if "coding mode" in low:
        webbrowser.open("https://github.com/shubhamrevatkar33-stack")
        open_app_local("vs code")
        return "Coding Mode ON! VS Code aur GitHub khol diya hai boss.", {"routine": "coding"}
    if "work mode" in low:
        webbrowser.open("https://web.whatsapp.com")
        webbrowser.open("https://mail.google.com")
        webbrowser.open("https://itch.io/dashboard")
        return "Work Mode ON! WhatsApp Web, Gmail aur itch.io khul gaye.", {"routine": "work"}
    if "game mode" in low:
        try:
            set_brightness_windows(100)
            set_windows_volume(80)
        except Exception:
            pass
        return "Game Mode ON! Brightness 100% aur Volume 80% set hai.", {"routine": "game"}

    return None, {}



# ═════════════════════════════════════════════════════════════
# v4.0 TURBO — ULTRA-FAST BRAIN, STUDIO VOICES & OS CLAP WAKE
# ═════════════════════════════════════════════════════════════

try:
    import winsound as _WINSOUND
except Exception:
    _WINSOUND = None

TTS_MEM_CACHE = {}  # (persona, engine, text_lower) -> response dict
V4_SPEAK_LOCK = threading.Lock()

# Natural, LOUD, non-robotic voice profiles (NO extreme pitch distortion!)
V4_EDGE_PROFILES = {
    "MAYA":   {"voice": "hi-IN-SwaraNeural",  "rate": "+3%", "pitch": "+0Hz", "volume": "+40%", "label": "Maya (Natural Hindi Girl)"},
    "LISA":   {"voice": "hi-IN-SwaraNeural",  "rate": "+6%", "pitch": "+4Hz", "volume": "+40%", "label": "Lisa (Sweet Hindi Girl)"},
    "JARVIS": {"voice": "hi-IN-MadhurNeural", "rate": "+4%", "pitch": "+0Hz", "volume": "+40%", "label": "Jarvis (Natural Male)"},
    "VENOM":  {"voice": "hi-IN-MadhurNeural", "rate": "-4%", "pitch": "-6Hz", "volume": "+45%", "label": "Venom (Deep Natural Male)"},
}
V4_GEMINI_VOICES = {
    "MAYA": "Aoede",
    "LISA": "Kore",
    "JARVIS": "Charon",
    "VENOM": "Fenrir",
}
V4_STYLE_PROMPTS = {
    "MAYA": "Read warmly, naturally, and expressively like a real friendly Indian young woman speaking aloud: ",
    "LISA": "Read cheerfully, sweetly, and clearly like a friendly Indian girl assistant: ",
    "JARVIS": "Read calmly, clearly, and confidently like a refined intelligent male assistant: ",
    "VENOM": "Read boldly, deeply, and calmly like a powerful protective cinematic male voice (no robotic distortion): ",
}


def v4_clean_speech_text(text):
    t = str(text or "")
    t = re.sub(r"https?://\S+", " link ", t)
    t = re.sub(r"[*_`#~|<>]+", " ", t)
    t = re.sub(r"[\U00010000-\U0010FFFF]+", "", t)
    t = t.replace("KB/s", "kilobytes per second").replace("AI", "A I")
    t = t.replace("CPU", "C P U").replace("RAM", "ram").replace("URL", "link")
    t = re.sub(r"\s+", " ", t).strip()
    return t[:280]


def v4_play_audio_native_windows(audio_bytes, mime="audio/wav"):
    """Play voice directly through Windows speakers EVEN WHEN browser/HUD is minimized or closed."""
    if not IS_WIN or not audio_bytes:
        return
    def _play():
        try:
            with V4_SPEAK_LOCK:
                ext = ".mp3" if "mpeg" in mime else ".wav"
                tmp_path = os.path.join(os.environ.get("TEMP", "."), f"novatrix_tts_{os.getpid()}{ext}")
                with open(tmp_path, "wb") as f:
                    f.write(audio_bytes)
                if ext == ".wav" and _WINSOUND:
                    _WINSOUND.PlaySound(tmp_path, _WINSOUND.SND_FILENAME)
                else:
                    # Play MP3 loudly via built-in Windows MediaPlayer COM / PowerShell (no extra deps!)
                    ps_cmd = (
                        f"Add-Type -AssemblyName presentationCore; "
                        f"$p = New-Object System.Windows.Media.MediaPlayer; "
                        f"$p.Volume = 1.0; "
                        f"$p.Open([uri]'{tmp_path}'); "
                        f"$p.Play(); "
                        f"Start-Sleep -Milliseconds 400; "
                        f"while($p.Position -lt $p.NaturalDuration.TimeSpan){{Start-Sleep -Milliseconds 120}}; "
                        f"$p.Close()"
                    )
                    import subprocess
                    subprocess.run(
                        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                        timeout=18,
                        creationflags=0x08000000,  # CREATE_NO_WINDOW
                    )
        except Exception:
            pass
    threading.Thread(target=_play, daemon=True).start()


def v4_synthesize_edge(text, persona, custom_voice=None):
    try:
        import edge_tts
    except Exception as e:
        return None, f"EDGE_MISSING:{e}"

    clean = v4_clean_speech_text(text)
    if not clean:
        return None, "EMPTY"

    prof = V4_EDGE_PROFILES.get(persona, V4_EDGE_PROFILES["MAYA"])
    voice = custom_voice or prof["voice"]

    async def _run():
        comm = edge_tts.Communicate(
            clean,
            voice,
            rate=prof["rate"],
            pitch=prof["pitch"],
            volume=prof["volume"],
        )
        chunks = bytearray()
        async for msg in comm.stream():
            if msg.get("type") == "audio":
                chunks.extend(msg.get("data", b""))
        return bytes(chunks)

    try:
        loop = asyncio.new_event_loop()
        try:
            mp3_bytes = loop.run_until_complete(_run())
        finally:
            loop.close()
        if mp3_bytes:
            return {
                "audio_b64": base64.b64encode(mp3_bytes).decode("ascii"),
                "mime": "audio/mpeg",
                "engine": "edge-hd",
                "voice": voice,
                "persona": persona,
                "raw_bytes": mp3_bytes,
            }, None
    except Exception as e:
        return None, f"EDGE_ERR:{e}"
    return None, "EDGE_EMPTY"


def v4_synthesize_gemini(text, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return None, "NO_KEY"
    clean = v4_clean_speech_text(text)
    if not clean:
        return None, "EMPTY"

    persona = cfg.get("persona", "MAYA").upper()
    if persona not in V4_GEMINI_VOICES:
        persona = "MAYA"
    voice_name = V4_GEMINI_VOICES[persona]
    styled_text = V4_STYLE_PROMPTS[persona] + clean

    candidates = [
        FAST_CACHE.get("tts_model"),
        "gemini-2.5-flash-preview-tts",
        "gemini-3.8-flash-lite-tts",
        "gemini-3.8-flash-tts",
        "gemini-3.1-flash-tts-preview",
    ]
    seen = set()
    for model in candidates:
        if not model or model in seen:
            continue
        seen.add(model)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        payload = {
            "contents": [{"parts": [{"text": styled_text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                    }
                },
            },
        }
        try:
            r = HTTP.post(url, json=payload, timeout=4.2)
            if r.status_code == 200:
                data = r.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                for p in parts:
                    inline = p.get("inlineData") or p.get("inline_data")
                    if inline and inline.get("data"):
                        FAST_CACHE["tts_model"] = model
                        raw = base64.b64decode(inline["data"])
                        mime = (inline.get("mimeType") or inline.get("mime_type") or "").lower()
                        if "wav" in mime:
                            wav_bytes = raw
                        else:
                            sr = 24000
                            m_sr = re.search(r"rate=(\d+)", mime)
                            if m_sr:
                                sr = int(m_sr.group(1))
                            wav_bytes = pcm_to_wav_bytes(raw, sample_rate=sr)
                        return {
                            "audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
                            "mime": "audio/wav",
                            "engine": "gemini-studio",
                            "model": model,
                            "voice": voice_name,
                            "persona": persona,
                            "raw_bytes": wav_bytes,
                        }, None
        except Exception:
            continue
    return None, "TTS_UNAVAILABLE"


def v4_synthesize_best(text, cfg, req_seq=None, play_native=False):
    if req_seq is not None and not is_latest_speaker(req_seq):
        return None, "SUPERSEDED"

    persona = cfg.get("persona", "MAYA").upper()
    engine = str(cfg.get("voice_engine", "auto")).lower()
    cache_key = (persona, engine, v4_clean_speech_text(text).lower())

    if cache_key in TTS_MEM_CACHE:
        cached = TTS_MEM_CACHE[cache_key]
        if play_native and cached.get("raw_bytes"):
            v4_play_audio_native_windows(cached["raw_bytes"], cached["mime"])
        return {k: v for k, v in cached.items() if k != "raw_bytes"}, None

    res, err = None, None
    # Prefer Gemini Studio TTS when API key exists for ultra-human emotion, else Edge HD natural voice
    if engine == "edge":
        res, err = v4_synthesize_edge(text, persona, cfg.get("edge_voice") or None)
    elif engine == "gemini":
        res, err = v4_synthesize_gemini(text, cfg)
        if not res:
            res, err = v4_synthesize_edge(text, persona, cfg.get("edge_voice") or None)
    else:
        if cfg.get("gemini_api_key", "").strip():
            res, err = v4_synthesize_gemini(text, cfg)
        if not res:
            res, err = v4_synthesize_edge(text, persona, cfg.get("edge_voice") or None)

    if res:
        if len(TTS_MEM_CACHE) > 80:
            TTS_MEM_CACHE.clear()
        TTS_MEM_CACHE[cache_key] = res
        if play_native and res.get("raw_bytes"):
            v4_play_audio_native_windows(res["raw_bytes"], res["mime"])
        return {k: v for k, v in res.items() if k != "raw_bytes"}, None
    return None, err or "TTS_FAILED"


def v4_instant_reply(text, cfg):
    """<15ms instant answers for everyday commands & conversation — zero API wait!"""
    low = text.strip().lower()
    persona = cfg.get("persona", "MAYA").upper()
    is_fem = persona in ("MAYA", "LISA")

    if low in ("hi", "hello", "hey", "hii", "namaste", "hello maya", "hello lisa", "hello jarvis", "hey jarvis", "hey maya", "wake up"):
        if persona == "VENOM":
            return "Haan bol. Venom jaag raha hai. Kya hukm hai?"
        if persona == "JARVIS":
            return "Hello boss. Jarvis online hai — bolo kya karna hai?"
        return f"Haanji boss! Main {'Maya' if persona=='MAYA' else 'Lisa'} ready hoon. Bolo kya help karun?"

    if any(k in low for k in ("kaise ho", "kaisi ho", "how are you")):
        if is_fem:
            return "Main bilkul badhiya hoon boss! Aap batao, aaj laptop pe kya kaam karna hai?"
        return "Sab top condition mein hai boss. Aap batao kya command hai?"

    if any(k in low for k in ("time", "samay", "kitne baje", "kya baje")):
        return f"Abhi {datetime.now().strftime('%I:%M %p')} baj rahe hain boss."

    if any(k in low for k in ("date", "tarikh", "aaj kya din", "today")):
        return f"Aaj {datetime.now().strftime('%A, %d %B %Y')} hai."

    if any(k in low for k in ("battery", "charge", "charging")):
        b = psutil.sensors_battery()
        if b:
            st = "charging pe hai" if b.power_plugged else "battery pe chal raha hai"
            return f"Battery {int(b.percent)} percent hai aur laptop {st}."
        return "Laptop power se connected hai boss."

    if any(k in low for k in ("system status", "cpu", "ram", "performance", "health")):
        return f"CPU {int(psutil.cpu_percent(0.05))} percent aur RAM {int(psutil.virtual_memory().percent)} percent chal raha hai. Sab smooth hai boss!"

    if any(k in low for k in ("thank", "shukriya", "dhanyavad", "thnx")):
        return "Arre welcome boss! Kuch aur kaam ho to bas bol dena." if is_fem else "Anytime boss."

    if any(k in low for k in ("mera naam", "who am i", "main kaun")):
        return "Aap Shubham Rewatkar ho — NOVATRIX DIGITAL ke Commander aur mere boss!"

    return None


def v4_fast_gemini(text, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return "Local mode mein hoon boss — WhatsApp, Chrome, apps aur laptop controls turant chalenge! Smart chat ke liye Settings mein Gemini API key daal dena."
    persona = cfg.get("persona", "MAYA").upper()
    if persona == "MAYA":
        sys_p = "You are Maya, a super friendly, warm, natural Indian girl AI living on Shubham's Windows laptop (NOVATRIX DIGITAL). Always use feminine Hinglish ('kar rahi hoon', 'bata rahi hoon'). Answer VERY fast in 1 crisp natural sentence."
    elif persona == "LISA":
        sys_p = "You are Lisa, a cheerful, smart, sweet Indian girl AI on Shubham's laptop (NOVATRIX DIGITAL). Use feminine Hinglish. Answer in 1 crisp natural sentence."
    elif persona == "VENOM":
        sys_p = "You are Venom, bold, deep, protective, fearless AI on Shubham's laptop. Answer in 1 short punchy Hinglish sentence."
    else:
        sys_p = "You are Jarvis, sharp, calm, intelligent male AI on Shubham's laptop (NOVATRIX DIGITAL). Answer in 1 crisp Hinglish sentence."

    models = [
        FAST_CACHE.get("chat_model"),
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.6-flash",
    ]
    seen = set()
    contents = list(CHAT_HISTORY[-4:]) + [{"role": "user", "parts": [{"text": text}]}]
    for m in models:
        if not m or m in seen:
            continue
        seen.add(m)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}"
        payload = {
            "systemInstruction": {"parts": [{"text": sys_p}]},
            "contents": contents,
            "generationConfig": {
                "temperature": 0.5,
                "maxOutputTokens": 75,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        try:
            r = HTTP.post(url, json=payload, timeout=3.2)
            if r.status_code != 200:
                # retry once without thinkingConfig for models that don't support it
                payload["generationConfig"].pop("thinkingConfig", None)
                r = HTTP.post(url, json=payload, timeout=3.2)
            if r.status_code == 200:
                j = r.json()
                parts = j.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                out = " ".join(p.get("text", "") for p in parts).strip()
                if out:
                    FAST_CACHE["chat_model"] = m
                    CHAT_HISTORY.append({"role": "user", "parts": [{"text": text}]})
                    CHAT_HISTORY.append({"role": "model", "parts": [{"text": out}]})
                    del CHAT_HISTORY[:-6]
                    return out
        except Exception:
            continue
    return "Abhi internet thoda slow hai boss, ek second baad dobara bolna."


def v4_on_clap_wake_background():
    """TRUE OS-level wake on double clap — works even when Chrome/HUD is minimized or closed!"""
    try:
        if _WINSOUND:
            _WINSOUND.Beep(880, 90)
            _WINSOUND.Beep(1320, 120)
    except Exception:
        pass

    # Bring HUD window forward/open
    try:
        webbrowser.open("http://127.0.0.1:5055")
    except Exception:
        pass

    # Speak short crisp wake greeting directly through Windows speakers
    cfg = load_config()
    p = cfg.get("persona", "MAYA").upper()
    wake_msg = "Haanji boss!" if p in ("MAYA", "LISA") else ("Bol." if p == "VENOM" else "Yes boss?")
    seq = next_speaker_seq()
    v4_synthesize_best(wake_msg, cfg, req_seq=seq, play_native=True)
    push_event("clap_wake", {"text": wake_msg})

    # Capture 1 spoken command right inside Python using sounddevice + SpeechRecognition (works OUTSIDE browser!)
    def _listen_once():
        try:
            import sounddevice as sd
            import numpy as np
            import speech_recognition as sr
            time.sleep(0.55)
            sr_rate = 16000
            dur = 4.2
            rec = sd.rec(int(dur * sr_rate), samplerate=sr_rate, channels=1, dtype="int16")
            sd.wait()
            wav_b = pcm_to_wav_bytes(rec.tobytes(), sample_rate=sr_rate, channels=1, sample_width=2)
            recognizer = sr.Recognizer()
            with sr.AudioFile(io.BytesIO(wav_b)) as src:
                audio_data = recognizer.record(src)
            spoken = recognizer.recognize_google(audio_data, language="hi-IN").strip()
            if spoken:
                reply, acts, _ = process_command_text(spoken, load_config())
                push_event("bg_command", {"user": spoken, "reply": reply, "actions": acts})
                s2 = next_speaker_seq()
                v4_synthesize_best(reply, load_config(), req_seq=s2, play_native=True)
        except Exception:
            pass

    threading.Thread(target=_listen_once, daemon=True).start()



# ═════════════════════════════════════════════════════════════
# v5.0 SYMBIOTE — 6 ORIGINAL ULTRA-FAST PC MODES
# ═════════════════════════════════════════════════════════════
def v5_creator_sort_exports():
    home = os.path.expanduser("~")
    dl = os.path.join(home, "Downloads")
    exp = os.path.join(home, "NOVATRIX_Exports")
    os.makedirs(exp, exist_ok=True)
    moved = 0
    if os.path.isdir(dl):
        for entry in os.listdir(dl):
            src = os.path.join(dl, entry)
            if os.path.isfile(src) and os.path.splitext(entry)[1].lower() in (".mp4", ".mov", ".apk", ".aab", ".png"):
                if "novatrix" in entry.lower() or "arrow" in entry.lower() or "jarvis" in entry.lower() or entry.lower().endswith((".mp4", ".apk")):
                    dst = os.path.join(exp, entry)
                    if not os.path.exists(dst):
                        try:
                            shutil.move(src, dst)
                            moved += 1
                        except Exception:
                            pass
    try:
        open_path_on_system(exp)
    except Exception:
        pass
    return moved


def v5_panic_boss_key():
    """Instant hide all windows + mute system audio + stop AI voice."""
    next_speaker_seq()
    try:
        set_windows_volume(0)
    except Exception:
        pass
    if IS_WIN:
        try:
            import pyautogui
            pyautogui.hotkey("win", "d")
        except Exception:
            pass
    push_event("panic_hide", {})
    return "Boss key activated — sab hide aur mute kar diya.", {"panic": True, "silent": True}


def v5_handle_modes(text, cfg):
    low = text.strip().lower()

    # 1. Ghost Guard Mode (Pro Security + Venom Warning)
    if any(k in low for k in ("ghost mode", "ghost guard", "stealth guard")):
        cfg["persona"] = "VENOM"
        cfg["theme"] = "VENOM"
        save_config(cfg)
        msg = start_away_mode()
        return f"Ghost Guard Mode ON! {msg} Koi laptop chhuega to photo kheench ke lock kar dunga.", {
            "persona": "VENOM", "mode": "ghost"
        }

    # 2. Hacker / Dev Matrix Mode
    if any(k in low for k in ("hacker mode", "matrix mode", "dev mode")):
        webbrowser.open("https://github.com/shubhamrevatkar33-stack/novatrixdigital/actions")
        try:
            open_app_local("vs code")
        except Exception:
            pass
        return "Hacker Matrix Mode ON! VS Code aur GitHub Actions khol diye hain boss.", {
            "mode": "matrix", "theme": "MATRIX"
        }

    # 3. Creator / Studio Mode
    if any(k in low for k in ("creator mode", "studio mode")):
        webbrowser.open("https://studio.youtube.com")
        webbrowser.open("https://itch.io/dashboard")
        moved = v5_creator_sort_exports()
        return f"Creator Studio Mode ON! YouTube Studio, itch.io aur NOVATRIX_Exports ready ({moved} files sorted).", {
            "mode": "creator"
        }

    # 4. Night / Chill Mode
    if any(k in low for k in ("night mode", "chill mode", "sleep mode light")):
        try:
            set_brightness_windows(20)
            set_windows_volume(35)
        except Exception:
            pass
        cfg["persona"] = "MAYA"
        save_config(cfg)
        return "Night Chill Mode ON boss. Brightness 20% aur volume 35% kar diya — aaram se enjoy karo.", {
            "persona": "MAYA", "mode": "night"
        }

    # 5. Panic / Boss Key Mode
    if any(k in low for k in ("panic mode", "boss key", "hide all", "sab chhupao")):
        return v5_panic_boss_key()

    # 6. Mini Floating Orb Mode
    if any(k in low for k in ("mini orb", "mini mode", "floating orb", "chhota orb")):
        return "Mini Orb Mode ON! Corner mein ready hoon — click karke wapas full screen kar lena.", {
            "mode": "mini"
        }

    if any(k in low for k in ("full mode", "fullscreen hud", "bada orb", "exit mini")):
        return "Full MAYA HUD wapas aa gaya boss!", {"mode": "full"}

    return None, {}


# ─────────────────────────────────────────────────────────────
# WINDOWS PC CONTROLS
# ─────────────────────────────────────────────────────────────
def set_windows_volume(percent):
    percent = max(0, min(100, int(percent)))
    if not IS_WIN:
        return f"Volume {percent}% set (demo mode — non-Windows OS)."
    try:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        devices = AudioUtilities.GetSpeakers()
        interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume = cast(interface, POINTER(IAudioEndpointVolume))
        volume.SetMasterVolumeLevelScalar(percent / 100.0, None)
        return f"Volume {percent}% set kar diya boss!"
    except Exception:
        try:
            ps = (
                f"$obj = New-Object -ComObject WScript.Shell; "
                f"1..50 | ForEach-Object {{ $obj.SendKeys([char]174) }}; "
                f"1..{percent // 2} | ForEach-Object {{ $obj.SendKeys([char]175) }}"
            )
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps])
            return f"Volume approx {percent}% set kar raha hoon boss!"
        except Exception as e:
            return f"Volume error: {e}"


def open_app_local(name_low):
    apps_win = {
        "chrome": "chrome",
        "google": "chrome",
        "notepad": "notepad",
        "calculator": "calc",
        "calc": "calc",
        "explorer": "explorer",
        "files": "explorer",
        "file explorer": "explorer",
        "cmd": "cmd",
        "terminal": "wt",
        "paint": "mspaint",
        "vscode": "code",
        "vs code": "code",
        "settings": "ms-settings:",
        "task manager": "taskmgr",
    }
    web_apps = {
        "youtube": "https://www.youtube.com",
        "whatsapp": "https://web.whatsapp.com",
        "instagram": "https://www.instagram.com",
        "github": "https://github.com",
        "gmail": "https://mail.google.com",
        "chatgpt": "https://chatgpt.com",
        "maps": "https://maps.google.com",
    }
    for k, url in web_apps.items():
        if k in name_low:
            webbrowser.open(url)
            return f"{k.title()} browser mein khol diya boss!"
    for k, cmd in apps_win.items():
        if k in name_low:
            if IS_WIN:
                try:
                    os.startfile(cmd)
                except Exception:
                    subprocess.Popen(cmd, shell=True)
            else:
                return f"{k.title()} launch ready (Windows laptop par direct khulega)."
            return f"{k.title()} khol diya boss!"
    # Special user folders
    home = os.path.expanduser("~")
    special_dirs = {
        "downloads": os.path.join(home, "Downloads"),
        "download": os.path.join(home, "Downloads"),
        "desktop": os.path.join(home, "Desktop"),
        "documents": os.path.join(home, "Documents"),
        "docs": os.path.join(home, "Documents"),
        "pictures": os.path.join(home, "Pictures"),
        "photos": os.path.join(home, "Pictures"),
        "videos": os.path.join(home, "Videos"),
        "music": os.path.join(home, "Music"),
    }
    for k, dpath in special_dirs.items():
        if k in name_low and os.path.isdir(dpath):
            open_path_on_system(dpath)
            return f"{k.title()} folder khol diya boss!"

    # System panels
    sys_panels = {
        "wifi": "ms-settings:network-wifi",
        "wi-fi": "ms-settings:network-wifi",
        "bluetooth": "ms-settings:bluetooth",
        "control panel": "control",
        "recycle bin": "shell:RecycleBinFolder",
        "device manager": "devmgmt.msc",
        "store": "ms-windows-store:",
        "camera": "microsoft.windows.camera:",
    }
    for k, cmd in sys_panels.items():
        if k in name_low:
            if IS_WIN:
                try:
                    os.startfile(cmd)
                except Exception:
                    subprocess.Popen(cmd, shell=True)
            return f"{k.title()} khol diya boss!"

    return None


def close_app_local(name_low):
    procs = {
        "chrome": "chrome.exe",
        "notepad": "notepad.exe",
        "calc": "CalculatorApp.exe",
        "calculator": "CalculatorApp.exe",
        "vscode": "Code.exe",
        "vs code": "Code.exe",
        "paint": "mspaint.exe",
        "edge": "msedge.exe",
        "spotify": "Spotify.exe",
        "discord": "Discord.exe",
    }
    for k, exe in procs.items():
        if k in name_low:
            if IS_WIN:
                subprocess.Popen(
                    ["taskkill", "/IM", exe, "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            return f"{k.title()} band kar diya boss!"
    return None


def play_youtube(query):
    clean = re.sub(
        r"(youtube|pe|par|mein|me|song|songs|gaana|gana|lagao|laga\s*do|play|chala\s*do|bajao|baja\s*do|on|the|a)",
        " ",
        query,
        flags=re.I,
    )
    clean = re.sub(r"\s+", " ", clean).strip() or "trending hindi song"
    url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(clean)}"
    try:
        r = HTTP.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=4,
        )
        m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', r.text)
        if m:
            url = f"https://www.youtube.com/watch?v={m.group(1)}&autoplay=1"
    except Exception:
        pass
    webbrowser.open(url)
    return f"YouTube par '{clean}' chala diya boss! Enjoy karo."


def take_screenshot():
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(SCREENSHOT_DIR, f"JARVIS_PC_{ts}.png")
    try:
        import pyautogui
        img = pyautogui.screenshot()
        img.save(path)
        return f"Screenshot save ho gaya: screenshots/JARVIS_PC_{ts}.png"
    except Exception as e:
        return f"Screenshot failed: {e}"



# ─────────────────────────────────────────────────────────────
# UNIVERSAL SYSTEM, FILE, FOLDER & APK ENGINE ("PURA SYSTEM")
# ─────────────────────────────────────────────────────────────
def get_user_search_roots():
    home = os.path.expanduser("~")
    roots = [
        os.path.join(home, "Desktop"),
        os.path.join(home, "Downloads"),
        os.path.join(home, "Documents"),
        os.path.join(home, "Pictures"),
        os.path.join(home, "Videos"),
        os.path.join(home, "Music"),
    ]
    # Also scan extra drives gently (e.g. D:, E:)
    if IS_WIN:
        for drv in ("D:\\", "E:\\", "F:\\"):
            if os.path.exists(drv):
                roots.append(drv)
    return [r for r in roots if os.path.isdir(r)]


def find_files_or_folders(query, want_ext=None, max_results=12, max_depth=3):
    q = re.sub(r"\s+", " ", query.lower().strip())
    words = [w for w in q.split() if len(w) >= 2]
    results = []
    seen = set()

    for root_dir in get_user_search_roots():
        base_depth = root_dir.rstrip(os.sep).count(os.sep)
        for cur, dirs, files in os.walk(root_dir):
            depth = cur.rstrip(os.sep).count(os.sep) - base_depth
            if depth >= max_depth:
                dirs[:] = []
            # Skip heavy/system folders
            dirs[:] = [
                d for d in dirs
                if d.lower() not in {"node_modules", ".git", "__pycache__", "windows", "$recycle.bin", "system volume information", "appdata"}
            ]
            # Match folders
            if not want_ext and words:
                for d in dirs:
                    dl = d.lower()
                    if all(w in dl for w in words):
                        fp = os.path.join(cur, d)
                        if fp not in seen:
                            seen.add(fp)
                            results.append({"name": d, "path": fp, "type": "folder"})
            # Match files
            for fn in files:
                fl = fn.lower()
                if want_ext and not fl.endswith(want_ext):
                    continue
                if want_ext and not words:
                    fp = os.path.join(cur, fn)
                    if fp not in seen:
                        seen.add(fp)
                        results.append({"name": fn, "path": fp, "type": "file"})
                elif words and all(w in fl for w in words):
                    fp = os.path.join(cur, fn)
                    if fp not in seen:
                        seen.add(fp)
                        results.append({"name": fn, "path": fp, "type": "file"})
                if len(results) >= max_results:
                    return results
    return results


def open_path_on_system(path, reveal_only=False):
    if not os.path.exists(path):
        return False
    if IS_WIN:
        if reveal_only and os.path.isfile(path):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            os.startfile(os.path.normpath(path))
    else:
        opener = "xdg-open"
        target = os.path.dirname(path) if (reveal_only and os.path.isfile(path)) else path
        try:
            subprocess.Popen([opener, target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    return True


def set_brightness_windows(percent):
    percent = max(5, min(100, int(percent)))
    if not IS_WIN:
        return f"Brightness {percent}% set (demo mode — non-Windows OS)."
    try:
        ps = (
            f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods)"
            f".WmiSetBrightness(1,{percent})"
        )
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps])
        return f"Screen brightness {percent}% set kar diya boss!"
    except Exception as e:
        return f"Brightness error: {e}"


def send_media_key(vk_name):
    if not IS_WIN:
        return f"Media key {vk_name} ready (Windows par chalega)."
    try:
        import pyautogui
        pyautogui.press(vk_name)
        return f"Media {vk_name} kar diya boss!"
    except Exception as e:
        return f"Media key error: {e}"


def fuzzy_close_process(query):
    q = re.sub(r"(close|band|karo|kar|do|kill|stop|exit|quit)", " ", query.lower()).strip()
    if not q or len(q) < 2:
        return None
    if not IS_WIN:
        return f"{q.title()} close ready (Windows par chalega)."
    killed = []
    for proc in psutil.process_iter(["name", "pid"]):
        try:
            pname = (proc.info["name"] or "").lower()
            if q in pname and pname not in {"explorer.exe", "system", "csrss.exe", "wininit.exe", "python.exe"}:
                proc.terminate()
                killed.append(proc.info["name"])
        except Exception:
            continue
    if killed:
        uniq = ", ".join(sorted(set(killed))[:3])
        return f"Band kar diya boss: {uniq}"
    return None


# ─────────────────────────────────────────────────────────────
# AWAY MODE — INTRUDER PHOTO + SIREN + AUTO-LOCK
# ─────────────────────────────────────────────────────────────
def capture_intruder_photo():
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"INTRUDER_{ts}.jpg"
    path = os.path.join(INTRUDER_DIR, filename)
    try:
        import cv2
        cam_idx = 0
        cap = cv2.VideoCapture(cam_idx, cv2.CAP_DSHOW if IS_WIN else cv2.CAP_ANY)
        if not cap.isOpened():
            return None, "Webcam open nahi ho paya."
        # AE/AWB warmup: skip initial dark frames
        frame = None
        for _ in range(10):
            ok, f = cap.read()
            if ok and f is not None:
                frame = f
            time.sleep(0.06)
        cap.release()
        if frame is not None:
            cv2.imwrite(path, frame)
            return filename, None
        return None, "Camera frame nahi mila."
    except Exception as e:
        return None, str(e)


def play_alarm_siren():
    if not IS_WIN:
        return
    try:
        import winsound
        for _ in range(4):
            winsound.Beep(1450, 220)
            winsound.Beep(980, 220)
    except Exception:
        pass


def get_idle_seconds():
    if IS_WIN:
        try:
            import ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
            millis = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
            return max(0.0, millis / 1000.0)
        except Exception:
            return None
    return None


def away_guard_worker():
    try:
        import pyautogui
        base_pos = pyautogui.position()
    except Exception:
        base_pos = None

    with STATE_LOCK:
        RUNTIME["away_arming"] = True
        RUNTIME["away_armed"] = False
    push_event("away_arming", {"seconds": 5})

    # 5s grace period so owner can step away cleanly
    for _ in range(50):
        with STATE_LOCK:
            if not RUNTIME["away_arming"] and not RUNTIME["away_armed"]:
                return
        time.sleep(0.1)

    with STATE_LOCK:
        RUNTIME["away_arming"] = False
        RUNTIME["away_armed"] = True
        try:
            import pyautogui
            base_pos = pyautogui.position()
        except Exception:
            base_pos = None
    push_event("away_armed", {"status": "ARMED"})

    while True:
        with STATE_LOCK:
            if not RUNTIME["away_armed"]:
                break
            do_alarm = RUNTIME["away_alarm"]
            do_lock = RUNTIME["away_autolock"]

        triggered = False
        reason = ""
        # Check mouse movement
        if base_pos is not None:
            try:
                import pyautogui
                cur = pyautogui.position()
                if abs(cur[0] - base_pos[0]) > 18 or abs(cur[1] - base_pos[1]) > 18:
                    triggered = True
                    reason = "Mouse moved"
            except Exception:
                pass
        # Check keyboard/input idle reset
        if not triggered:
            idle = get_idle_seconds()
            if idle is not None and idle < 1.2:
                triggered = True
                reason = "Keyboard/mouse activity detected"

        if triggered:
            photo_name, err = capture_intruder_photo()
            with STATE_LOCK:
                RUNTIME["away_armed"] = False
                RUNTIME["away_last_alert"] = f"{reason} at {datetime.now().strftime('%I:%M:%S %p')}"
                if photo_name:
                    RUNTIME["away_photo_count"] = len(list_intruder_photos())
            push_event("away_triggered", {
                "reason": reason,
                "photo": photo_name,
                "error": err,
                "alert": RUNTIME["away_last_alert"],
            })
            if do_alarm:
                threading.Thread(target=play_alarm_siren, daemon=True).start()
            if do_lock and IS_WIN:
                time.sleep(0.4)
                subprocess.Popen("rundll32.exe user32.dll,LockWorkStation", shell=True)
            break
        time.sleep(0.35)


def start_away_mode():
    with STATE_LOCK:
        if RUNTIME["away_armed"] or RUNTIME["away_arming"]:
            return "Away mode pehle se ON hai boss!"
    threading.Thread(target=away_guard_worker, daemon=True).start()
    return "Away Mode 5 second mein ARM ho jayega boss! Kisi ne laptop ko haath lagaya to webcam photo + alarm + lock chalega."


def stop_away_mode():
    with STATE_LOCK:
        RUNTIME["away_armed"] = False
        RUNTIME["away_arming"] = False
    push_event("away_disarmed", {})
    return "Away Mode OFF kar diya boss! Welcome back."


def list_intruder_photos():
    files = []
    if os.path.isdir(INTRUDER_DIR):
        for fn in sorted(os.listdir(INTRUDER_DIR), reverse=True):
            if fn.lower().endswith((".jpg", ".jpeg", ".png")):
                files.append(fn)
    return files


# ─────────────────────────────────────────────────────────────
# DOUBLE-CLAP WAKE (ZCR + ADAPTIVE NOISE FLOOR — V27.8 PORT)
# ─────────────────────────────────────────────────────────────
class ClapDetector:
    def __init__(self):
        self.running = False
        self.thread = None

    def start(self):
        if self.running:
            return
        self.running = True
        with STATE_LOCK:
            RUNTIME["clap_enabled"] = True
            RUNTIME["clap_status"] = "ACTIVE"
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        with STATE_LOCK:
            RUNTIME["clap_enabled"] = False
            RUNTIME["clap_status"] = "OFF"

    def _loop(self):
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as e:
            with STATE_LOCK:
                RUNTIME["clap_status"] = f"NO_MIC_LIB"
                RUNTIME["clap_enabled"] = False
            self.running = False
            push_event("status_note", {"text": f"Clap detector libs missing: {e}"})
            return

        sr = 16000
        block = 1024
        noise_floor = 0.02
        last_clap_ts = 0.0
        gap_quiet_frames = 0
        last_wake_ts = 0.0

        def callback(indata, frames, time_info, status):
            nonlocal noise_floor, last_clap_ts, gap_quiet_frames, last_wake_ts
            if not self.running:
                return
            x = indata[:, 0].astype(np.float32)
            peak = float(np.max(np.abs(x)))
            rms = float(np.sqrt(np.mean(x * x)) + 1e-9)
            crest = peak / rms
            # Zero-Crossing Rate (claps have crisp high-freq snap)
            zcr = float(np.mean(np.abs(np.diff(np.signbit(x)))))

            if peak < max(0.18, noise_floor * 3.0):
                noise_floor = noise_floor * 0.94 + rms * 0.06
                gap_quiet_frames += 1

            threshold = max(0.42, noise_floor * 5.0)
            is_clap = peak >= threshold and crest >= 3.3 and zcr >= 0.08
            now = time.time()
            if is_clap and (now - last_wake_ts) > 3.0:
                delta = now - last_clap_ts
                if 0.16 <= delta <= 0.76 and gap_quiet_frames >= 1:
                    last_wake_ts = now
                    last_clap_ts = 0.0
                    gap_quiet_frames = 0
                    threading.Thread(target=v4_on_clap_wake_background, daemon=True).start()
                else:
                    last_clap_ts = now
                    gap_quiet_frames = 0

        try:
            with sd.InputStream(samplerate=sr, channels=1, blocksize=block, callback=callback):
                while self.running:
                    time.sleep(0.15)
        except Exception as e:
            with STATE_LOCK:
                RUNTIME["clap_status"] = "MIC_ERR"
                RUNTIME["clap_enabled"] = False
            self.running = False
            push_event("status_note", {"text": f"Mic error in Clap Lock: {e}"})


# ─────────────────────────────────────────────────────────────
# BACKGROUND VOICE LISTENER (LISTENS EVEN WHEN MINIMIZED)
# ─────────────────────────────────────────────────────────────
class BackgroundListener:
    def __init__(self):
        self.running = False
        self.thread = None

    def start(self):
        if self.running:
            return
        self.running = True
        with STATE_LOCK:
            RUNTIME["bg_listen_enabled"] = True
            RUNTIME["bg_listen_status"] = "LISTENING"
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        with STATE_LOCK:
            RUNTIME["bg_listen_enabled"] = False
            RUNTIME["bg_listen_status"] = "OFF"

    def _loop(self):
        try:
            import numpy as np
            import sounddevice as sd
            import speech_recognition as sr_mod
        except Exception as e:
            with STATE_LOCK:
                RUNTIME["bg_listen_status"] = "NO_LIBS"
                RUNTIME["bg_listen_enabled"] = False
            self.running = False
            push_event("status_note", {"text": f"Background listener libs missing: {e}"})
            return

        recognizer = sr_mod.Recognizer()
        sr = 16000
        chunk_sec = 4.2

        while self.running:
            try:
                audio_np = sd.rec(int(chunk_sec * sr), samplerate=sr, channels=1, dtype="int16")
                sd.wait()
                if not self.running:
                    break
                # Quick energy gate to avoid sending silence
                rms = float(np.sqrt(np.mean((audio_np.astype(np.float32) / 32768.0) ** 2)))
                if rms < 0.015:
                    continue
                audio_data = sr_mod.AudioData(audio_np.tobytes(), sr, 2)
                text = recognizer.recognize_google(audio_data, language="en-IN").strip()
                if text and len(text) >= 2:
                    cfg = load_config()
                    reply, actions, source = process_command_text(text, cfg)
                    push_event("bg_command", {
                        "text": text,
                        "reply": reply,
                        "actions": actions,
                        "source": source,
                    })
            except Exception:
                continue


CLAP = ClapDetector()
BG_LISTEN = BackgroundListener()


# ─────────────────────────────────────────────────────────────
# COMMAND ROUTER & GEMINI CHAT
# ─────────────────────────────────────────────────────────────
def handle_local_command(text, cfg):
    low = text.lower().strip()
    actions = {}

    # Persona / Theme switching
    if any(k in low for k in ["danger look", "danger mode", "venom mode", "venom look", "red mode", "डेंजर लुक"]):
        cfg["theme"] = "DANGER"
        cfg["persona"] = "VENOM"
        save_config(cfg)
        actions["theme"] = "DANGER"
        actions["persona"] = "VENOM"
        return "Danger look activated! Ab sambhal ke rehna boss... batao kya karna hai?", actions

    if any(k in low for k in ["gold mode", "novatrix mode", "golden look", "royal mode"]):
        cfg["theme"] = "GOLD"
        save_config(cfg)
        actions["theme"] = "GOLD"
        return "NOVATRIX Royal Gold mode activated, boss!", actions

    if any(k in low for k in ["lisa mode", "hey lisa", "switch to lisa", "लीसा"]):
        cfg["persona"] = "LISA"
        cfg["theme"] = "CYAN"
        save_config(cfg)
        actions["theme"] = "CYAN"
        actions["persona"] = "LISA"
        return "Haan boss, main LISA aa gayi! Bolo kya plan hai?", actions

    if any(k in low for k in ["jarvis mode", "switch to jarvis", "normal mode", "जार्विस"]):
        cfg["persona"] = "JARVIS"
        cfg["theme"] = "CYAN"
        save_config(cfg)
        actions["theme"] = "CYAN"
        actions["persona"] = "JARVIS"
        return "JARVIS online, sir. All systems operational.", actions

    # Away Mode controls
    if any(k in low for k in ["away mode on", "start away", "enable away", "security on", "guard on", "अवे मोड ऑन"]):
        actions["away"] = "ARMING"
        return start_away_mode(), actions
    if any(k in low for k in ["away mode off", "stop away", "disable away", "security off", "guard off", "अवे मोड ऑफ"]):
        actions["away"] = "OFF"
        return stop_away_mode(), actions

    # Clap wake controls
    if any(k in low for k in ["clap wake on", "clap on", "enable clap", "क्लैप ऑन"]):
        CLAP.start()
        cfg["clap_enabled"] = True
        save_config(cfg)
        actions["clap"] = True
        return "Double-Clap Wake ON kar diya boss! Do baar clap bajao aur main wake ho jaungi.", actions
    if any(k in low for k in ["clap wake off", "clap off", "disable clap", "क्लैप ऑफ"]):
        CLAP.stop()
        cfg["clap_enabled"] = False
        save_config(cfg)
        actions["clap"] = False
        return "Clap Wake OFF kar diya boss.", actions

    # Background Listen controls
    if any(k in low for k in ["background listen on", "always listen on", "bg listen on", "background mic on"]):
        BG_LISTEN.start()
        cfg["bg_listen_enabled"] = True
        save_config(cfg)
        actions["bg_listen"] = True
        return "Background Voice Listening ON! Ab laptop minimize karke bhi commands de sakte ho boss.", actions
    if any(k in low for k in ["background listen off", "always listen off", "bg listen off", "background mic off"]):
        BG_LISTEN.stop()
        cfg["bg_listen_enabled"] = False
        save_config(cfg)
        actions["bg_listen"] = False
        return "Background Voice Listening OFF kar diya boss.", actions

    # APK finder & opener
    if "apk" in low:
        apks = find_files_or_folders("", want_ext=".apk", max_results=12, max_depth=4)
        if not apks:
            return "Laptop ke main folders (Desktop/Downloads/Documents/Drives) mein abhi koi .apk file nahi mili boss.", actions
        # Check if user asked for a specific apk
        q_clean = re.sub(r"(mere|laptop|me|mein|kitne|hai|hain|dikhao|batao|kholo|open|find|search|apk|file|files|show|list|folder|saare|sare|sab)", " ", low).strip()
        if q_clean:
            matched = [a for a in apks if all(w in a["name"].lower() for w in q_clean.split())]
            if matched:
                open_path_on_system(matched[0]["path"], reveal_only=True)
                actions["files"] = matched[:6]
                return f"APK mil gaya boss: {matched[0]['name']} — folder mein select karke khol diya!", actions
        if any(k in low for k in ["kholo", "open", "latest"]):
            open_path_on_system(apks[0]["path"], reveal_only=True)
        names = ", ".join(a["name"] for a in apks[:5])
        actions["files"] = apks[:10]
        return f"Laptop par {len(apks)} APK mile boss: {names}{'...' if len(apks) > 5 else ''}", actions

    # Brightness control
    bm = re.search(r"(?:brightness|light|roshni|ब्राइटनेस)\D{0,12}(\d{1,3})", low)
    if bm:
        return set_brightness_windows(int(bm.group(1))), actions

    # Media controls
    if any(k in low for k in ["pause", "play pause", "resume music", "gaana roko"]):
        return send_media_key("playpause"), actions
    if any(k in low for k in ["next song", "agla gaana", "next track"]):
        return send_media_key("nexttrack"), actions
    if any(k in low for k in ["previous song", "pichhla gaana", "prev track"]):
        return send_media_key("prevtrack"), actions

    # Show desktop / minimize all
    if any(k in low for k in ["show desktop", "minimize all", "sab minimize"]):
        if IS_WIN:
            import pyautogui
            pyautogui.hotkey("win", "d")
        return "Desktop dikha diya boss!", actions

    # Sleep / Restart / Shutdown
    if "sleep pc" in low or "sleep laptop" in low:
        if IS_WIN:
            subprocess.Popen("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", shell=True)
        return "Laptop sleep mode mein daal raha hoon boss.", actions
    if "restart pc" in low or "restart laptop" in low:
        if IS_WIN:
            subprocess.Popen("shutdown /r /t 10", shell=True)
        return "Laptop 10 second mein restart hoga boss! Cancel ke liye 'cancel shutdown' bolo.", actions
    if "shutdown pc" in low or "shutdown laptop" in low:
        if IS_WIN:
            subprocess.Popen("shutdown /s /t 10", shell=True)
        return "Laptop 10 second mein shutdown hoga boss! Cancel ke liye 'cancel shutdown' bolo.", actions
    if "cancel shutdown" in low or "abort shutdown" in low:
        if IS_WIN:
            subprocess.Popen("shutdown /a", shell=True)
        return "Shutdown/Restart cancel kar diya boss!", actions

    # Close Apps (known + fuzzy any running process)
    if any(k in low for k in ["close ", "band karo", "band kar do", "kill "]):
        res = close_app_local(low) or fuzzy_close_process(low)
        if res:
            return res, actions

    # Universal Folder / File search & open
    if any(k in low for k in ["folder", "file", "find ", "search file", "dhundho", "dhoondho"]):
        q_clean = re.sub(r"(mera|mere|laptop|me|mein|wala|wali|folder|file|files|kholo|khol|do|open|find|search|dikhao|dhundho|dhoondho|ka|ki|ke)", " ", low).strip()
        if q_clean:
            hits = find_files_or_folders(q_clean, max_results=10, max_depth=3)
            if hits:
                if any(k in low for k in ["kholo", "open", "khol"]):
                    open_path_on_system(hits[0]["path"])
                actions["files"] = hits[:8]
                names = ", ".join(h["name"] for h in hits[:4])
                return f"{len(hits)} match mile boss: {names}", actions
            return f"'{q_clean}' naam ka koi file ya folder nahi mila boss.", actions

    # Volume control
    vm = re.search(r"(?:volume|vol|awaaz|awaz|sound|वॉल्यूम)\D{0,12}(\d{1,3})", low)
    if vm:
        pct = int(vm.group(1))
        return set_windows_volume(pct), actions
    if "mute" in low or "silent" in low:
        return set_windows_volume(0), actions
    if any(k in low for k in ["volume up", "awaaz badha", "full volume"]):
        return set_windows_volume(90), actions
    if any(k in low for k in ["volume down", "awaaz kam"]):
        return set_windows_volume(25), actions

    # YouTube Song / Video Play
    if any(k in low for k in ["song", "gaana", "gana", "lagao", "laga do", "chala do", "play "]):
        return play_youtube(text), actions

    # Screenshot
    if "screenshot" in low or "स्क्रीनशॉट" in low:
        return take_screenshot(), actions

    # Lock PC
    if "lock pc" in low or "lock laptop" in low or "lock screen" in low or "लॉक करो" in low:
        if IS_WIN:
            subprocess.Popen("rundll32.exe user32.dll,LockWorkStation", shell=True)
        return "Laptop lock kar diya boss!", actions

    # System Telemetry
    if any(k in low for k in ["cpu", "ram", "battery", "system status", "health"]):
        cpu = psutil.cpu_percent(interval=0.1)
        ram = psutil.virtual_memory().percent
        bat = psutil.sensors_battery()
        bat_txt = f"{int(bat.percent)}% ({'charging' if bat.power_plugged else 'on battery'})" if bat else "AC Power"
        return f"System report boss — CPU {cpu}%, RAM {ram}%, Battery {bat_txt}.", actions

    # Time / Date
    if any(k in low for k in ["time kya", "what time", "kitne baje", "समय क्या"]):
        return f"Abhi {datetime.now().strftime('%I:%M %p')} baj rahe hain boss.", actions
    if any(k in low for k in ["date", "tarikh", "aaj ka din"]):
        return f"Aaj {datetime.now().strftime('%A, %d %B %Y')} hai boss.", actions

    # Open App / Site
    if any(k in low for k in ["open ", "kholo", "khol do", "start ", "launch ", "खोलो"]):
        res = open_app_local(low)
        if res:
            return res, actions

    return None, actions


def call_gemini(text, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return "Settings mein apni free Gemini API key daalo boss — phir mobile jaisi Gemini voice aur fast AI dono chalenge! (Local PC commands abhi bhi chalenge.)"
    persona = cfg.get("persona", "LISA").upper()
    if persona == "LISA":
        sys_p = (
            "You are LISA, a charming, witty, friendly female AI living on Shubham's Windows laptop "
            "(created by NOVATRIX DIGITAL). Always use feminine Hindi/Hinglish verbs ('kar rahi hoon', 'bataungi'). "
            "Reply super fast and crisp in 1-2 short natural sentences."
        )
    elif persona == "VENOM":
        sys_p = (
            "You are DANGER/VENOM mode AI on Shubham's Windows laptop. Bold, deep, intense, protective attitude. "
            "Reply in 1-2 crisp Hinglish sentences."
        )
    else:
        sys_p = (
            "You are JARVIS, a sharp, calm Sigma Male AI on Shubham's Windows laptop "
            "(created by NOVATRIX DIGITAL). Reply in 1-2 crisp Hinglish sentences."
        )

    models = [cfg.get("chat_model", "gemini-3.5-flash-lite"), "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-helium"]
    seen = set()
    for m in models:
        if not m or m in seen:
            continue
        seen.add(m)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}"
        payload = {
            "systemInstruction": {"parts": [{"text": sys_p}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"temperature": 0.55, "maxOutputTokens": 120},
        }
        try:
            r = HTTP.post(url, json=payload, timeout=7)
            if r.status_code == 200:
                j = r.json()
                parts = j.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                out = " ".join(p.get("text", "") for p in parts).strip()
                if out:
                    return out
        except Exception:
            continue
    return "Abhi AI server busy hai boss, ek second baad dobara try karo."


def process_command_text(text, cfg):
    t0 = time.time()
    low = text.strip().lower()
    # Explicit Maya / Lisa / Jarvis / Venom persona switches
    if any(k in low for k in ("maya mode", "switch to maya", "maya bano")):
        cfg["persona"] = "MAYA"; cfg["theme"] = "VENOM"; save_config(cfg)
        return "Haanji boss! Main Maya aa gayi hoon — bolo kya help karun?", {"persona": "MAYA", "theme": "VENOM"}, "instant"
    if any(k in low for k in ("lisa mode", "nilisa", "switch to lisa")):
        cfg["persona"] = "LISA"; cfg["theme"] = "VENOM"; save_config(cfg)
        return "Hey boss! Lisa active hai — bolo kya karna hai?", {"persona": "MAYA", "theme": "VENOM"}, "instant"
    v3_reply, v3_actions = handle_v3_commands(text, cfg)
    if v3_reply is not None:
        v3_actions["latency_ms"] = int((time.time() - t0) * 1000)
        return v3_reply, v3_actions, "instant_auto"
    inst = v4_instant_reply(text, cfg)
    if inst is not None:
        return inst, {"latency_ms": int((time.time() - t0) * 1000)}, "instant"
    local_reply, actions = handle_local_command(text, cfg)
    if local_reply is not None:
        actions["latency_ms"] = int((time.time() - t0) * 1000)
        return local_reply, actions, "local"
    out = v4_fast_gemini(text, cfg)
    return out, {"latency_ms": int((time.time() - t0) * 1000)}, "gemini_turbo"


def call_gemini_v3(text, cfg):
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        return "Main local mode mein hoon boss — WhatsApp, Chrome, apps aur PC controls abhi bhi chalenge! General AI chat ke liye Settings mein free Gemini API key daal dena."
    persona = cfg.get("persona", "LISA").upper()
    if persona == "LISA":
        sys_p = (
            "You are LISA (Maya-style warm, sweet, smart, charming female AI companion) on Shubham's Windows laptop "
            "(NOVATRIX DIGITAL). Speak natural conversational Hinglish with feminine verbs ('kar rahi hoon', 'bata rahi hoon'). "
            "Reply super fast in 1-2 short natural sentences without markdown."
        )
    elif persona == "VENOM":
        sys_p = (
            "You are VENOM symbiote AI on Shubham's Windows laptop. Deep, intense, fearless, fiercely loyal. "
            "Reply in 1-2 crisp Hinglish sentences without markdown."
        )
    else:
        sys_p = (
            "You are JARVIS, a sharp, calm, intelligent AI on Shubham's Windows laptop (NOVATRIX DIGITAL). "
            "Reply in 1-2 crisp Hinglish sentences without markdown."
        )

    models = [
        FAST_CACHE.get("chat_model"),
        cfg.get("chat_model"),
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.6-flash",
    ]
    seen = set()
    contents = list(CHAT_HISTORY[-6:]) + [{"role": "user", "parts": [{"text": text}]}]

    for m in models:
        if not m or m in seen:
            continue
        seen.add(m)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}"
        payload = {
            "systemInstruction": {"parts": [{"text": sys_p}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.55, "maxOutputTokens": 110},
        }
        try:
            r = HTTP.post(url, json=payload, timeout=4.5)
            if r.status_code == 200:
                j = r.json()
                parts = j.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                out = " ".join(p.get("text", "") for p in parts).strip()
                if out:
                    FAST_CACHE["chat_model"] = m
                    CHAT_HISTORY.append({"role": "user", "parts": [{"text": text}]})
                    CHAT_HISTORY.append({"role": "model", "parts": [{"text": out}]})
                    del CHAT_HISTORY[:-8]
                    return out
        except Exception:
            continue
    return "Network thoda slow hai boss, ek second baad dobara bolo."


# ─────────────────────────────────────────────────────────────
# FLASK ROUTES
# ─────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory(UI_DIR, "index.html")


@app.route("/intruder_photos/<path:filename>")
def serve_intruder_photo(filename):
    return send_from_directory(INTRUDER_DIR, filename)


@app.route("/api/telemetry")
def telemetry():
    cpu = psutil.cpu_percent(interval=0.05)
    ram = psutil.virtual_memory().percent
    disk = psutil.disk_usage("/" if not IS_WIN else "C:\\").percent
    bat = psutil.sensors_battery()
    photos = list_intruder_photos()
    with STATE_LOCK:
        rt = dict(RUNTIME)
    rt["away_photo_count"] = len(photos)
    return jsonify({
        "cpu": cpu,
        "ram": ram,
        "disk": disk,
        "battery": int(bat.percent) if bat else 100,
        "plugged": bool(bat.power_plugged) if bat else True,
        "os": f"{platform.system()} {platform.release()}",
        "time": datetime.now().strftime("%I:%M:%S %p"),
        "runtime": rt,
        "reminders": list(ACTIVE_REMINDERS),
        "net_up_kb": _v3_net_speeds()[0],
        "net_dn_kb": _v3_net_speeds()[1],
        "fast_model": FAST_CACHE.get("chat_model") or "auto",
    })


def _v3_net_speeds():
    try:
        nc = psutil.net_io_counters()
        now = time.time()
        dt = max(0.25, now - NET_PREV["t"])
        up = max(0.0, (nc.bytes_sent - NET_PREV["sent"]) / dt / 1024.0)
        dn = max(0.0, (nc.bytes_recv - NET_PREV["recv"]) / dt / 1024.0)
        NET_PREV["t"], NET_PREV["sent"], NET_PREV["recv"] = now, nc.bytes_sent, nc.bytes_recv
        return round(up, 1), round(dn, 1)
    except Exception:
        return 0.0, 0.0


@app.route("/api/events")
def events_api():
    since = request.args.get("since", 0, type=int)
    with EVENT_LOCK:
        items = [e for e in EVENT_QUEUE if e["id"] > since]
    return jsonify({"events": items})


@app.route("/api/config", methods=["GET", "POST"])
def config_api():
    cfg = load_config()
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        for k in ("gemini_api_key", "persona", "theme", "chat_model", "voice_engine", "edge_voice", "gemini_voice"):
            if k in body and body[k] is not None:
                cfg[k] = str(body[k]).strip()
        for b in ("tts_enabled", "clap_enabled", "bg_listen_enabled", "away_alarm", "away_autolock", "whatsapp_auto_send", "prefer_gemini_voice"):
            if b in body:
                cfg[b] = bool(body[b])
        save_config(cfg)
        with STATE_LOCK:
            RUNTIME["away_alarm"] = cfg.get("away_alarm", True)
            RUNTIME["away_autolock"] = cfg.get("away_autolock", True)
        if cfg.get("clap_enabled"):
            CLAP.start()
        else:
            CLAP.stop()
        if cfg.get("bg_listen_enabled"):
            BG_LISTEN.start()
        else:
            BG_LISTEN.stop()

    safe = dict(cfg)
    safe["has_key"] = bool(cfg.get("gemini_api_key", "").strip())
    safe["gemini_api_key"] = ""
    safe["voice"] = VOICE_MAP.get(cfg.get("persona", "LISA").upper(), "Kore")
    return jsonify(safe)


@app.route("/api/tts", methods=["POST"])
def tts_api():
    body = request.get_json(silent=True) or {}
    text = str(body.get("text", "")).strip()
    if not text:
        return jsonify({"error": "EMPTY"}), 400
    seq = next_speaker_seq()
    cfg = load_config()
    res, err = v4_synthesize_best(text, cfg, req_seq=seq, play_native=False)
    if res:
        res["seq"] = seq
        return jsonify(res)
    if err == "SUPERSEDED":
        return jsonify({"skipped": True, "reason": "SUPERSEDED"}), 200
    return jsonify({"error": err or "TTS_FAILED"}), 503


@app.route("/api/tts/stop", methods=["POST"])
def tts_stop_api():
    seq = next_speaker_seq()
    return jsonify({"ok": True, "seq": seq})


@app.route("/api/contacts", methods=["GET", "POST", "DELETE"])
def contacts_api():
    contacts = load_contacts()
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "")).strip()
        phone = str(body.get("phone", "")).strip()
        if name and phone:
            contacts[name] = phone
            save_json_dict(CONTACTS_PATH, contacts)
    elif request.method == "DELETE":
        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "")).strip()
        if name in contacts:
            del contacts[name]
            save_json_dict(CONTACTS_PATH, contacts)
    return jsonify({"contacts": contacts})


@app.route("/api/shortcuts", methods=["GET", "POST", "DELETE"])
def shortcuts_api():
    sc = load_shortcuts()
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "")).strip().lower()
        url = str(body.get("url", "")).strip()
        if name and url:
            if not url.startswith("http"):
                url = "https://" + url
            sc[name] = url
            save_json_dict(SHORTCUTS_PATH, sc)
    elif request.method == "DELETE":
        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "")).strip().lower()
        if name in sc:
            del sc[name]
            save_json_dict(SHORTCUTS_PATH, sc)
    return jsonify({"shortcuts": sc})


@app.route("/api/vision", methods=["POST"])
def vision_api():
    body = request.get_json(silent=True) or {}
    q = str(body.get("question", "")).strip()
    cfg = load_config()
    return jsonify({"reply": analyze_screen_vision(q, cfg)})


@app.route("/api/mode", methods=["POST"])
def mode_api():
    body = request.get_json(silent=True) or {}
    name = str(body.get("mode", "")).strip().lower()
    cfg = load_config()
    rep, acts = v5_handle_modes(f"{name} mode", cfg)
    if rep is None:
        return jsonify({"reply": "Unknown mode", "actions": {}}), 400
    return jsonify({"reply": rep, "actions": acts})


@app.route("/api/organize", methods=["POST"])
def organize_api():
    return jsonify({"reply": organize_downloads_folder()})


@app.route("/api/whatsapp/send", methods=["POST"])
def whatsapp_send_api():
    body = request.get_json(silent=True) or {}
    target = str(body.get("target", "")).strip()
    msg = str(body.get("message", "")).strip()
    cfg = load_config()
    if not target or not msg:
        return jsonify({"reply": "Contact aur message dono bharo boss!"}), 400
    reply, acts = send_whatsapp_message(target, msg, auto_send=bool(cfg.get("whatsapp_auto_send", True)))
    return jsonify({"reply": reply, "actions": acts})


@app.route("/api/away/toggle", methods=["POST"])
def away_toggle_api():
    body = request.get_json(silent=True) or {}
    enable = bool(body.get("enable", False))
    msg = start_away_mode() if enable else stop_away_mode()
    with STATE_LOCK:
        rt = dict(RUNTIME)
    return jsonify({"reply": msg, "runtime": rt})


@app.route("/api/files/search", methods=["POST"])
def files_search_api():
    body = request.get_json(silent=True) or {}
    q = str(body.get("query", "")).strip()
    ext = body.get("ext")
    if ext:
        ext = str(ext).lower()
    hits = find_files_or_folders(q, want_ext=ext, max_results=20, max_depth=4)
    return jsonify({"results": hits})


@app.route("/api/files/open", methods=["POST"])
def files_open_api():
    body = request.get_json(silent=True) or {}
    target = str(body.get("path", "")).strip()
    reveal = bool(body.get("reveal", False))
    if not target or not os.path.exists(target):
        return jsonify({"ok": False, "error": "Path not found"}), 404
    open_path_on_system(target, reveal_only=reveal)
    return jsonify({"ok": True, "path": target})


@app.route("/api/away/photos")
def away_photos_api():
    photos = list_intruder_photos()
    return jsonify({"photos": photos, "urls": [f"/intruder_photos/{p}" for p in photos]})


@app.route("/api/clap/toggle", methods=["POST"])
def clap_toggle_api():
    body = request.get_json(silent=True) or {}
    enable = bool(body.get("enable", False))
    cfg = load_config()
    cfg["clap_enabled"] = enable
    save_config(cfg)
    if enable:
        CLAP.start()
        return jsonify({"enabled": True, "reply": "Double-Clap Wake ON! Do baar clap bajao boss."})
    CLAP.stop()
    return jsonify({"enabled": False, "reply": "Double-Clap Wake OFF."})


@app.route("/api/bglisten/toggle", methods=["POST"])
def bglisten_toggle_api():
    body = request.get_json(silent=True) or {}
    enable = bool(body.get("enable", False))
    cfg = load_config()
    cfg["bg_listen_enabled"] = enable
    save_config(cfg)
    if enable:
        BG_LISTEN.start()
        return jsonify({"enabled": True, "reply": "Background Voice Listening ON! Minimize karke bhi bolo."})
    BG_LISTEN.stop()
    return jsonify({"enabled": False, "reply": "Background Voice Listening OFF."})


@app.route("/api/command", methods=["POST"])
def command_api():
    body = request.get_json(silent=True) or {}
    text = str(body.get("text", "")).strip()
    if not text:
        return jsonify({"reply": "Kuch bolo boss!", "actions": {}})
    cfg = load_config()
    reply, actions, source = process_command_text(text, cfg)
    return jsonify({"reply": reply, "actions": actions, "source": source})


if __name__ == "__main__":
    boot_cfg = load_config()
    with STATE_LOCK:
        RUNTIME["away_alarm"] = boot_cfg.get("away_alarm", True)
        RUNTIME["away_autolock"] = boot_cfg.get("away_autolock", True)
    if boot_cfg.get("clap_enabled"):
        CLAP.start()
    if boot_cfg.get("bg_listen_enabled"):
        BG_LISTEN.start()
    print("=====================================================")
    print("  NOVATRIX DIGITAL — JARVIS & LISA PC v5.0 SYMBIOTE (MAYA HUD)")
    print("  Maya Neural Voice | WhatsApp & Chrome Auto | Single-Speaker Lock")
    print("  Open: http://127.0.0.1:5055")
    print("=====================================================")
    threading.Timer(1.2, lambda: webbrowser.open("http://127.0.0.1:5055")).start()
    app.run(host="127.0.0.1", port=5055, debug=False, threaded=True)
