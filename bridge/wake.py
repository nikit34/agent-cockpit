"""Find closed Claude sessions and open them without a window to take in bridge mail."""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
import mmap
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time
from uuid import UUID

DESKTOP = Path("Library/Application Support/Claude/claude-code-sessions")
MAX_WAKES = 3
RECHECK_OPEN = 15
RECHECK_WAKE = 10 * 60
QUIET = 3
STALLED = 30 * 60
RECENT_DAYS = 30
RECENT_LIMIT = 200
TAIL = 131_072
DESKTOP_CACHE = {}
ENTRYPOINT = re.compile(rb'"entrypoint":"([^"]*)"')
CWD = re.compile(rb'"cwd":("(?:[^"\\]|\\.)*")')


def load(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def profiles():
    default = Path.home() / ".claude"
    rows = [(path, path / ".claude.json") for path in sorted((default / "accounts").glob("*")) if path.is_dir()]
    return [*rows, (None, Path.home() / ".claude.json")]


def account_of(config):
    account = load(config).get("oauthAccount") or {}
    return account.get("accountUuid"), account.get("organizationUuid")


def is_running(session):
    default = Path.home() / ".claude"
    for root in (default, *(default / "accounts").glob("*")):
        for path in (root / "sessions").glob("*.json"):
            with suppress(OSError, ValueError):
                os.kill(int(path.stem), 0)
                if load(path).get("sessionId") == session:
                    return True
    return False


def transcripts(name="*"):
    default = Path.home() / ".claude"
    found = {}
    for root in (default, *sorted((default / "accounts").glob("*"))):
        for path in (root / "projects").glob(f"*/{name}.jsonl"):
            with suppress(ValueError, OSError):
                session = str(UUID(path.stem))
                changed = path.stat().st_mtime
                if session not in found or changed > found[session][0]:
                    found[session] = (changed, path.resolve())
    return found


def desktop_sessions():
    found = {}
    for path in (Path.home() / DESKTOP).glob("*/*/local_*.json"):
        with suppress(OSError):
            changed = path.stat().st_mtime_ns
            if DESKTOP_CACHE.get(path, (None,))[0] != changed:
                data = load(path)
                DESKTOP_CACHE[path] = (changed, data.get("cliSessionId"), {
                    "owner": (path.parts[-3], path.parts[-2]), "name": data.get("title"),
                    "mode": data.get("permissionMode"), "archived": bool(data.get("isArchived"))})
            _, session, row = DESKTOP_CACHE[path]
            if session:
                found[session] = row
    return found


def last_record(data, kind):
    marker = b'{"type":"' + kind.encode() + b'"'
    start = data.rfind(b"\n" + marker)
    if start < 0 and data[:len(marker)] != marker:
        return {}
    start += 1
    end = data.find(b"\n", start)
    with suppress(ValueError):
        return json.loads(data[start:end if end >= 0 else len(data)])
    return {}


def project_folder(data, project):
    for match in CWD.finditer(data):
        with suppress(ValueError):
            cwd = json.loads(match.group(1))
            if re.sub(r"[^A-Za-z0-9]", "-", cwd) == project:
                return cwd
    return None


def closed_session(session):
    row = transcripts(session).get(session)
    if row is None:
        return None
    path = row[1]
    with path.open("rb") as file:
        if not path.stat().st_size:
            return None
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            owner = last_record(data, "session-owner")
            mode = last_record(data, "permission-mode").get("permissionMode")
            cwd = project_folder(data, path.parent.name)
    owner = (owner.get("accountUuid"), owner.get("organizationUuid"))
    if not all(owner) or not mode:
        app = desktop_sessions().get(session, {})
        owner = owner if all(owner) else app.get("owner", (None, None))
        mode = mode or app.get("mode")
    owners = [folder for folder, config in profiles() if all(owner) and account_of(config) == owner]
    reason = None
    if is_running(session):
        reason = "it is already open but cannot receive messages"
    elif cwd is None or not Path(cwd).is_dir():
        reason = "its project folder is gone"
    elif not all(owner):
        reason = "its Claude account is unknown"
    elif not owners:
        reason = "its Claude account is not set up here"
    return {"session": session, "cwd": cwd, "mode": mode or "default", "owner": owner, "profiles": owners, "reason": reason}


def closed_peers(project, open_addresses):
    desktop = desktop_sessions()
    oldest = time.time() - RECENT_DAYS * 86400
    peers = []
    for session, (changed, path) in sorted(transcripts().items(), key=lambda item: item[1][0], reverse=True):
        address = f"claude:{session}"
        if changed < oldest or len(peers) >= RECENT_LIMIT:
            break
        if project and path.parent.name != re.sub(r"[^A-Za-z0-9]", "-", str(project)):
            continue
        app = desktop.get(session, {})
        if address in open_addresses or app.get("archived"):
            continue
        with suppress(OSError):
            with path.open("rb") as file:
                head = file.read(TAIL)
                file.seek(max(0, path.stat().st_size - TAIL))
                tail = file.read()
            started_by = ENTRYPOINT.search(head)
            if not app and started_by and started_by.group(1).startswith(b"sdk"):
                continue
            name = app.get("name")
            for kind, key in (("custom-title", "customTitle"), ("agent-name", "agentName"), ("ai-title", "aiTitle")):
                name = name or last_record(tail, kind).get(key)
            cwd = project_folder(head, path.parent.name) or project_folder(tail, path.parent.name)
            last_active = datetime.fromtimestamp(changed, timezone.utc).isoformat(timespec="seconds")
            peers.append({"address": address, "cwd": cwd, "name": name, "last_active": last_active})
    return peers


def clean_environment(profile, path):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "CODEX_"))}
    env["PATH"] = path
    if profile is not None:
        env["CLAUDE_CONFIG_DIR"] = str(profile)
    return env


