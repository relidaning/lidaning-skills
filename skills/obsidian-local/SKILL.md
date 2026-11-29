---
name: obsidian-local
description: >
  Activate when user mentions Obsidian, vault, or notes, or asks to
  search/read/write/edit/delete vault content. Primary interface to the
  local Obsidian vault via a headless MCP server (auto-started in Docker,
  Obsidian app not required): read, write, patch, search, tag, move, and delete.
---

## Agent compatibility

Use the current agent’s available MCP tools for the `obsidian-vault`
server; exact tool prefixes vary between Claude Code and Codex. Resolve
`scripts/vault-mcp.sh` relative to this loaded skill directory; the absolute
helper paths below describe the original deployment.

## Overview

Two MCP servers, one skill:

- **obsidian-vault** (primary) — headless server that edits the vault's
  files directly, so the Obsidian app does **not** need to be running.
  It's the `obsidian-vault-mcp` Docker container (`@bitbonsai/mcpvault`
  behind `supergateway`), built from this skill's `server/` dir. It serves
  `http://127.0.0.1:27125/mcp` and mounts the configured host vault
  at `/vault`. Its tools show up as
  `mcp__obsidian-vault__*`. It is registered at **project scope** only, in
  `/data/apps/blank_dir/.mcp.json`. In any other project the native tools
  aren't loaded, so use `vault-mcp.sh call` (see "Calling the tools").
- **obsidian** (app-only extras, not currently registered) — the Local REST
  API plugin's own endpoint at `http://127.0.0.1:27123/mcp/`. Works only
  while Obsidian is running. It's needed only for what needs the live app:
  `command_execute` (e.g. `app:reload`), `open_file`, and
  `active_file_get_path`. To use it, add the `obsidian` entry from this
  skill's `mcp.json` to a project's `.mcp.json`.

Helper script: `/data/apps/lidaning-skills/skills/obsidian-local/scripts/vault-mcp.sh`
(referred to below as `vault-mcp.sh`).

Set the host vault path, excluded folders, and optional deployment settings in
`server/.env`, using [the example](server/.env.example) as a template.
Environment variables override the file. Recreate both services after editing
the settings. See [deployment and coverage](references/change-feed.md#deployment-and-coverage).

## Step 0 — ensure the server is up (every time the skill triggers)

Before any vault operation, run:

```bash
/data/apps/lidaning-skills/skills/obsidian-local/scripts/vault-mcp.sh ensure
```

It checks `/healthz`. If the server isn't healthy, it starts the container
(`docker compose up -d`, and builds the image on first run), waits for it,
and prints the tool list with arguments (`*` = required). Don't skip this
step because the tools look loaded: the container may have been stopped
since the session started.

## Calling the tools

1. **`mcp__obsidian-vault__*` tools are available in this session** → call them directly.
2. **They aren't** (you're in a project other than `/data/apps/blank_dir`,
   or the server was down when the session started) → call the same tools
   through the script. The
   arguments are the same JSON:

   ```bash
   vault-mcp.sh call read_note '{"path":"Folder/Note.md"}'
   vault-mcp.sh call search_notes '{"query":"lora","limit":10}'
   ```

   It prints the tool's text result and exits 1 on a tool error. Running
   `/mcp` → reconnect `obsidian-vault` also loads the native tools for the
   rest of the session.

Other subcommands: `vault-mcp.sh tools`, `vault-mcp.sh logs`, `vault-mcp.sh stop`.

## obsidian-vault tools

| Tool | Purpose |
|---|---|
| `read_note(path)` | Read a note (frontmatter + body) |
| `read_multiple_notes(paths[≤10])` | Batch read |
| `get_note_outline(path)` | Headings with line numbers, without the body |
| `read_note_lines(path, startLine, endLine)` | Read one section after `get_note_outline` |
| `write_note(path, content, frontmatter?, mode?)` | Create/overwrite; `mode`: `overwrite` (default) \| `append` \| `prepend`. Creates parent dirs |
| `patch_note(path, oldString, newString, replaceAll?)` | Exact-string replace inside a note (in-place section edit) |
| `search_notes(query, limit?, pathPrefix?, searchContent?, searchFrontmatter?, caseSensitive?, excludePaths?)` | Full-text / frontmatter search |
| `list_directory(path?)` | List dirs and files (`""` = vault root) |
| `get_frontmatter(path)` / `update_frontmatter(path, frontmatter, merge?)` | Read / set frontmatter without touching the body |
| `manage_tags(path, operation, tags?)` | `add` \| `remove` \| `list` tags on a note |
| `list_all_tags()` | All tags with counts (frontmatter + inline) |
| `get_notes_info(paths)` | Size/dates metadata without content |
| `get_vault_stats(recentCount?)` | Note/folder counts, recently modified files |
| `list_vault_changes(after?, directory?, type?, limit?)` | Read the persistent file-change feed, optionally scoped to a directory tree |
| `wiki_link(document)` | Resolve and read a `[[Wiki Link]]` |
| `move_note(oldPath, newPath, overwrite?)` | Rename/move a note |
| `move_file(oldPath, newPath, confirmOldPath, confirmNewPath)` | Move any file (binary-safe) |
| `delete_note(path, confirmPath, trashMode?)` | `trashMode`: `none` (permanent, default) \| `local` (vault `.trash`) \| `system` |

