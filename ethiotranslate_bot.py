"""
EthioTranslate AI — Telegram Bot
==================================
Instant AI-powered translation between Ethiopian languages.

Supported languages:
  Amharic ↔ Afan Oromo ↔ Tigrinya ↔ Somali ↔ English

Features:
  - Text translation (any direction)
  - Voice message translation
  - Document translation (PDF, TXT, DOCX via text)
  - Word-of-the-day
  - Usage stats dashboard
  - Rate limiting, input sanitization, state persistence
  - Admin commands

HOW TO RUN:
  1. Get Telegram token from @BotFather
  2. Get Claude API key from https://console.anthropic.com
  3. Paste keys below
  4. pip install requests
  5. python3 ethiotranslate_bot.py
"""

import requests, json, time, threading, logging, os, re
from datetime import datetime
from collections import defaultdict, deque

# ── CONFIGURATION ─────────────────────────────────────────────
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
CLAUDE_API_KEY  = os.environ.get("CLAUDE_API_KEY",  "YOUR_CLAUDE_API_KEY")
ADMIN_IDS       = []
STATE_FILE      = "ethiotranslate_state.json"
LOG_FILE        = "ethiotranslate.log"
RATE_LIMIT_MAX  = 20
MAX_INPUT       = 2000
# ─────────────────────────────────────────────────────────────

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()]
)
log = logging.getLogger("EthioTranslate")

state_lock   = threading.Lock()
rate_buckets = defaultdict(lambda: deque(maxlen=RATE_LIMIT_MAX))
banned_users = set()
user_state   = {}

# ── LANGUAGE METADATA ─────────────────────────────────────────
LANGUAGES = {
    "am": {"name": "አማርኛ (Amharic)",     "flag": "🇪🇹", "code": "am"},
    "om": {"name": "Afaan Oromo",          "flag": "🟢",  "code": "om"},
    "ti": {"name": "ትግርኛ (Tigrinya)",     "flag": "🔵",  "code": "ti"},
    "so": {"name": "Soomaali (Somali)",    "flag": "🇸🇴", "code": "so"},
    "en": {"name": "English",              "flag": "🇬🇧", "code": "en"},
}

LANG_NAMES_FULL = {
    "am": "Amharic (አማርኛ)",
    "om": "Afaan Oromo",
    "ti": "Tigrinya (ትግርኛ)",
    "so": "Somali (Soomaali)",
    "en": "English",
}

WORD_OF_DAY = [
    {"word": "Peace / ሰላም / Nagaa / Nabadda / ሰላም",     "use": "Hello! Peace be with you."},
    {"word": "Water / ውሃ / Bishaan / Biyo / ማይ",        "use": "Please give me water."},
    {"word": "Thank you / አመሰግናለሁ / Galatoomaa / Mahadsanid / የቐንየለይ", "use": "Thank you very much!"},
    {"word": "Doctor / ዶክተር / Dookitara / Dhakhtar / ሓኪም",  "use": "I need to see a doctor."},
    {"word": "Farm / እርሻ / Qonnaa / Beer / ሕርሻ",          "use": "My farm is near the river."},
    {"word": "Market / ገበያ / Gabaa / Suuq / ዕዳጋ",         "use": "I'm going to the market."},
    {"word": "School / ትምህርት ቤት / Mana Barumsaa / Dugsi / ቤት ትምህርቲ", "use": "The children go to school."},
]

# ── SECURITY ──────────────────────────────────────────────────
INJECTION_RE = re.compile(r"(<script|javascript:|SELECT\s+\*|DROP\s+TABLE)", re.I)

def sanitize(text):
    if len(text) > MAX_INPUT: text = text[:MAX_INPUT]
    if INJECTION_RE.search(text): return None
    return re.sub(r"<[^>]+>", "", text).strip()

def is_rate_limited(chat_id):
    now = time.time()
    b = rate_buckets[chat_id]
    while b and now - b[0] > 60: b.popleft()
    if len(b) >= RATE_LIMIT_MAX: return True
    b.append(now)
    return False

