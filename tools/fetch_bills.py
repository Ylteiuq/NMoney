"""手动运行一次 IMAP 收件。只向本地收件目录投递加密 ZIP，不打开账本。"""

import argparse
from email import message_from_bytes, policy
from email.errors import MessageError
from getpass import getpass
import imaplib
from pathlib import Path
import re
import ssl
import subprocess

from nmoney.infrastructure.database import DEFAULT_DB
from nmoney.infrastructure.inbox import Inbox


MAX_MESSAGE = 24 * 1024 * 1024  # 16 MiB 附件经 MIME 编码后会变大。


def attachments(raw, sender):
    """IMAP FROM 只做子串搜索，再核对解析后的唯一发件地址。不访问正文链接。"""
    if not raw or len(raw) > MAX_MESSAGE:
        return
    try:
        mail = message_from_bytes(raw, policy=policy.default)
        origins = mail.get_all("From", [])
        if len(origins) != 1 or origins[0].defects or len(origins[0].addresses) != 1:
            return
        if origins[0].addresses[0].addr_spec.casefold() != sender.casefold():
            return
        for part in mail.iter_attachments():
            if not part.is_multipart() and (part.get_filename() or "").lower().endswith(".zip"):
                yield part.get_payload(decode=True) or b""
    except (MessageError, ValueError, LookupError, RecursionError):
        return


def _ok(response):
    status, data = response
    if status != "OK":
        raise imaplib.IMAP4.error("收件请求失败")
    return data


def collect(client, senders, inbox):
    """每个来源最多核对最近 10 封候选邮件，不依赖已读状态。"""
    _ok(client.select("INBOX", readonly=True))
    received = 0
    for sender in senders:
        if not re.fullmatch(r"[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+", sender):
            raise ValueError("请填写要接收的完整发件邮箱地址。")
        results = _ok(client.uid("SEARCH", None, "FROM", f'"{sender}"', "SMALLER", str(MAX_MESSAGE + 1)))
        for uid in (results[0] or b"").split()[-10:]:
            if not uid.isdigit():
                raise ValueError("邮箱返回了无效的邮件编号。")
            parts = _ok(client.uid("FETCH", uid, f"(BODY.PEEK[]<0.{MAX_MESSAGE + 1}>)"))
            for part in parts:
                if isinstance(part, tuple):
                    for data in attachments(part[1], sender):
                        received += inbox.receive(data)
    return received


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="服务商公布的 IMAP SSL 主机名，端口 993")
    parser.add_argument("--account", required=True, help="账单专用邮箱账号")
    parser.add_argument("--sender", required=True, action="append", help="核实过的发件邮箱地址，可重复指定")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="仅用路径确定收件目录")
    parser.add_argument("--keychain", action="store_true", help="使用 macOS 钥匙串中的专用授权码")
    args = parser.parse_args()
    inbox = Inbox(args.db)
    try:
        inbox.prepare()
        if args.keychain:
            password = subprocess.check_output(
                ["/usr/bin/security", "find-generic-password", "-s", "NMoney IMAP " + args.host,
                 "-a", args.account, "-w"], stderr=subprocess.DEVNULL, text=True).rstrip("\n")
        else:
            password = getpass("邮箱客户端专用授权码（不是账单解压码） ")
        if not password or any(c in args.account + password for c in "\r\n\x00"):
            parser.error("请检查邮箱账号和客户端专用授权码。")
        with imaplib.IMAP4_SSL(args.host, ssl_context=ssl.create_default_context(), timeout=20) as client:
            client.login(args.account, password)
            count = collect(client, args.sender, inbox)
    except subprocess.CalledProcessError:
        parser.error("无法读取对应主机和邮箱的钥匙串项目。")
    except (imaplib.IMAP4.error, OSError, EOFError, ValueError):
        parser.error("收件失败，请核对 IMAP 主机、授权码、发件地址和本地收件目录。")
    print(f"新收 {count} 份加密账单。请在「导入账单」刷新本地收件箱。")


if __name__ == "__main__":
    main()
