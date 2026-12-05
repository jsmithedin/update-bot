#!/usr/bin/env -S uv run --script
# /// script
# dependencies = ["requests"]
# ///
"""Daily Docker image check — Telegram message with update buttons.

  --dry-run   print the message and check results; send nothing, save no state
"""

import os
import sys

import requests

import docker_updates as du

TG_API = "https://api.telegram.org/bot{token}/{method}"
MAX_MSG_LEN = 3500


def build_message(offers: list[dict], warnings: list[str]) -> tuple[str, list[list[dict]]]:
    pulls = [o for o in offers if o["kind"] == "pull"]
    bumps = [o for o in offers if o["kind"] == "bump"]
    lines = ["Docker updates available"]
    keyboard: list[list[dict]] = []

    if pulls:
        lines += ["", "Newer images (pull + recreate):"]
        for o in pulls:
            lines.append(f"• {o['project']}: {', '.join(o['services'])}")
            keyboard.append(
                [{"text": f"Update {o['project']} ({len(o['services'])})", "callback_data": f"dk:{o['id']}"}]
            )
    if bumps:
        lines += ["", "Pinned versions with a newer tag:"]
        for o in bumps:
            note = ""
            if o["major"]:
                note += " [MAJOR]"
            if not o["file"]:
                note += " [edit by hand: not found in compose file]"
            elif not o["writable"]:
                note += " [file not writable: manual edit]"
            lines.append(f"• {o['project']}/{', '.join(o['services'])}: {o['from_tag']} → {o['to_tag']}{note}")
            short = o["from"].rsplit("/", 1)[-1].split(":")[0]
            keyboard.append(
                [{"text": f"Bump {short} → {o['to_tag']}", "callback_data": f"dk:{o['id']}"}]
            )
    if warnings:
        lines += ["", "Warnings:"] + [f"• {w}" for w in warnings[:5]]

    text = "\n".join(lines)
    if len(text) > MAX_MSG_LEN:
        text = text[: MAX_MSG_LEN - 1] + "…"
    return text, keyboard


def send(token: str, chat_id: str, text: str, keyboard: list[list[dict]]) -> None:
    payload: dict = {"chat_id": chat_id, "text": text}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    resp = requests.post(
        TG_API.format(token=token, method="sendMessage"), json=payload, timeout=30
    )
    resp.raise_for_status()
    if not resp.json().get("ok"):
        raise RuntimeError(f"Telegram API error: {resp.text}")


def main() -> int:
    dry = "--dry-run" in sys.argv
    token = os.environ.get("TG_BOT_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")
    if not dry and (not token or not chat_id):
        print("TG_BOT_TOKEN and TG_CHAT_ID must be set", file=sys.stderr)
        return 1

    ignore = [i.strip() for i in os.environ.get("DOCKER_UPDATE_IGNORE", "").split(",")]
    offers, warnings = du.check_all(
        du.parse_roots(), ignore, log=lambda m: print(m, file=sys.stderr)
    )
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)

    if not offers:
        print("No Docker updates.", file=sys.stderr)
        return 0

    text, keyboard = build_message(offers, warnings)
    if dry:
        print(text)
        return 0

    du.save_offers(offers)
    send(token, chat_id, text, keyboard)
    return 0


if __name__ == "__main__":
    sys.exit(main())