### App-only (obsidian plugin server, needs Obsidian running)

| Tool | Purpose |
|---|---|
| `command_execute` / `command_list` | Run Obsidian commands, e.g. `app:reload` after editing `.obsidian/` settings |
| `open_file` | Open a note in the Obsidian app |
| `active_file_get_path` | Which note is open right now |

If the app is closed, say so and skip these steps. Don't try to start Obsidian.
The plugin's REST API is `http://127.0.0.1:27123` (needs the app and
`$OBSIDIAN_MCP_TOKEN`). Note that `$OBSIDIAN_MCP_URL` now points at the
container (27125), not at the plugin.

For scripts/cron with no MCP session, use the Python client
`scripts/vault_mcp.py` (`call`, `read_note`, `write_note`, `exists`); it
talks to the container, bypasses the proxy and starts the container if it's
down. `tasks-queue` and `sub-maxer` use it.

For app integrations, see [the vault change feed contract](references/change-feed.md)
for event fields, cursor handling, and server setup.

## Workflows

### Search notes

1. **If RAG is available** (`rag_search` tool present): call `rag_search(query, k=10)` first — it returns semantic matches with vault-relative paths and snippets. Use those paths to read full notes as needed.
2. If RAG is unavailable or returns nothing useful, use `search_notes` (add `pathPrefix` to scope it to a folder).
3. Present matching paths and snippets.

### Native Vim search exclusions

The user's `leader+sg` / `<Space>sg` means the native Obsidian Search panel
opened by `vim-file-explorer:toggle-search`, not MCP or RAG queries. Its
exclusions belong in the vault's `.obsidian/app.json` `userIgnoreFilters`
(Settings → Files and links → Excluded files). The current native exclusions
cover `claude-maxer`, `0_lidaning`, `log`/`logs` directories and `.log`/rotated log files.
`leader+sl` / `<Space>sl` invokes `vim-file-explorer:search-lidaning` for a
search restricted to `0_lidaning`; its per-run app/cache facade permits that
otherwise ignored folder without changing other panels. Both editor vimrc and
the explorer/search leader map define it; the two modes keep separate queries.
Search leaves can initially contain a DeferredView with no `getQuery` or search
component. Await `leaf.loadIfDeferred()` before using search APIs, both before
reading the previous query and after opening the panel. Reveal an existing Search
leaf directly with `workspace.revealLeaf`; repeatedly running `global-search:open`
can asynchronously overwrite the query restored for a mode. Verify commands in the
live renderer: REST command HTTP 204 alone does not prove execution succeeded
(Obsidian can catch and log the command exception internally).
Trace the actual keybinding before changing search behavior. Do not substitute
assistant-side result filtering for a requested plugin/UI change.

### Read a note

`read_note("path/to/note.md")`. For long notes, run `get_note_outline` first,
then `read_note_lines` for just the section you need.

### Create a note

`write_note` with `path` and `content`. It creates parent directories as needed.

### Update a note

- Whole file: `write_note` (default `overwrite`)
- Section edit: `get_note_outline` / `read_note` to find the exact text, then `patch_note`
- Append: `write_note` with `mode: "append"`
- Frontmatter only: `update_frontmatter` (`merge: true` keeps the other keys)

New content added to a note (a create, a write, or an append — e.g. a word
pasted into a vocab log) is headed by the current date as an H1, `# YYYY-MM-DD`,
directly above that content. Before adding the heading, check with
`get_note_outline` whether a `# YYYY-MM-DD` for today already exists in the note. If it
does, add the new content under that existing heading instead of creating a duplicate
(use `patch_note` to insert it at the end of that section, or append if it's the last section).

### Delete a note

Confirm with the user first. Then call `delete_note(path, confirmPath=path)`. Prefer
`trashMode: "local"` unless the user asks for a permanent delete.

## Rules

- **Ensure first** — run `vault-mcp.sh ensure` whenever this skill triggers, before any vault call
- **obsidian-vault first** — use it for all file operations; the plugin server is only for app-only actions
- **RAG first for search** — if `rag_search` is available, always try it before `search_notes`;
  RAG gives semantic matches across the whole vault without requiring an exact path
- **Search before read** — if the user doesn't know the exact path, search first
- **Vault-relative paths** — all paths are relative to vault root, e.g. `Folder/Note.md`
- **Human-readable markdown** — when creating or updating a note, ensure the output is clean,
  well-structured markdown. Proper headings, balanced blank lines, fenced code blocks with
  language tags, readable link text, no wall-of-text paragraphs. The note should be
  immediately readable in Obsidian's preview and source modes
- **Date-stamp new content as H1** — any content written or appended to a note (create, write,
  or append) gets the current date as an H1 heading, `# YYYY-MM-DD`, directly above it. If a
  heading for today already exists in the note, add the new content under that heading instead
  of creating a duplicate
- **Generated docs go to vault root** — when Claude generates a standalone report/doc to save
  in the vault (e.g. a summary, an audit log, a run report) and the user hasn't given an
  explicit path, write it to the vault root (no subfolder) so the user can find it immediately
  without navigating. This overrides any other default subfolder convention unless the user
  specifies a path or a project's own docs say otherwise for that specific artifact.
  **Exception — paper summary notes**: notes produced by the `paper-fetch` skill for
  downloaded papers always go to `0_dev/AI/Papers/`, not the vault root.
