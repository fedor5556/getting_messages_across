# Transcriber_userbot

Userbot (my real Telegram session, Telethon) that offers transcriptions of MY
outgoing voice / video-note / video messages to chat partners. Both sides see
a "via @bot" prompt with Plain/Summary buttons (a companion bot renders the
buttons — user accounts can't; keeping my copy visible is what makes
replace/retract deletes work). A button tap edits the prompt message itself
into the transcription. Voice/video-notes the partner actually PLAYS drop out
of the batch (detected via UpdateReadMessagesContents — the "listened circle"
update); when all are played the offer deletes itself for both sides.
Transcription: Groq whisper-large-v3, summary: llama-3.3-70b-versatile.
Private chats only, allowlisted partners only (fail-closed), batches survive
restarts in `data/state.db` (message IDs only — audio downloads lazily at
button-press time, so prompts are instant).

## Run
- `COMPLETE_LAUNCH.bat` (server, hands off to the Admin_hub runner) or
  `RUN_APP.bat` (visible window). Stop with `STOP_ALL.bat`.
- Entry point: `venv\Scripts\python.exe src\main.py`.

## Secrets (.env — see .env.example)
`API_ID`, `API_HASH`, `SESSION_STRING`, `COMPANION_BOT_TOKEN`, `GROQ_API_KEY`,
`ALLOWED_CHATS`, `BATCH_EXPIRY_HOURS`, `POLISH_TRANSCRIPTS`,
`TRANSCRIBE_LANGUAGE`.

Generate `SESSION_STRING` **locally, once**: `venv\Scripts\python.exe generate_session.py`
(interactive phone/code login — never run on the server). The string is a full
account login; deliver only via the .env DM channel.

The companion bot needs **inline mode enabled**: send `/setinline` to @BotFather.

## How a batch works
Every outgoing voice in an allowed chat joins the chat's open batch (text
messages in between don't split it). The prompt is reposted with the running
count; a button tap finalises the batch, downloads the clips, and transcribes
them in order into the prompt message. A clip the partner plays leaves the
batch (prompt count shrinks; at zero the offer retracts for both). Unanswered
offers expire after `BATCH_EXPIRY_HOURS` (default 24h).

## Readability pass
Whisper hears well but types badly: it returns one unbroken run-on block with
every "uh"/"ну вот" intact. So each transcript goes through a second cheap
llama-3.3-70b call that fixes only the typography — punctuation, sentence
boundaries, paragraph breaks, disfluencies — and is forbidden from summarising,
translating, answering, or adding anything. Clips are polished concurrently
(~1s for a whole batch).

It is **best-effort**: every failure path returns whisper's raw text, because
an ugly transcript is an annoyance while a silently shortened one is a lie
about what was said. A result is rejected and retried (at a higher temperature,
so it actually resamples) when it is empty, when its length falls outside
0.6–1.8× the source, or when it introduces an alphabet the speaker never used —
that last check is what catches both a whole-message translation and
llama's habit of rendering Russian "теперь" as the Czech "nyní". Measured over
10 runs on a 1.5k-char Russian transcript: 1 fell back to raw, 0 lost content.
Kill switch: `POLISH_TRANSCRIPTS=0`.

## Ops note
Python 3.14 venv on Windows: each launch shows as TWO python PIDs (venv
launcher + real interpreter child) — that's one instance, not two.