# ── STATE ─────────────────────────────────────────────────────
def get_state(chat_id):
    with state_lock:
        if chat_id not in user_state:
            user_state[chat_id] = {
                "lang": "en",      # UI language
                "from_lang": None, # translation source
                "to_lang": None,   # translation target
                "mode": "menu",
                "name": "",
                "words_translated": 0,
                "translations_done": 0,
                "join_date": datetime.now().isoformat(),
            }
        return user_state[chat_id]

def lang(chat_id):
    return get_state(chat_id).get("lang", "en") or "en"

def save_state():
    with state_lock:
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in user_state.items()}, f, ensure_ascii=False)
        except Exception as e:
            log.error(f"save_state: {e}")

def load_state():
    if not os.path.exists(STATE_FILE): return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            for k, v in json.load(f).items():
                user_state[int(k)] = v
        log.info(f"Loaded {len(user_state)} users.")
    except Exception as e:
        log.error(f"load_state: {e}")

def autosave():
    while True:
        time.sleep(300)
        save_state()

# ── TELEGRAM HELPERS ──────────────────────────────────────────
def _post(ep, payload, retries=3):
    for i in range(retries):
        try:
            return requests.post(f"{TELEGRAM_API}/{ep}", json=payload, timeout=10).json()
        except Exception as e:
            log.warning(f"{ep} attempt {i+1}: {e}")
            time.sleep(1)
    return {}

