# Transcriber_userbot

Userbot (my real Telegram session, Telethon) that offers transcriptions of MY
outgoing voice / video-note / video messages to chat partners. The partner sees
a "via @bot" prompt with Plain/Summary buttons (a companion bot renders the
buttons — user accounts can't); on my side the prompt and the transcription are
deleted-for-self, so my chat stays clean. Transcription: Groq whisper-large-v3,
summary: llama-3.3-70b-versatile. Private chats only, allowlisted partners only
(fail-closed), batches survive restarts in `data/state.db`.

## Run
- `COMPLETE_LAUNCH.bat` (server, hands off to the Admin_hub runner) or
  `RUN_APP.bat` (visible window). Stop with `STOP_ALL.bat`.
- Entry point: `venv\Scripts\python.exe src\main.py`.

## Secrets (.env — see .env.example)
`API_ID`, `API_HASH`, `SESSION_STRING`, `COMPANION_BOT_TOKEN`, `GROQ_API_KEY`,
`ALLOWED_CHATS`, `BATCH_EXPIRY_HOURS`.

Generate `SESSION_STRING` **locally, once**: `venv\Scripts\python.exe generate_session.py`
(interactive phone/code login — never run on the server). The string is a full
account login; deliver only via the .env DM channel.

The companion bot needs **inline mode enabled**: send `/setinline` to @BotFather.

## How a batch works
Every outgoing voice in an allowed chat downloads to `data/media/` and joins the
chat's open batch (text messages in between don't split it). The prompt is
reposted with the running count; a button tap finalises the batch and
transcribes all clips in order. Unanswered offers expire after
`BATCH_EXPIRY_HOURS` (default 24h).
