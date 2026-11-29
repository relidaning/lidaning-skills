# Vault change feed

Call the read-only `list_vault_changes` tool on `obsidian-vault`. For example:

```bash
vault-mcp.sh call list_vault_changes '{"directory":"Projects","after":0,"limit":100}'
```

- `directory` selects a vault-relative directory and its descendants. Omit it
  to read across the visible vault. A move matches if either path is in scope.
- `type` optionally selects `created`, `modified`, `deleted`, or `moved`.
- `after` is the last processed cursor, starting at 0. `limit` defaults to 100
  and accepts 1–500.

MCP returns the same JSON object in `structuredContent` and in the text result.
Each event includes `id`, `type`, `path`, `directory` (empty at the vault root),
`noteName` (the filename without its extension), `observedAt` (UTC scan time),
and `fileModifiedAt` (UTC filesystem mtime, null for deletions). A move also
includes `oldPath`.

Save `streamId` and `nextCursor` after processing the page. Use that cursor
on the next call with the same filters. If `hasMore` is true, keep paging even
if the page is empty. The server bounds how many records it examines per call.
Use `streamId` and event `id` together to deduplicate retries. If the stream ID
changes or the cursor is ahead of the stream, reconcile against a fresh listing.
Use `scannedAt` to check the last successful scan. A tool error should leave
the app's cursor unchanged.

For an app that mirrors a directory, read the current file on create or update,
remove its entry on delete, and apply a move to whichever endpoints are in the
app's scope. The server applies its current listing exclusions to history and
projects moves with one visible endpoint into a create or delete. Reconcile
from a fresh listing after changing visibility rules.

## Deployment and coverage

Copy `server/.env.example` to `server/.env` for a new installation. Set
`OBSIDIAN_VAULT_PATH` to an existing absolute host path and
`VAULT_EXCLUDED_DIRS` to a comma-separated list of vault-relative folders.
An explicit empty value uses only mcpvault's built-in exclusions. On upgrade
from `server/config/excluded-dirs`, transfer the existing folder names before
recreating the services. From the skill directory, apply changes with:

```bash
docker compose --env-file server/.env -f server/docker-compose.yml up -d --build
```

Set `VAULT_UID` and `VAULT_GID` in the same file if the vault owner differs
from the Compose default of 1000:1000. The shell helper infers them from the
vault when it starts a stopped deployment.

The recorder takes its initial baseline from the visible files, including
attachments, and then compares filesystem snapshots. It records observed
changes from Obsidian, MCP, sync tools, and direct writes. It skips symbolic
links. Edits within one scan interval can collapse into one event, and files
created and removed between scans can be missed. Moves are inferred when a
file's identity stays the same across two snapshots and the new path was
previously unused. Other renames can appear as separate events. On restart
the recorder compares against its last committed snapshot, so changes that
persisted while it was stopped are reported at the next scan.

Set `VAULT_CHANGES_DIR` to an existing host directory writable by the service
user. Set `VAULT_CHANGES_DB` to the SQLite file inside that directory. Compose
mounts the directory into both containers so SQLite can create its journal
files beside the database. The journal stores paths and metadata outside the
vault. SQLite commits the checkpoint and events in one transaction, and MCP
processes read the same committed journal. The scan interval is controlled by
`VAULT_CHANGES_INTERVAL_MS` and defaults to 5000 ms.

To relocate an existing feed, stop the MCP service and recorder, copy the
database with SQLite's backup API to the new location, and apply the updated
Compose configuration. Preserving the database preserves the stream ID,
existing cursors, and change history. Only one deployment should write to a
database. If the database directory is synced, avoid simultaneous use from
different machines.
