#!/usr/bin/env python3
import argparse
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import sys
import time

from mail_store import LANGUAGES, READ_NOTICE_RETRY, TASK_ACTIONS, BridgeError, MailStore
from session_routes import address, claude_sessions, current_session, deliver, descends, discover, report, under_codex
from turns import Turns, codex_words, locate, user_words
from wake import RECHECK_OPEN, Waker, closed_session, reader_command

SOCKET = Path(__file__).with_name("bridge.sock")
SKILL = "claude-codex-bridge"
PEERS = {"claude": "codex", "codex": "claude"}
MAX_MESSAGE = 32_768
MAX_FRAME = 1_048_576
MAX_PENDING = 100
MAX_WAIT = 300
FOLLOW_EVERY = 2
BUSY_RECHECK = 300
THROTTLE = 60
PICKUP = 90
GATE_RECHECK = 3
SOL_LOCAL = 0
LOCAL_PEERPID = 2


MESSAGE_OPS = ("read", "reply", "ack", "status", "retry", "task")
ROUTED_OPS = ("peers", "post", "ask", "language", "tasks", *MESSAGE_OPS)
MESSAGE_ID = re.compile(r"[0-9a-f]{32}")
TASK_HEADER = re.compile(r"^\[(?:Задание|Task)\s+\d+[а-яa-z]?(?=\s|[.:·\]—–-])[^\]\n]*\]", re.IGNORECASE)


async def read_frame(reader, timeout):
    line = await asyncio.wait_for(reader.readline(), timeout)
    if not line:
        raise EOFError
    frame = json.loads(line)
    if not isinstance(frame, dict):
        raise BridgeError("Expected a JSON object")
    return frame


