import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class MyMailTest(unittest.TestCase):
    def test_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = root / "scripts/mail.py"
            helper.parent.mkdir()
            shutil.copy(Path(__file__).resolve().parents[1] / "skills/mymail/scripts/mail.py", helper)
            app = root / "mymail"
            app.write_text("""#!/bin/sh
[ "$*" = "config --json" ] || exit 1
printf '{"db_path":"%s/cache #1"}' "$HOME"
""")
            app.chmod(0o700)
            db = sqlite3.connect(root / "cache #1")
            db.executescript("""
                CREATE TABLE accounts(id,email,is_demo,last_sync_at,last_error);
                INSERT INTO accounts VALUES(1,'me',0,NULL,NULL),(2,'demo',1,NULL,NULL);
                CREATE TABLE mailboxes(id,name,role);
                INSERT INTO mailboxes VALUES(1,'Inbox','inbox'),(2,'Sent','sent');
                CREATE TABLE messages(id,account_id,mailbox_id,date_iso,date_ts,
                    from_name,from_addr,subject,is_read,has_attachments,to_addrs,cc_addrs,text_body);
                INSERT INTO messages SELECT email||name,accounts.id,mailboxes.id,'today',
                    mailboxes.id,'sender','address','subject',0,0,'me','','Café 50%'
                    FROM accounts CROSS JOIN mailboxes;
            """)

            def run(*args):
                return json.loads(subprocess.check_output(
                    [sys.executable, helper, *args], cwd=root,
                    env={"HOME": tmp, "PATH": tmp + os.pathsep + os.defpath}))

            self.assertEqual(len(run("accounts")), 1)
            self.assertEqual(run("search", "--unread", "CAFÉ")[0]["id"], "meInbox")
            self.assertEqual(run("search", "51%"), [])
            self.assertEqual(run("search", "--folder", "*", "--limit", "1")[0]["id"], "meSent")
            self.assertEqual(run("read", "meInbox")["text_body"], "Café 50%")
            self.assertEqual(len(run("search", "--unread")), 1)
            db.close()
