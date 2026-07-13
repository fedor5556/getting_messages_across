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
from telethon.tl.types import UpdateReadMessagesContents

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
BATCH_EXPIRY_HOURS = float(os.getenv("BATCH_EXPIRY_HOURS") or "24")
SWEEP_INTERVAL_SECONDS = 30 * 60
TG_LIMIT = 4096
GROQ_FILE_LIMIT = 24 * 1024 * 1024  # Groq rejects uploads over ~25 MB

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
MEDIA_DIR = os.path.join(DATA_DIR, "media")
DB_PATH = os.path.join(DATA_DIR, "state.db")
# Must exist before the clients are constructed below - the bot's .session
# file lives in data/ and Telethon opens it at client creation time.
os.makedirs(MEDIA_DIR, exist_ok=True)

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
# The bot session MUST be a file, not in-memory: an in-memory session re-does
# a full bot login on every restart, and Telegram flood-limits
# ImportBotAuthorization (real incident: 753s FloodWait after a day of
# restart-heavy development). data/ is gitignored; login happens once.
bot = TelegramClient(os.path.join(DATA_DIR, "bot"), API_ID, API_HASH)

# Serialises batch state changes: handlers run as concurrent asyncio tasks, and
# two back-to-back voice messages must not both create a "new" batch.
batch_lock = asyncio.Lock()


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}")