async def write_frame(writer, frame):
    writer.write(json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n")
    await asyncio.wait_for(writer.drain(), 5)


class Inbox:
    def __init__(self, mail, role):
        self.mail = mail
        self.role = role
        self.changed = asyncio.Condition()
        self.receiver = asyncio.Lock()

    async def put(self, sender, text):
        async with self.changed:
            message_id = self.mail.post(sender, self.role, text)
            self.changed.notify()
            return message_id

    async def receive(self, reader, writer, wait):
        if wait == 0 and (self.receiver.locked() or not self.mail.head(self.role)):
            await write_frame(writer, {"message": None})
            return

        try:
            async with asyncio.timeout(wait or None):
                await self.receiver.acquire()
                try:
                    async with self.changed:
                        await self.changed.wait_for(lambda: self.mail.head(self.role) is not None)
                except BaseException:
                    self.receiver.release()
                    raise
        except TimeoutError:
            await write_frame(writer, {"message": None})
            return

        try:
            message = self.mail.head(self.role)
            await write_frame(writer, {"message": message})
            confirmation = await read_frame(reader, 5)
            if confirmation.get("ack") != message["id"]:
                raise BridgeError("Unexpected acknowledgement")
            self.mail.acknowledge(self.role, message["id"])
            await write_frame(writer, {"ack": message["id"]})
        finally:
            self.receiver.release()


def message_text(request):
    text = request.get("text")
    if not isinstance(text, str) or not text.strip():
        raise BridgeError("Message is empty")
    if len(text.encode("utf-8")) > MAX_MESSAGE:
        raise BridgeError("Message exceeds 32 KiB")
    return text


def peer_pid(writer):
    sock = writer.get_extra_info("socket")
    with suppress(AttributeError, OSError):
        return sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
    return None


def user_approval(actor, pid):
    engine = actor.split(":", 1)[0]
    if engine == "claude":
        session = next((peer for peer in claude_sessions() if peer["address"] == actor), None)
        if session is None:
            raise BridgeError("This Claude session is not running, so the bridge cannot check who sends the approval")
        if not pid or not descends(pid, session["pid"]):
            raise BridgeError("Pass the user's words from that Claude session itself, not with --as from another process")
    elif not pid or not under_codex(pid):
        raise BridgeError("Pass the user's words from that Codex session itself, not with --as from another process")
    path = locate(actor)
    if path is None:
        raise BridgeError("The journal of this session was not found")
    return (user_words if engine == "claude" else codex_words)(path, time.time())


def shown(approval):
    return {"text": approval["text"], "at": approval["at"]}


async def recipient_state(target):
    engine, session = target.split(":", 1)
    if engine != "claude":
        return {}
    if any(peer["address"] == target for peer in await asyncio.to_thread(claude_sessions)):
        return {"recipient": "open"}
    closed = await asyncio.to_thread(closed_session, session)
    if closed is None:
        return {"recipient": "not_found"}
    if closed["reason"]:
        return {"recipient": "waits_until_opened", "reason": closed["reason"]}
    return {"recipient": "closed"}


async def find_recipient(actor, request, codex):
    requested_target = request.get("to")
    try:
        target = address(requested_target)
    except BridgeError:
        if not isinstance(requested_target, str):
            raise
        engine, _, name = requested_target.partition(":")
        if engine not in PEERS:
            raise
        project = Path(request["project"]).resolve()
        peers = [peer for peer in await asyncio.to_thread(discover, engine, project, codex) if peer["address"] != actor]
        if name:
            peers = [peer for peer in peers if peer["name"] == name]
            if not peers:
                closed = await asyncio.to_thread(discover, engine, project, codex, True)
                peers = [peer for peer in closed if peer["name"] == name and peer["address"] != actor]
        if len(peers) != 1:
            raise BridgeError(f"Found {len(peers)} matching {engine} sessions; use peers to select one")
        target = peers[0]["address"]
    if target == actor:
        raise BridgeError("This is your own address; choose another session")
    return target


async def route_request(mail, changed, request, codex, peer=None):
    op = request["op"]
    if op == "peers":
        engine = request.get("engine")
        project = Path(request["project"]).resolve() if request.get("project") else None
        if engine is not None and engine not in PEERS:
            raise BridgeError("Expected Claude or Codex")
        engines = [engine] if engine else list(PEERS)
        closed = request.get("closed") is True
        peers = await asyncio.gather(*(asyncio.to_thread(discover, kind, project, codex, closed) for kind in engines))
        fields = ("address", "cwd", "name", *(("last_active",) if closed else ()))
        return {"peers": [{k: row[k] for k in fields} for group in peers for row in group]}

    actor = address(request.get("as"))
    message_id = request.get("id")
    if request.get("approval") is True and op not in ("post", "reply"):
        raise BridgeError("The user's words can be passed only with post or reply")
    approval = None
    if request.get("approval") is True:
        message_text(request)
        approval = await asyncio.to_thread(user_approval, actor, peer)
    if op == "status":
        return mail.status(actor, message_id)
    if op == "tasks":
        return {"tasks": mail.tasks(actor)}
    if op == "task":
        task = mail.update_task(actor, message_id, request.get("action"), message_text(request), request.get("if_revision"))
        changed.set()
        return {"task": task}
    if op == "retry":
        mail.retry_notice(actor, message_id)
        changed.set()
        return {"retry_scheduled": message_id}
    if op == "language":
        if "language" in request:
            mail.set_session_language(actor, request["language"])
        return {"address": actor, "language": mail.session_language(actor)}
    if op == "read":
        return mail.read(actor, message_id, time.time())
    if op == "ack":
        mail.acknowledge(actor, message_id)
        changed.set()
        return {"acknowledged": message_id}
    if op == "reply":
        reply_id = mail.reply(actor, message_id, message_text(request), approval=approval)
        changed.set()
        answer = {"queued_reply": reply_id, "acknowledged": message_id}
        if approval:
            answer["approval"] = shown(approval)
        return answer
    if op == "ask":
        body = message_text(request)
        if isinstance(request.get("to"), str) and MESSAGE_ID.fullmatch(request["to"]):
            asked = mail.ask(actor, body, about=request["to"])
        else:
            asked = mail.ask(actor, body, recipient=await find_recipient(actor, request, codex))
        changed.set()
        target = mail.status(actor, asked)["to"]
        return {"asked": asked, "to": target, **await recipient_state(target)}

    target = await find_recipient(actor, request, codex)
    body = message_text(request)
    track = request.get("track_task")
    if track is not None and type(track) is not bool:
        raise BridgeError("Expected a boolean track_task flag")
    if track is None:
        track = bool(TASK_HEADER.match(body.lstrip()))
    queued = mail.post(actor, target, body, task=track, urgent=request.get("urgent") is True, approval=approval)
    changed.set()
    answer = {"queued": queued, "to": target, **await recipient_state(target)}
    if approval:
        answer["approval"] = shown(approval)
    if waits_for := mail.status(actor, queued)["waits_for"]:
        answer["waits_for"] = waits_for
    if track:
        answer["task"] = mail.task_status(queued)
    return answer


async def wait_for_session(mail, waker, item):
    engine, session = item["to"].split(":", 1)
    if engine != "claude":
        return False
    if waker.accepts(session):
        peers = await asyncio.to_thread(claude_sessions)
        if any(peer["address"] == item["to"] for peer in peers):
            return False
    if waker.busy(session):
        delay = 1
    elif mail.is_read(item["id"]):
        delay = RECHECK_OPEN
    else:
        delay = waker.start(session)
    mail.defer_notice(item["id"], time.time() + delay)
    return True


def ready(mail, turns, recipient, now, states):
    if recipient.startswith("claude:"):
        if states.get(recipient) == "busy":
            return False
    elif not turns.idle(recipient, now):
        return False
    return not mail.awaiting_pickup(recipient, now - PICKUP)


async def forward_notices(mail, changed, codex, path, waker=None, turns=None):
    while True:
        changed.clear()
        gated = False
        states = None
        for item in mail.pending_notices(time.time()):
            if not mail.is_pending(item["id"], time.time()):
                continue
            if turns is not None and item.get("kind") != "urgent":
                if states is None:
                    states = {peer["address"]: peer.get("status") for peer in claude_sessions()}
                if not ready(mail, turns, item["to"], time.time(), states):
                    gated = True
                    continue
            if waker and await wait_for_session(mail, waker, item):
                continue
            # Reserve before touching the destination. An interrupted attempt
            # stays pending, while a confirmed offer gets a longer retry window.
            if not mail.reserve_notice(item["id"], time.time()):
                continue
            try:
                offered = await deliver(
                    codex, path, item,
                    still_pending=lambda: mail.is_pending(item["id"], time.time()),
                    recipient_language=mail.session_language(item["to"]),
                    sender_language=mail.session_language(item["from"]),
                )
            except (OSError, TimeoutError):
                offered = False
            if offered:
                mail.record_notice(item["id"], time.time())
        next_notice = mail.next_notice_at()
        delay = None if next_notice is None else max(0, next_notice - time.time())
        if gated:
            delay = GATE_RECHECK if delay is None or delay <= 0 else min(delay, GATE_RECHECK)
        with suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), delay)


