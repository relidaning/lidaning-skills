# Local decision storage

## Storage and access

EvolvingMe owns its local data-source configuration. It does not depend on a
cloud-storage skill, sync client, provider URL or account. Configure the directory
containing `evolvingme.sqlite3` and domain notebooks through:

1. `EVOLVINGME_DATA_DIR`, when set (highest priority).
2. `data_dir` in the JSON file selected by absolute `EVOLVINGME_CONFIG`, or
   `scripts/config.local.json` relative to the real skill source when no file is selected.
3. The existing `<app-root>/data/evolvingme/` default when no setting is supplied.

Copy [scripts/config.example.json](../scripts/config.example.json) to
`scripts/config.local.json` and edit the local copy to set `data_dir`. The local
file is ignored by Git so pulling updates preserves each instance’s settings.
Never put instance settings in the tracked example. With no local file, the
built-in default preserves `<app-root>/data/evolvingme/`. Relative
`data_dir` values resolve against the selected config file's directory, never
against the working directory. Absolute paths and leading `~/` are supported.
`EVOLVINGME_DATA_DIR` remains an absolute-path override. Unknown keys, empty
values, malformed JSON and an explicitly selected missing config file fail
rather than silently selecting another database. An explicit data-directory
environment override bypasses file configuration. Keep database contents out of
version control and do not put credentials in this configuration.

For existing installations, copy the previous `scripts/config.json` to
`scripts/config.local.json` before pulling this change; the old tracked file is
removed. Keep the same value to preserve the selected database.

Changing the setting selects a source; it does not copy, merge or migrate data.
Do not move the existing database as part of configuration. Guardrails’ standing
EvolvingMe exception covers recording at the configured local destination,
including file-based settings outside the default root, without another prompt.
Unconfigured destinations and remote APIs still require authorization. If the user independently
chooses a synchronized folder, synchronization remains their deployment concern:
close all connections and complete sync on both instances before a sequential
handoff; never use concurrent writers across instances. SQLite transactions and
local locks do not coordinate independent synced copies. Do not inspect client
credentials or configure a sync provider to resolve a local data path.


Use `<app-root>/data/evolvingme/` by default. Resolve installation symlinks
first: when the real skill folder is `<app-root>/skills/evolvingme/`, app root
is the parent of `skills/` (the distribution repository root), not the project
the agent is currently working on. For this deployment the default is
`/data/apps/lidaning-skills/data/evolvingme/`. For another installation layout,
select an absolute `EVOLVINGME_DATA_DIR` explicitly rather than guessing a root.
The configured data directory overrides the default;
reject relative overrides. Use the same root across agents; project scope is
recorded inside records, not inferred from the caller's cwd. Create directories
only when needed. Never commit runtime records; ignore the selected data root.
Existing records under the former `skills/evolvingme/data/` location require
an explicit migration preserving IDs and revisions; changing the default does
not move or merge them automatically.

This request authorizes the decision-memory workflow when invoked, within the
conversation and stated scope. Respect applicable private-data permissions:
do not crawl chat histories, vaults, credentials or unrelated files. Obtain
permission if required for a new data source or destination. Exclude secrets
and unnecessary personal details; use minimal redacted summaries. Exporting
data or training a model is a separate operation requiring user authorization.
Do not claim that local storage is encrypted or technically access controlled.

Read [the record contract](records.md) before writing records and
[SQLite usage](sqlite.md) for commands, migration and recovery.
SQLite is the default storage interface: `<data-root>/evolvingme.sqlite3`.
Use `scripts/store.py` relative to the real skill source; send complete revisions
on stdin, never in shell arguments. It validates the existing JSON schema and
atomically appends revisions and updates the indexed head view. Never directly
edit database rows or overwrite earlier revisions. No service or paid session
is needed. The Guardrails standing allowlist covers this minimal local workflow.

Legacy JSONL files are migration inputs, not a parallel writable backend.
Before first recording against an existing root, explicitly import its
`decisions/` and `principles/` files with `import-jsonl <data-root>`. Imports are
transactional and idempotent; originals remain untouched. Do not silently read
or migrate former roots. A root containing legacy records must be imported
before recall or append, so older evidence is not silently omitted.

### Database-file path compatibility

`data_dir` and `EVOLVINGME_DATA_DIR` also accept a SQLite filename ending in
`.sqlite3`, `.sqlite`, or `.db`. An existing directory always remains a data
directory, regardless of its suffix. For file paths, the database is opened
at that exact path; domain notebooks and legacy imports use its parent directory.
Relative config-file paths still resolve against the config file directory.
This selects storage only; it never moves or merges existing data.
