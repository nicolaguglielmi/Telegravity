# 🛰️ Telegravity

> *Chat-control for any MCP agent.*
> The orbital uplink between Telegram and your AI coding agent —
> works with **Antigravity**, **Claude Code**, **Cursor**, **Cline**, **Zed Agent**,
> or anything else that speaks the Model Context Protocol.

Telegravity is a single-binary MCP server that turns Telegram into a remote
cockpit for your AI coding agent. It exposes a tiny set of tools the agent
calls to pull your instructions, post live status updates, and stream
conversation history — while the Telegram side gives you a polished
dashboard, conversation hub, and an *Active Mode* that wakes the agent the
instant you type.

## ✨ What you get

- **Wow-effect onboarding** — first `/start` runs a four-step guided tour
- **Live dashboard** with agent heartbeat (`💭 Thinking · ⚡ Executing · ✅ Done`),
  unread inbox counter, current workspace, and chat-mode badge
- **Conversation hub** — per-thread history with interaction logs, files
  touched, and step counters
- **Active Mode** — `wait_for_remote_instruction` long-polls so the agent
  reacts to your Telegram messages in milliseconds
- **Push notifications from Antigravity** — via Antigravity's lifecycle hooks
  your phone pings when the agent finishes a turn, errors out, or sits on a
  permission prompt; in *Away mode* you reply to the ping and the agent
  carries on with your answer — no Active Mode, no agent cooperation needed
