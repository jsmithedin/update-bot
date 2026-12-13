# update-bot

Daily Arch/AUR update notifications via Telegram, with a one-tap "Update now" button that runs `paru -Syu --noconfirm` and reports the result back to the same chat.

Designed for an always-on Arch box. Reuses an existing Telegram bot (e.g. one already used for arr-stack notifications).

## How it works

Two scripts, both run via [`uv`](https://docs.astral.sh/uv/) with inline PEP 723 dependencies — no separate venv or requirements file.

| Script | Role | Trigger |
|---|---|---|
| `update_checker.py` | Checks for repo and AUR updates, sends a Telegram message if any are pending | systemd timer, daily at 09:00 |
| `update_bot.py` | Long-polls Telegram for inline button presses, runs the update | systemd user service, always running |

When updates are available, the checker sends a message listing them with an inline **Update now** button. Pressing the button triggers a full system upgrade and posts a structured result back to the chat:

- **Starting update...** — initial acknowledgement
- **Progress edits** — the status message updates every 3 minutes with elapsed time during long runs
- **Completion summary** — success or failure with a parsed reason for common errors (sudo blocked, disk full, pacman lock, AUR build failure, network issues)
- **Post-update verification** — re-runs `checkupdates` and `paru -Qua` to report remaining packages
- **Duplicate protection** — a second button press while an update is running is rejected with an alert

On failure, the last ~3500 characters of `paru` output are included. Successful updates omit the full log.

## Prerequisites

On the Arch host:

- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) (e.g. at `~/.local/bin/uv`)
- [`pacman-contrib`](https://archlinux.org/packages/extra/x86_64/pacman-contrib/) — provides `checkupdates`
- [`fakeroot`](https://archlinux.org/packages/core/x86_64/fakeroot/) — required by `checkupdates`
- [`paru`](https://github.com/morganamilo/paru) — AUR helper
- A Telegram bot token and chat ID

Passwordless `pacman` via sudo (required so `paru` doesn't block on a password prompt during remote updates):

```bash
echo "$(whoami) ALL=(ALL) NOPASSWD: /usr/bin/pacman" | sudo tee /etc/sudoers.d/paru-update
sudo chmod 440 /etc/sudoers.d/paru-update
```

## Configuration

Copy the example env file and fill in your values:

```bash
install -m600 -D config/update-bot.env.example ~/.config/update-bot.env
```

| Variable | Description |
|---|---|
| `TG_BOT_TOKEN` | Bot token from [@BotFather](https://t.me/BotFather) |
| `TG_CHAT_ID` | Chat ID to send notifications to (and accept button presses from) |

Both scripts read these from the environment. The systemd units load them via `EnvironmentFile`.

### Telegram bot conflict

**Before deploying `update_bot.py`, confirm nothing else on the same bot token long-polls `getUpdates`.** Telegram only allows one long-poll consumer per token — a second one gets HTTP 409 errors.

The checker only calls `sendMessage`, so it does not conflict. Other services that push messages (webhooks, one-off API calls) are fine; only a second long-polling `getUpdates` loop is a problem.

## Installation

```bash
# Install scripts
install -m755 scripts/update_checker.py scripts/update_bot.py ~/scripts/

# Install user systemd units
install -m644 systemd/*.service systemd/*.timer ~/.config/systemd/user/

# Enable and start
systemctl --user daemon-reload
systemctl --user enable --now update-bot.service
systemctl --user enable --now update-checker.timer
```

The systemd units use `%h` so paths resolve to the installing user's home directory (systemd does not inherit shell `PATH`). If `uv` lives elsewhere, edit `ExecStart` in the unit file after copying it.

### Timer behaviour

`update-checker.timer` fires at **09:00** daily with `Persistent=true`, so a missed run (e.g. machine was off) is caught on next boot.

## Manual testing

```bash
# Source config for ad-hoc runs
set -a && source ~/.config/update-bot.env && set +a

# Checker — should send a message if updates are pending, otherwise exit silently
uv run ~/scripts/update_checker.py

# Bot — should already be running via systemd; check status
systemctl --user status update-bot.service
journalctl --user -u update-bot.service -f
```

## Troubleshooting

### `Failed to load environment files: No such file or directory`

The config file hasn't been created yet:

```bash
install -m600 -D config/update-bot.env.example ~/.config/update-bot.env
# edit ~/.config/update-bot.env — set TG_BOT_TOKEN and TG_CHAT_ID
```

### `Failed to spawn 'start' task: No such file or directory`

One of the paths in `ExecStart` doesn't exist. Check each on the host:

```bash
test -x ~/.local/bin/uv && echo "uv ok" || echo "uv missing — install uv or fix path in unit"
test -x ~/scripts/update_bot.py && echo "script ok" || echo "script missing — run install step"
```

If `uv` is installed somewhere else (e.g. `/usr/bin/uv`), edit the unit:

```bash
systemctl --user edit --full update-bot.service
# fix the ExecStart line, then:
systemctl --user daemon-reload
systemctl --user restart update-bot.service
```

After fixing paths or config, always reinstall units and reload if you pulled changes from the repo:

```bash
install -m644 systemd/*.service systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart update-bot.service
```

### `checkupdates failed (exit 2)`

**pacman-contrib 1.13.1+ (Dec 2025) changed exit codes.** Exit 2 now means *no updates available*, not an error. Older versions used exit 0 for that. The scripts handle both conventions.

If you see exit 2 with no output after upgrading pacman-contrib, that is normal — it means the repo is up to date.

For genuine errors, checkupdates exits **1** on new versions or **2 with stderr** on old versions:

```bash
checkupdates
echo "exit: $?"
```

Common fixes when checkupdates actually fails:

```bash
sudo pacman -S fakeroot pacman-contrib
pgrep -a pacman; pgrep -a paru   # db lock?
```

Do not run `checkupdates` as root.

If `checkupdates` works in your shell but failed via an older copy of this script, reinstall the latest scripts — they also force `TMPDIR=/tmp` for subprocesses.

### Acceptance checklist

- [ ] Run `update_checker.py` with pending updates → Telegram message with correct package list and a working button
- [ ] Press the button → "Starting update...", progress edits during long runs, then a completion summary with remaining-update verification; `paru -Qu` empty afterwards
- [ ] Press the button again while an update is running → alert: "Update already in progress"
- [ ] Restart `update-bot.service` mid-poll → no duplicate update run on restart
- [ ] Run `update_checker.py` with nothing to update → no message sent, clean exit

## Project layout

```
scripts/
  update_checker.py   # daily oneshot checker
  update_bot.py       # long-poll callback listener
systemd/
  update-checker.service
  update-checker.timer
  update-bot.service
config/
  update-bot.env.example
```

## Out of scope

- `--skipreview` handling for AUR PKGBUILD review prompts
- Webhook mode (long polling is sufficient for an always-on box)
- Retry/backoff tuning beyond `RestartSec=10` on the bot service
- Full log streaming or document upload for large build output

## Docker image updates

`docker_checker.py` (timer, daily 09:10) finds Docker Compose projects from the labels on running containers, limited to `DOCKER_COMPOSE_ROOTS` (default `/etc/docker-compose`, `~/homelab`, `~/cloudflared`), and sends one Telegram message with a button per update. It replaces Diun.

- **Floating tags** (`latest`, `develop`, ...): runs `docker compose pull` for those services and compares image IDs with what is running. Button: **Update <project>** (`pull` + `up -d`).
- **Pinned tags** (`2026.12.0`, `v3.40`, `2.1.4-alpine`): asks the registry for a newer tag with the same prefix, suffix and number of version parts. Button: **Bump <image> → <tag>**, which edits the compose file, pulls, recreates, and **reverts the file if it fails**. Major version jumps are marked `[MAJOR]`. If the compose file is not writable by the bot's user the message says so and the button prints the `sudo sed` command instead.
- After an update the bot waits for containers to be running/healthy, reports problems, and prunes dangling images.
- When two or more offers are safe to apply, the message starts with an **Update all (N)** button: one approval, then the bot applies them one after another (same pull, recreate, verify and revert-on-failure as a single button). It skips `[MAJOR]` bumps and anything needing a manual edit, which keep their own buttons. Clean results are one line in a final summary; anything that failed or left a container unhealthy gets its full message.
- **Update everything (system + N)**: when system packages are also pending, the Docker message has a button that runs the Arch update first (`paru -Syu --noconfirm`, as **Update now** does) and then every safe Docker update. It stops if the system update fails, so Docker is not touched on a half-updated system. It refuses while elegoo-web reports anything other than Idle (`PRINTER_STATUS_URL`, default `http://localhost:8088/api/status`; set it empty to disable the check; if the printer cannot be reached it carries on and says so). If the update replaced the running kernel (its modules directory is gone) the last message says a reboot is needed; it never reboots.
- Offers are stored in `~/.cache/update-bot-docker.json`; each button works once and expires at the next check.
- Shares the update lock with the Arch update, so only one runs at a time.
- Bumps leave an uncommitted change when the compose file is in a git repo.

`uv run scripts/docker_checker.py --dry-run` prints the message without sending anything (it still pulls floating images).