# --- Persistence --------------------------------------------------------------
# Batches survive restarts in SQLite so the offer stays clickable for hours (or
# across a bot restart). Only message IDs are stored - audio is downloaded
# lazily at button-press time, which keeps the prompt instant and stores
# nothing for offers nobody taps. All DB access happens on the event-loop
# thread; only Groq calls go to worker threads.
#
# batch status lifecycle:
#   open -> processing -> done
#   open -> listened   (every clip was played by the partner -> offer retracted)
#   open|processing -> expired
#   processing -> open (on failure, so the button can be retried)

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
        PRIMARY KEY (batch_id, msg_id))""")
    db.commit()


def _now():
    return datetime.now().isoformat(timespec="seconds")


# --- Prompt content ------------------------------------------------------------


def _is_transcribable(msg):
    """ONLY voice messages and round video-notes. Anything reached through
    msg.video is deliberately out: GIFs/video-stickers have no audio track
    (Groq 400 poisoned a batch), link previews expose the linked page's video
    (a pasted YouTube URL offered to 'transcribe' it), and Fedor doesn't want
    regular video files transcribed either."""
    return bool(msg.voice or msg.video_note)


def _prompt_text(n):
    if n <= 1:
        return "🎤 Transcribe?"
    return f"🎤 Transcribe {n} messages?"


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
# partner can tap them without ever starting the bot.
#
# The prompt stays visible on Fedor's side too: deleting it for-self (tried
# first) breaks reposting - a delete-for-everyone of a message you no longer
# have silently does nothing, so old prompts piled up on the partner's side.
# Owning our copy is what makes every replace/retract below actually work.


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
    return sent.id


async def _replace_prompt(chat_id, batch_id, old_prompt_id):
    """Delete the old prompt (for both sides) and post a fresh one at the
    bottom of the chat with the current clip count. Caller holds batch_lock."""
    if old_prompt_id:
        try:
            await user.delete_messages(chat_id, old_prompt_id)
        except Exception as e:
            print(f"Couldn't delete old prompt {old_prompt_id}: {e}")
    prompt_id = await _send_prompt(chat_id, batch_id)
    db.execute("UPDATE batches SET prompt_msg_id=?, updated_at=? WHERE id=?",
               (prompt_id, _now(), batch_id))
    db.commit()
    return prompt_id


@user.on(events.NewMessage(outgoing=True))
async def on_outgoing_media(event):
    msg = event.message
    if not event.is_private:
        return
    if not _is_transcribable(msg):
        return
    chat_id = event.chat_id
    if chat_id not in ALLOWED_CHAT_IDS:
        return
    if msg.file and msg.file.size and msg.file.size > GROQ_FILE_LIMIT:
        log(f"Skipping media {msg.id} in chat {chat_id}: "
            f"{msg.file.size} bytes exceeds the Groq upload limit")
        return

    kind = "voice" if msg.voice else "video_note"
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
        db.execute("INSERT OR IGNORE INTO clips (batch_id, msg_id) VALUES (?, ?)",
                   (batch_id, msg.id))
        count = db.execute("SELECT COUNT(*) FROM clips WHERE batch_id=?",
                           (batch_id,)).fetchone()[0]
        prompt_id = await _replace_prompt(chat_id, batch_id, old_prompt_id)

    log(f"Outgoing {kind} in chat {chat_id} -> batch {batch_id[:8]} "
        f"(now {count} clip(s)), prompt {'sent' if prompt_id else 'FAILED'}")


# --- Listened detection -----------------------------------------------------------
# When the partner plays a voice/video-note, Telegram sends the sender an
# UpdateReadMessagesContents naming the played message IDs (that's what fills
# in the little circle next to the message). A played message no longer needs
# a transcription: drop it from its batch, repost the prompt with the reduced
# count, and when nothing is left retract the offer for both sides.
# (Message IDs are one global sequence for a user account, so incoming voices
# Fedor plays simply never match any stored clip ID.)


@user.on(events.Raw(types=UpdateReadMessagesContents))
async def on_media_listened(update):
    ids = list(update.messages or [])
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    async with batch_lock:
        hits = db.execute(
            f"SELECT DISTINCT b.id, b.chat_id, b.prompt_msg_id "
            f"FROM batches b JOIN clips c ON c.batch_id = b.id "
            f"WHERE b.status='open' AND c.msg_id IN ({marks})", ids).fetchall()
        for batch_id, chat_id, prompt_msg_id in hits:
            db.execute(
                f"DELETE FROM clips WHERE batch_id=? AND msg_id IN ({marks})",
                [batch_id] + ids)
            remaining = db.execute(
                "SELECT COUNT(*) FROM clips WHERE batch_id=?",
                (batch_id,)).fetchone()[0]
            if remaining == 0:
                db.execute("UPDATE batches SET status='listened', updated_at=? "
                           "WHERE id=?", (_now(), batch_id))
                db.commit()
                if prompt_msg_id:
                    try:
                        await user.delete_messages(chat_id, prompt_msg_id)
                    except Exception as e:
                        print(f"Couldn't retract prompt {prompt_msg_id}: {e}")
                log(f"Batch {batch_id[:8]} fully listened - offer retracted")
            else:
                await _replace_prompt(chat_id, batch_id, prompt_msg_id)
                log(f"Batch {batch_id[:8]}: clip(s) listened, "
                    f"{remaining} remaining")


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
        # Only the chat partner (or Fedor himself) may spend Groq quota.
        if event.sender_id not in (chat_id, MY_ID):
            await event.answer("This button isn't for you.")
            return
        db.execute("UPDATE batches SET status='processing', updated_at=? "
                   "WHERE id=?", (_now(), batch_id))
        db.commit()
        clip_ids = [r[0] for r in db.execute(
            "SELECT msg_id FROM clips WHERE batch_id=? ORDER BY msg_id",
            (batch_id,))]

    n = len(clip_ids)
    await event.answer("Transcribing... ⏳")
    try:
        await event.edit(f"Transcribing {n} message{'s' if n != 1 else ''}... ⏳")
    except Exception:
        pass
    log(f"Processing batch {batch_id[:8]} of {n} as '{action}' "
        f"(chat {chat_id}, pressed by {event.sender_id})")

    temp_files = []
    try:
        # Audio is fetched only now (lazy): the original messages are still in
        # the chat, and this keeps the prompt path instant.
        msgs = await user.get_messages(chat_id, ids=clip_ids)
        # Same predicate as intake: heals batches that already contain a
        # non-transcribable clip from before this filter existed.
        msgs = [m for m in msgs if m is not None and _is_transcribable(m)]
        if not msgs:
            raise RuntimeError("original messages are no longer available")

        transcripts = []
        for idx, m in enumerate(msgs, 1):
            ext = ".ogg" if m.voice else ".mp4"
            target = os.path.join(MEDIA_DIR, f"clip_{chat_id}_{m.id}{ext}")
            path = await m.download_media(file=target)
            if not path:
                raise RuntimeError(f"download failed for message {m.id}")
            temp_files.append(path)
            transcript = await asyncio.to_thread(transcribe_audio, path)
            if not transcript:
                raise RuntimeError(
                    f"transcription failed on clip {idx}/{len(msgs)}")
            transcripts.append(transcript)
            log(f"Transcribed {idx}/{len(msgs)} OK ({len(transcript)} chars)")

        if len(transcripts) == 1:
            combined = transcripts[0]
        else:
            # Timestamp each block (message send time, local clock) so the
            # reader can match transcripts to messages even when some clips
            # were played and dropped out of the batch.
            combined = "\n\n".join(
                f"Message {i} ({m.date.astimezone():%H:%M}):\n{t}"
                for i, (m, t) in enumerate(zip(msgs, transcripts), 1))

        if action == "summary":
            summary = await asyncio.to_thread(summarize_text, combined)
            if summary:
                text = (f"🧠 Summary:\n{summary}\n\n"
                        f"📝 Transcription:\n{combined}")
            else:
                log("Summarization FAILED - sending transcription only")
                text = f"📝 Transcription (summary failed):\n\n{combined}"
        else:
            text = f"📝 Transcription:\n\n{combined}"

        # The transcription REPLACES the prompt message (edit-in-place, buttons
        # gone). Overflow beyond Telegram's 4096-char edit limit continues as
        # ordinary messages from Fedor, visible to both sides.
        chunks = _split_chunks(text)
        edited = False
        try:
            await event.edit(chunks[0], parse_mode=None)
            edited = True
        except Exception as e:
            print(f"Could not edit prompt into transcription: {e}")
        for chunk in chunks[1:] if edited else chunks:
            await user.send_message(chat_id, chunk, parse_mode=None)

        async with batch_lock:
            db.execute("UPDATE batches SET status='done', updated_at=? "
                       "WHERE id=?", (_now(), batch_id))
            db.commit()
        log(f"Batch {batch_id[:8]} done ({len(transcripts)} clip(s), "
            f"{len(combined)} chars)")

    except Exception as e:
        print(f"Error processing batch {batch_id[:8]}: {e}")
        traceback.print_exc()
        # Reopen the batch and restore the buttons so the partner can retry.
        async with batch_lock:
            db.execute("UPDATE batches SET status='open', updated_at=? "
                       "WHERE id=?", (_now(), batch_id))
            db.commit()
        try:
            await event.edit("❌ Transcription failed - you can try again.\n"
                             + _prompt_text(n),
                             buttons=_prompt_buttons(batch_id))
        except Exception:
            pass
    finally:
        for path in temp_files:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError as e:
                print(f"Failed to delete temp file {path}: {e}")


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
                db.commit()
            for batch_id, chat_id, prompt_msg_id in stale:
                # Remove the dead prompt from both sides; if it fails the
                # button just answers "expired".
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
