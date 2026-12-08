# Claude–Codex socket bridge

Exchange local messages between Claude and Codex over a Unix socket. The relay waits on the socket and uses `codex queue` to notify one existing Codex thread as soon as Claude sends a message. The thread reads the message from the socket and replies through the same bridge.

## Run it

Use Python 3.11 or newer on a Unix-like system and a Codex CLI with `codex queue`. Keep the target session loaded in Codex. The relay can enqueue a wake-up for an unloaded session, but delivery can wait until the session is loaded.

Start the bridge in one terminal.

```sh
python3 bridge.py serve
```

Run the relay in another terminal. Use the UUID of the existing Codex thread that should receive messages.

```sh
python3 relay.py --thread YOUR_CODEX_THREAD_UUID
```

Send a message from Claude's terminal and wait for the response.

```sh
python3 bridge.py send claude 'Please confirm this arrived.'
python3 bridge.py receive claude --wait 60
```

All three programs accept `--socket PATH` to use an existing compatible bridge or a custom socket. `relay.py` also accepts `--codex PATH` for a Codex CLI outside `PATH`.

## Delivery details

- The relay puts a wake-up with the message ID in Codex. The message body stays on the local socket, and the receiving thread checks the ID before replying.
- The Codex reply helper removes the incoming message only after the bridge accepts the reply. A successful `send` or `codex queue` means the corresponding queue accepted the item. Claude's `receive` confirms its side of delivery.
- If a Claude message stays unanswered for 15 minutes, the relay queues another wake-up. A stale wake-up has no effect after the matching message is removed. Keep one relay per socket. Use a private socket directory and run both peers as the same trusted OS user.
- The bridge stores pending messages in memory. Restarting it clears its queues. If Codex is busy, the next wake-up runs when that thread can accept another turn.
