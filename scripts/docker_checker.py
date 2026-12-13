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
import update_checker as uc

TG_API = "https://api.telegram.org/bot{token}/{method}"
MAX_MSG_LEN = 3500


def build_message(
    offers: list[dict], warnings: list[str], system_pending: int = 0
) -> tuple[str, list[list[dict]]]:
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

    ready = [o for o in offers if du.bulk_eligible(o)]
    if len(ready) > 1:
        keyboard.insert(0, [{"text": f"Update all ({len(ready)})", "callback_data": "dk:all"}])
        if len(ready) < len(offers):
            lines += ["", "Update all skips [MAJOR] bumps and anything needing a manual edit."]

    if system_pending and ready:
        keyboard.insert(
            0,
            [{"text": f"Update everything (system + {len(ready)})", "callback_data": "dk:every"}],
        )
        lines += [
            "",
            f"Update everything: {system_pending} system package(s) first, then the {len(ready)} "
            "safe Docker update(s). Refused while the printer is busy; a reboot may be needed after.",
        ]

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

    system_pending = 0
    try:
        pending = [uc.run_checkupdates(), uc.run_cmd(["paru", "-Qua"])]
        system_pending = sum(len(p.splitlines()) for p in pending if p)
    except Exception as exc:  # no button, but the Docker offers still go out
        print(f"warning: system update check failed: {exc}", file=sys.stderr)
    text, keyboard = build_message(offers, warnings, system_pending)
    if dry:
        print(text)
        return 0

    du.save_offers(offers)
    send(token, chat_id, text, keyboard)
    return 0


if __name__ == "__main__":
    sys.exit(main())
