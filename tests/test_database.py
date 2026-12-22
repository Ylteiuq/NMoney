"""离线升级和常规启动互相独立，测试不读取用户账本。"""

from pathlib import Path
import sqlite3
import tempfile
import unittest

from nmoney.infrastructure.database import APPLICATION_ID, SCHEMA_VERSION, database, initialize
from tools.migrate_v1 import migrate


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        initialize(self.path)

    def test_initialize_is_read_only_for_existing_ledger_and_rejects_unknown_versions(self):
        before = self.path.read_bytes()
        initialize(self.path)
        self.assertEqual(before, self.path.read_bytes())
        for app, version in ((0, 0), (0, SCHEMA_VERSION), (APPLICATION_ID, SCHEMA_VERSION + 1)):
            with database(self.path) as db:
                db.execute(f"PRAGMA application_id={app}")
                db.execute(f"PRAGMA user_version={version}")
            before = self.path.read_bytes()
            with self.assertRaises(ValueError):
                initialize(self.path)
            self.assertEqual(before, self.path.read_bytes())

    def create_unversioned(self):
        if sqlite3.sqlite_version_info < (3, 35):
            self.skipTest("离线迁移需要 SQLite 3.35 或更高版本")
        with database(self.path) as db:
            db.executescript("""
                PRAGMA user_version=0;
                PRAGMA application_id=0;
                ALTER TABLE trades DROP COLUMN manual_daily;
                ALTER TABLE trades ADD COLUMN daily_source TEXT;
                ALTER TABLE trades ADD COLUMN initial_daily TEXT;
                CREATE TABLE daily_choices (trade_id INTEGER PRIMARY KEY REFERENCES trades(id), choice TEXT);
                CREATE TABLE included_exceptions (trade_id INTEGER PRIMARY KEY REFERENCES trades(id));
            """)
            db.executemany("""INSERT INTO trades (id, platform, order_id, time, merchant, product, source_category,
                direction, cents, status, exported_at, manual_category, note, initial_daily, daily_source)
                VALUES (?, '微信', ?, '2026-11-20 08:00:00', '商家', '商品', '商户消费',
                        '支出', 900, '支付成功', '', '咖啡', '保留备注', ?, 'peers')""",
                           [(i, str(i), v) for i, v in enumerate(('yes', 'no', 'pending', 'pending', 'pending', None), 1)])
            db.executescript("""
                INSERT INTO daily_choices VALUES (4, 'no'), (5, 'yes');
                INSERT INTO included_exceptions VALUES (3), (4), (6);
                INSERT INTO merchant_rules VALUES ('微信', '商家', '洗衣');
                UPDATE trades SET initial_category='数码' WHERE id=1;
            """)

    def test_migration_preserves_decisions_backups_and_primary_keys(self):
        self.create_unversioned()
        backup = migrate(self.path)
        initialize(self.path)
        with database(backup) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM daily_choices").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT manual_category FROM trades LIMIT 1").fetchone()[0], "咖啡")
        with database(self.path) as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT id,manual_daily FROM trades ORDER BY id")],
                             [(1, None), (2, None), (3, "pending"), (4, "no"), (5, "yes"), (6, "yes")])
            self.assertEqual(tuple(db.execute("SELECT manual_category,note,initial_category FROM trades WHERE id=1").fetchone()),
                             ("餐饮", "保留备注", "休闲"))
            self.assertEqual(db.execute("SELECT category FROM merchant_rules").fetchone()[0], "日用")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
            columns = {r[1] for r in db.execute("PRAGMA table_info(trades)")}
            self.assertFalse(tables & {"daily_choices", "included_exceptions"})
            self.assertFalse(columns & {"daily_source", "initial_daily"})
        with self.assertRaises(ValueError):
            migrate(self.path)

    def test_interrupted_upgrade_rolls_back_schema_and_data(self):
        self.create_unversioned()
        with database(self.path) as db:
            db.execute("CREATE INDEX in_use ON trades(daily_source)")
        before = self.path.read_bytes()
        with self.assertRaises(sqlite3.OperationalError):
            migrate(self.path)
        self.assertEqual(before, self.path.read_bytes())

    def test_unlinked_repayment_requires_review(self):
        self.create_unversioned()
        with database(self.path) as db:
            db.execute("INSERT INTO income_choices VALUES (1,'repayment',NULL)")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "还款"):
            migrate(self.path)
        self.assertEqual(before, self.path.read_bytes())
