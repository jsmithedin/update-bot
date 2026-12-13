"""Docker Compose image update detection and application.

Shared by docker_checker.py (daily check, sends Telegram offers) and
update_bot.py (handles the button presses). Stdlib + requests only.

Projects are discovered from the compose labels on existing containers, so
whatever directory a stack was actually started from is what gets managed.
Only projects whose working dir is under DOCKER_COMPOSE_ROOTS are considered.

Two kinds of image:
  * floating (latest, develop, ...): `compose pull`, then compare the pulled
    image ID against the one the container is running.
  * pinned (2026.12.0, v3.40, 2.1.4-alpine, ...): ask the registry for a newer
    tag with the same shape/suffix; applying it edits the compose file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

DEFAULT_ROOTS = "/etc/docker-compose,~/homelab,~/cloudflared"
STATE_PATH = Path.home() / ".cache" / "update-bot-docker.json"
VERSION_RE = re.compile(
    r"^(?P<pre>v?)(?P<ver>\d+(?:\.\d+)+)(?P<suf>(?:[-_.+][A-Za-z0-9._-]*)?)$"
)
MAX_TAG_PAGES = 30


def cmd_env() -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = os.path.expanduser("~")
    system = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    env["PATH"] = f"{system}:{env.get('PATH', '')}"
    return env


def sh(
    cmd: list[str], cwd: Path | None = None, timeout: int = 900
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        env=cmd_env(),
        timeout=timeout,
    )


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #


@dataclass
class Container:
    service: str
    image_id: str
    running: bool


@dataclass
class Project:
    name: str
    workdir: Path
    files: list[Path]
    containers: dict[str, Container] = field(default_factory=dict)

    def base_cmd(self) -> list[str]:
        cmd = ["docker", "compose", "-p", self.name]
        for f in self.files:
            cmd += ["-f", str(f)]
        return cmd


def parse_roots(value: str | None = None) -> list[Path]:
    raw = value if value is not None else os.environ.get("DOCKER_COMPOSE_ROOTS")
    roots = []
    for part in (raw or DEFAULT_ROOTS).split(","):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser().resolve())
    return roots


def _under(path: Path, roots: list[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def discover(roots: list[Path]) -> tuple[list[Project], list[str]]:
    """Return (projects under roots, human-readable skip notes)."""
    ids = sh(["docker", "ps", "-aq"]).stdout.split()
    if not ids:
        return [], []
    inspect = sh(["docker", "inspect", *ids])
    if inspect.returncode != 0:
        raise RuntimeError(f"docker inspect failed: {inspect.stderr.strip()}")

    projects: dict[str, Project] = {}
    skipped: dict[str, str] = {}
    for c in json.loads(inspect.stdout):
        labels = c["Config"].get("Labels") or {}
        name = labels.get("com.docker.compose.project")
        workdir = labels.get("com.docker.compose.project.working_dir")
        files = labels.get("com.docker.compose.project.config_files")
        service = labels.get("com.docker.compose.service")
        if not (name and workdir and files and service):
            continue
        wd = Path(workdir)
        if not _under(wd.resolve() if wd.exists() else wd, roots):
            continue
        cfs = [Path(f) for f in files.split(",") if f]
        if not wd.exists() or not all(f.exists() for f in cfs):
            skipped[name] = f"{name}: compose files missing ({workdir})"
            continue
        proj = projects.setdefault(name, Project(name, wd, cfs))
        proj.containers.setdefault(
            service,
            Container(service, c["Image"], bool(c["State"].get("Running"))),
        )
    return sorted(projects.values(), key=lambda p: p.name), sorted(skipped.values())


def find_project(name: str, roots: list[Path]) -> Project | None:
    projects, _ = discover(roots)
    return next((p for p in projects if p.name == name), None)


def resolve_images(proj: Project) -> dict[str, str]:
    """service -> configured image reference (build-only services omitted)."""
    res = sh([*proj.base_cmd(), "config", "--format", "json"], cwd=proj.workdir)
    if res.returncode != 0:
        raise RuntimeError(f"compose config failed: {res.stderr.strip()[-300:]}")
    services = json.loads(res.stdout).get("services", {})
    return {n: s["image"] for n, s in services.items() if s.get("image")}


# --------------------------------------------------------------------------- #
# Image refs and registry
# --------------------------------------------------------------------------- #


def split_ref(ref: str) -> tuple[str, str, str] | None:
    """-> (host, repo, tag); None for digest-pinned refs."""
    if "@" in ref:
        return None
    name, tag = ref, "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
    parts = name.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        host, repo = parts[0], "/".join(parts[1:])
    else:
        host, repo = "docker.io", name
    if host == "docker.io" and "/" not in repo:
        repo = f"library/{repo}"
    return host, repo, tag


def _fetch_token(session: requests.Session, challenge: str, repo: str) -> str | None:
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.get("realm")
    if not realm:
        return None
    query = {"scope": params.get("scope") or f"repository:{repo}:pull"}
    if params.get("service"):
        query["service"] = params["service"]
    resp = session.get(realm, params=query, timeout=30)
    resp.raise_for_status()
    body = resp.json()
    return body.get("token") or body.get("access_token")


def list_tags(host: str, repo: str, session: requests.Session) -> list[str]:
    base = "https://registry-1.docker.io" if host == "docker.io" else f"https://{host}"
    url = f"{base}/v2/{repo}/tags/list?n=1000"
    token: str | None = None
    tags: list[str] = []
    for _ in range(MAX_TAG_PAGES):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = session.get(url, headers=headers, timeout=30)
        if resp.status_code == 401 and token is None:
            token = _fetch_token(session, resp.headers.get("WWW-Authenticate", ""), repo)
            if token:
                continue
        resp.raise_for_status()
        tags += resp.json().get("tags") or []
        nxt = resp.links.get("next", {}).get("url")
        if not nxt:
            break
        url = requests.compat.urljoin(base + "/", nxt)
    return tags


def _ver(m: re.Match[str]) -> tuple[int, ...]:
    return tuple(int(x) for x in m["ver"].split("."))


def newer_pinned(tag: str, tags: list[str]) -> str | None:
    """Highest tag with the same prefix/suffix/shape as `tag` and a greater version."""
    cur = VERSION_RE.match(tag)
    if not cur:
        return None
    cv = _ver(cur)
    best: tuple[tuple[int, ...], str] | None = None
    for t in tags:
        m = VERSION_RE.match(t)
        if not m or m["pre"] != cur["pre"] or m["suf"] != cur["suf"]:
            continue
        v = _ver(m)
        if len(v) != len(cv) or v <= cv:
            continue
        if best is None or v > best[0]:
            best = (v, t)
    return best[1] if best else None


# --------------------------------------------------------------------------- #
# Check
# --------------------------------------------------------------------------- #


def _ignored(ignore: list[str], project: str, service: str, ref: str) -> bool:
    return any(i and (i in ref or i == f"{project}:{service}") for i in ignore)


def _local_image_id(ref: str) -> str | None:
    res = sh(["docker", "image", "inspect", "--format", "{{.Id}}", ref])
    return res.stdout.strip() if res.returncode == 0 else None


def locate_ref(files: list[Path], ref: str) -> Path | None:
    for f in files:
        if ref in f.read_text():
            return f
    return None


def offer_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:8]


def check_all(
    roots: list[Path], ignore: list[str], log=lambda m: None
) -> tuple[list[dict], list[str]]:
    """Return (offers, warnings). Pulls floating images as a side effect."""
    projects, skipped = discover(roots)
    for note in skipped:  # log only: these would nag on every run
        log(f"skipped {note}")
    warnings: list[str] = []
    offers: list[dict] = []
    session = requests.Session()
    tag_cache: dict[tuple[str, str], list[str]] = {}

    for proj in projects:
        try:
            images = resolve_images(proj)
        except Exception as exc:
            warnings.append(f"{proj.name}: {exc}")
            continue

        floating: list[tuple[str, str]] = []
        pinned: dict[str, tuple[list[str], tuple[str, str, str]]] = {}
        for svc in proj.containers:
            ref = images.get(svc)
            if not ref or _ignored(ignore, proj.name, svc, ref):
                continue
            parts = split_ref(ref)
            if parts is None:
                continue
            if VERSION_RE.match(parts[2]):
                pinned.setdefault(ref, ([], parts))[0].append(svc)
            else:
                floating.append((svc, ref))

        if floating:
            names = [s for s, _ in floating]
            log(f"pull {proj.name}: {' '.join(names)}")
            res = sh([*proj.base_cmd(), "pull", "--quiet", *names], cwd=proj.workdir, timeout=1800)
            if res.returncode != 0:
                warnings.append(f"{proj.name}: pull failed: {res.stderr.strip()[-300:]}")
            changed = []
            for svc, ref in floating:
                new_id = _local_image_id(ref)
                if new_id and new_id != proj.containers[svc].image_id:
                    changed.append(svc)
            if changed:
                offers.append(
                    {
                        "id": offer_id("pull", proj.name, *changed),
                        "kind": "pull",
                        "project": proj.name,
                        "services": changed,
                    }
                )

        for ref, (svcs, (host, repo, tag)) in pinned.items():
            try:
                if (host, repo) not in tag_cache:
                    tag_cache[(host, repo)] = list_tags(host, repo, session)
                new_tag = newer_pinned(tag, tag_cache[(host, repo)])
            except Exception as exc:
                warnings.append(f"{proj.name}: tag lookup for {ref} failed: {exc}")
                continue
            if not new_tag:
                continue
            new_ref = ref.rsplit(":", 1)[0] + ":" + new_tag
            fpath = locate_ref(proj.files, ref)
            cur_v, new_v = VERSION_RE.match(tag), VERSION_RE.match(new_tag)
            offers.append(
                {
                    "id": offer_id("bump", proj.name, ref, new_tag),
                    "kind": "bump",
                    "project": proj.name,
                    "services": svcs,
                    "from": ref,
                    "to": new_ref,
                    "from_tag": tag,
                    "to_tag": new_tag,
                    "major": _ver(cur_v)[0] != _ver(new_v)[0],
                    "file": str(fpath) if fpath else None,
                    "writable": bool(fpath and os.access(fpath, os.W_OK)),
                }
            )
    return offers, warnings


def save_offers(offers: list[dict]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps({o["id"]: o for o in offers}, indent=2))


def load_offer(oid: str) -> dict | None:
    try:
        return json.loads(STATE_PATH.read_text()).get(oid)
    except (FileNotFoundError, ValueError):
        return None


def load_offers() -> list[dict]:
    try:
        return list(json.loads(STATE_PATH.read_text()).values())
    except (FileNotFoundError, ValueError):
        return []


def bulk_eligible(offer: dict) -> bool:
    """Safe for "Update all": not a major bump, and the compose file can be edited here."""
    if offer["kind"] != "bump":
        return True
    return not offer["major"] and bool(offer["file"]) and offer["writable"]


def drop_offer(oid: str) -> None:
    try:
        data = json.loads(STATE_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return
    if data.pop(oid, None) is not None:
        STATE_PATH.write_text(json.dumps(data, indent=2))


# --------------------------------------------------------------------------- #
# Apply
# --------------------------------------------------------------------------- #


def bump_compose_file(files: list[Path], ref_from: str, ref_to: str) -> tuple[Path, str]:
    """Rewrite ref_from -> ref_to in the first file that contains it.

    Returns (path, original_text) so the caller can revert. Raises
    PermissionError (with the manual command) if the file is not writable.
    """
    path = locate_ref(files, ref_from)
    if path is None:
        raise RuntimeError(
            f"{ref_from} not found literally in the compose files "
            "(image may come from an env variable) — edit it by hand"
        )
    original = path.read_text()
    if not os.access(path, os.W_OK):
        raise PermissionError(
            f"{path} is not writable by this user. Run:\n"
            f"sudo sed -i 's|{ref_from}|{ref_to}|' {path}"
        )
    path.write_text(original.replace(ref_from, ref_to))
    return path, original


def verify_project(proj: Project, wait: int = 90) -> list[str]:
    """Return problems (empty = all containers running and not unhealthy)."""
    deadline = time.monotonic() + wait
    while True:
        res = sh([*proj.base_cmd(), "ps", "-a", "--format", "json"], cwd=proj.workdir, timeout=60)
        problems: list[str] = []
        starting = False
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            c = json.loads(line)
            name, state, health = c.get("Service"), c.get("State"), c.get("Health") or ""
            if state != "running":
                problems.append(f"{name}: {state}")
            elif health == "unhealthy":
                problems.append(f"{name}: unhealthy")
            elif health == "starting":
                starting = True
        if not problems and not starting:
            return []
        if time.monotonic() >= deadline:
            if starting:
                problems.append("still health-checking after wait")
            return problems
        time.sleep(5)


def prune_dangling() -> str:
    res = sh(["docker", "image", "prune", "-f"], timeout=300)
    m = re.search(r"Total reclaimed space:\s*(.+)", res.stdout)
    return m.group(1).strip() if m else "0B"