def shell_path():
    fallback = os.pathsep.join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                                os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")])
    try:
        shell = os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell
        result = subprocess.run([shell, "-lic", 'printf "\\036%s\\036" "$PATH"'], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15, start_new_session=True)
        return result.stdout.split("\x1e")[1] or fallback
    except (OSError, IndexError, KeyError, subprocess.SubprocessError):
        return fallback


def claude_binary():
    installed = Path.home() / ".local/bin/claude"
    return str(installed) if installed.exists() else shutil.which("claude")


class Waker:
    def __init__(self, changed, has_mail, reader_command, claude=None):
        self.changed = changed
        self.has_mail = has_mail
        self.reader_command = reader_command
        self.claude = claude
        self.path = None
        self.tasks = {}
        self.closing = set()
        self.held = {}

    def busy(self, session):
        return session in self.tasks

    def accepts(self, session):
        return session not in self.closing

    def start(self, session):
        if session in self.tasks:
            return 1
        if self.held.get(session, 0) > time.time():
            return RECHECK_OPEN
        if len(self.tasks) < MAX_WAKES:
            self.tasks[session] = asyncio.create_task(self.run(session))
        return 1

    async def stop(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self, session):
        try:
            problem = await self.open(session)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            problem = str(error) or type(error).__name__
        finally:
            self.tasks.pop(session, None)
            self.closing.discard(session)
            self.changed.set()
        if problem:
            self.held[session] = time.time() + RECHECK_WAKE
            print(f"bridge: Claude session {session[:8]} stays closed because {problem}", file=sys.stderr, flush=True)

    def signed_in(self, target, binary):
        for profile in target["profiles"]:
            config = Path.home() / ".claude.json" if profile is None else profile / ".claude.json"
            result = subprocess.run([binary, "auth", "status", "--json"], env=clean_environment(profile, self.path),
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            with suppress(ValueError):
                if json.loads(result.stdout).get("loggedIn") and account_of(config) == target["owner"]:
                    return True, profile
        return False, None

    async def open(self, session):
        target = await asyncio.to_thread(closed_session, session)
        if target is None:
            return "its transcript was not found"
        if target["reason"]:
            return target["reason"]
        binary = self.claude or claude_binary()
        if not binary:
            return "Claude Code was not found"
        if self.path is None:
            self.path = await asyncio.to_thread(shell_path)
        ready, profile = await asyncio.to_thread(self.signed_in, target, binary)
        if not ready:
            return "its Claude account is signed out"

        argv = [binary, "-p", "--resume", session, "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--permission-mode", target["mode"],
                "--allowedTools", f"Bash({self.reader_command(f'claude:{session}')}:*)"]
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=target["cwd"], env=clean_environment(profile, self.path),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            finished = await self.follow(session, process)
            self.closing.add(session)
            process.stdin.close()
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(process.stdout.read(), process.wait()), 60)
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
        if not finished:
            return f"Claude Code stopped with code {process.returncode}"
        return None

    async def follow(self, session, process):
        line = b""
        answered = False
        while True:
            try:
                chunk = await asyncio.wait_for(process.stdout.read(65536), QUIET if answered else STALLED)
            except TimeoutError:
                if not answered:
                    return False
                if not self.has_mail(f"claude:{session}"):
                    return True
                answered = False
                continue
            if not chunk:
                return answered
            *lines, line = (line + chunk).split(b"\n")
            for row in lines:
                with suppress(ValueError, AttributeError):
                    kind = json.loads(row).get("type")
                    if kind in ("result", "assistant", "user"):
                        answered = kind == "result"


def reader_command(socket_path):
    bridge = Path(__file__).with_name("bridge.py").resolve()
    return lambda actor: shlex.join([sys.executable, str(bridge), "--socket", str(socket_path), "--as", actor])