- **Path-aware workspaces** — pick a project in Telegram and the agent is told
  its real directory (auto-imported from Antigravity's project registry);
  queued instructions arrive tagged with the target path
- **Agent execution, scoped to the workspace** — `run_command` / `read_file` /
  `write_file` run jailed to the selected project's directory, so a remote
  selection takes effect even when a different folder is open in the IDE (opt-in)
- **Single-user lockdown** — only your authorized `chat_id` can drive the bot
- **Confirm-to-execute** shell and file-view actions from the dashboard too
- **MarkdownV2 throughout** — user-supplied text never breaks the layout

## 🚀 Install

```bash
pip install telegravity
```

or, from source:

```bash
git clone https://github.com/nicolaguglielmi/Telegravity.git
cd Telegravity
pip install -e .
```

### Claude Code: one-step plugin install

The repo doubles as a Claude Code plugin marketplace. After the `pip install`
above, run inside Claude Code:

```
/plugin marketplace add nicolaguglielmi/Telegravity
/plugin install telegravity@telegravity
```

That wires the MCP server, the *Active Mode* skill, and the
`/telegravity:active-mode` command in one step — skip the manual MCP
configuration below. Put your credentials in `~/.telegravity/.env` (see next
section) so the server finds them no matter which project is open.

## 🔑 Configure

Create a `.env` in the project where you want to run the agent — or put it in
`~/.telegravity/.env` to configure the server globally. The global file is
always layered underneath: it fills in anything the environment and the
project-local `.env` didn't set, so it works no matter which directory your
MCP client launches the server from:

```env
# Required
TELEGRAM_TOKEN=123456:ABC...           # from @BotFather
AUTHORIZED_CHAT_ID=123456789           # ask @userinfobot on Telegram

# Optional
INITIAL_WORKSPACES=MyApp,SideProject
ENABLE_SHELL_EXEC=0                    # 1 to allow run_command + chat shell
ENABLE_FILE_VIEW=0                     # 1 to allow read_file + chat file view
ENABLE_FILE_WRITE=0                    # 1 to allow the agent's write_file tool
# TELEGRAVITY_AUTOIMPORT=1             # auto-import Antigravity projects (default on)
# TELEGRAVITY_WORKSPACE_BASE=/abs/dir  # give bare labels a path under <base>/<label>
# TELEGRAVITY_DATA_DIR=/abs/path       # default ~/.telegravity
# TELEGRAVITY_NOTIFY_MIN_SEC=30        # hooks: skip pings for shorter turns
# TELEGRAVITY_APPROVAL_NUDGE_SEC=60    # hooks: "may need approval" delay (0 = off)
```

## 🧩 Wire to your MCP client

Add this to your MCP configuration. The block name (`telegravity` here) is
arbitrary — the *command* is what matters.

<details open>
<summary><b>Antigravity</b> — <code>mcp_config.json</code></summary>

```json
{
  "mcpServers": {
    "telegravity": {
      "command": "telegravity",
      "env": {
        "TELEGRAM_TOKEN": "...",
        "AUTHORIZED_CHAT_ID": "..."
      }
    }
  }
}
```
</details>

<details>
<summary><b>Claude Code</b> — <code>~/.claude.json</code> (or per-project <code>.mcp.json</code>)</summary>

```json
{
  "mcpServers": {
    "telegravity": {
      "command": "telegravity",
      "env": {
        "TELEGRAM_TOKEN": "...",
        "AUTHORIZED_CHAT_ID": "..."
      }
    }
  }
}
```

Or one-liner: `claude mcp add telegravity -e TELEGRAM_TOKEN=... -e AUTHORIZED_CHAT_ID=... -- telegravity`
</details>

<details>
<summary><b>Cursor / Cline / Zed Agent</b></summary>

All three read the same MCP server schema. Drop the block above into the
client's MCP settings file. Refer to your IDE docs for the exact path.
</details>

If you installed in a venv and the `telegravity` command isn't on `PATH`,
either point `command` at `/abs/path/to/venv/bin/telegravity` or use
`python -m telegravity`.

Runtime data (state, conversations, logs, workspace list) is written to
`~/.telegravity` by default — no working directory required, so the config
above works out of the box. Set `TELEGRAVITY_DATA_DIR` in the `env` block to
relocate it.

## 🎮 Use it

1. Open the chat with your bot and send `/start` — welcome card + 30-second
   tour show up.
2. Pick a workspace from the dashboard — the project you want the agent to work
   on. Workspaces (and their real directories) are auto-imported from
   Antigravity's project registry; add your own in `workspaces.txt`.
3. In your IDE, install the bundled
   [`SKILL.md`](skills/telegravity-active-mode/SKILL.md) (Active Mode) and ask
   the agent to *"enter Active Mode"* — in Claude Code with the plugin
   installed, just run `/telegravity:active-mode`. The agent calls
   `wait_for_remote_instruction`, parks, and wakes on every Telegram message.
4. Type your instruction in Telegram. It arrives tagged with the workspace's
   directory; the agent works there — using its own tools, or Telegravity's
   workspace-rooted `run_command` / `read_file` / `write_file` when the chosen
   project isn't the folder open in the IDE — reports back with `send_message`,
   and animates the dashboard via `update_conversation` /
   `register_agent_activity`.

### Slash commands

| Command            | Action                              |
| ------------------ | ----------------------------------- |
| `/menu`            | Open the dashboard                  |
| `/conversations`   | Open the conversation hub           |
| `/workspaces`      | Switch workspace                    |
| `/chat`            | Toggle Chat Mode                    |
| `/activity`        | Show the activity feed              |
| `/notify`          | Toggle push notifications           |
| `/away`            | Toggle Away mode (reply to continue)|
| `/reload`          | Re-scan all workspace sources       |
| `/help`            | Show the welcome card               |

## 🔧 MCP tools exposed to the agent

| Tool                              | Purpose                                                                |
| --------------------------------- | ---------------------------------------------------------------------- |
| `check_telegram_updates()`        | Drain buffered Telegram messages since last call                        |
| `wait_for_remote_instruction(t)`  | Long-poll up to `t` seconds for the next user message — *Active Mode*   |
| `send_message(text)`              | Push a message from agent → user                                        |
| `register_agent_activity(...)`    | Heartbeat for the dashboard (`thinking` / `executing` / `done` / …)     |
| `get_state()`                     | Compact snapshot of workspace, its directory, conversations, buffer     |
| `set_active_workspace(name)`      | Switch the active workspace (the project to work on)                    |
| `run_command(cmd, timeout_sec)`   | Run a shell command in the active workspace's dir (`ENABLE_SHELL_EXEC`)  |
| `read_file(rel_path)`             | Read a file under the active workspace (`ENABLE_FILE_VIEW`)             |
| `write_file(rel_path, content)`   | Write a file under the active workspace (`ENABLE_FILE_WRITE`)           |
| `update_conversation(...)`        | Add a rich interaction log (title, summary, files, progress, content)   |
| `import_conversations(ws, [...])` | Bulk-seed conversation titles (idempotent)                              |

Plus the resource `telegram://inbox` for read-only buffer access.

## 📲 Push notifications (Antigravity hooks)

MCP can't push — the agent only hears from Telegravity when it calls a tool.
Antigravity's **lifecycle hooks** run outside MCP, so they can. One command
installs them for every project, in the IDE and in the `agy` CLI:

```bash
telegravity install-hooks
```

It writes an Antigravity plugin to `~/.gemini/config/plugins/telegravity/`
(`plugin.json` + `hooks.json`). Restart Antigravity (and any `agy` session)
to load it. What you get:

| When | On your phone |
| ---- | ------------- |
| The agent ends a turn (`Stop`) | 🔔 *waiting for you*, with your request and the agent's last message — skipped for turns under 30 s, which you were probably watching |
| It stops on an error or a limit | ❌ / ⚠️ with the reason — always |
| A `run_command` started 60 s ago with no result (`PreToolUse` → no `PostToolUse`) | ⏳ *may need your approval* with the command; stamped ✅ once it goes through |
| You cancel it yourself | nothing |

**Away mode** (`/away`, or the 📱 button on the dashboard) holds the turn open
when the agent stops: *reply* to the notification and your text becomes its
next instruction, or tap **▶️ Continue** / **⏹ Let it stop**. It waits up to
10 minutes (`install-hooks --wait SECONDS`), then lets the agent stop. Turning
Away mode off releases anything still waiting. `/notify` mutes the pings.

```bash
telegravity install-hooks --no-tool-watch     # only the Stop notification
telegravity install-hooks --matcher 'run_command|write_to_file'
telegravity install-hooks --print             # show hooks.json, write nothing
telegravity uninstall-hooks
```

How it works: the hook runs `python -m telegravity hook`, which hands the event
to the running Telegravity server over a token-protected socket on
`127.0.0.1` (the server owns the Telegram long-poll, so it can also wait for
your reply). If no server is running, the hook still sends the notification
straight through the Bot API, one-way — so it works with plain `agy` too, as
long as `~/.telegravity/.env` holds your credentials.

Limits, verified against `agy` 1.5:

- **Hooks can't approve a permission prompt.** A `PreToolUse` hook can deny a
  tool, but an `allow` (even with `permissionOverrides`) still shows
  Antigravity's own prompt. So Telegravity tells you a prompt is probably
  waiting; you approve it in the IDE. The hook answers `ask`, which leaves your
  permission settings exactly as they are.
- **Ten remote replies per turn.** Antigravity honours at most 10 hook
  continuations per user turn; the notification says when you've hit it.
- **Remove the hooks before uninstalling Telegravity**
  (`telegravity uninstall-hooks`): Antigravity treats a hook that can't run as
  a failure.

## ⚠️ Limitations to know

- **MCP is reactive.** Your agent only calls these tools when it's running.
  Without Active Mode, Telegram messages sit in the buffer until the agent
  thinks again. Use `wait_for_remote_instruction` for instant pickup — or,
  in Antigravity, the hooks above, which notify you and take your reply
  without the agent's cooperation.
- **Telegravity can't switch the IDE's open folder.** No MCP primitive can
  redirect Antigravity to another project. Instead the selected workspace's
  *path* is handed to the agent, and `run_command` / `read_file` / `write_file`
  operate on that directory — so a remote workspace selection takes effect even
  when a different folder is open in the IDE.
- **One Telegram identity.** This is a *single-user* tool by design — the
  whole security model leans on the `AUTHORIZED_CHAT_ID` filter.
- **One bot, one process.** The bot uses long-poll `get_updates`; running
  two copies against the same token will cause Telegram-side conflicts.
- **No transport encryption claim.** State lives as JSON under `~/.telegravity/`
  (or your `TELEGRAVITY_DATA_DIR`).
  Don't store secrets in conversation titles or summaries.

## 🛡️ Security model

- Every inbound update is filtered against `AUTHORIZED_CHAT_ID`.
  Unauthorized senders are logged and silently ignored.
- Shell exec and file read/write are *off* by default (`ENABLE_SHELL_EXEC` /
  `ENABLE_FILE_VIEW` / `ENABLE_FILE_WRITE`). The dashboard's shell/file actions
  go through a tap-to-confirm prompt with a 60-second TTL. `read_file` /
  `write_file` are path-jailed to the selected workspace directory (the current
  working directory only as a fallback); `run_command` runs with its `cwd` set
  to that directory.
- The Telegram bot token never leaves your machine. No outbound network
  calls besides Telegram and the MCP transport (stdio).
- The hook socket listens on `127.0.0.1` only and refuses any request without
  the random per-run token kept in `<data dir>/hook-endpoint.json` (mode 0600).
  A Telegram reply reaches the agent only while Away mode is on and a hook is
  waiting — the same trust level as Chat Mode.

## 🧪 Develop

```bash
pip install -e ".[dev]"
pytest                # full suite + coverage report + 90% threshold
```

Run the package directly:

```bash
python -m telegravity
```

Tests: **329 passing · 95% coverage (90% enforced) · branch coverage on**.
Compatible with MCP SDK 1.3+ and 2.x (`MCPServer`, with a `FastMCP` fallback).

## 📐 Architecture

See [ARCHITECTURE.md](ARCHITECTURE.md) for the deep dive.

## 📜 License

[MIT](LICENSE).