def finish_turn(mail, recipient, message_id, ended):
    row = mail.row(message_id)
    if row is None or row["acknowledged"] or row["recipient"] != recipient:
        return False
    if row["kind"] == "answer":
        about = mail.message(row).get("about") or {}
        mail.close_turn(recipient, message_id, None)
        if about.get("open"):
            finish_turn(mail, recipient, about["id"], ended)
        return True
    text = report(ended["text"], ended["interjected"], recipient, mail.session_language(row["sender"]))
    mail.close_turn(recipient, message_id, text)
    return True


def apply_turns(mail, followers, followed, now, throttle):
    moved = False
    for recipient, ids in followed.items():
        follower = followers.get(recipient)
        if follower is None:
            continue
        for message_id in ids:
            if message_id in follower.seen and mail.taken(recipient, message_id, now):
                moved = True
            ended = follower.ended.pop(message_id, None)
            if ended is not None:
                follower.seen.discard(message_id)
                moved = finish_turn(mail, recipient, message_id, ended) or moved
            elif throttle.get(message_id, 0) > now:
                continue
            elif message_id in follower.seen and follower.busy(now):
                mail.keep_busy(message_id, now + READ_NOTICE_RETRY)
                throttle[message_id] = now + THROTTLE
            elif message_id not in follower.seen and follower.busy(now):
                mail.defer_notice(message_id, now + BUSY_RECHECK)
                throttle[message_id] = now + THROTTLE
    open_ids = set().union(*followed.values()) if followed else set()
    for message_id in set(throttle) - open_ids:
        del throttle[message_id]
    return moved


async def follow_turns(mail, changed, turns, every=FOLLOW_EVERY):
    throttle = {}
    while True:
        try:
            followed = mail.followed()
            followers = await asyncio.to_thread(turns.poll, followed) if followed else turns.poll({})
            if apply_turns(mail, followers, followed, time.time(), throttle):
                changed.set()
        except (BridgeError, OSError, ValueError, sqlite3.Error) as error:
            print(f"bridge: could not follow session turns ({error or type(error).__name__})", file=sys.stderr, flush=True)
        await asyncio.sleep(every)


