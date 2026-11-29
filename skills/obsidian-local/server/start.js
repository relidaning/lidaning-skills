#!/usr/bin/env node
// mcpvault's own entrypoint (dist/server.js), with one addition: the path
// filter also hides the vault folders listed in VAULT_EXCLUDED_DIRS. mcpvault
// routes every tool (read, write, search, list, tags, links) through this
// filter but has no CLI option for extra patterns, hence this wrapper. It is
// copied into mcpvault's dist/ at build time so its imports resolve there.
import { serveStdio } from "@modelcontextprotocol/server/stdio";
import { createServer } from "./src/createServer.js";
import { PathFilter } from "./src/pathfilter.js";
import { parseCliArgs } from "./src/cli.js";
import { recordChanges, registerChangesTool } from "./vault-changes.js";
import { createWriteStream, existsSync, readFileSync } from "fs";
import { join, posix, resolve } from "path";

// supergateway runs with --logLevel none (at info it logs every message body,
// i.e. full note text), which also drops this process's stderr. Write straight
// to the container's log (PID 1's stderr) instead.
let logStream = null;
try {
  logStream = createWriteStream("/proc/1/fd/2", { flags: "a" });
  logStream.on("error", () => { logStream = null; });
} catch { /* fall back */ }
const log = (msg) => (logStream ? logStream.write(`[mcpvault] ${msg}\n`) : console.error(msg));
const args = process.argv.slice(2);
const recorder = args[0] === "--record-changes";
const { vaultPathArg, readOnly } = parseCliArgs(recorder ? args.slice(1) : args);
const vaultPath = resolve(vaultPathArg || process.cwd());
const { version } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf-8"));

class ExcludingPathFilter extends PathFilter {
  constructor() {
    super();
    const setting = process.env.VAULT_EXCLUDED_DIRS;
    if (setting === undefined) throw new Error("VAULT_EXCLUDED_DIRS must be set");
    const dirs = setting.trim() ? setting.split(",").map(dir => dir.trim().replace(/\/+$/, "")) : [];
    for (const dir of dirs) {
      if (!dir || /[\\*?]/.test(dir) || dir.split("/").some(part => !part || part === "." || part === "..")) {
        throw new Error("VAULT_EXCLUDED_DIRS must contain comma-separated vault-relative directories");
      }
      if (!existsSync(join(vaultPath, dir))) log(`warning: excluded folder missing: ${dir}`);
    }
    this.ignoredPatterns.push(...dirs.flatMap(dir => [dir, `${dir}/**`]));
    log(`excluded folders: ${dirs.join(", ") || "(none)"}`);
  }

  isIgnoredPath(normalizedPath) {
    // Resolve "." and ".." first: "0_dev/../0_lidaning/x.md" names a file in an
    // excluded folder, and the file system resolves it that way when reading.
    const clean = posix.normalize(normalizedPath).replace(/^\/+/, "");
    if (clean === ".." || clean.startsWith("../")) return true;
    return super.isIgnoredPath(clean) || super.isIgnoredPath(normalizedPath);
  }
}

const pathFilter = new ExcludingPathFilter();
if (recorder) {
  await recordChanges(vaultPath, pathFilter, msg => console.error(`[vault-changes] ${msg}`));
}
const serverHandle = serveStdio(
  () => {
    const server = createServer(vaultPath, { version, readOnly, pathFilter });
    registerChangesTool(server, vaultPath, pathFilter);
    return server;
  },
  { onerror: (error) => console.error(error) },
);

let isShuttingDown = false;
async function shutdown() {
  if (isShuttingDown) return;
  isShuttingDown = true;
  try { await serverHandle.close(); } catch { /* exit regardless */ }
  process.exit(0);
}
process.stdin.on("end", shutdown);
process.stdin.on("close", shutdown);
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
