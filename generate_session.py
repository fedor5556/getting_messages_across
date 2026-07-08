"""One-time, LOCAL-ONLY helper: log in as your Telegram account and print the
StringSession for .env.

Run it on YOUR PC (never on the server - it needs interactive phone/code input):

    venv\\Scripts\\python.exe generate_session.py

It asks for API_ID / API_HASH (https://my.telegram.org), then your phone number
and the login code Telegram sends you (and your 2FA password if you have one).

The printed string IS a full login to your account: anyone holding it can read
and send messages as you. Put it in .env as SESSION_STRING, deliver it to the
server only via the .env DM channel, and never commit or paste it anywhere else.
"""
import sys

from telethon.sessions import StringSession
from telethon.sync import TelegramClient


def main():
    api_id = input("API_ID: ").strip()
    api_hash = input("API_HASH: ").strip()
    if not api_id.isdigit() or not api_hash:
        print("API_ID must be a number and API_HASH non-empty. Aborting.")
        sys.exit(1)

    with TelegramClient(StringSession(), int(api_id), api_hash) as client:
        session_string = client.session.save()
        me = client.get_me()

    print()
    print(f"Logged in as: {me.first_name} (@{me.username}, id {me.id})")
    print()
    print("Add this line to .env (KEEP IT SECRET - it is a full account login):")
    print()
    print(f"SESSION_STRING={session_string}")


if __name__ == "__main__":
    main()