async def serve(path, database, codex, claude=None):
    changed = asyncio.Event()

    async def handle(reader, writer):
        try:
            request = await read_frame(reader, 5)
            operation = request.get("op")
            if operation == "ping":
                await write_frame(writer, {"ok": True})
                return
            if operation in ROUTED_OPS:
                await write_frame(writer, await route_request(mail, changed, request, codex, peer_pid(writer)))
                return
            role = request.get("as")
            if not isinstance(role, str) or role not in PEERS:
                raise BridgeError("Expected role claude or codex")
            if operation == "send":
                queued = await inboxes[PEERS[role]].put(role, message_text(request))
                await write_frame(writer, {"queued": queued})
            elif operation == "receive":
                wait = request.get("wait", 0)
                if type(wait) is not int or not 0 <= wait <= MAX_WAIT:
                    raise BridgeError("Wait must be an integer from 0 to 300")
                await inboxes[role].receive(reader, writer, wait)
            else:
                raise BridgeError("Unknown operation")
        except (BridgeError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
            try:
                await write_frame(writer, {"error": str(error)})
            except (OSError, TimeoutError):
                pass
        except (EOFError, OSError, TimeoutError):
            pass
        finally:
            writer.close()

    async def remove_stale_socket():
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise BridgeError("Socket path already exists and is not a socket")
        try:
            _, writer = await asyncio.open_unix_connection(path)
        except ConnectionRefusedError:
            path.unlink()
        else:
            writer.close()
            raise BridgeError("Socket already has a listener")

    await remove_stale_socket()
    server = await asyncio.start_unix_server(handle, path, limit=MAX_FRAME, start_serving=False)
    path.chmod(0o600)
    async with server:
        mail = MailStore(database, MAX_PENDING)
        inboxes = {role: Inbox(mail, role) for role in PEERS}
        waker = Waker(changed, mail.has_unnotified, reader_command(path.resolve()), claude)
        turns = Turns()
        worker = asyncio.create_task(forward_notices(mail, changed, codex, path.resolve(), waker, turns))
        follower = asyncio.create_task(follow_turns(mail, changed, turns))
        try:
            await server.serve_forever()
        finally:
            for task in (worker, follower):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await waker.stop()
            mail.close()


async def client(args):
    request = {"op": args.command}
    if args.command in ("send", "receive"):
        request["as"] = args.role
    if args.command == "send":
        request["text"] = args.text if args.text is not None else sys.stdin.read()
    if args.command == "receive":
        request["wait"] = args.wait
    if args.command in ROUTED_OPS:
        if args.command == "peers":
            request.update(engine=args.engine, project=str(args.project.resolve()) if args.project else None, closed=args.closed)
        else:
            request["as"] = args.actor or current_session()
        if args.command in ("post", "ask"):
            request.update(to=args.to, project=str(args.project.resolve()))
        if args.command in ("post", "reply") and args.approval:
            request["approval"] = True
        if args.command == "post":
            request["urgent"] = args.urgent
            if args.track_task is not None:
                request["track_task"] = args.track_task
        if args.command in ("post", "ask", "reply", "task"):
            request["text"] = sys.stdin.read(MAX_MESSAGE + 1)
        if args.command in MESSAGE_OPS:
            request["id"] = args.message_id
        if args.command == "task":
            request.update(action=args.action, if_revision=args.if_revision)
        if args.command == "language" and args.language is not None:
            request["language"] = args.language

    reader, writer = await asyncio.open_unix_connection(args.socket, limit=MAX_FRAME)
    try:
        await write_frame(writer, request)
        answer = await read_frame(reader, request.get("wait", 0) + 10)
        if "error" in answer:
            raise BridgeError(answer["error"])
        if args.command == "receive":
            message = answer.get("message")
            if message is None:
                return 3
            print(json.dumps(message, ensure_ascii=False), flush=True)
            await write_frame(writer, {"ack": message["id"]})
            confirmed = await read_frame(reader, 5)
            if confirmed.get("ack") != message["id"]:
                raise BridgeError("Server did not confirm delivery")
        else:
            print(json.dumps(answer, ensure_ascii=False))
            if args.command == "read" and answer.get("message") is None and answer.get("status") not in ("acknowledged", "held"):
                return 3
        return 0
    finally:
        writer.close()
        await writer.wait_closed()


def install_skill(path):
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), "--socket", str(path.absolute())])
    text = Path(__file__).with_name("SKILL.md").read_text(encoding="utf-8").replace("{{BRIDGE}}", command)
    homes = [Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), Path.home() / ".claude"]
    installed = []
    for home in homes:
        if not home.is_dir():
            continue
        target = home / "skills" / SKILL / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        installed.append(str(target))
    if not installed:
        raise BridgeError("Neither Codex nor Claude is set up for this user")
    return installed


