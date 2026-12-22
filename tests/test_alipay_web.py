"""用虚构的网页日账单验证核对、补记与个人订单的优先级。"""

import csv
from datetime import date, timedelta
from decimal import Decimal
import io
import os
from zipfile import ZipInfo

from app import application
from test_ledger import LedgerCase, alipay, zipped


ACCOUNT = "00000000123456789000"
DAY = date(2026, 11, 8)
FILENAME = f"{ACCOUNT}_2026-11-08_2026-11-10_业务账单.zip"
ORDERS = [
    [("001", "在线支付", "-18.00"), ("002", "在线支付", "-8.50")],
    [],
    [("002", "交易退款", "8.50"), ("003", "交易付款", "28.00"), ("003", "交易分账", "-0.25")],
]


class GBKName(ZipInfo):
    """模拟实际下载包里未标 UTF-8 的 GBK 文件名。"""

    def _encodeFilenameFlags(self):
        return self.filename.encode("gbk"), self.flag_bits


def daily_files(day, orders, account=ACCOUNT):
    def encode(rows):
        content = io.StringIO(newline="")
        csv.writer(content).writerows(rows)
        return content.getvalue().encode("gb18030")

    tomorrow = day + timedelta(days=1)
    preamble = [[f"#账号：[{account}]"],
                [f"#起始日期：[{day:%Y年%m月%d日} 00:00:00]   终止日期：[{tomorrow:%Y年%m月%d日} 00:00:00]"],
                ["#------------------"]]
    stamp = [f"#导出时间：[{tomorrow:%Y年%m月%d日} 08:45:00]"]
    rows = [["#支付宝账务明细查询"], *preamble,
            ["账务流水号", "业务流水号", "商户订单号", "商品名称", "发生时间", "对方账号", "收入金额（+元）",
             "支出金额（-元）", "账户余额（元）", "交易渠道", "业务类型", "备注"]]
    plus, minus = [], []
    for n, (order, kind, raw) in enumerate(orders):
        value = Decimal(raw)
        (plus if value > 0 else minus).append(value)
        rows.append([f"{day:%Y%m%d}{n}\t", order + "\t", "merchant-id", "午餐，测试套餐",
                     f"{day} 12:{n:02d}:05", "测试餐厅(test@example.invalid)", max(value, 0),
                     min(value, 0), "123.00", "支付宝", kind, "附言不入库"])
    income, expense = sum(plus), sum(minus)
    rows.extend([["#-----账务明细列表结束----"], [f"#支出合计：{len(minus)}笔，共{expense:.2f}元"],
                 [f"#收入合计：{len(plus)}笔，共{income:.2f}元"], stamp])
    summary = [["#支付宝账务汇总查询"], *preamble,
               ["类型", "收入笔数", "收入金额（+元）", "支出笔数", "支出金额（-元）", "总金额（元）"],
               ["合计", len(plus), income, len(minus), expense, income + expense],
               ["#-----账务汇总列表结束----"], stamp]
    key = f"{account}_{day:%Y%m%d}_账务明细"
    return [(key + ".csv", encode(rows)), (key + "(汇总).csv", encode(summary))]


def batch():
    pairs = [pair for i, group in enumerate(ORDERS) for pair in daily_files(DAY + timedelta(days=i), group)]
    return zipped([(GBKName(name), data) for name, data in reversed(pairs)])


