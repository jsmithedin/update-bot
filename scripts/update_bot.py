#!/usr/bin/env -S uv run --script
# /// script
# dependencies = ["requests"]
# ///
"""Long-polling Telegram listener for inline update callbacks.

IMPORTANT: Only one process may long-poll getUpdates per bot token. Before
deploying, confirm no other service (e.g. arr-stack notifications) uses
getUpdates on the same TG_BOT_TOKEN — a second consumer gets HTTP 409s.
"""

import fcntl
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests

import docker_updates as du

TG_API = "https://api.telegram.org/bot{token}/{method}"
MAX_MSG_LEN = 3500
CALLBACK_DATA = "sysupdate:run"
POLL_TIMEOUT = 30
UPDATE_TIMEOUT = 3600
PROGRESS_INTERVAL = 180
DOCKER_TIMEOUT = 1800
OFFSET_PATH = Path.home() / ".cache" / "update-bot-offset"
LOCK_PATH = Path.home() / ".cache" / "update-bot.lock"
CHECKUPDATES = "/usr/bin/checkupdates"


def cmd_env() -> dict[str, str]:
    """Environment for pacman/paru subprocesses (see update_checker.py)."""
    env = os.environ.copy()
    env["HOME"] = os.path.expanduser("~")
    system = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    env["PATH"] = f"{system}:{env.get('PATH', '')}"
    env["TMPDIR"] = "/tmp"
    return env


def parse_checkupdates(result: subprocess.CompletedProcess[str]) -> str:
    """Return pending repo updates, or "" if none (see update_checker.py)."""
    code = result.returncode
    out = result.stdout.strip()
    err = result.stderr.strip()

    if code == 0:
        return out
    if code == 1:
        if out:
            return out
        detail = err or "(no output)"
        raise RuntimeError(f"checkupdates failed (exit 1): {detail}")
    if code == 2:
        # exit 2 means "no updates available" — stderr may contain sync noise, ignore it
        return out
    detail = err or out or "(no output)"
    raise RuntimeError(f"checkupdates failed (exit {code}): {detail}")


def run_checkupdates() -> str:
    result = subprocess.run(
        [CHECKUPDATES],
        capture_output=True,
        text=True,
        env=cmd_env(),
    )
    return parse_checkupdates(result)


