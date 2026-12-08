#!/usr/bin/env python3
"""Inspect a Claude message and acknowledge it after queuing a Codex reply."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import sys


from bridge import MAX_FRAME, SOCKET


MAX_REPLY = 32_768


class BridgeError(Exception):
    pass


@contextmanager
def connection(path, timeout=1.5):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        with conn.makefile("rb") as reader:
            yield conn, reader


def exchange(peer, request):
    conn, reader = peer
    conn.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
    frame = json.loads(reader.readline(MAX_FRAME))
    if "error" in frame:
        raise BridgeError(frame["error"])
    return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, default=SOCKET)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("peek")
    reply = modes.add_parser("reply")
    reply.add_argument("message_id")
    args = parser.parse_args()

    body = sys.stdin.read(MAX_REPLY + 1).strip() if args.mode == "reply" else None
    if args.mode == "reply" and (not body or len(body.encode("utf-8")) > MAX_REPLY):
        parser.error("Provide a non-empty UTF-8 reply of at most 32 KiB on stdin.")

    try:
        with connection(args.socket) as inbox:
            incoming = exchange(inbox, {"op": "receive", "as": "codex", "wait": 0}).get("message")
            if args.mode == "peek":
                print(json.dumps(incoming, ensure_ascii=False))
                return 0 if incoming else 3
            if not incoming or incoming.get("id") != args.message_id or incoming.get("from") != "claude":
                raise BridgeError("Expected Claude message is not at the head of the inbox.")

            with connection(args.socket) as outbox:
                outgoing = exchange(outbox, {"op": "send", "as": "codex", "text": body})
            queued_id = outgoing.get("queued")
            if not queued_id:
                raise BridgeError("Bridge did not confirm the reply.")
            # Report the reply ID before ACK, so an ACK failure never implies an unsuccessful send.
            print(json.dumps({"queued_reply": queued_id, "in_reply_to": args.message_id}), flush=True)
            ack = exchange(inbox, {"ack": args.message_id})
            if ack.get("ack") != args.message_id:
                raise BridgeError("Reply was queued, but receipt ACK could not be verified.")
            print(json.dumps({"acknowledged": args.message_id}))
            return 0
    except (OSError, ValueError, BridgeError) as error:
        print(f"bridge reply: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
