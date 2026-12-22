"""无须邮箱或网络。使用合成邮件验证只读下载、附件筛选和收件去重。"""

from email.message import EmailMessage
from email.policy import SMTP
from io import BytesIO
import imaplib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from nmoney.infrastructure.inbox import Inbox
from tools import fetch_bills


SENDER = "export@example.invalid"


def message(content, sender=SENDER):
    mail = EmailMessage(policy=SMTP)
    mail["From"] = "账单服务 <" + sender + ">"
    mail.set_content("正文和链接不参与收件。")
    mail.add_attachment(content, maintype="application", subtype="zip", filename="../未核实的附件.ZIP")
    return mail.as_bytes()


def mailbox(*messages):
    client = Mock()
    client.select.return_value = "OK", [str(len(messages)).encode()]
    ids = b" ".join(str(i + 1).encode() for i in range(len(messages)))
    client.uid.side_effect = [("OK", [ids])] + [
        ("OK", [(b"1 (BODY[]", raw), b")"]) for raw in messages
    ]
    return client


class MailTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = Path(tmp.name) / "demo.db"
        self.inbox = Inbox(self.ledger)

    @unittest.skipUnless(shutil.which("zip"), "需要 zip 命令构造加密测试附件")
    def test_readonly_fetch_duplicate_and_archive(self):
        name = "transactions(20260101-20260112).csv"
        (self.ledger.parent / name).write_bytes(b"synthetic statement")
        data = subprocess.check_output(["zip", "-q", "-P", "test-only", "-", name], cwd=self.ledger.parent)
        mail = message(data)
        client = mailbox(message(data, "invalid-" + SENDER), mail, mail)
        self.assertEqual(fetch_bills.collect(client, [SENDER], self.inbox), 1)
        client.select.assert_called_once_with("INBOX", readonly=True)
        search, *fetches = client.uid.call_args_list
        self.assertIn('"' + SENDER + '"', search.args)
        self.assertIn("SMALLER", search.args)
        for fetch in fetches:
            self.assertEqual(fetch.args[0], "FETCH")
            self.assertIn("BODY.PEEK[]", fetch.args[-1])
        file_id, = self.inbox.pending()
        path = self.inbox.pending()[file_id]
        self.assertTrue(path.name.startswith("CSV-20260101-20260112-"))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.inbox.read(file_id), data)
        self.inbox.archive(file_id)
        self.assertEqual(fetch_bills.collect(mailbox(mail), [SENDER], self.inbox), 0)
        self.assertEqual(self.inbox.pending(), {})
        self.assertFalse(self.ledger.exists())

    def test_rejects_plaintext_non_zip_and_wrong_senders(self):
        plain = BytesIO()
        with ZipFile(plain, "w") as archive:
            archive.writestr("bill.csv", b"plaintext")
        client = mailbox(b"no attachments", message(b"bad zip"), message(plain.getvalue()))
        self.assertEqual(fetch_bills.collect(client, [SENDER], self.inbox), 0)
        self.assertFalse(self.inbox.pending())
        self.assertEqual(list(fetch_bills.attachments(message(b"x", SENDER + ".bad"), SENDER)), [])
        self.assertEqual(list(fetch_bills.attachments(message(b"x"), SENDER.upper())), [b"x"])
        with self.assertRaises(ValueError):
            fetch_bills.collect(mailbox(), ["*"], self.inbox)
        client.select.return_value = "NO", [b"rejected"]
        with self.assertRaises(imaplib.IMAP4.error):
            fetch_bills.collect(client, [SENDER], self.inbox)

    def test_command_uses_host_bound_keychain_and_verifies_tls(self):
        with patch("sys.argv", ["fetch_bills", "--host", "imap.example.invalid", "--account", "demo",
                               "--sender", SENDER, "--keychain", "--db", str(self.ledger)]), \
                patch("tools.fetch_bills.subprocess.check_output", return_value="fake\n") as keychain, \
                patch("tools.fetch_bills.imaplib.IMAP4_SSL") as imap, patch("builtins.print") as output:
            client = imap.return_value.__enter__.return_value = mailbox()
            fetch_bills.main()
        self.assertIn("NMoney IMAP imap.example.invalid", keychain.call_args.args[0])
        self.assertTrue(imap.call_args.kwargs["ssl_context"].check_hostname)
        client.login.assert_called_once_with("demo", "fake")
        self.assertNotIn("fake", str(output.call_args))
