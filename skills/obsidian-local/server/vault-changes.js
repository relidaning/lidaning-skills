import { randomUUID } from "node:crypto";
import { lstat, opendir } from "node:fs/promises";
import { basename, dirname, extname, join } from "node:path";
import { DatabaseSync } from "node:sqlite";

const databasePath = process.env.VAULT_CHANGES_DB || "/change-state/changes.sqlite";
const types = ["created", "modified", "deleted", "moved"];
const toolName = "list_vault_changes";

async function scan(root, filter) {
  const files = new Map();
  async function visit(directory) {
    try {
      for await (const entry of await opendir(join(root, directory))) {
        const path = directory ? directory + "/" + entry.name : entry.name;
        if (!filter.isAllowedForListing(path)) continue;
        if (entry.isDirectory()) {
          await visit(path);
        } else if (entry.isFile()) {
          const stat = await lstat(join(root, path), { bigint: true }).catch(error => {
            if (error.code !== "ENOENT") throw error;
          });
          if (!stat?.isFile()) continue;
          files.set(path, {
            identity: stat.nlink === 1n && stat.birthtimeNs > 0n
              ? [stat.dev, stat.ino, stat.birthtimeNs].join(":") : null,
            revision: [stat.ino, stat.birthtimeNs, stat.mtimeNs, stat.ctimeNs, stat.size].join(":"),
            fileModifiedAt: new Date(Number(stat.mtimeMs)).toISOString(),
          });
        }
      }
    } catch (error) {
      if (!directory || !["ENOENT", "ENOTDIR"].includes(error.code)) throw error;
    }
  }

  await visit("");
  return files;
}

export async function recordChanges(root, filter, log) {
  const interval = Number(process.env.VAULT_CHANGES_INTERVAL_MS || 5000);
  if (!Number.isSafeInteger(interval) || interval < 100 || interval > 2147483647) {
    throw new Error("VAULT_CHANGES_INTERVAL_MS must be an integer from 100 to 2147483647");
  }
  const source = process.env.VAULT_CHANGES_SOURCE || root;
  const db = new DatabaseSync(databasePath);
  db.exec(`
    PRAGMA busy_timeout = 5000;
    PRAGMA journal_mode = WAL;
    CREATE TABLE IF NOT EXISTS feed (
      singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
      stream_id TEXT NOT NULL, source TEXT NOT NULL, scanned_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, snapshot TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS changes (
      id INTEGER PRIMARY KEY, type TEXT NOT NULL, path TEXT NOT NULL,
      old_path TEXT, observed_at TEXT NOT NULL, file_modified_at TEXT
    );
  `);
  const getFeed = db.prepare("SELECT * FROM feed");
  const getFiles = db.prepare("SELECT path, snapshot FROM files");
  const setFile = db.prepare("INSERT OR REPLACE INTO files VALUES (?, ?)");
  const removeFile = db.prepare("DELETE FROM files WHERE path = ?");
  const addChange = db.prepare("INSERT INTO changes VALUES (NULL, ?, ?, ?, ?, ?)");
  const setFeed = db.prepare("INSERT OR REPLACE INTO feed VALUES (1, ?, ?, ?)");

  async function tick() {
    // Hold the writer lock across the scan so an overlapping recorder cannot
    // commit a newer snapshot first. WAL lets MCP readers use the last commit.
    db.exec("BEGIN IMMEDIATE");
    try {
      const feed = getFeed.get();
      if (feed && feed.source !== source) throw new Error("Change database belongs to another vault");
      filter.reload();
      const filterVersion = filter.mtime;
      if (filter.failed) throw new Error("Vault path filter is unavailable");
      const current = await scan(root, filter);
      filter.reload();
      if (filter.failed || filter.mtime !== filterVersion) throw new Error("Vault path filter changed during scan");

      const observedAt = new Date().toISOString();
      const previous = new Map(getFiles.all().map(({ path, snapshot }) => [path, JSON.parse(snapshot)]));
      const removed = new Map();
      for (const [path, file] of previous) {
        if (current.has(path)) continue;
        removeFile.run(path);
        if (filter.isAllowedForListing(path)) {
          if (file.identity) removed.set(file.identity, path);
        } else {
          previous.delete(path);
        }
      }
      const moved = new Set();
      for (const [path, file] of current) {
        const old = previous.get(path);
        if (old?.revision === file.revision) continue;
        setFile.run(path, JSON.stringify(file));
        if (!feed) continue;
        const oldPath = !old && removed.get(file.identity);
        if (oldPath) moved.add(oldPath);
        addChange.run(oldPath ? "moved" : old ? "modified" : "created",
          path, oldPath || null, observedAt, file.fileModifiedAt);
      }
      for (const path of previous.keys()) {
        if (!current.has(path) && !moved.has(path)) {
          addChange.run("deleted", path, null, observedAt, null);
        }
      }
      setFeed.run(feed?.stream_id || randomUUID(), source, observedAt);
      db.exec("COMMIT");
    } catch (error) {
      db.exec("ROLLBACK");
      throw error;
    }
  }

  let previousError;
  for (;;) {
    try {
      await tick();
      if (previousError) log("change recorder resumed");
      previousError = undefined;
    } catch (error) {
      if (previousError !== error.message) log("change scan failed: " + error.message);
      previousError = error.message;
    }
    await new Promise(resolve => setTimeout(resolve, interval));
  }
}

