"""使用虚构账单覆盖真实入口。直接运行 python3 -m unittest discover -s tests。"""

import csv
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urlencode
from wsgiref.util import setup_testing_defaults
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from app import application
from nmoney.infrastructure.database import initialize, repository_session
from nmoney.models.statement import Statement, Transaction
from nmoney.services.classification import classify
from nmoney.services.ledger import LedgerService


def alipay(orders, exported="2026-11-23 06:00:00"):
    header = ("交易时间", "交易分类", "交易对方", "对方账号", "商品说明", "收/支",
              "金额", "收/付款方式", "交易状态", "交易订单号", "商家订单号")
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["支付宝交易明细"])
    writer.writerow(["导出时间：[" + exported + "]"])
    writer.writerow(header)
    for order, category, price, status in orders:
        writer.writerow(["2026-11-08 12:30:00", category, "甲商户", "", "商品", "支出",
                         price, "余额", status, order + "\t", ""])
    return buffer.getvalue().encode("gb18030")


def wechat(order):
    # 模拟 Excel 的共享文本、缺省单元格、序列日期和长文本订单号。
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheet = ET.Element("worksheet", xmlns=ns)
    content = ET.SubElement(sheet, "sheetData")
    strings = ET.Element("sst", xmlns=ns)
    header = ["交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)", "支付方式", "当前状态", "交易单号"]
    values = ["46334.5", "商户消费", "便利店", "日用品", "支出", "9.00", "", "支付成功", order]
    for num, items in enumerate((["导出时间：[2026-11-23 07:00:00]"], header, values), 1):
        row = ET.SubElement(content, "row")
        for col, value in enumerate(items):
            if value == "":
                continue
            cell = ET.SubElement(row, "c", r=chr(65 + col) + str(num))
            if num != 3 or col not in (0, 5):
                cell.set("t", "s")
                ET.SubElement(ET.SubElement(strings, "si"), "t").text = value
                value = str(len(strings) - 1)
            ET.SubElement(cell, "v").text = value
    data = io.BytesIO()
    with ZipFile(data, "w") as book:
        book.writestr("xl/worksheets/sheet1.xml", ET.tostring(sheet))
        book.writestr("xl/sharedStrings.xml", ET.tostring(strings))
        book.writestr("xl/workbook.xml", '<workbook xmlns="' + ns + '"/>')
    return data.getvalue()


def zipped(entries):
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        for filename, data in entries:
            archive.writestr(filename, data)
    return output.getvalue()


class LedgerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        initialize(self.path)
        self.service = LedgerService(partial(repository_session, self.path))
        self.app = application(self.path)

    def fetch(self, path, body=None, query=None, status="200 OK", *, code=""):
        env = {}
        setup_testing_defaults(env)
        env.update(PATH_INFO=path, QUERY_STRING=urlencode(query or {}))
        env["HTTP_X_NMONEY_ZIP_CODE"] = quote(code)
        if body is not None:
            if isinstance(body, dict):
                body = json.dumps(body).encode()
            env.update(REQUEST_METHOD="POST", HTTP_X_NMONEY="1", CONTENT_LENGTH=str(len(body)))
            env["wsgi.input"] = io.BytesIO(body)
        response = []
        raw = b"".join(self.app(env, lambda code, headers: response.append(code)))
        self.assertEqual(response, [status], raw[:500])
        return json.loads(raw) if path.startswith("/api/") else raw

    def upload(self, name, data, status="200 OK"):
        return self.fetch("/api/import", data, {"filename": name}, status)

    def mark(self, row, category, rule="keep"):
        self.fetch("/api/annotate", {"id": row["id"], "category": category, "note": "手工备注", "rule": rule})


