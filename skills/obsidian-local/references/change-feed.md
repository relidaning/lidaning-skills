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

From the skill directory, run `docker compose -f server/docker-compose.yml up -d --build`
to install the updated image and recorder in an existing Compose deployment.
Use the same environment and vault-owner UID/GID as the current deployment.

The recorder takes its initial baseline from the visible files, including
attachments, and then compares filesystem snapshots. It records observed
changes from Obsidian, MCP, sync tools, and direct writes. It skips symbolic
links. Edits within one scan interval can collapse into one event, and files
created and removed between scans can be missed. Moves are inferred when a
file's identity stays the same across two snapshots and the new path was
previously unused. Other renames can appear as separate events. On restart
the recorder compares against its last committed snapshot, so changes that
persisted while it was stopped are reported at the next scan.

The Compose setting `VAULT_CHANGES_INTERVAL_MS` defaults to 5000. The recorder
uses Node's SQLite driver to store file metadata, events, and the baseline in
the named volume selected by `VAULT_CHANGES_VOLUME`. History stays until the
volume is removed. For a different vault path, use a separate volume name.
The journal stores paths and metadata beside the service, outside the synced
vault. SQLite updates the checkpoint and events in one transaction. The MCP
processes read the committed journal through the same mounted volume.
