"""一次性迁移无版本号的 NMoney 账本。退出服务后在根目录运行 python3 -m tools.migrate_v1 路径。"""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from nmoney.infrastructure.database import APPLICATION_ID


def check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("账本完整性或外键检查失败。")


def migrate(path):
    if sqlite3.sqlite_version_info < (3, 35):
        raise ValueError("迁移需要 SQLite 3.35 或更高版本。")
    path = Path(path).resolve(strict=True)
    uri = path.as_uri()
    with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA application_id").fetchone()[0] or db.execute("PRAGMA user_version").fetchone()[0]:
            raise ValueError("仅支持尚未迁移的无版本号账本。")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"trades", "merchant_rules", "included_exceptions", "daily_choices", "aa_links", "settings",
                "monthly_allowances", "income_supplements", "income_choices", "loan_repayments", "loan_settlements"} <= tables:
            raise ValueError("文件不是支持的 NMoney 账本，或缺少必要的表。")
        check(db)
        if db.execute("""SELECT 1 FROM income_choices c LEFT JOIN loan_repayments l ON c.trade_id=l.receipt_id
                         WHERE c.kind='repayment' AND l.loan_id IS NULL""").fetchone():
            raise ValueError("有还款未关联借出流水，请先在原账本核对。")
        # 写锁阻止其他写入，用第二条只读连接备份同一快照，包含 WAL 中已提交的数据。
        directory = path.parent / "backups"
        directory.mkdir(mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=directory, prefix="before-v1-", suffix=".sqlite3", delete=False) as backup:
            with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source, closing(sqlite3.connect(backup.name)) as dest:
                source.backup(dest)
                check(dest)

        db.execute("ALTER TABLE trades ADD COLUMN manual_daily TEXT CHECK(manual_daily IN ('yes','no','pending'))")
        db.execute("""UPDATE trades SET manual_daily = COALESCE(
            (SELECT choice FROM daily_choices WHERE trade_id=trades.id),
            CASE WHEN initial_daily='pending' THEN 'pending'
                 WHEN EXISTS (SELECT 1 FROM included_exceptions WHERE trade_id=trades.id) THEN 'yes' END)""")
        for table, field in (("trades", "manual_category"), ("trades", "initial_category"), ("merchant_rules", "category")):
            db.executemany(f"UPDATE {table} SET {field}=? WHERE {field}=?",
                           [("餐饮", "咖啡"), ("休闲", "数码"), ("日用", "洗衣")])
        db.execute("DROP TABLE daily_choices")
        db.execute("DROP TABLE included_exceptions")
        db.execute("ALTER TABLE trades DROP COLUMN initial_daily")
        db.execute("ALTER TABLE trades DROP COLUMN daily_source")
        db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute("PRAGMA user_version=1")
        check(db)
    return Path(backup.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    try:
        saved = migrate(parser.parse_args().path)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(f"未迁移账本。{exc}")
    print(f"已升级到版本 1。原账本备份保存在 {saved}")