class ImportTest(LedgerCase):
    @unittest.skipUnless(shutil.which("zip"), "需要 zip 命令生成虚构的 ZipCrypto 测试包")
    def test_encrypted_wechat_preview_then_import(self):
        order = "000019001234567890123456789"
        (self.path.parent / "test.xlsx").write_bytes(wechat(order))
        # 命令行只用虚构密码来构造测试包。应用读取用户文件时不调用外部命令。
        data = subprocess.check_output(["zip", "-q", "-P", "001234", "-", "test.xlsx"], cwd=self.path.parent)
        query = {"filename": "微信.ZIP"}
        before = self.path.read_bytes()
        for code in ("", "wrong-password", "1234"):
            result = self.fetch("/api/import", data, query, "400 Bad Request", code=code)
            self.assertIn("解压码", result["error"])
            if code:
                self.assertNotIn(code, result["error"])
        preview = self.fetch("/api/import/preview", data, query, code="001234")
        self.assertEqual(preview, dict(platform="微信", start="2026-11-08", end="2026-11-08", count=1,
                                       preview=True, added=1, changed=0, skipped=0))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.fetch("/api/import", data, query, code="001234"), dict(preview, preview=False))
        self.assertEqual(self.fetch("/api/ledger")["rows"][0]["order_id"], order)
        self.assertEqual(self.fetch("/api/import", data, query, code="001234")["skipped"], 1)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("bsdtar"), "需要 macOS 的 libarchive")
    def test_encrypted_alipay_aes(self):
        (self.path.parent / "test.csv").write_bytes(alipay([("a", "餐饮美食", "2.50", "交易成功")]))
        data = subprocess.check_output(["bsdtar", "--format", "zip", "--options", "zip:encryption=aes256",
                                        "--passphrase", "012345", "-cf", "-", "test.csv"], cwd=self.path.parent)
        query = {"filename": "支付宝.zip"}
        self.fetch("/api/import", data, query, "400 Bad Request", code="12345")
        self.assertEqual(self.fetch("/api/import", data, query, code="012345")["platform"], "支付宝")
        self.assertEqual(self.fetch("/api/ledger")["rows"][0]["cents"], 250)

    def test_preview_does_not_advance_snapshot_or_reclassify(self):
        self.upload("a.csv", alipay([("a", "其他", "12.00", "交易成功")]))
        row = self.fetch("/api/ledger")["rows"][0]
        self.mark(row, "休闲")
        refund = ("a", "其他", "12.00", "已全额退款")
        data = zipped([("账单.csv", alipay([refund, refund], "2026-11-25 08:00:00"))])
        before = self.path.read_bytes()
        with patch("nmoney.services.ledger.classify", side_effect=AssertionError("预览不应写入")):
            result = self.fetch("/api/import/preview", data, {"filename": "a.zip"})
        self.assertEqual((result["changed"], result["skipped"]), (1, 1))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.upload("a.zip", data), dict(result, preview=False))
        self.assertEqual(self.fetch("/api/ledger")["rows"][0]["note"], "手工备注")

    def test_invalid_zip_is_rejected_as_a_whole(self):
        good = ("a.csv", alipay([("a", "其他", "1.00", "交易成功")]))
        for data in (b"broken", zipped([]), zipped([good, ("extra.pdf", b"x")]), zipped([("a.pdf", b"x")]),
                     zipped([("../a.csv", good[1])]), zipped([("a.xlsx", b"broken")]), zipped([("a.csv", b"")])):
            self.upload("bill.zip", data, "400 Bad Request")
        self.assertEqual(self.fetch("/api/ledger")["rows"], [])

    def test_zip_limits_and_malformed_workbook(self):
        book = wechat("untrusted")
        with patch("nmoney.infrastructure.archives.MAX_FILE", len(book) - 1):
            result = self.upload("bill.zip", zipped([("a.xlsx", book)]), "400 Bad Request")
            self.assertIn("16 MB", result["error"])
        with ZipFile(io.BytesIO(book)) as original:
            contents = {entry: original.read(entry) for entry in original.namelist()}
        sheet = "xl/worksheets/sheet1.xml"
        for invalid in (b"<!DOCTYPE worksheet>" + contents[sheet],
                        contents[sheet].replace(b'r="A1"', b'r="ZZZ1"'),
                        contents[sheet].replace(b"<v>0</v>", b"<v>-1</v>")):
            payload = zipped({**contents, sheet: invalid}.items())
            self.upload("bill.zip", zipped([("a.xlsx", payload)]), "400 Bad Request")
        self.assertEqual(self.fetch("/api/ledger")["rows"], [])

    def test_inbox_archive_failure_does_not_undo_import(self):
        inbox = Path(self.fetch("/api/inbox")["directory"])
        path = inbox / "账单.zip"
        path.write_bytes(zipped([("a.xlsx", wechat("a"))]))
        (inbox / "已导入").symlink_to(self.path.parent, target_is_directory=True)
        query = {"inbox": self.fetch("/api/inbox")["files"][0]["id"]}
        saved = self.fetch("/api/import", b"", query)
        self.assertIn("未能归档", saved["warning"])
        self.assertTrue(path.exists())
        self.assertEqual(len(self.fetch("/api/ledger")["rows"]), 1)
        self.assertEqual(self.fetch("/api/import", b"", query)["skipped"], 1)

    def test_inbox_only_archives_confirmed_current_file(self):
        inbox = Path(self.fetch("/api/inbox")["directory"])
        self.assertTrue(inbox.is_dir())
        path = inbox / "账单.zip"
        path.write_bytes(b"incomplete")
        (inbox / "other.csv").write_bytes(b"ignored")
        (inbox / ".temp.zip").write_bytes(b"ignored")
        (inbox / "link.zip").symlink_to(self.path)
        pending, = self.fetch("/api/inbox")["files"]
        self.assertEqual(pending["name"], path.name)
        self.fetch("/api/import", b"", {"inbox": pending["id"]}, "400 Bad Request")
        self.assertTrue(path.exists())
        data = zipped([("bill.xlsx", wechat("abc"))])
        path.write_bytes(data)
        for old in (pending["id"], "../ledger.db", str(path)):
            self.fetch("/api/import", b"", {"inbox": old}, "400 Bad Request")
        query = {"inbox": self.fetch("/api/inbox")["files"][0]["id"]}
        self.fetch("/api/import", data, query, "400 Bad Request")
        self.fetch("/api/import/preview", b"", query)
        with patch("nmoney.services.ledger.classify", side_effect=ValueError("模拟失败")):
            self.fetch("/api/import", b"", query, "400 Bad Request")
        self.assertTrue(path.exists())
        self.assertEqual(self.fetch("/api/ledger")["rows"], [])
        self.assertEqual(self.fetch("/api/import", b"", query)["added"], 1)
        self.assertEqual(self.fetch("/api/inbox")["files"], [])
        archived, = (inbox / "已导入").iterdir()
        self.assertEqual(archived.read_bytes(), data)
        self.assertFalse(path.exists())