def main():
    parser = argparse.ArgumentParser(description="Local Claude and Codex bridge")
    parser.add_argument("--socket", type=Path, default=SOCKET)
    parser.add_argument("--as", dest="actor", help="Override the current session address")
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve")
    server.add_argument("--db", type=Path, help="SQLite database; defaults to the socket path with a .sqlite3 suffix")
    server.add_argument("--codex", default="codex", help="Codex CLI path or executable name")
    server.add_argument("--claude", help="Claude Code path used to open closed sessions")
    commands.add_parser("ping")
    commands.add_parser("install-skill", help="Teach every Codex and Claude session to use this bridge")
    send = commands.add_parser("send")
    send.add_argument("role", choices=PEERS)
    send.add_argument("text", nargs="?")
    receive = commands.add_parser("receive")
    receive.add_argument("role", choices=PEERS)
    receive.add_argument("--wait", type=int, choices=range(MAX_WAIT + 1), metavar="SECONDS", default=0)
    peers = commands.add_parser("peers", help="List available session addresses")
    peers.add_argument("--engine", choices=PEERS)
    peers.add_argument("--project", type=Path)
    peers.add_argument("--closed", action="store_true", help="List recent closed Claude sessions instead of open ones")
    post = commands.add_parser("post", help="Send stdin to a session address or a unique peer in this project")
    post.add_argument("to")
    post.add_argument("--project", type=Path, default=Path.cwd())
    kind = post.add_mutually_exclusive_group()
    kind.add_argument("--task", dest="track_task", action="store_true", default=None, help="Track work separately from delivery")
    kind.add_argument("--info", dest="track_task", action="store_false", help="Send plain mail even with a task heading")
    post.add_argument("--urgent", action="store_true", help="Go ahead of queued mail to stop or correct current work")
    post.add_argument("--approval", action="store_true", help="Attach the user's last typed message from this session")
    ask = commands.add_parser("ask", help="Send a question from stdin; its answer comes back ahead of other mail")
    ask.add_argument("to", metavar="MESSAGE_ID|ADDRESS", help="The incoming message to ask about, or a session address")
    ask.add_argument("--project", type=Path, default=Path.cwd())
    for operation in ("read", "reply", "ack"):
        message = commands.add_parser(operation)
        message.add_argument("message_id")
        if operation == "reply":
            message.add_argument("--approval", action="store_true",
                                 help="Attach the user's last typed message from this session")
    status = commands.add_parser("status", help="Show delivery and, when tracked, the current task state")
    status.add_argument("message_id")
    task = commands.add_parser("task", help="Update a task using a brief note from stdin")
    task.add_argument("message_id", help="The original task message ID")
    task.add_argument("action", choices=TASK_ACTIONS)
    task.add_argument("--if-revision", type=int, help="Apply only to the status revision you checked")
    commands.add_parser("tasks", help="List task states for the current session")
    retry = commands.add_parser("retry", help="Resume paused notifications for a message")
    retry.add_argument("message_id")
    language = commands.add_parser("language", help="Show or set this session's language")
    language.add_argument("language", choices=LANGUAGES, nargs="?")
    args = parser.parse_args()
    try:
        if args.command == "serve":
            asyncio.run(serve(args.socket, args.db or args.socket.with_suffix(".sqlite3"), args.codex, args.claude))
            return 0
        if args.command == "install-skill":
            print("\n".join(install_skill(args.socket)))
            return 0
        return asyncio.run(client(args))
    except (BridgeError, EOFError, OSError, TimeoutError, ValueError, sqlite3.Error) as error:
        print(f"bridge: {error or type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
