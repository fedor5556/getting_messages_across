import os
import sys

# Initialize logging FIRST -- before the env checks, client init, and handler
# definitions below -- so ANY startup failure is written to logs/main.log
# instead of vanishing. log_tee tees stdout+stderr and is fail-safe: it
# degrades to console-only if the log file can't be opened.
import log_tee
log_tee.setup("main")

import asyncio
import logging
import sqlite3
import traceback
import uuid
from datetime import datetime, timedelta

from dotenv import load_dotenv
from groq import Groq
from telethon import Button, TelegramClient, events
from telethon.sessions import StringSession

load_dotenv()

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s",
                    level=logging.INFO, stream=sys.stdout)
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)


def _require(name):
    val = os.getenv(name)
    if not val:
        print(f"Error: {name} not found in environment.")
        sys.exit(1)
    return val


API_ID = int(_require("API_ID"))
API_HASH = _require("API_HASH")
SESSION_STRING = _require("SESSION_STRING")
COMPANION_BOT_TOKEN = _require("COMPANION_BOT_TOKEN")

try:
    groq_client = Groq()
except Exception as e:
    print(f"Failed to initialize Groq client (did you set GROQ_API_KEY?): {e}")
    sys.exit(1)

# --- Behavior constants ------------------------------------------------------
BATCH_EXPIRY_HOURS = float(os.getenv("BATCH_EXPIRY_HOURS", "24"))
SWEEP_INTERVAL_SECONDS = 30 * 60
TG_LIMIT = 4096
GROQ_FILE_LIMIT = 24 * 1024 * 1024  # Groq rejects uploads over ~25 MB

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
MEDIA_DIR = os.path.join(DATA_DIR, "media")
DB_PATH = os.path.join(DATA_DIR, "state.db")

# --- Access control (fail-closed allowlist) ----------------------------------
# ALLOWED_CHATS in .env: comma-separated @usernames and/or numeric Telegram user
# IDs of the chat PARTNERS whose private chats get the transcription offer.
# Missing/empty => the offer appears NOWHERE (fail closed), so a lost .env can
# never make the userbot spam every contact or burn the Groq quota.


def _parse_allowed(raw):
    names, ids = set(), set()
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if entry.lstrip("-").isdigit():
            ids.add(int(entry))
        else:
            names.add(entry.lstrip("@").lower())
    return names, ids


ALLOWED_NAMES, ALLOWED_RAW_IDS = _parse_allowed(os.getenv("ALLOWED_CHATS"))
if not ALLOWED_NAMES and not ALLOWED_RAW_IDS:
    print("WARNING: ALLOWED_CHATS is not set in .env - the offer will appear in "
          "no chats until it is configured (fail-closed).")

# Filled at startup: usernames resolved to numeric IDs via the user session.
ALLOWED_CHAT_IDS = set()
MY_ID = None
BOT_USERNAME = None

# Two clients, one process, one asyncio loop: the user session watches outgoing
# media and sends/deletes messages as Fedor; the companion bot exists solely to
# render inline buttons (user accounts cannot attach them) and receive taps.
user = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot = TelegramClient(StringSession(), API_ID, API_HASH)

# Serialises batch state changes: handlers run as concurrent asyncio tasks, and
# two back-to-back voice messages must not both create a "new" batch.
batch_lock = asyncio.Lock()


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}")


# --- Persistence --------------------------------------------------------------
# Batches survive restarts in SQLite so the offer stays clickable for hours (or
# across a bot restart): the audio is already downloaded to data/media, and the
# button callback only needs the rows + files. All DB access happens on the
# event-loop thread; only Groq calls go to worker threads.
#
# batch status lifecycle: open -> processing -> done | expired
#                          ^________|  (on failure, so the button can be retried)

db = None


