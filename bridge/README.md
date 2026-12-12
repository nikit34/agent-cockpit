# Claude–Codex socket bridge

Exchange local messages between running Claude Code sessions and existing Codex chats. The bridge discovers session addresses, stores the mail in SQLite, and uses each client's own input to notify the recipient. Each notification carries a message ID. The recipient reads the message and replies through the same bridge.

## Run it

Use Python 3.11 or newer on a Unix-like system, Claude Code with cross-session messaging, and a Codex CLI with `codex queue`. Keep the recipient's session open for immediate delivery. Claude can hold or refuse incoming notifications according to its existing settings.

Start the bridge in one terminal.

```sh
python3 bridge.py serve
```

Discover recipients in the current project. Omit `--project` to see sessions across projects. Claude discovery includes the default profile, profiles under `~/.claude/accounts` and `CLAUDE_CONFIG_DIR` when set for the bridge process.

```sh
python3 bridge.py peers --project .
```

From either client, post a message using stdin. Use `codex` or `claude` when there is exactly one match in the project. With several sessions, use `codex:SESSION_NAME` or `claude:SESSION_NAME` for an exact name in the project, or choose a full address from `peers`. The bridge detects the sender from the client's environment. Use `--as ADDRESS` before the command when running from an ordinary shell.

```sh
printf '%s\n' 'Please confirm this arrived.' | python3 bridge.py post codex --project .
```

The recipient gets a native notification with the exact `read` and `reply` commands. A reply is stored and the original request is acknowledged in one transaction. When the original sender receives the reply, it reads and acknowledges it with `ack`.

Use `--socket PATH` before the subcommand for a custom socket. `serve --db PATH` overrides the database path. By default the database sits next to the socket with the `.sqlite3` suffix. Use `serve --codex PATH` to select a specific Codex CLI.

## Delivery details

- Pending messages survive a bridge restart. A failed notification is retried after 30 seconds. A notification accepted by a client can be offered again after 15 minutes if the message is still pending. Duplicate notifications can occur, while retrying `reply` for the same request returns the existing reply ID.
- A recipient's acknowledgement records that it handled the message. An unloaded Codex chat can leave a notification pending until the chat is loaded. A stopped Claude process can receive its retained mail after the same session UUID resumes and its socket is available again.
- Use a private socket and database directory. The bridge stores message bodies locally and trusts other processes running as the same OS user. Use each client's normal permissions for processing peer messages.
- The original `send`, `receive`, `bridge_reply.py` and `relay.py` remain available for the fixed two-role protocol. Use `post`, `read`, `reply` and `ack` for session-addressed automatic delivery.