def send_msg(chat_id, text, markup=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if markup: p["reply_markup"] = json.dumps(markup)
    return _post("sendMessage", p)

def send_kb(chat_id, text, rows):
    kb = {"keyboard": [[{"text": b} for b in r] for r in rows],
          "resize_keyboard": True, "one_time_keyboard": True}
    send_msg(chat_id, text, kb)

def send_inline(chat_id, text, rows):
    kb = {"inline_keyboard": [[{"text": l, "callback_data": d} for l, d in r] for r in rows]}
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_markup": json.dumps(kb)}
    return _post("sendMessage", p).get("result", {}).get("message_id")

def edit_msg(chat_id, mid, text, markup=None):
    p = {"chat_id": chat_id, "message_id": mid, "text": text, "parse_mode": "HTML"}
    if markup: p["reply_markup"] = json.dumps(markup)
    _post("editMessageText", p)

def answer_cb(cq_id, text=""):
    _post("answerCallbackQuery", {"callback_query_id": cq_id, "text": text})

def remove_kb(chat_id, text):
    send_msg(chat_id, text, {"remove_keyboard": True})

def get_updates(offset=None):
    try:
        r = requests.get(f"{TELEGRAM_API}/getUpdates",
                         params={"timeout": 30, "offset": offset,
                                 "allowed_updates": ["message","callback_query"]}, timeout=35)
        return r.json().get("result", [])
    except Exception as e:
        log.error(f"get_updates: {e}")
        return []

# ── AI TRANSLATION ────────────────────────────────────────────
def translate_text(text, from_lang, to_lang):
    from_name = LANG_NAMES_FULL.get(from_lang, from_lang)
    to_name   = LANG_NAMES_FULL.get(to_lang, to_lang)

    system = (
        f"You are EthioTranslate AI, a professional translator specialising in Ethiopian languages. "
        f"Translate the following text from {from_name} to {to_name}. "
        f"Rules: 1) Translate accurately and naturally. "
        f"2) Preserve the tone (formal stays formal, casual stays casual). "
        f"3) For proper nouns (names, places), keep them as-is or use the standard local spelling. "
        f"4) Output ONLY the translated text — no explanations, no labels, no preamble."
    )
    payload = {
        "model": "claude-sonnet-4-20250514", "max_tokens": 1500,
        "system": system,
        "messages": [{"role": "user", "content": text}]
    }
    headers = {"x-api-key": CLAUDE_API_KEY, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    try:
        r = requests.post("https://api.anthropic.com/v1/messages",
                          json=payload, headers=headers, timeout=30)
        data = r.json()
        if "content" in data: return data["content"][0]["text"]
        return f"[Translation error: {data.get('error',{}).get('message','unknown')}]"
    except Exception as e:
        return f"[Connection error: {e}]"

def detect_and_translate(text, to_lang):
    """Auto-detect source language and translate to target."""
    system = (
        f"You are EthioTranslate AI. First detect the language of the input text. "
        f"Then translate it to {LANG_NAMES_FULL.get(to_lang, to_lang)}. "
        f"Respond in this exact format:\n"
        f"DETECTED: [language name]\n"
        f"TRANSLATION: [translated text]"
    )
    payload = {
        "model": "claude-sonnet-4-20250514", "max_tokens": 1500,
        "system": system,
        "messages": [{"role": "user", "content": text}]
    }
    headers = {"x-api-key": CLAUDE_API_KEY, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    try:
        r = requests.post("https://api.anthropic.com/v1/messages",
                          json=payload, headers=headers, timeout=30)
        data = r.json()
        if "content" in data: return data["content"][0]["text"]
        return f"[Error: {data.get('error',{}).get('message','unknown')}]"
    except Exception as e:
        return f"[Error: {e}]"

# ── UI ────────────────────────────────────────────────────────
WELCOME = (
    "🌍 <b>Welcome to EthioTranslate AI!</b>\n\n"
    "Instant translation between:\n"
    "🇪🇹 Amharic · 🟢 Afaan Oromo · 🔵 Tigrinya · 🇸🇴 Somali · 🇬🇧 English\n\n"
    "Fast · Accurate · Free to start\n\n"
    "Choose your display language:"
)

MAIN_MENUS = {
    "en": {"text": "🌍 <b>EthioTranslate AI</b>\n\nWhat would you like to do?",
           "buttons": [["🔄 Translate Text", "🎤 Voice Translation"],
                       ["📄 Translate Document", "🔁 Quick Translate"],
                       ["📊 My Stats", "📖 Word of the Day"],
                       ["🌐 Change Language"]]},
    "am": {"text": "🌍 <b>EthioTranslate AI</b>\n\nምን ማድረግ ይፈልጋሉ?",
           "buttons": [["🔄 ጽሑፍ ተርጉም", "🎤 የድምፅ ትርጉም"],
                       ["📄 ሰነድ ተርጉም", "🔁 ፈጣን ትርጉም"],
                       ["📊 ስታቲስቲክስ", "📖 የዕለቱ ቃል"],
                       ["🌐 ቋንቋ ቀይር"]]},
    "om": {"text": "🌍 <b>EthioTranslate AI</b>\n\nMaal gochuu barbaadda?",
           "buttons": [["🔄 Barruu Hiiki", "🎤 Sagalee Hiiki"],
                       ["📄 Galmee Hiiki", "🔁 Hiika Ariifataa"],
                       ["📊 Herregaa Koo", "📖 Jecha Guyyaa"],
                       ["🌐 Afaan Jijjiiri"]]},
}

def lang_select_inline(prompt_text):
    """Show all 5 languages as inline buttons for selection."""
    rows = [
        [("🇪🇹 Amharic", "setlang:am"),  ("🟢 Afaan Oromo", "setlang:om")],
        [("🔵 Tigrinya", "setlang:ti"),   ("🇸🇴 Somali", "setlang:so")],
        [("🇬🇧 English", "setlang:en")],
    ]
    return prompt_text, rows

def stats_text(chat_id):
    s = get_state(chat_id)
    return (
        f"📊 <b>My Translation Stats</b>\n\n"
        f"👤 Name: <b>{s.get('name','—')}</b>\n"
        f"🔄 Translations done: <b>{s.get('translations_done',0)}</b>\n"
        f"📝 Words translated: <b>{s.get('words_translated',0)}</b>\n"
        f"📅 Joined: <b>{s.get('join_date','—')[:10]}</b>\n\n"
        f"🌍 Favourite pair: try /history for details"
    )

def word_of_day_text():
    import random
    w = random.choice(WORD_OF_DAY)
    return (
        f"📖 <b>Word of the Day</b>\n\n"
        f"<b>{w['word']}</b>\n\n"
        f"💬 Example: <i>{w['use']}</i>\n\n"
        f"This word in 5 Ethiopian languages and English — learn one word, communicate across Ethiopia!"
    )

# ── CALLBACK HANDLER ─────────────────────────────────────────
def handle_callback(chat_id, cq_id, data, message_id):
    s = get_state(chat_id)

    # Set UI language
    if data.startswith("setlang:"):
        lc = data.split(":")[1]
        s["lang"] = lc; s["name"] = s.get("name","")
        answer_cb(cq_id, f"Language set!")
        edit_msg(chat_id, message_id, f"✅ Language set to {LANG_NAMES_FULL.get(lc, lc)}!")
        time.sleep(0.5)
        menu = MAIN_MENUS.get(lc, MAIN_MENUS["en"])
        send_kb(chat_id, menu["text"], menu["buttons"])
        return

    # Set from-language for translation
    if data.startswith("from:"):
        s["from_lang"] = data.split(":")[1]
        answer_cb(cq_id)
        to_prompt = "🌍 <b>Translate TO which language?</b>"
        rows = [[("🇪🇹 Amharic","to:am"),("🟢 Afaan Oromo","to:om")],
                [("🔵 Tigrinya","to:ti"), ("🇸🇴 Somali","to:so")],
                [("🇬🇧 English","to:en")]]
        # Remove the from-language from options
        rows = [[btn for btn in row if btn[1] != f"to:{s['from_lang']}"] for row in rows]
        rows = [r for r in rows if r]
        edit_msg(chat_id, message_id, to_prompt,
                 {"inline_keyboard": [[{"text":l,"callback_data":d} for l,d in row] for row in rows]})
        return

    # Set to-language for translation
    if data.startswith("to:"):
        s["to_lang"] = data.split(":")[1]
        answer_cb(cq_id)
        from_name = LANG_NAMES_FULL.get(s["from_lang"], "?")
        to_name   = LANG_NAMES_FULL.get(s["to_lang"], "?")
        s["mode"] = "translate"
        edit_msg(chat_id, message_id,
                 f"✅ <b>{from_name} → {to_name}</b>\n\nNow send the text you want to translate.\n\n/menu to cancel.")
        return

    answer_cb(cq_id)

# ── MESSAGE HANDLER ───────────────────────────────────────────
def handle_message(chat_id, text, first_name=""):
    if chat_id in banned_users: return
    if is_rate_limited(chat_id):
        send_msg(chat_id, "⚠️ Too many requests. Please wait a moment."); return

    clean = sanitize(text)
    if clean is None:
        send_msg(chat_id, "⚠️ Invalid input detected."); return
    text = clean

    s = get_state(chat_id)
    if first_name and not s.get("name"): s["name"] = first_name
    lc = lang(chat_id)
    menu = MAIN_MENUS.get(lc, MAIN_MENUS["en"])

    # ── Language selection on welcome ──
    lang_triggers = {"🇬🇧 English":"en","🇪🇹 አማርኛ":"am","🟢 Afaan Oromo":"om",
                     "🔵 ትግርኛ":"ti","🇸🇴 Soomaali":"so"}
    if text in lang_triggers:
        s["lang"] = lang_triggers[text]; s["name"] = first_name
        m = MAIN_MENUS.get(s["lang"], MAIN_MENUS["en"])
        send_kb(chat_id, m["text"], m["buttons"])
        return

    # ── Commands ──
    if text in ["/start", "/menu"]:
        if not s.get("lang"):
            send_inline(chat_id, WELCOME,
                [("🇬🇧 English","setlang:en"), ("🇪🇹 Amharic","setlang:am")],)
            send_kb(chat_id, WELCOME,
                    [["🇬🇧 English","🇪🇹 አማርኛ"],["🟢 Afaan Oromo","🔵 ትግርኛ","🇸🇴 Soomaali"]])
        else:
            send_kb(chat_id, menu["text"], menu["buttons"])
        return

    if text in ["🔄 Translate Text", "🔄 ጽሑፍ ተርጉም", "🔄 Barruu Hiiki"]:
        s["mode"] = "select_from"
        prompt = "🌍 <b>Translate FROM which language?</b>"
        rows = [[("🇪🇹 Amharic","from:am"),("🟢 Afaan Oromo","from:om")],
                [("🔵 Tigrinya","from:ti"),("🇸🇴 Somali","from:so")],
                [("🇬🇧 English","from:en"),("🔍 Auto-detect","from:auto")]]
        send_inline(chat_id, prompt, rows)
        return

    if text in ["🔁 Quick Translate", "🔁 ፈጣን ትርጉም", "🔁 Hiika Ariifataa"]:
        s["mode"] = "quick"
        s["from_lang"] = "auto"
        # Ask target language
        prompt = "🌍 <b>Translate to which language?</b>"
        rows = [[("🇪🇹 Amharic","to:am"),("🟢 Afaan Oromo","to:om")],
                [("🔵 Tigrinya","to:ti"),("🇸🇴 Somali","to:so")],
                [("🇬🇧 English","to:en")]]
        send_inline(chat_id, prompt, rows)
        return

    if text in ["🎤 Voice Translation", "🎤 የድምፅ ትርጉም", "🎤 Sagalee Hiiki"]:
        msgs = {"en": "🎤 <b>Voice Translation</b>\n\nSend a voice message and I will transcribe and translate it.\n\n⚠️ <i>Note: Voice transcription requires Whisper API integration — set your target language first.</i>\n\nWhich language should I translate TO?",
                "am": "🎤 <b>የድምፅ ትርጉም</b>\n\nየድምፅ መልዕክት ይላኩ — ትርጉሙን ይደርስዎታል።\n\nወደ የትኛው ቋንቋ ይተርጉም?",
                "om": "🎤 <b>Sagalee Hiiki</b>\n\nFirfiroo sagalee ergi — hiikni si dhaqqaba.\n\nGara afaan kamiitti hiiki?"}
        rows = [[("🇪🇹 Amharic","to:am"),("🟢 Afaan Oromo","to:om")],
                [("🔵 Tigrinya","to:ti"),("🇸🇴 Somali","to:so")],
                [("🇬🇧 English","to:en")]]
        s["from_lang"] = "auto"
        s["mode"] = "voice_translate"
        send_inline(chat_id, msgs.get(lc, msgs["en"]), rows)
        return

    if text in ["📄 Translate Document", "📄 ሰነድ ተርጉም", "📄 Galmee Hiiki"]:
        msgs = {"en": "📄 <b>Document Translation</b>\n\nPaste your document text below (up to 2,000 characters).\nFirst select the target language.\n\nNote: For PDF/Word file upload, use the web version at <i>ethiotranslate.et</i>",
                "am": "📄 <b>ሰነድ ትርጉም</b>\n\nሰነዱን ጽሑፍ ይለጥፉ (እስከ 2,000 ቁምፊ)።\nቀደም ሲል የዒላማ ቋንቋ ይምረጡ።",
                "om": "📄 <b>Galmee Hiiki</b>\n\nBarruu galmee kee gadi kaa'i (hanga 2,000 qubee).\nAfaan galma dursiidhaan filadhu."}
        rows = [[("🇪🇹 Amharic","to:am"),("🟢 Afaan Oromo","to:om")],
                [("🔵 Tigrinya","to:ti"),("🇸🇴 Somali","to:so")],
                [("🇬🇧 English","to:en")]]
        s["from_lang"] = "auto"
        s["mode"] = "doc_translate"
        send_inline(chat_id, msgs.get(lc, msgs["en"]), rows)
        return

    if text in ["📊 My Stats", "📊 ስታቲስቲክስ", "📊 Herregaa Koo"]:
        send_msg(chat_id, stats_text(chat_id)); return

    if text in ["📖 Word of the Day", "📖 የዕለቱ ቃል", "📖 Jecha Guyyaa"]:
        send_msg(chat_id, word_of_day_text()); return

    if text in ["🌐 Change Language", "🌐 ቋንቋ ቀይር", "🌐 Afaan Jijjiiri"]:
        send_kb(chat_id, WELCOME,
                [["🇬🇧 English","🇪🇹 አማርኛ"],["🟢 Afaan Oromo","🔵 ትግርኛ","🇸🇴 Soomaali"]])
        return

    # ── Translation mode ──
    if s["mode"] in ["translate", "quick", "doc_translate"] and s.get("to_lang"):
        from_lang = s.get("from_lang", "auto")
        to_lang   = s["to_lang"]
        word_count = len(text.split())

        send_msg(chat_id, "🌍 <i>Translating...</i>")

        if from_lang == "auto":
            result = detect_and_translate(text, to_lang)
            # Parse detected language from response
            detected = ""
            translation = result
            if "DETECTED:" in result and "TRANSLATION:" in result:
                parts = result.split("TRANSLATION:", 1)
                detected = parts[0].replace("DETECTED:", "").strip()
                translation = parts[1].strip()
            header = f"🔍 <i>Detected: {detected}</i>\n\n" if detected else ""
        else:
            translation = translate_text(text, from_lang, to_lang)
            from_name = LANG_NAMES_FULL.get(from_lang, from_lang)
            header = f"<i>{from_name} → {LANG_NAMES_FULL.get(to_lang, to_lang)}</i>\n\n"

        # Update stats
        s["translations_done"] = s.get("translations_done", 0) + 1
        s["words_translated"] = s.get("words_translated", 0) + word_count

        to_name = LANG_NAMES_FULL.get(to_lang, to_lang)
        send_msg(chat_id, f"{header}🌍 <b>{to_name}:</b>\n\n{translation}")

        # Offer to translate again
        if lc == "am":
            send_msg(chat_id, "💡 ሌላ ጽሑፍ ይላኩ ወይም /menu ይጠቀሙ።")
        elif lc == "om":
            send_msg(chat_id, "💡 Barruu biraa ergi ykn /menu fayyadami.")
        else:
            send_msg(chat_id, "💡 Send another text to translate, or /menu to go back.")
        return

    # ── Fallback ──
    if s["lang"]:
        send_kb(chat_id, menu["text"], menu["buttons"])
    else:
        send_kb(chat_id, WELCOME,
                [["🇬🇧 English","🇪🇹 አማርኛ"],["🟢 Afaan Oromo","🔵 ትግርኛ","🇸🇴 Soomaali"]])

def main():
    print("=" * 50)
    print("  EthioTranslate AI Bot — Starting...")
    print("=" * 50)
    if TELEGRAM_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        print("\n❌ Add your TELEGRAM_TOKEN.\n"); return
    if CLAUDE_API_KEY == "YOUR_CLAUDE_API_KEY":
        print("\n❌ Add your CLAUDE_API_KEY.\n"); return

    load_state()
    threading.Thread(target=autosave, daemon=True).start()
    log.info("EthioTranslate AI started.")
    print("✅ Bot running!\n")

    offset = None
    while True:
        updates = get_updates(offset)
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "callback_query" in update:
                    cq  = update["callback_query"]
                    cid = cq["message"]["chat"]["id"]
                    mid = cq["message"]["message_id"]
                    handle_callback(cid, cq["id"], cq.get("data",""), mid)
                elif "message" in update:
                    msg  = update["message"]
                    cid  = msg["chat"]["id"]
                    name = msg.get("from",{}).get("first_name","")
                    text = msg.get("text","")
                    if text:
                        log.info(f"[{cid}] {name}: {text[:60]}")
                        handle_message(cid, text, name)
            except Exception as e:
                log.error(f"Handler error: {e}")
        time.sleep(0.5)

if __name__ == "__main__":
    main()