class AlipayWebTest(LedgerCase):
    def test_preview_import_replay_and_personal_snapshot(self):
        self.upload("个人.csv", alipay([("already", "餐饮美食", "18.00", "交易成功")]))
        data = batch()
        before = self.path.read_bytes()
        result = self.fetch("/api/import/preview", data, {"filename": "statement.zip"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual((result["start"], result["end"], result["count"]), ("2026-11-08", "2026-11-10", 3))
        web = result["web"]
        self.assertEqual((web["flows"], web["days"], web["review"], web["net"], web["ledger_only"]), (5, 3, 1, 1800, 1))
        self.assertNotIn("test@example.invalid", str(web))
        self.assertEqual(web["in_ledger"], 0)
        self.assertEqual(self.upload("业务账单.zip", data), dict(result, preview=False, web=dict(web, in_ledger=2)))
        self.assertEqual(self.upload("业务账单.zip", data)["skipped"], 2)
        current = self.fetch("/api/ledger")
        rows = {row["order_id"]: row for row in current["rows"]}
        self.assertEqual(set(rows), {"001", "002", "already"})
        self.assertEqual(rows["001"]["merchant"], "测试餐厅")
        self.assertEqual(rows["002"]["paid_cents"], 0)
        self.assertEqual(current["payments"]["refunds"], 850)
        self.mark(rows["001"], "休闲")
        self.fetch("/api/daily", {"ids": [rows["001"]["id"]], "choice": "no"})
        self.assertEqual(self.upload("个人.csv", alipay([("001", "餐饮美食", "18.00", "交易成功")]))["changed"], 1)
        self.assertEqual(self.upload("网页.zip", data)["added"], 0)
        enriched = next(r for r in self.fetch("/api/ledger")["rows"] if r["order_id"] == "001")
        self.assertEqual((enriched["id"], enriched["source_category"], enriched["manual_category"],
                          enriched["note"], enriched["manual_daily"]), (rows["001"]["id"], "餐饮美食", "休闲", "手工备注", "no"))

    def test_only_clear_payments_can_be_added(self):
        self.upload("个人.csv", alipay([("a", "其他", "5.00", "交易成功")]))
        rows = [("a", "在线支付", "-8"), ("b", "交易退款", "5"), ("c", "在线支付", "-5"),
                ("c", "交易退款", "6"), ("d", "在线支付", "-8"), ("d", "在线支付", "-8"),
                ("e", "在线支付", "-12.50"), ("e", "交易退款", "1.25"), ("", "在线支付", "-1")]
        detail, summary = daily_files(DAY, rows)
        data = self.upload("明细.csv", detail[1])
        self.assertEqual((data["added"], data["changed"], data["web"]["review"], data["web"]["net"]), (1, 0, 5, 1125))
        saved = {r["order_id"]: r for r in self.fetch("/api/ledger")["rows"]}
        self.assertEqual((saved["a"]["cents"], saved["e"]["paid_cents"]), (500, 1125))
        self.upload("汇总.csv", summary[1], "400 Bad Request")

    def test_batch_requires_matching_days_accounts_and_totals(self):
        one = daily_files(DAY, ORDERS[0])
        two = daily_files(DAY + timedelta(days=1), [])
        broken = (one[1][0], one[1][1].replace(b"-26.50", b"-20.00"))
        bad_footer = (one[0][0], one[0][1].replace(b"-26.50", b"-20.00"))
        for files in ([one[0], broken], [bad_footer, one[1]], one + two[:1], one + daily_files(DAY + timedelta(days=2), []),
                      one + daily_files(DAY + timedelta(days=1), [], ACCOUNT + "9"), one + [("other.csv", b"")]):
            self.upload("raw.zip", zipped(files), "400 Bad Request")
        self.assertEqual(self.fetch("/api/ledger")["rows"], [])
        self.assertEqual(self.upload("raw.zip", zipped(two))["count"], 0)

    def test_downloads_do_not_move_or_expose_unrelated_files(self):
        folder = self.path.parent / "Downloads"
        folder.mkdir()
        self.app = application(self.path, downloads=folder)
        (folder / "private.zip").write_bytes(b"ignored")
        (folder / FILENAME.replace(".zip", " (9).zip")).symlink_to(self.path)
        for n in range(4):
            path = folder / (FILENAME.replace(".zip", f" ({n}).zip") if n else FILENAME)
            path.write_bytes(batch())
            os.utime(path, (1000 + n, 1000 + n))
        def scan():
            return self.fetch("/api/inbox", query={"downloads": "1"})["downloads"]
        files = scan()
        self.assertEqual(len(files), 3)
        self.assertNotIn(ACCOUNT, str(files))
        self.assertNotIn("private", str(files))
        old = files[0]["id"]
        path.write_bytes(b"changed")
        for bad in (old, str(path), "../private.zip"):
            self.fetch("/api/import", b"", {"download": bad}, "400 Bad Request")
        path.write_bytes(batch())
        before = path.read_bytes()
        query = {"download": scan()[0]["id"]}
        self.fetch("/api/import", b"", {**query, "inbox": old}, "400 Bad Request")
        self.fetch("/api/import", b"body", query, "400 Bad Request")
        self.assertEqual(self.fetch("/api/import/preview", b"", query)["added"], 2)
        self.assertEqual(self.fetch("/api/import", b"", query)["added"], 2)
        self.assertEqual(self.fetch("/api/import", b"", query)["skipped"], 2)
        self.assertEqual(path.read_bytes(), before)