function listChanges(source, filter, args = {}) {
  const { after = 0, limit = 100, directory = "", type } = args;
  if (!Number.isSafeInteger(after) || after < 0) throw new Error("after must be a nonnegative integer");
  if (!Number.isInteger(limit) || limit < 1 || limit > 500) throw new Error("limit must be an integer from 1 to 500");
  if (type !== undefined && !types.includes(type)) throw new Error("Unknown change type");
  if (typeof directory !== "string" || /^[\/\\]/.test(directory) ||
      /[\\\x00]/.test(directory) || directory.split("/").some(part => part === ".." || part === ".")) {
    throw new Error("directory must be a vault-relative directory");
  }
  const scope = directory.replace(/\/+$/, "").replace(/\/{2,}/g, "/");
  filter.reload();
  if (filter.failed) throw new Error("Vault path filter is unavailable");
  const filterVersion = filter.mtime;
  const matches = path => path && (!scope || path.startsWith(scope + "/"));
  const visible = path => path && filter.isAllowedForListing(path);
  const db = new DatabaseSync(databasePath, { readOnly: true });
  try {
    db.exec("PRAGMA busy_timeout = 5000; BEGIN");
    const feed = db.prepare("SELECT * FROM feed").get();
    if (!feed) throw new Error("Vault change baseline is not ready");
    if (feed.source !== source) throw new Error("Change database belongs to another vault");
    const highWaterMark = db.prepare("SELECT coalesce(max(id), 0) AS id FROM changes").get().id;
    if (after > highWaterMark) throw new Error("Cursor is ahead of this change stream");
    const events = [];
    let nextCursor = after;
    const rows = db.prepare("SELECT * FROM changes WHERE id > ? ORDER BY id LIMIT 2000").iterate(after);
    for (const row of rows) {
      nextCursor = row.id;
      let { path, old_path: oldPath, type: changeType, file_modified_at: fileModifiedAt } = row;
      if (changeType === "moved") {
        if (!visible(oldPath)) {
          oldPath = null;
          changeType = "created";
        } else if (!visible(path)) {
          path = oldPath;
          oldPath = null;
          fileModifiedAt = null;
          changeType = "deleted";
        }
      }
      if (!visible(path) || (!matches(path) && !matches(oldPath)) || (type && type !== changeType)) continue;
      events.push({
        id: row.id, type: changeType, path, directory: dirname(path) === "." ? "" : dirname(path),
        noteName: basename(path, extname(path)), observedAt: row.observed_at, fileModifiedAt,
        ...(oldPath ? { oldPath } : {}),
      });
      if (events.length === limit) break;
    }
    if (filter.failed || filter.mtime !== filterVersion) throw new Error("Vault path filter changed during query");
    return { streamId: feed.stream_id, scannedAt: feed.scanned_at, events, nextCursor,
      hasMore: nextCursor < highWaterMark };
  } finally {
    db.close();
  }
}

export function registerChangesTool(server, root, filter) {
  // Preserve mcpvault's handlers for every existing tool.
  const list = server._getRequestHandler("tools/list");
  const call = server._getRequestHandler("tools/call");
  server.setRequestHandler("tools/list", async (request, context) => {
    const result = await list(request, context);
    return { ...result, tools: [...result.tools, {
      name: toolName,
      description: "Read recorded vault file changes after a cursor, optionally scoped to a directory tree.",
      annotations: { readOnlyHint: true },
      inputSchema: {
        type: "object",
        properties: {
          after: { type: "integer", minimum: 0, default: 0 },
          limit: { type: "integer", minimum: 1, maximum: 500, default: 100 },
          directory: { type: "string", description: "Vault-relative directory. Omit for the entire visible vault." },
          type: { type: "string", enum: types },
        },
      },
    }] };
  });
  server.setRequestHandler("tools/call", async (request, context) => {
    if (request.params.name !== toolName) return call(request, context);
    try {
      const result = listChanges(process.env.VAULT_CHANGES_SOURCE || root, filter, request.params.arguments);
      return { content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result };
    } catch (error) {
      return { content: [{ type: "text", text: error.message }], isError: true };
    }
  });
}