def tg_request(token: str, method: str, **payload) -> dict:
    resp = requests.post(
        TG_API.format(token=token, method=method),
        json=payload,
        timeout=POLL_TIMEOUT + 10,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error ({method}): {data}")
    return data


def send_message(token: str, chat_id: str, text: str) -> int:
    data = tg_request(token, "sendMessage", chat_id=chat_id, text=text)
    return data["result"]["message_id"]


def edit_message(token: str, chat_id: str, message_id: int, text: str) -> None:
    tg_request(
        token,
        "editMessageText",
        chat_id=chat_id,
        message_id=message_id,
        text=text,
    )


def answer_callback(token: str, query_id: str, **kwargs) -> None:
    """Acknowledge a button press. Failure (e.g. stale query id) is not fatal."""
    try:
        tg_request(token, "answerCallbackQuery", callback_query_id=query_id, **kwargs)
    except Exception as exc:
        print(f"answerCallbackQuery failed: {exc}", file=sys.stderr)


def truncate(text: str, limit: int = MAX_MSG_LEN) -> str:
    if len(text) <= limit:
        return text
    return "…\n" + text[-(limit - 2) :]


def format_elapsed(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def load_offset() -> int:
    try:
        return int(OFFSET_PATH.read_text().strip())
    except (FileNotFoundError, ValueError):
        return 0


def save_offset(offset: int) -> None:
    OFFSET_PATH.parent.mkdir(parents=True, exist_ok=True)
    OFFSET_PATH.write_text(str(offset))


def run_query_cmd(cmd: list[str]) -> str:
    if cmd == ["checkupdates"]:
        return run_checkupdates()
    result = subprocess.run(cmd, capture_output=True, text=True, env=cmd_env())
    if result.returncode not in (0, 1):
        parts = [s for s in (result.stderr.strip(), result.stdout.strip()) if s]
        detail = "\n".join(parts) if parts else "(no output)"
        raise RuntimeError(f"{cmd[0]} failed (exit {result.returncode}): {detail}")
    return result.stdout.strip()


def list_pending_updates() -> tuple[str, str]:
    return run_checkupdates(), run_query_cmd(["paru", "-Qua"])


def format_remaining(
    repo: str, aur: str, *, verification_failed: bool = False
) -> str:
    if verification_failed:
        return "Remaining updates: could not verify"
    if not repo and not aur:
        return "Remaining updates: none"
    parts: list[str] = []
    if repo:
        parts.append(f"Repo:\n{repo}")
    if aur:
        parts.append(f"AUR:\n{aur}")
    return "Still pending:\n\n" + "\n\n".join(parts)


def parse_failure_reason(output: str, exit_code: int) -> str | None:
    if exit_code == 0:
        return None

    lower = output.lower()
    if "unable to lock database" in lower:
        return "pacman database locked (another package manager may be running)"
    if "no space left on device" in lower:
        return "disk full"
    if re.search(
        r"incorrect password|authentication failure|a password is required",
        output,
        re.IGNORECASE,
    ):
        return "sudo blocked — check sudoers"
    if "failed to synchronize" in lower or "could not resolve host" in lower:
        return "network or mirror error"
    if "error: target not found" in lower:
        return "package not found in repos"

    match = re.search(r"error making:\s*(\S+)", output)
    if match:
        return f"AUR build failed for {match.group(1)}"
    if "error making:" in lower or "==> error:" in lower:
        return "AUR build failed"

    return None


def build_result_message(
    exit_code: int,
    output: str,
    repo: str,
    aur: str,
    *,
    timed_out: bool = False,
    verification_failed: bool = False,
) -> str:
    if timed_out:
        header = f"Update failed (timed out after {UPDATE_TIMEOUT}s)."
    elif exit_code == 0:
        header = "Update complete."
    else:
        reason = parse_failure_reason(output, exit_code)
        header = f"Update failed — {reason}" if reason else f"Update failed (exit {exit_code})."

    body = f"{header}\n\n{format_remaining(repo, aur, verification_failed=verification_failed)}"
    if output and (timed_out or exit_code != 0):
        remaining = MAX_MSG_LEN - len(body) - 2
        if remaining > 200:
            body += "\n\n" + truncate(output, remaining)
    return body


class UpdateLock:
    def __init__(self) -> None:
        self._fd: int | None = None

    def acquire(self) -> bool:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None


def run_system_update(
    token: str,
    chat_id: str,
    progress_message_id: int,
) -> tuple[int, str]:
    start = time.monotonic()
    last_edit = start
    proc = subprocess.Popen(
        ["paru", "-Syu", "--noconfirm"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=cmd_env(),
    )

    try:
        while proc.poll() is None:
            elapsed = time.monotonic() - start
            if elapsed > UPDATE_TIMEOUT:
                proc.kill()
                proc.wait()
                stdout, stderr = proc.communicate()
                output = (stdout + stderr).strip()
                raise subprocess.TimeoutExpired(proc.args, UPDATE_TIMEOUT, output)

            now = time.monotonic()
            if now - last_edit >= PROGRESS_INTERVAL:
                edit_message(
                    token,
                    chat_id,
                    progress_message_id,
                    f"Update running… ({format_elapsed(elapsed)} elapsed)",
                )
                last_edit = now
            time.sleep(5)
    except subprocess.TimeoutExpired:
        raise
    except Exception:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise

    stdout, stderr = proc.communicate()
    output = (stdout + stderr).strip()
    return proc.returncode, output


def do_system_update(token: str, chat_id: str) -> bool:
    """Run the Arch update and report it. The caller holds the update lock. True on success."""
    progress_message_id = send_message(token, chat_id, "Starting update...")
    timed_out = False
    output = ""
    verification_failed = False

    try:
        exit_code, output = run_system_update(token, chat_id, progress_message_id)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = -1
        output = (exc.output or "").strip() if isinstance(exc.output, str) else ""

    try:
        repo, aur = list_pending_updates()
    except Exception as exc:
        print(f"Post-update check failed: {exc}", file=sys.stderr)
        repo, aur = "", ""
        verification_failed = True

    body = build_result_message(
        exit_code,
        output,
        repo,
        aur,
        timed_out=timed_out,
        verification_failed=verification_failed,
    )
    send_message(token, chat_id, body)
    return exit_code == 0 and not timed_out


def handle_callback(token: str, chat_id: str, query: dict) -> None:
    query_id = query["id"]
    lock = UpdateLock()
    if not lock.acquire():
        answer_callback(token, query_id, text="Update already in progress", show_alert=True)
        return

    try:
        answer_callback(token, query_id)
        do_system_update(token, chat_id)
    finally:
        lock.release()


def run_logged(
    cmd: list[str],
    cwd: Path,
    token: str,
    chat_id: str,
    message_id: int,
    label: str,
) -> tuple[int, str]:
    """Run cmd, editing the progress message periodically. Output goes to a temp
    file (not a pipe) so a chatty `docker compose pull` cannot fill a pipe and hang."""
    import tempfile

    start = last_edit = time.monotonic()
    with tempfile.TemporaryFile("w+") as out:
        proc = subprocess.Popen(
            cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, text=True, env=cmd_env()
        )
        while proc.poll() is None:
            now = time.monotonic()
            if now - start > DOCKER_TIMEOUT:
                proc.kill()
                proc.wait()
                out.seek(0)
                return -1, out.read() + f"\n(timed out after {DOCKER_TIMEOUT}s)"
            if now - last_edit >= PROGRESS_INTERVAL:
                edit_message(
                    token, chat_id, message_id,
                    f"{label}… ({format_elapsed(now - start)} elapsed)",
                )
                last_edit = now
            time.sleep(3)
        out.seek(0)
        return proc.returncode, out.read().strip()


def apply_docker_offer(token: str, chat_id: str, offer: dict) -> str:
    """Execute a pull or bump offer; return the result message."""
    roots = du.parse_roots()
    proj = du.find_project(offer["project"], roots)
    if proj is None:
        return f"{offer['project']}: project not found any more (containers removed?)"

    services = offer["services"]
    mid = send_message(token, chat_id, f"Updating {proj.name}…")
    backup: tuple[Path, str] | None = None

    if offer["kind"] == "bump":
        try:
            backup = du.bump_compose_file(proj.files, offer["from"], offer["to"])
        except (PermissionError, RuntimeError) as exc:
            return f"Bump {offer['from_tag']} → {offer['to_tag']} not applied.\n{exc}"
        edit_message(
            token, chat_id, mid,
            f"Updating {proj.name}: {offer['from']} → {offer['to']}…",
        )

    code, output = run_logged(
        [*proj.base_cmd(), "pull", "--quiet", *services], proj.workdir,
        token, chat_id, mid, f"Pulling {proj.name}",
    )
    if code == 0:
        code, output = run_logged(
            [*proj.base_cmd(), "up", "-d"], proj.workdir,
            token, chat_id, mid, f"Recreating {proj.name}",
        )

    if code != 0 and backup:
        backup[0].write_text(backup[1])
        header = f"{proj.name} update failed (exit {code}); compose file reverted."
        return header + "\n\n" + truncate(output, MAX_MSG_LEN - len(header) - 2)
    if code != 0:
        header = f"{proj.name} update failed (exit {code})."
        return header + "\n\n" + truncate(output, MAX_MSG_LEN - len(header) - 2)

    problems = du.verify_project(proj)
    reclaimed = du.prune_dangling()
    what = (
        f"{offer['from_tag']} → {offer['to_tag']}"
        if backup
        else ", ".join(services)
    )
    lines = [f"{proj.name}: updated ({what})."]
    if problems:
        lines.append("Problems after update:\n" + "\n".join(f"• {p}" for p in problems))
        if backup:
            lines.append(
                f"The compose file keeps the new tag; revert with git checkout or edit {backup[0]}."
            )
    else:
        lines.append("All containers running.")
    if backup:
        in_git = (
            du.sh(
                ["git", "-C", str(backup[0].parent), "rev-parse", "--is-inside-work-tree"]
            ).returncode
            == 0
        )
        lines.append(
            f"Edited {backup[0]}"
            + (" — uncommitted change, commit when happy." if in_git else ".")
        )
    lines.append(f"Pruned dangling images: reclaimed {reclaimed}.")
    return "\n".join(lines)


def handle_docker_callback(token: str, chat_id: str, query: dict) -> None:
    query_id = query["id"]
    oid = query["data"].split(":", 1)[1]
    offer = du.load_offer(oid)
    if offer is None:
        answer_callback(
            token, query_id,
            text="Offer expired or already applied — wait for the next check",
            show_alert=True,
        )
        return

    lock = UpdateLock()
    if not lock.acquire():
        answer_callback(token, query_id, text="Another update is in progress", show_alert=True)
        return

    try:
        answer_callback(token, query_id)
        du.drop_offer(oid)  # one shot: a double tap cannot apply twice
        try:
            body = apply_docker_offer(token, chat_id, offer)
        except Exception as exc:
            body = f"{offer['project']}: update crashed: {exc}"
        send_message(token, chat_id, truncate(body))
    finally:
        lock.release()


def do_docker_batch(token: str, chat_id: str, todo: list[dict]) -> int:
    """Apply offers one after another and send a summary. Caller holds the lock.
    Returns the number that need attention."""
    send_message(token, chat_id, f"Updating {len(todo)} Docker item(s), one at a time…")
    summary: list[str] = []
    for offer in todo:
        du.drop_offer(offer["id"])  # one shot, as for a single button
        try:
            body = apply_docker_offer(token, chat_id, offer)
        except Exception as exc:
            body = f"{offer['project']}: update crashed: {exc}"
        ok = "All containers running." in body
        if not ok:
            send_message(token, chat_id, truncate(body))  # full detail for anything not clean
        summary.append(("✓ " if ok else "✗ ") + body.splitlines()[0])
    failed = sum(1 for line in summary if line.startswith("✗"))
    head = "All Docker updates applied." if not failed else f"{failed} of {len(summary)} need attention."
    send_message(token, chat_id, truncate(head + "\n\n" + "\n".join(summary)))
    return failed


def handle_docker_all(token: str, chat_id: str, query: dict) -> None:
    """One approval for every safe pending offer, applied one after another."""
    query_id = query["id"]
    todo = [o for o in du.load_offers() if du.bulk_eligible(o)]
    if not todo:
        answer_callback(
            token, query_id,
            text="Nothing left to update: offers expired or already applied",
            show_alert=True,
        )
        return

    lock = UpdateLock()
    if not lock.acquire():
        answer_callback(token, query_id, text="Another update is in progress", show_alert=True)
        return

    try:
        answer_callback(token, query_id)
        do_docker_batch(token, chat_id, todo)
    finally:
        lock.release()


PRINTER_STATUS_URL = os.environ.get("PRINTER_STATUS_URL", "http://localhost:8088/api/status")
PRINTER_IDLE = 1  # elegoo-web machine_status.status: 1 = Idle


def printer_state() -> tuple[str, str]:
    """-> (verdict, detail). verdict is "idle", "busy" or "unknown" (not configured/unreachable)."""
    if not PRINTER_STATUS_URL:
        return "unknown", "printer check disabled"
    try:
        resp = requests.get(PRINTER_STATUS_URL, timeout=5)
        resp.raise_for_status()
        status = resp.json()["status"]["machine_status"]["status"]
    except Exception as exc:
        return "unknown", f"could not check the printer ({type(exc).__name__})"
    if status == PRINTER_IDLE:
        return "idle", "printer idle"
    return "busy", f"printer status code {status}"


def reboot_needed() -> bool:
    """True when the running kernel's modules were replaced by the update."""
    return not Path("/usr/lib/modules", os.uname().release).is_dir()


def handle_everything(token: str, chat_id: str, query: dict) -> None:
    """System update first, then every safe Docker update. Refuses while the printer is busy."""
    query_id = query["id"]
    verdict, detail = printer_state()
    if verdict == "busy":
        answer_callback(
            token, query_id,
            text=f"Not now: the printer is busy ({detail}). Try again when it is idle.",
            show_alert=True,
        )
        return

    lock = UpdateLock()
    if not lock.acquire():
        answer_callback(token, query_id, text="Another update is in progress", show_alert=True)
        return

    try:
        answer_callback(token, query_id)
        note = " (printer check failed, carrying on)" if verdict == "unknown" else ""
        send_message(token, chat_id, f"Updating everything: system packages first, then Docker.{note}")
        if not do_system_update(token, chat_id):
            send_message(
                token, chat_id,
                "System update did not finish cleanly, so the Docker updates were not started.",
            )
            return
        todo = [o for o in du.load_offers() if du.bulk_eligible(o)]
        failed = do_docker_batch(token, chat_id, todo) if todo else 0
        if not todo:
            send_message(token, chat_id, "No Docker updates were pending.")
        if reboot_needed():
            send_message(
                token, chat_id,
                "Reboot needed: the running kernel was replaced. Do it when the printer is idle.",
            )
        elif failed:
            send_message(token, chat_id, "Done, but some Docker updates need attention (see above).")
    finally:
        lock.release()


def process_update(token: str, chat_id: str, update: dict) -> None:
    query = update.get("callback_query")
    if not query:
        return

    data = query.get("data") or ""
    if data != CALLBACK_DATA and not data.startswith("dk:"):
        return

    message = query.get("message") or {}
    msg_chat = message.get("chat") or {}
    msg_chat_id = str(msg_chat.get("id", ""))
    if msg_chat_id != str(chat_id):
        return

    if data == "dk:every":
        handle_everything(token, chat_id, query)
    elif data == "dk:all":
        handle_docker_all(token, chat_id, query)
    elif data.startswith("dk:"):
        handle_docker_callback(token, chat_id, query)
    else:
        handle_callback(token, chat_id, query)


def poll_loop(token: str, chat_id: str) -> None:
    offset = load_offset()

    while True:
        data = tg_request(
            token,
            "getUpdates",
            offset=offset,
            timeout=POLL_TIMEOUT,
            allowed_updates=["callback_query"],
        )
        updates = data.get("result", [])

        for update in updates:
            update_id = update["update_id"]
            try:
                process_update(token, chat_id, update)
            except Exception as exc:
                print(f"Error handling update {update_id}: {exc}", file=sys.stderr)
            offset = update_id + 1
            save_offset(offset)


def main() -> int:
    token = os.environ.get("TG_BOT_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")
    if not token or not chat_id:
        print("TG_BOT_TOKEN and TG_CHAT_ID must be set", file=sys.stderr)
        return 1

    while True:
        try:
            poll_loop(token, chat_id)
        except requests.RequestException as exc:
            print(f"Poll error: {exc}", file=sys.stderr)
            time.sleep(10)


if __name__ == "__main__":
    sys.exit(main())
