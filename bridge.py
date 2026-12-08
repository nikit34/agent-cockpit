#!/usr/bin/env python3
import argparse
import asyncio
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import stat
import sys
import uuid

SOCKET = Path(__file__).with_name("bridge.sock")
PEERS = {"claude": "codex", "codex": "claude"}
MAX_MESSAGE = 32_768
MAX_FRAME = 262_144
MAX_PENDING = 100
MAX_WAIT = 300


class BridgeError(Exception):
    pass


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
    def __init__(self):
        self.messages = deque()
        self.changed = asyncio.Condition()
        self.receiver = asyncio.Lock()

    async def put(self, message):
        async with self.changed:
            if len(self.messages) >= MAX_PENDING:
                raise BridgeError("Recipient inbox is full")
            self.messages.append(message)
            self.changed.notify()

    async def receive(self, reader, writer, wait):
        if wait == 0 and (self.receiver.locked() or not self.messages):
            await write_frame(writer, {"message": None})
            return

        try:
            async with asyncio.timeout(wait or None):
                await self.receiver.acquire()
                try:
                    async with self.changed:
                        await self.changed.wait_for(lambda: bool(self.messages))
                except BaseException:
                    self.receiver.release()
                    raise
        except TimeoutError:
            await write_frame(writer, {"message": None})
            return

        try:
            message = self.messages[0]
            await write_frame(writer, {"message": message})
            confirmation = await read_frame(reader, 5)
            if confirmation.get("ack") != message["id"]:
                raise BridgeError("Unexpected acknowledgement")
            self.messages.popleft()
            await write_frame(writer, {"ack": message["id"]})
        finally:
            self.receiver.release()


async def serve(path):
    inboxes = {role: Inbox() for role in PEERS}

    async def handle(reader, writer):
        try:
            request = await read_frame(reader, 5)
            operation = request.get("op")
            if operation == "ping":
                await write_frame(writer, {"ok": True})
                return
            role = request.get("as")
            if not isinstance(role, str) or role not in PEERS:
                raise BridgeError("Expected role claude or codex")
            if operation == "send":
                message = request.get("text")
                if not isinstance(message, str) or not message.strip():
                    raise BridgeError("Message is empty")
                if len(message.encode("utf-8")) > MAX_MESSAGE:
                    raise BridgeError("Message exceeds 32 KiB")
                item = {
                    "id": uuid.uuid4().hex,
                    "from": role,
                    "to": PEERS[role],
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "text": message,
                }
                await inboxes[item["to"]].put(item)
                await write_frame(writer, {"queued": item["id"]})
            elif operation == "receive":
                wait = request.get("wait", 0)
                if type(wait) is not int or not 0 <= wait <= MAX_WAIT:
                    raise BridgeError("Wait must be an integer from 0 to 300")
                await inboxes[role].receive(reader, writer, wait)
            else:
                raise BridgeError("Unknown operation")
        except (BridgeError, ValueError, UnicodeError) as error:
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
    server = await asyncio.start_unix_server(handle, path, limit=MAX_FRAME)
    path.chmod(0o600)
    async with server:
        await server.serve_forever()


async def client(args):
    request = {"op": args.command}
    if args.command in ("send", "receive"):
        request["as"] = args.role
    if args.command == "send":
        request["text"] = args.text if args.text is not None else sys.stdin.read()
    if args.command == "receive":
        request["wait"] = args.wait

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
        return 0
    finally:
        writer.close()
        await writer.wait_closed()


def main():
    parser = argparse.ArgumentParser(description="Local Claude and Codex bridge")
    parser.add_argument("--socket", type=Path, default=SOCKET)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("ping")
    send = commands.add_parser("send")
    send.add_argument("role", choices=PEERS)
    send.add_argument("text", nargs="?")
    receive = commands.add_parser("receive")
    receive.add_argument("role", choices=PEERS)
    receive.add_argument("--wait", type=int, choices=range(MAX_WAIT + 1), metavar="SECONDS", default=0)
    args = parser.parse_args()
    try:
        if args.command == "serve":
            asyncio.run(serve(args.socket))
            return 0
        return asyncio.run(client(args))
    except (BridgeError, EOFError, OSError, TimeoutError, ValueError) as error:
        print(f"bridge: {error or type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