class LedgerTest(LedgerCase):
    def test_overlap_snapshot_and_refund(self):
        order = "202611080000000000000001"
        original = [(order, "餐饮美食", "20.00", "交易成功"),
                    ("second", "餐饮美食", "20.00", "交易成功")]
        first = alipay(original, "2026-11-09 00:00:00")
        self.assertEqual(self.upload("支付宝.csv", first)["added"], 2)
        self.assertEqual(self.upload("微信.xlsx", wechat(order))["added"], 1)
        self.assertEqual(self.upload("微信.xlsx", wechat(order))["skipped"], 1)
        current = self.fetch("/api/ledger")
        self.assertEqual(current["groups"]["已计入"], {"count": 3, "cents": 4900})
        self.assertEqual(next(r["time"] for r in current["rows"] if r["platform"] == "微信"), "2026-11-08 12:00:00")
        self.mark(next(r for r in current["rows"] if r["order_id"] == order and r["platform"] == "支付宝"), "休闲")
        latest = alipay([(order, "餐饮美食", "20.00", "已全额退款")])
        self.assertEqual(self.upload("支付宝.csv", latest)["changed"], 1)
        self.assertEqual(self.upload("支付宝.csv", first)["skipped"], 2)
        self.app = application(self.path)  # 重开同一个数据库
        current = self.fetch("/api/ledger")
        self.assertEqual(current["groups"]["已计入"]["cents"], 2900)
        self.assertEqual((current["payments"]["cents"], current["payments"]["refunds"]), (2900, 2000))
        refunded = next(r for r in current["rows"] if r["category"] == "已退款")
        self.assertEqual((refunded["note"], refunded["manual_category"]), ("手工备注", "休闲"))
        self.assertEqual(self.fetch("/api/ledger", query={"start":"2026-11-09"})["rows"], [])

    def test_annotation_failure_rolls_back_prior_write(self):
        self.upload("支付宝.csv", alipay([("meal", "餐饮美食", "120.00", "交易成功")]))
        before = self.fetch("/api/ledger")
        payload = {"id": before["rows"][0]["id"], "category": "借出", "note": "修改中的备注",
                   "rule": "set"}
        with patch("nmoney.services.ledger.classify", side_effect=ValueError("初分失败")):
            error = self.fetch("/api/annotate", payload, status="400 Bad Request")
        self.assertEqual(error["error"], "初分失败")
        self.assertEqual(self.fetch("/api/ledger"), before)

    def test_cap_manual_and_merchant_rule(self):
        self.fetch("/api/cap", {"cents": 10000})
        self.upload("支付宝.csv", alipay([("a", "其他", "100.00", "交易成功"), ("b", "其他", "100.01", "交易成功"),
                                         ("c", "其他", "7.00", "交易成功")]))
        initial = self.fetch("/api/ledger")
        self.assertEqual(initial["groups"]["待分类"], {"count": 2, "cents": 10700})
        a, b, c = sorted(initial["rows"], key=lambda r: r["order_id"])
        self.mark(a, "日用", "set")
        self.mark(c, "借出")
        self.fetch("/api/cap", {"cents": 10001})
        state = self.fetch("/api/ledger")
        self.assertEqual(state["groups"]["已计入"], {"count": 2, "cents": 20001})
        self.mark(a, "日用", "remove")
        state = self.fetch("/api/ledger", query={"platform":"支付宝", "end":"2026-11-08"})
        self.assertEqual(state["groups"]["已计入"], {"count": 1, "cents": 10000})
        self.assertEqual(state["groups"]["待分类"]["count"], 1)
        self.assertEqual(self.fetch("/api/ledger", query={"platform":"微信"})["rows"], [])

    def test_partial_refund_and_invalid_file(self):
        good = alipay([("a", "餐饮美食", "20.00", "已退款(￥3.25)"),
                       ("b", "餐饮美食", "11.00", "部分退款"), ("c", "餐饮美食", "11.00", "交易关闭")])
        self.upload("支付宝.csv", good)
        state = self.fetch("/api/ledger")
        self.assertEqual(state["groups"]["已计入"], {"count": 1, "cents": 1675})
        self.assertEqual({r["category"] for r in state["rows"]}, {"餐饮", "退款待核对", "未成交"})
        bad = alipay([("new", "餐饮美食", "2.00", "交易成功"), ("", "餐饮美食", "4.00", "交易成功")])
        self.upload("不完整.csv", bad, "400 Bad Request")
        self.assertEqual(len(self.fetch("/api/ledger")["rows"]), 3)
        self.assertIn(b"NMoney", self.fetch("/"))
        for path in ("/style.css", "/app.js", "/favicon.svg"):
            self.assertTrue(self.fetch(path))

    def add_trades(self, *trades):
        for trade in trades:
            self.service.import_statement(Statement(trade.platform, "2026-12-03 14:00:00", [trade]))
        return {r["order_id"]: r["id"] for r in self.service.dashboard()["rows"]}

    def test_cross_month_aa_and_over_cap_exception(self):
        self.fetch("/api/cap", {"cents": 10000})
        payment = Transaction("支付宝", "meal", "2026-11-30 18:00:00", "小厨", "聚餐", "餐饮美食", "支出", 11200, "交易成功")
        other = Transaction("微信", "other", "2026-11-29 12:00:00", "小厨", "聚餐", "商户消费", "支出", 22000, "支付成功")
        receipts = [Transaction("微信", order, "2026-12-01 08:00:00", order, "/", "群收款", "收入", 3734, "已存入零钱")
                    for order in ("A", "B", "C")]
        ids = self.add_trades(payment, other, *receipts)
        november = {"start":"2026-11-01", "end":"2026-11-30", "platform":"支付宝"}
        for friend in ("A", "B", "A"):
            self.fetch("/api/aa", {"receipt_id": ids[friend], "expense_id": ids["meal"]})
        month = self.fetch("/api/ledger", query=november)
        self.assertEqual(month["groups"]["超上限"], {"count": 1, "cents": 3732})
        self.assertEqual(month["groups"]["日常生活"]["count"], 0)
        self.fetch("/api/daily", {"ids": [ids["meal"]], "choice": "yes"})
        month = self.fetch("/api/ledger", query=november)
        self.assertEqual(month["groups"]["日常生活"]["cents"], 11200)
        self.assertEqual((month["known_spending"], month["deducted_receipts"]), (3732, 7468))
        self.assertEqual(month["payments"], dict(count=1, gross=11200, cents=3732, refunds=0, repaid=7468,
                                                 unpriced=0, unpriced_gross=0))
        self.assertEqual(dict(month["months"])["2026-11"]["paid"], 3732)
        self.assertEqual(len(month["rows"][0]["receipts"]), 2)
        self.fetch("/api/aa", {"receipt_id": ids["C"], "expense_id": ids["meal"]}, status="400 Bad Request")
        candidates = self.fetch("/api/aa-options", query={"receipt_id":ids["A"]})
        self.assertEqual(candidates[0]["id"], ids["meal"])
        self.fetch("/api/aa", {"receipt_id": ids["B"], "expense_id": ids["other"]})
        self.fetch("/api/aa", {"receipt_id": ids["A"], "expense_id": None})
        # 解除关联后，日常开支仍是退款后付款全额。
        after_unlink = self.fetch("/api/ledger", query=november)
        self.assertEqual(after_unlink["groups"]["日常生活"]["cents"], 11200)
        self.fetch("/api/daily", {"ids": [ids["meal"]], "choice": "no"})
        before_override = self.fetch("/api/ledger", query=november)
        self.assertEqual(before_override["known_over_cap"], 11200)
        self.assertEqual(before_override["deducted_receipts"], 0)
        self.mark({"id": ids["meal"]}, "餐饮")
        self.assertEqual(self.fetch("/api/ledger", query=november)["groups"]["已计入"]["count"], 0)
        self.fetch("/api/daily", {"ids": [ids["meal"]], "choice": "yes"})
        self.add_trades(payment)
        included = self.fetch("/api/ledger", query=november)
        self.assertEqual(included["groups"]["已计入"]["cents"], 11200)
        self.assertEqual(included["known_spending"], before_override["known_spending"])
        self.assertEqual(included["known_over_cap"], 0)
        self.fetch("/api/daily", {"ids": [ids["meal"]], "choice": "no"})
        self.assertEqual(self.fetch("/api/ledger", query=november)["groups"]["已计入"]["count"],0)

    def test_payments_after_later_refund(self):
        self.upload("支付宝.csv", alipay([("meal", "餐饮美食", "100.00", "交易成功"),
                                         ("move", "其他", "200.00", "交易成功")]))
        receipt = Transaction("微信", "aa", "2026-12-01 10:00:00", "同伴", "/", "群收款", "收入", 6000, "已存入零钱")
        refund = Transaction("支付宝", "refund", "2026-12-02 10:00:00", "甲商户", "退单", "退款", "收入", 7000, "退款成功")
        ids = self.add_trades(receipt, refund)
        rows = self.fetch("/api/ledger")["rows"]
        self.mark(next(r for r in rows if r["order_id"] == "move"), "内部划转")
        self.fetch("/api/aa", {"receipt_id": ids["aa"], "expense_id": ids["meal"]})
        self.upload("支付宝.csv", alipay([("meal", "餐饮美食", "100.00", "已退款(￥70.00)")], "2026-12-03 12:00:00"))
        data = self.fetch("/api/ledger")
        # 原单后续退款 70 元，只剩 30 元可由回款抵扣。退款入账和其余回款不能再次冲减。
        self.assertEqual(data["payments"], dict(count=1, gross=10000, cents=0, refunds=7000, repaid=3000,
                                                unpriced=0, unpriced_gross=0))
        self.assertEqual([r["order_id"] for r in data["rows"] if r["payment"]], ["meal"])
        self.assertEqual([m["paid"] for _, m in data["months"]], [0, 0])

    def test_funds_and_meituan(self):
        def fund(order, product, status="交易成功"):
            return Transaction("支付宝", order, "2026-11-01 12:00:00", "蚂蚁财富", product, "投资理财",
                               "不计收支", 10000, status)
        def groupbuy(order, cents, product="团购-美团App-订单"):
            return Transaction("微信", order, "2026-11-01 09:00:00", "美团", product, "商户消费", "支出", cents, "支付成功")
        self.add_trades(fund("f1","甲基金-买入"), fund("f2","甲基金-买入","付款成功，基金份额确认中"),
                        fund("f3","甲基金-赎回"), fund("f4","甲基金-买入","交易关闭"), fund("f5","甲基金-买入","未支付"),
                        groupbuy("m1",461), groupbuy("m2",485), groupbuy("m3",461,"火锅买单"))
        data = self.fetch("/api/ledger")
        self.assertEqual(data["funds"], [["甲基金", {"count":2, "cents":20000}]])
        self.assertEqual(data["months"][0][1]["invested"],data["invested"])
        self.assertEqual(dict(data["categories"]), {"美团":485,"餐饮":922})
        self.assertEqual(data["groups"]["日常生活"]["cents"],1407)
        self.assertEqual(data["outflow"]["cents"],21407)
        self.assertEqual(data["payments"]["cents"], 1407)
        self.assertEqual([r["payment"] for r in data["rows"] if r["fund"]], [False, False])
        self.assertEqual(data["groups"]["已计入"]["cents"],1407)
        self.assertEqual(data["known_spending"],1407)

    def test_only_current_categories_accepted(self):
        def pay(order, merchant, product):
            return Transaction("微信", order, "2026-11-15 10:00:00", merchant, product,
                               "商户消费", "支出", 1000, "支付成功")
        ids = self.add_trades(pay("a", "甲店", "商品"), pay("b", "乙店", "商品"),
                              pay("c", "丙店", "耳机"), pay("d", "公寓", "洗衣机"))
        self.mark({"id": ids["a"]}, "餐饮")
        self.mark({"id": ids["b"]}, "日用", "set")
        state = self.fetch("/api/ledger")
        rows = {r["order_id"]: r for r in state["rows"]}
        self.assertEqual((rows["a"]["manual_category"], rows["a"]["note"]), ("餐饮", "手工备注"))
        self.assertEqual(rows["b"]["merchant_category"], "日用")
        self.assertTrue({"咖啡", "数码", "洗衣"}.isdisjoint(state["choices"]))
        self.assertEqual(dict(state["categories"]), {"餐饮": 1000, "日用": 2000, "休闲": 1000})
        self.fetch("/api/daily", {"ids": [ids["a"]], "choice": "yes"})
        self.fetch("/api/annotate", {"id": ids["a"], "category": "数码", "note": "", "rule": "keep"},
                   status="400 Bad Request")
        self.assertEqual(self.fetch("/api/ledger")["groups"]["日常生活"]["cents"], 4000)

    def test_all_outflows_and_independent_daily_choices(self):
        self.upload("支付宝.csv", alipay([("advance", "其他", "630.00", "交易成功"),
                                         ("closed", "其他", "8.00", "交易关闭"),
                                         ("refunded", "餐饮美食", "10.00", "已全额退款"),
                                         ("partial", "餐饮美食", "8.00", "已退款(￥2.50)"),
                                         ("uncertain", "其他", "5.00", "部分退款")]))
        data = self.fetch("/api/ledger")
        rows = {r["order_id"]: r for r in data["rows"]}
        advance = rows["advance"]
        self.mark(advance, "代付待回款")
        def choose(names, choice, **extra):
            return self.fetch("/api/daily", {"ids": [rows[n]["id"] for n in names], "choice": choice, **extra})
        choose(["advance"], "no")
        self.assertEqual(choose(["advance", "refunded", "partial", "uncertain"], "yes", pending_only=True)["changed"], 1)
        data = self.fetch("/api/ledger")
        self.assertEqual(data["outflow"], dict(cents=65300, count=4, pending=0, daily_unpriced=1, extra_invested=0))
        self.assertEqual(data["payments"], dict(count=4, gross=65300, cents=63550, refunds=1250, repaid=0,
                                                unpriced=1, unpriced_gross=500))
        month = data["months"][0][1]
        self.assertEqual((month["paid"], month["paid_unpriced"]), (63550, 1))
        self.assertEqual(data["groups"]["日常生活"], dict(count=2, cents=550))
        self.fetch("/api/daily", {"ids":[advance["id"]],"choice":"yes"}, status="400 Bad Request")
        choose(["partial"], None)
        self.add_trades(Transaction("支付宝","advance","2026-11-08 12:30:00","甲商户","商品","其他","支出",63000,"交易成功"))
        self.app = application(self.path)
        data = self.fetch("/api/ledger")
        self.assertEqual(data["groups"]["日常生活"]["cents"], 0)
        self.assertEqual(data["outflow"]["pending"], 1)
        self.assertEqual(data["outflow"]["cents"], 65300)
        self.assertEqual(next(r for r in data["rows"] if r["id"] == advance["id"])["category"], "代付待回款")
        self.fetch("/api/daily", {"ids": [advance["id"],rows["closed"]["id"]], "choice":"no"}, status="400 Bad Request")
        self.assertEqual(self.fetch("/api/ledger")["groups"]["日常生活"]["cents"], 0)

    def test_initial_classification_preserves_manual_edits_and_uncertain_orders(self):
        def pay(order, merchant, product):
            return Transaction("微信", order, "2026-11-15 10:00:00", merchant, product,
                               "商户消费", "支出", 1200, "支付成功")
        self.add_trades(pay("a", "甲商户", "套餐"), pay("b", "甲商户", "套餐"), pay("c", "甲商户", "套餐"),
                        pay("d", "乙商户", "其他"), pay("e", "美团", "团购-美团"))
        rows = {r["order_id"]: r for r in self.fetch("/api/ledger")["rows"]}
        for order in ("a", "b"):
            self.mark(rows[order], "餐饮")
        def trial(apply):
            with repository_session(self.path, immediate=apply) as repo:
                return classify(repo, "2026-11-01", "2026-11-30", apply)
        self.assertEqual(trial(False)["yes"], 5)
        self.assertEqual(self.fetch("/api/ledger")["outflow"]["pending"], 0)
        trial(True)
        current = self.fetch("/api/ledger")
        c = next(r for r in current["rows"] if r["order_id"] == "c")
        self.assertEqual((c["category"], c["daily_choice"], c["manual_category"]), ("餐饮", "yes", None))
        self.assertEqual(current["outflow"]["pending"], 0)
        self.fetch("/api/daily", {"ids": [c["id"]], "choice": None})
        self.fetch("/api/daily", {"ids": [rows["a"]["id"]], "choice": "no"})
        trial(True)
        current = self.fetch("/api/ledger")
        self.assertEqual(current["groups"]["日常生活"], {"count": 3, "cents": 3600})
        self.assertEqual(current["outflow"]["pending"], 1)

    def test_known_spending_excludes_unknown_over_cap_and_loans(self):
        self.fetch("/api/cap", {"cents": 10000})
        self.upload("支付宝.csv", alipay([("meal", "餐饮美食", "135.00", "交易成功"),
                                         ("unknown", "其他", "200.00", "交易成功"),
                                         ("loan", "其他", "500.00", "交易成功")]))
        rows = self.fetch("/api/ledger")["rows"]
        self.mark(next(r for r in rows if r["order_id"] == "loan"), "借出")
        state = self.fetch("/api/ledger")
        self.assertEqual(state["groups"]["超上限"]["cents"], 33500)
        self.assertEqual((state["known_spending"], state["known_over_cap"]), (13500, 13500))

    def test_monthly_budget_separates_cash_from_consumption_and_savings(self):
        def tx(order, cents, category, direction, merchant, product, status):
            return Transaction("支付宝", order, "2026-11-10 11:00:00", merchant, product, category, direction, cents, status)
        ids = self.add_trades(
            tx("member", 63000, "其他", "支出", "商家", "会员订阅", "交易成功"),
            tx("loan", 47800, "转账", "支出", "同学", "/", "交易成功"),
            tx("base", 200000, "转账", "收入", "家人", "生活费", "已到账"),
            tx("wages", 70000, "转账", "收入", "商家", "劳务费", "已到账"),
            tx("sale", 8000, "收入", "收入", "买家", "闲鱼卖笔", "等待对方确认收货"),
            tx("unknown", 20000, "转账", "收入", "同学", "/", "已到账"),
            tx("aa", 2200, "群收款", "收入", "朋友", "/", "已到账"),
            tx("refund", 3000, "退款", "收入", "商家", "/", "退款成功"),
            tx("fund", 20000, "投资理财", "不计收支", "蚂蚁财富", "基金-买入", "交易成功"))
        self.mark({"id": ids["loan"]}, "借出")
        query = {"budget_month":"2026-11", "platform":"微信"}
        def budget():
            return self.fetch("/api/ledger", query=query)["budget"]
        report = budget()
        self.assertEqual((report["total"], report["spent"], report["lent"]), (292200, 0, 47800))
        self.assertEqual((report["remaining"], report["cash_left"], report["spending_left"]), (292200,181400,229200))
        self.assertEqual(len(report["incomes"]),5)
        self.assertEqual({r["order_id"] for r in report["incomes"]}, {"base","wages","sale","unknown","aa"})
        manual = {"month":"2026-11", "id":"bank", "label":"银行卡劳务", "cents":70000}
        for _ in range(2):
            self.fetch("/api/budget/supplement", manual)
        self.assertEqual((budget()["manual"],budget()["extra"]), (70000,22200))
        self.fetch("/api/budget/income", {"id":ids["wages"],"kind":"matched","supplement_id":"bank"})
        self.fetch("/api/budget/income", {"id":ids["aa"],"kind":"extra"})
        self.fetch("/api/budget/income", {"id":ids["unknown"],"kind":"matched","supplement_id":"bank"}, status="400 Bad Request")
        self.fetch("/api/budget/lending", {"value":1})
        self.assertEqual((budget()["remaining"],budget()["reconciliation_remaining"]), (292200,181400))
        self.fetch("/api/budget/lending", {"value":0})
        self.assertEqual((budget()["remaining"],budget()["reconciliation_remaining"]), (292200,229200))
        self.fetch("/api/budget/base", {"month":"2026-11","cents":180000})
        self.assertEqual(budget()["remaining"],272200)
        self.fetch("/api/budget/supplement", dict(manual,cents=None))
        self.assertEqual((budget()["extra"],budget()["manual"]), (92200,0))
        self.fetch("/api/budget/income", {"id":ids["sale"],"kind":"extra"})
        self.assertEqual(budget()["remaining"],272200)
        # 同一订单的较新快照确认收货，卖货款只在这时候进入可用额度。
        updated = tx("sale", 8000, "收入", "收入", "买家", "闲鱼卖笔", "交易成功")
        self.service.import_statement(Statement("支付宝", "2026-12-04", [updated]))
        self.assertEqual(budget()["remaining"],280200)
        self.assertEqual(self.fetch("/api/ledger", query={"budget_month":"2026-12"})["budget"]["remaining"],200000)

    def test_daily_budget_chart_and_details_follow_manual_overrides(self):
        def pay(order, amount, category, platform="支付宝"):
            return Transaction(platform, order, "2026-11-10 12:00:00", order, category, category, "支出", amount, "交易成功")
        trades = [pay("regular", 1250, "餐饮美食"), pay("gift", 20000, "生日"), pay("pen", 25900, "日用百货"),
                  pay("member", 63000, "订阅", "微信"), pay("extra", 3700, "电影票")]
        ids = self.add_trades(*trades)
        self.fetch("/api/daily", {"ids": [ids["gift"], ids["pen"]], "choice": "yes"})
        query = {"start": "2026-11-01", "end": "2026-11-30", "budget_month": "2026-11"}
        def report(**filters):
            return self.fetch("/api/ledger", query=dict(query, **filters))
        def assert_totals(cents, count):
            data = report()
            self.assertEqual(data["budget"]["spent"], cents)
            self.assertEqual(data["budget"]["remaining"], data["budget"]["total"] - cents)
            self.assertEqual(data["groups"]["日常生活"], {"cents": cents, "count": count})
            self.assertEqual(dict(data["months"])["2026-11"]["daily"], cents)
            details = {}
            for row in data["rows"]:
                if row["daily"]:
                    name = row["daily_category"]
                    details[name] = details.get(name, 0) + row["daily_cents"]
            self.assertEqual(dict(data["daily_categories"]), details)
            self.assertEqual(sum(details.values()), cents)
        assert_totals(50850, 4)
        self.fetch("/api/daily", {"ids": [ids[k] for k in ("gift", "pen", "member")], "choice": "yes"})
        self.add_trades(*trades)
        self.app = application(self.path)
        assert_totals(113850, 5)
        wechat = report(platform="微信")
        self.assertEqual(wechat["daily_categories"], [["会员订阅", 63000]])
        self.assertEqual(wechat["budget"]["spent"], 113850)
        self.fetch("/api/daily", {"ids": [ids["gift"]], "choice": None})
        assert_totals(93850, 4)
        gift = next(r for r in report()["rows"] if r["id"] == ids["gift"])
        self.assertIsNone(gift["daily_choice"])
        self.fetch("/api/daily", {"ids": [ids["pen"]], "choice": "no"})
        assert_totals(67950, 3)

    def test_import_defaults_and_manual_review(self):
        ids = self.add_trades(
            Transaction("支付宝","meal","2026-11-10 18:00:00","刘成政餐饮店","晚餐","餐饮美食","支出",1450,"交易成功"),
            Transaction("支付宝","fund","2026-11-10 18:00:00","蚂蚁财富","某基金-定投","投资理财","不计收支",500,"交易成功"),
            Transaction("微信","transfer","2026-11-10 18:00:00","同学","/","转账","支出",500,"对方已收钱"))
        rows = {r["order_id"]:r for r in self.fetch("/api/ledger")["rows"]}
        self.assertEqual([rows[k]["daily_choice"] for k in ("meal","fund","transfer")], ["yes","no","yes"])
        self.assertIsNone(rows["meal"]["manual_daily"])
        self.fetch("/api/daily", {"ids":[ids["meal"]],"choice":None})
        self.upload("新增.csv", alipay([("next","其他","1.00","交易成功")]))
        meal = next(r for r in self.fetch("/api/ledger")["rows"] if r["order_id"]=="meal")
        self.assertEqual((meal["manual_daily"],meal["daily_choice"]), ("pending",None))

    def test_daily_review_idempotence_batch_rollback_and_reimport(self):
        self.upload("支付宝.csv", alipay([("a", "餐饮美食", "220.00", "交易成功"),
                                         ("b", "餐饮美食", "9.00", "交易成功")]))
        a, b = sorted(self.fetch("/api/ledger")["rows"], key=lambda r: r["order_id"])
        pending = {"ids": [a["id"], a["id"]], "choice": None}
        self.assertEqual(self.fetch("/api/daily", pending)["changed"], 1)
        self.assertEqual(self.fetch("/api/daily", pending)["changed"], 0)
        before = self.fetch("/api/ledger")
        self.fetch("/api/daily", {"ids": [a["id"], 999], "choice": "yes"}, status="400 Bad Request")
        self.assertEqual(self.fetch("/api/ledger"), before)
        batch = {"ids": [a["id"], b["id"]], "choice": "yes", "pending_only": True}
        self.assertEqual(self.fetch("/api/daily", batch)["changed"], 1)
        self.assertEqual(self.fetch("/api/daily", batch)["changed"], 0)
        self.upload("新账单.csv", alipay([("a", "餐饮美食", "220.00", "已退款(￥10.00)")], "2026-12-01 01:00:00"))
        self.fetch("/api/cap", {"cents": 500})
        data = self.fetch("/api/ledger")
        self.assertEqual({r["id"]: r["manual_daily"] for r in data["rows"]}, {a["id"]: "yes", b["id"]: None})
        self.assertEqual(data["groups"]["日常生活"], {"count": 1, "cents": 21000})

    def test_repayment_matching_and_settlement(self):
        def transfer(order, date, amount, incoming):
            return Transaction("微信",order,date+" 12:00:00","朋友","转账","转账","收入" if incoming else "支出",
                               amount,"已存入零钱" if incoming else "对方已收钱")
        ids = self.add_trades(transfer("principal","2026-11-20",47800,False),
                              transfer("first","2026-12-02",30000,True),
                              transfer("second","2026-12-12",10000,True),
                              transfer("early","2026-11-01",20000,True),
                              transfer("excess","2026-12-14",20000,True))
        loan = ids["principal"]
        self.mark({"id":loan}, "借出")
        self.fetch("/api/budget/lending", {"value":1})
        def month(m):
            return self.fetch("/api/ledger",query={"start":m+"-01","end":m+"-28","budget_month":m})
        def link(order, status="200 OK"):
            return self.fetch("/api/budget/income",{"id":ids[order],"kind":"repayment","loan_id":loan},status=status)
        def settle(closed):
            self.fetch("/api/loans/settle",{"loan_id":loan,"closed":closed})
        self.fetch("/api/budget/income", {"id": ids["first"], "kind": "repayment"}, status="400 Bad Request")
        link("early","400 Bad Request")
        for name in ("first","first","second"):
            link(name)
        dec = month("2026-12")["budget"]
        self.assertEqual((dec["extra"],dec["returned"],dec["remaining"],dec["cash_left"]), (20000,40000,220000,260000))
        self.assertEqual(dec["loans"][0]["outstanding"],7800)
        self.assertEqual(month("2026-11")["groups"]["日常生活"]["cents"],0)
        settle(True)
        nov = month("2026-11")
        row = next(r for r in nov["rows"] if r["id"]==loan)
        self.assertEqual((row["category"],row["personal"],row["daily_category"],row["daily_cents"]),
                         ("借出",47800,"借款结清差额",7800))
        self.assertEqual(nov["groups"]["日常生活"]["cents"],7800)
        self.assertEqual((nov["budget"]["remaining"],nov["budget"]["cash_left"]), (212200,172200))
        self.assertEqual(nov["daily_categories"], [["借款结清差额", 7800]])
        self.assertEqual(month("2026-12")["budget"]["remaining"],220000)
        self.fetch("/api/budget/income",{"id":ids["first"],"kind":"extra"},status="400 Bad Request")
        settle(False)
        self.assertEqual(month("2026-11")["groups"]["日常生活"]["cents"],0)
        link("excess")
        self.assertEqual(month("2026-12")["budget"]["returned"],47800)
        settle(True)
        self.assertEqual(month("2026-11")["budget"]["loans"][0]["daily_loss"],0)

    def test_medical_and_cap_use_payment_after_refund(self):
        def pay(order, amount, status="交易成功"):
            return Transaction("支付宝", order, "2026-11-10 11:00:00", "药房", "购药",
                               "医疗健康", "支出", amount, status)
        ids = self.add_trades(pay("at", 20000), pay("over", 20001), pay("partial", 26000),
                              pay("full", 24000, "已全额退款"), pay("full_amount", 26000, "已退款(￥260.00)"))

        def report():
            return self.fetch("/api/ledger", query={"budget_month": "2026-11"})

        self.assertEqual(report()["cap"], 20000)
        self.assertEqual(report()["budget"]["spent"], 20000)
        # 较新快照把 260 元的订单退至刚好 200 元。无需重新标注。
        self.service.import_statement(Statement("支付宝", "2026-12-04", [pay("partial", 26000, "已退款(￥60.00)")]))
        data = report()
        self.assertEqual(data["daily_categories"], [["医疗", 40000]])
        self.assertEqual(data["groups"]["日常生活"]["count"], 2)
        self.assertEqual(data["budget"]["reconciliation_remaining"], 200000 - 60001)
        self.assertEqual(data["budget"]["medical"], 60001)
        self.fetch("/api/daily", {"ids": [ids["over"]], "choice": "yes"})
        self.fetch("/api/daily", {"ids": [ids["at"]], "choice": "no"})
        self.assertEqual(report()["budget"]["spent"], 40001)
        self.fetch("/api/cap", {"cents": 15000})
        initialize(self.path)
        self.assertEqual(report()["cap"], 15000)
        self.assertEqual(report()["daily_categories"], [["医疗", 20001]])

    def test_automatic_daily_and_manual_choices_persist(self):
        def buy(order, cents):
            return Transaction("微信", order, "2026-12-01 09:00:00", "商户", "商品",
                               "商户消费", "支出", cents, "支付成功")
        ids = self.add_trades(buy("small", 900), buy("large", 25000), buy("manual", 900))
        self.fetch("/api/daily", {"ids": [ids["manual"]], "choice": "no"})
        self.add_trades(buy("similar", 900))
        data = self.fetch("/api/ledger", query={"budget_month": "2026-12"})
        choices = {r["order_id"]: r["daily_choice"] for r in data["rows"]}
        self.assertEqual(choices, {"small": "yes", "large": "no", "manual": "no", "similar": "yes"})
        self.assertEqual(data["budget"]["spent"], 1800)

    def test_settled_income_independent_of_optional_aa_links(self):
        def tx(order, amount, kind, direction, status, date="2026-12-01"):
            return Transaction("微信", order, date + " 12:00:00", "测试商户", "火锅", kind, direction, amount, status)
        ids = self.add_trades(tx("meal", 8900, "商户消费", "支出", "已退款(¥50.00)", "2026-11-30"),
                              tx("tea", 1800, "商户消费", "支出", "支付成功"),
                              tx("share", 2600, "转账", "收入", "已存入零钱"),
                              tx("packet", 900, "微信红包", "收入", "已存入零钱"),
                              tx("waiting", 900, "转账", "收入", "等待收款"),
                              tx("refund", 5000, "退款", "收入", "退款成功"))
        def link(receipt, expense, status="200 OK"):
            self.fetch("/api/aa", {"receipt_id":ids[receipt], "expense_id":ids[expense] if expense else None}, status=status)
        def income(order, kind):
            self.fetch("/api/budget/income", {"id":ids[order], "kind":kind})
        def budget(month="2026-12"):
            return self.fetch("/api/ledger", query={"budget_month":month})["budget"]
        # 普通转账和红包到账即计入，无需先标记 AA 或匹配原单。
        self.assertEqual((budget()["extra"], budget()["spent"], budget()["remaining"]), (3500, 1800, 201700))
        for _ in range(2):
            link("share", "meal")
            link("packet", "tea")
        self.assertEqual((budget()["extra"], budget()["spent"], budget()["remaining"]), (3500, 1800, 201700))
        # 回款撤销只影响到账月份的预算；原付款的个人承担额单独用于对账。
        cancelled = tx("share", 2600, "转账", "收入", "已撤销")
        self.service.import_statement(Statement("微信", "2026-12-04 00:00:00", [cancelled]))
        self.assertEqual((budget("2026-11")["spent"], budget()["extra"]), (3900, 900))
        self.service.import_statement(Statement("微信", "2026-12-05 00:00:00",
                                             [tx("share", 2600, "转账", "收入", "已存入零钱")]))
        self.assertEqual(budget("2026-11")["spent"], 3900)
        self.assertIn(ids["meal"], [r["id"] for r in self.fetch("/api/aa-options", query={"receipt_id":ids["share"]})])
        for invalid in ("waiting", "refund"):
            link(invalid, "meal", "400 Bad Request")
        link("share", "tea", "400 Bad Request")
        self.assertEqual(budget("2026-11")["spent"], 3900)
        income("share", "extra")
        self.assertEqual((budget("2026-11")["spent"], budget()["extra"]), (3900, 3500))
        income("share", "ignore")
        link("packet", None)
        self.assertEqual((budget()["extra"], budget()["spent"]), (900, 1800))
        self.assertEqual(next(r["kind"] for r in budget()["incomes"] if r["id"] == ids["packet"]), "split")

    def test_red_packet_is_income_when_received_and_manual_choice_survives_reimport(self):
        def packet(status):
            return Transaction("微信", "gift", "2026-12-07 12:00:00", "朋友", "/", "微信红包", "收入", 880, status)
        self.service.import_statement(Statement("微信", "2026-12-07 13:00:00", [packet("待领取")]))
        def report():
            return self.fetch("/api/ledger", query={"budget_month":"2026-12"})
        data = report()
        self.assertEqual(data["budget"]["extra"], 0)
        ident = data["rows"][0]["id"]
        self.service.import_statement(Statement("微信", "2026-12-08 08:00:00", [packet("已领取")]))
        self.assertEqual(report()["budget"]["remaining"], 200880)
        self.fetch("/api/budget/income", {"id":ident, "kind":"ignore"})
        self.service.import_statement(Statement("微信", "2026-12-09 08:00:00", [packet("已存入零钱")]))
        self.assertEqual(report()["budget"]["remaining"], 200000)
        self.fetch("/api/budget/income", {"id":ident, "kind":"auto"})
        self.assertEqual(report()["budget"]["remaining"], 200880)
