# Changelog

## Unreleased

### Added
- **Push notifications from Antigravity.** `telegravity install-hooks` installs
  an Antigravity plugin whose lifecycle hooks ping your phone when the agent
  ends a turn (with its last message), stops on an error or a limit, or seems
  stuck on a permission prompt (a `run_command` with no result after 60 s).
  Works in the IDE and in `agy`; without a running server the hook sends the
  notification straight through the Bot API.
- **Away mode** (`/away`, dashboard button): when the agent stops, the hook
  holds the turn open — reply to the notification and your text becomes the
  agent's next instruction, or tap Continue / Let it stop. No Active Mode or
  agent cooperation required.
- `/notify` to mute pushes; Push/Away status on the dashboard; the dashboard
  heartbeat now follows real Antigravity activity through the hooks.
- `TELEGRAVITY_NOTIFY_MIN_SEC` (default 30) and
  `TELEGRAVITY_APPROVAL_NUDGE_SEC` (default 60).

## 0.3.1 — 2026-08-18

### Changed
- Maintainer contact now points at the GitHub profile and the issue tracker
  instead of a plain-text email address in the package metadata and the
  plugin manifests. Functionally identical to 0.3.0, which was removed from
  PyPI; a published version can never be re-uploaded, hence the bump.

## 0.3.0 — 2026-08-06

### Fixed
- **Works with MCP SDK 2.0.** The SDK removed `mcp.server.fastmcp`; Telegravity
  now uses `mcp.server.MCPServer` and falls back to `FastMCP` on mcp 1.x. The
  broken `mcp[fastmcp]` dependency extra is gone (`mcp>=1.3` — the floor where
  the fallback supports server instructions and async resources).
- **`TELEGRAVITY_DATA_DIR` now works from a `.env` file.** Paths re-resolve
  after each `load_dotenv` (`paths.refresh()`); previously the documented
  option was silently ignored unless exported as a real environment variable.

### Added
- **Claude Code plugin packaging.** The repository now doubles as a plugin
  marketplace: `/plugin marketplace add nicolaguglielmi/Telegravity`, then
  `/plugin install telegravity` wires the MCP server, the Active Mode skill,
  and the `/telegravity:active-mode` command in one step.
- **Global config fallback.** `~/.telegravity/.env` (the data dir) is always
  layered underneath the environment and any project-local `.env`, filling in
  whatever they didn't set — so MCP clients that launch the server from an
  arbitrary directory need zero per-project setup, and an unrelated project's
  `.env` can't mask the credentials.
- `LICENSE` (MIT) and this changelog.

### Changed
- The Active Mode skill moved from `SKILL.md` to
  `skills/telegravity-active-mode/SKILL.md` (Claude Code plugin layout).
- Packaging metadata: real repository URLs, SPDX license expression,
  Python 3.13/3.14 classifiers, author contact.

### Removed
- The legacy `tasks.json` migration, which read from the process working
  directory — an MCP server can be launched from any directory, so it could
  silently ingest an unrelated project's file into the conversations store.
- Dead view renderers (`render_followup_captured`, `render_unauthorized`).

## 0.2.0 — 2026-06

- Rebuilt as Telegravity: path-aware workspaces, agent-scoped execution tools
  (`run_command` / `read_file` / `write_file`), Active Mode, onboarding tour,
  data dir moved to `~/.telegravity`.
