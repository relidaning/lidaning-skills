"""Read cached MyMail messages without changing mailbox state."""
import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def log(operation, outcome):
    now = datetime.now(timezone.utc)
    directory = Path(__file__).resolve().parents[1] / "logs"
    try:
        directory.mkdir(exist_ok=True)
        with (directory / f"{now.date()}.log").open("a") as stream:
            level = "INFO" if outcome in ("start", "ok") else "ERROR"
            print(now.isoformat(), level, operation, outcome, file=stream)
    except OSError:
        print("Cannot write MyMail skill log", file=sys.stderr)


def query(db, args):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    if args.command == "accounts":
        return [dict(row) for row in db.execute(
            "SELECT email,last_sync_at,last_error IS NOT NULL AS sync_error "
            "FROM accounts WHERE is_demo=0 ORDER BY email")]

    fields = """m.id,a.email AS account,b.name AS folder,m.date_iso,
                m.from_name,m.from_addr,m.subject,m.is_read,m.has_attachments"""
    source = """ FROM messages m JOIN accounts a ON a.id=m.account_id
                 JOIN mailboxes b ON b.id=m.mailbox_id WHERE a.is_demo=0"""
    if args.command == "read":
        row = db.execute("SELECT " + fields + ",m.to_addrs,m.cc_addrs,m.text_body"
                         + source + " AND m.id=?", (args.id,)).fetchone()
        if row is None:
            raise ValueError("Message not found in local cache")
        return dict(row)

    params = []
    if args.account:
        source += " AND a.email=? COLLATE NOCASE"
        params.append(args.account)
    if args.folder != "*":
        source += " AND (b.role=? OR b.name=? COLLATE NOCASE)"
        params.extend([args.folder, args.folder])
    if args.unread:
        source += " AND m.is_read=0"
    if args.query:
        source += " AND matches(m.from_name,m.from_addr,m.subject,m.text_body)"
        needle = args.query.casefold()
        db.create_function("matches", 4, lambda *values: any(
            needle in value.casefold() for value in values))
    if not 1 <= args.limit <= 100 or args.offset < 0:
        raise ValueError("Use limit 1–100 and nonnegative offset")
    sql = "SELECT " + fields + source + " ORDER BY m.date_ts DESC,m.id LIMIT ? OFFSET ?"
    return [dict(row) for row in db.execute(sql, [*params, args.limit, args.offset])]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("accounts")
    commands.add_parser("read").add_argument("id")
    search = commands.add_parser("search")
    search.add_argument("query", nargs="?")
    search.add_argument("--account")
    search.add_argument("--folder", default="inbox")
    search.add_argument("--unread", action="store_true")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()
    log(args.command, "start")
    try:
        config = subprocess.check_output(["mymail", "config", "--json"],
                                         timeout=10, stderr=subprocess.DEVNULL)
        path = Path(json.loads(config)["db_path"])
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            print(json.dumps(query(db, args), ensure_ascii=False))
        finally:
            db.close()
    except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError,
            KeyError, TypeError) as error:
        log(args.command, type(error).__name__)
        sys.exit(f"MyMail cache unavailable or query failed: {error}")
    log(args.command, "ok")


if __name__ == "__main__":
    main()