def init_db():
    global db
    os.makedirs(MEDIA_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("""CREATE TABLE IF NOT EXISTS batches (
        id TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        prompt_msg_id INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS clips (
        batch_id TEXT NOT NULL,
        msg_id INTEGER NOT NULL,
        file_path TEXT NOT NULL,
        PRIMARY KEY (batch_id, msg_id))""")
    db.commit()


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _delete_batch_files(batch_id):
    for (path,) in db.execute("SELECT file_path FROM clips WHERE batch_id=?",
                              (batch_id,)):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as e:
            print(f"Failed to delete media file {path}: {e}")


# --- Prompt content ------------------------------------------------------------


def _prompt_text(n):
    if n <= 1:
        return ("🎤 This voice message can be transcribed to text.\n"
                "Tap an option below and the transcription will appear "
                "right here in the chat.")
    return (f"🎤 These {n} voice messages can be transcribed to text "
            "(all together, in order).\n"
            "Tap an option below and the transcription will appear "
            "right here in the chat.")


def _prompt_buttons(batch_id):
    return [[
        Button.inline("📝 Plain text", f"p:{batch_id}".encode()),
        Button.inline("🧠 Summary", f"s:{batch_id}".encode()),
    ]]


def _split_chunks(text, limit=TG_LIMIT):
    """Split text into <=limit pieces, preferring newline/space boundaries."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return [c for c in chunks if c.strip()] or ["(empty)"]


# --- Groq (same models and calls as Constan_transcriber) -----------------------
# Both are sync SDK calls; run them via asyncio.to_thread so the event loop
# (and both Telegram connections) stay responsive during transcription.


def transcribe_audio(file_path):
    try:
        with open(file_path, "rb") as f:
            transcription = groq_client.audio.transcriptions.create(
                file=(file_path, f.read()),
                model="whisper-large-v3",
                temperature=0,
                response_format="verbose_json",
            )
        return transcription.text
    except Exception as e:
        print(f"Transcription error: {e}")
        return None


def summarize_text(transcript):
    try:
        completion = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {
                    "role": "system",
                    "content": "You are a helpful assistant. Summarize the "
                               "following transcribed voice message clearly and "
                               "concisely, highlighting the main points. Answer "
                               "in the same language as the transcript.",
                },
                {"role": "user", "content": transcript},
            ],
            temperature=1,
            max_completion_tokens=1024,
            top_p=1,
            stream=False,
            stop=None,
        )
        return completion.choices[0].message.content
    except Exception as e:
        print(f"Summarization error: {e}")
        return None


# --- The via-bot prompt ---------------------------------------------------------
# A user account cannot attach inline buttons, so the prompt is sent THROUGH the
# companion bot's inline mode (like typing @bot in a chat): the message appears
# in the chat from Fedor, labeled "via @bot", and carries the buttons. The
# partner can tap them without ever starting the bot. Immediately after sending,
# the userbot deletes the prompt for itself only (revoke=False) - the partner
# still sees it, Fedor's side stays clean.


async def _send_prompt(chat_id, batch_id):
    results = await user.inline_query(BOT_USERNAME, batch_id)
    if not results:
        log(f"Inline query returned no results for batch {batch_id} - "
            "is inline mode enabled on the companion bot (/setinline)?")
        return None
    sent = await results[0].click(chat_id)
    if sent is None:
        log(f"Prompt click returned no message for batch {batch_id}")
        return None
    try:
        await user.delete_messages(chat_id, sent.id, revoke=False)
    except Exception as e:
        # Not fatal: the prompt just stays visible on Fedor's side too.
        print(f"Could not delete prompt {sent.id} for self: {e}")
    return sent.id


@user.on(events.NewMessage(outgoing=True))
async def on_outgoing_media(event):
    msg = event.message
    if not event.is_private:
        return
    if not (msg.voice or msg.video_note or msg.video):
        return
    chat_id = event.chat_id
    if chat_id not in ALLOWED_CHAT_IDS:
        return
    if msg.file and msg.file.size and msg.file.size > GROQ_FILE_LIMIT:
        log(f"Skipping media {msg.id} in chat {chat_id}: "
            f"{msg.file.size} bytes exceeds the Groq upload limit")
        return

    kind = "voice" if msg.voice else ("video_note" if msg.video_note else "video")
    ext = ".ogg" if msg.voice else ".mp4"
    target = os.path.join(MEDIA_DIR, f"{chat_id}_{msg.id}{ext}")
    try:
        path = await msg.download_media(file=target)
    except Exception as e:
        print(f"Failed to download outgoing {kind} {msg.id}: {e}")
        return
    if not path:
        return

    async with batch_lock:
        row = db.execute(
            "SELECT id, prompt_msg_id FROM batches "
            "WHERE chat_id=? AND status='open'", (chat_id,)).fetchone()
        if row:
            batch_id, old_prompt_id = row
        else:
            batch_id, old_prompt_id = uuid.uuid4().hex, None
            db.execute(
                "INSERT INTO batches (id, chat_id, status, created_at, updated_at) "
                "VALUES (?, ?, 'open', ?, ?)",
                (batch_id, chat_id, _now(), _now()))
        db.execute(
            "INSERT OR IGNORE INTO clips (batch_id, msg_id, file_path) "
            "VALUES (?, ?, ?)", (batch_id, msg.id, path))
        db.execute("UPDATE batches SET updated_at=? WHERE id=?",
                   (_now(), batch_id))
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM clips WHERE batch_id=?",
                           (batch_id,)).fetchone()[0]

        # Repost the prompt under the newest message so the buttons always sit
        # at the bottom of the conversation with an up-to-date count.
        if old_prompt_id:
            try:
                await user.delete_messages(chat_id, old_prompt_id)
            except Exception as e:
                print(f"Couldn't delete old prompt {old_prompt_id}: {e}")
        prompt_id = await _send_prompt(chat_id, batch_id)
        db.execute("UPDATE batches SET prompt_msg_id=? WHERE id=?",
                   (prompt_id, batch_id))
        db.commit()

    log(f"Outgoing {kind} in chat {chat_id} -> batch {batch_id[:8]} "
        f"(now {count} clip(s)), prompt {'sent' if prompt_id else 'FAILED'}")


# --- Companion bot: inline results + button callbacks ---------------------------


@bot.on(events.InlineQuery)
async def on_inline_query(event):
    # Anyone on Telegram can type @bot in any chat; only the owner's own
    # account may pull prompt messages out of it.
    if event.query.user_id != MY_ID:
        await event.answer([], cache_time=300)
        return
    batch_id = (event.text or "").strip()
    row = db.execute("SELECT COUNT(*) FROM clips WHERE batch_id=?",
                     (batch_id,)).fetchone()
    count = row[0] if row else 0
    if not count:
        await event.answer([], cache_time=0)
        return
    article = event.builder.article(
        title="Transcription offer",
        text=_prompt_text(count),
        buttons=_prompt_buttons(batch_id),
    )
    # cache_time=0: Telegram would otherwise cache the article for a repeated
    # query string, serving a stale clip count when a batch grows.
    await event.answer([article], cache_time=0)


@bot.on(events.CallbackQuery)
async def on_button(event):
    data = (event.data or b"").decode(errors="replace")
    if len(data) < 3 or data[0] not in ("p", "s") or data[1] != ":":
        await event.answer()
        return
    action = "plain" if data[0] == "p" else "summary"
    batch_id = data[2:]

    async with batch_lock:
        row = db.execute("SELECT chat_id, status FROM batches WHERE id=?",
                         (batch_id,)).fetchone()
        if row is None:
            await event.answer("This offer has expired.")
            return
        chat_id, status = row
        if status != "open":
            # Also fires on a double-tap while the first tap is mid-processing.
            await event.answer("Already processed (or expired).")
            return
        # Only the chat partner (or Fedor from another device, before the
        # self-delete lands) may spend Groq quota on this batch.
        if event.sender_id not in (chat_id, MY_ID):
            await event.answer("This button isn't for you.")
            return
        db.execute("UPDATE batches SET status='processing', updated_at=? "
                   "WHERE id=?", (_now(), batch_id))
        db.commit()
        clips = db.execute(
            "SELECT msg_id, file_path FROM clips WHERE batch_id=? "
            "ORDER BY msg_id", (batch_id,)).fetchall()

    n = len(clips)
    await event.answer("Transcribing... ⏳")
    try:
        await event.edit(f"Processing {n} message{'s' if n != 1 else ''}... ⏳")
    except Exception:
        pass
    log(f"Processing batch {batch_id[:8]} of {n} as '{action}' "
        f"(chat {chat_id}, pressed by {event.sender_id})")

    try:
        transcripts = []
        for idx, (msg_id, path) in enumerate(clips, 1):
            transcript = await asyncio.to_thread(transcribe_audio, path)
            if not transcript:
                raise RuntimeError(f"transcription failed on clip {idx}/{n}")
            transcripts.append(transcript)
            log(f"Transcribed {idx}/{n} OK ({len(transcript)} chars)")
        combined = "\n\n".join(transcripts)

        if action == "summary":
            summary = await asyncio.to_thread(summarize_text, combined)
            if summary:
                text = (f"🧠 Summary:\n{summary}\n\n"
                        f"📝 Original transcription:\n{combined}")
            else:
                log("Summarization FAILED - sending transcription only")
                text = (f"📝 Transcription (summary failed):\n\n{combined}")
        else:
            text = f"📝 Transcription:\n\n{combined}"

        # Deliver as Fedor, then hide each chunk from his own side. parse_mode
        # None: transcripts routinely contain _ and * that would break Markdown.
        for chunk in _split_chunks(text):
            sent = await user.send_message(chat_id, chunk, parse_mode=None)
            try:
                await user.delete_messages(chat_id, sent.id, revoke=False)
            except Exception as e:
                print(f"Could not hide transcription chunk for self: {e}")

        async with batch_lock:
            db.execute("UPDATE batches SET status='done', updated_at=? "
                       "WHERE id=?", (_now(), batch_id))
            db.commit()
            _delete_batch_files(batch_id)
        try:
            await event.edit("✅ Transcription posted below.")
        except Exception:
            pass
        log(f"Batch {batch_id[:8]} done ({n} clip(s), {len(combined)} chars)")

    except Exception as e:
        print(f"Error processing batch {batch_id[:8]}: {e}")
        traceback.print_exc()
        # Reopen the batch and restore the buttons so the partner can retry.
        async with batch_lock:
            db.execute("UPDATE batches SET status='open', updated_at=? "
                       "WHERE id=?", (_now(), batch_id))
            db.commit()
        try:
            await event.edit(
                "❌ Transcription failed - you can try again.\n\n"
                + _prompt_text(n),
                buttons=_prompt_buttons(batch_id))
        except Exception:
            pass


# --- Expiry sweeper --------------------------------------------------------------


async def sweep_expired():
    while True:
        try:
            cutoff = (datetime.now()
                      - timedelta(hours=BATCH_EXPIRY_HOURS)).isoformat(
                          timespec="seconds")
            async with batch_lock:
                stale = db.execute(
                    "SELECT id, chat_id, prompt_msg_id FROM batches "
                    "WHERE status IN ('open', 'processing') AND updated_at < ?",
                    (cutoff,)).fetchall()
                for batch_id, chat_id, prompt_msg_id in stale:
                    db.execute("UPDATE batches SET status='expired', "
                               "updated_at=? WHERE id=?", (_now(), batch_id))
                    _delete_batch_files(batch_id)
                db.commit()
            for batch_id, chat_id, prompt_msg_id in stale:
                # Best-effort: remove the now-dead prompt from the partner's
                # side too. If it fails the button just answers "expired".
                if prompt_msg_id:
                    try:
                        await user.delete_messages(chat_id, prompt_msg_id)
                    except Exception:
                        pass
            if stale:
                log(f"Expired {len(stale)} stale batch(es)")
        except Exception as e:
            print(f"Expiry sweep error: {e}")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


# --- Startup ----------------------------------------------------------------------


async def resolve_allowed_chats():
    ids = set(ALLOWED_RAW_IDS)
    for name in ALLOWED_NAMES:
        try:
            entity = await user.get_entity(name)
            ids.add(entity.id)
            log(f"Allowlist: @{name} -> {entity.id}")
        except Exception as e:
            log(f"Allowlist: could NOT resolve @{name} ({e}) - entry skipped")
    return ids


async def main():
    global MY_ID, BOT_USERNAME, ALLOWED_CHAT_IDS

    init_db()

    # connect(), not start(): start() would prompt interactively for a phone
    # number when the session is invalid, which hangs forever on the server.
    await user.connect()
    if not await user.is_user_authorized():
        print("Error: SESSION_STRING is missing/expired/revoked. Re-generate it "
              "locally with generate_session.py and redeliver .env.")
        sys.exit(1)
    me = await user.get_me()
    MY_ID = me.id

    await bot.start(bot_token=COMPANION_BOT_TOKEN)
    bot_me = await bot.get_me()
    BOT_USERNAME = bot_me.username

    ALLOWED_CHAT_IDS = await resolve_allowed_chats()
    log(f"Started: user @{me.username} ({MY_ID}), companion @{BOT_USERNAME}, "
        f"{len(ALLOWED_CHAT_IDS)} allowed chat(s), "
        f"expiry {BATCH_EXPIRY_HOURS}h")
    if not ALLOWED_CHAT_IDS:
        log("NOTE: allowlist is empty - the bot is idle (fail-closed).")

    asyncio.create_task(sweep_expired())
    await asyncio.gather(
        user.run_until_disconnected(),
        bot.run_until_disconnected(),
    )


if __name__ == "__main__":
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] Starting Transcriber Userbot...")
    try:
        asyncio.run(main())
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] WARNING: event loop "
              "returned; process exiting.")
    except Exception:
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] FATAL:")
        traceback.print_exc()  # -> teed into logs/main.log
        raise
