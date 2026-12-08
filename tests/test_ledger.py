"""使用虚构账单覆盖真实入口。直接运行 python3 -m unittest discover -s tests。"""

import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from app import application
from nmoney.ledger import database, import_statement, initialize
from nmoney.statements import Statement, Transaction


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


class LedgerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        initialize(self.path)
        self.app = application(self.path)

    def fetch(self, path, body=None, query=None, status="200 OK"):
        env = {}
        setup_testing_defaults(env)
        env.update(PATH_INFO=path, QUERY_STRING=urlencode(query or {}))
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
                   "rule": "set", "include_over_cap": True}
        error = self.fetch("/api/annotate", payload, status="400 Bad Request")
        self.assertEqual(error["error"], "请先选择一项消费用途，再手动计入。")
        self.assertEqual(self.fetch("/api/ledger"), before)

    def test_cap_manual_and_merchant_rule(self):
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
        with database(self.path) as conn:
            for trade in trades:
                import_statement(conn, Statement(trade.platform, "2026-12-03 14:00:00", [trade]))
            return {r["order_id"]: r["id"] for r in conn.execute("SELECT id, order_id FROM trades")}

    def test_cross_month_aa_and_over_cap_exception(self):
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
        annotation = {"id": ids["meal"], "category":"餐饮", "rule":"keep", "note":"聚餐", "include_over_cap":True}
        self.fetch("/api/annotate", annotation)
        self.add_trades(payment)
        included = self.fetch("/api/ledger", query=november)
        self.assertEqual(included["groups"]["已计入"]["cents"], 11200)
        self.assertEqual(included["known_spending"], before_override["known_spending"])
        self.assertEqual(included["known_over_cap"], 0)
        self.fetch("/api/annotate", dict(annotation, include_over_cap=False))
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
        self.assertEqual(data["groups"]["日常生活"]["cents"],922)
        self.assertEqual(data["outflow"]["cents"],21407)
        self.assertEqual(data["payments"]["cents"], 1407)
        self.assertEqual([r["payment"] for r in data["rows"] if r["fund"]], [False, False])
        self.assertEqual(data["groups"]["已计入"]["cents"],1407)
        self.assertEqual(data["known_spending"],1407)

    def test_merged_categories_on_existing_and_new_trades(self):
        def pay(order, merchant, product):
            return Transaction("微信", order, "2026-11-15 10:00:00", merchant, product,
                               "商户消费", "支出", 1000, "支付成功")
        ids = self.add_trades(pay("a", "甲店", "商品"), pay("b", "乙店", "商品"),
                              pay("c", "丙店", "耳机"), pay("d", "公寓", "洗衣机"))
        with database(self.path) as conn:
            conn.execute("UPDATE trades SET manual_category='咖啡', note='原备注' WHERE id=?", (ids["a"],))
            conn.execute("INSERT INTO merchant_rules VALUES ('微信','乙店','洗衣')")
        state = self.fetch("/api/ledger")
        rows = {r["order_id"]: r for r in state["rows"]}
        self.assertEqual((rows["a"]["manual_category"], rows["a"]["note"]), ("餐饮", "原备注"))
        self.assertEqual(rows["b"]["merchant_category"], "日用")
        self.assertTrue({"咖啡", "数码", "洗衣"}.isdisjoint(state["choices"]))
        self.assertEqual(dict(state["categories"]), {"餐饮": 1000, "日用": 2000, "休闲": 1000})
        self.fetch("/api/daily", {"ids": [ids["a"]], "choice": "yes"})
        self.mark(rows["a"], "数码")
        self.assertEqual(self.fetch("/api/ledger")["groups"]["日常生活"]["cents"], 3000)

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
        from nmoney.trial import first_pass
        def pay(order, merchant, product):
            return Transaction("微信", order, "2026-11-15 10:00:00", merchant, product,
                               "商户消费", "支出", 1200, "支付成功")
        self.add_trades(pay("a", "甲商户", "套餐"), pay("b", "甲商户", "套餐"), pay("c", "甲商户", "套餐"),
                        pay("d", "乙商户", "其他"), pay("e", "美团", "团购-美团"))
        rows = {r["order_id"]: r for r in self.fetch("/api/ledger")["rows"]}
        for order in ("a", "b"):
            self.mark(rows[order], "餐饮")
        def trial(apply):
            with database(self.path) as conn:
                return first_pass(conn, "2026-11-01", "2026-11-30", apply)
        self.assertEqual(trial(False)["yes"], 3)
        self.assertEqual(self.fetch("/api/ledger")["outflow"]["pending"], 2)
        trial(True)
        current = self.fetch("/api/ledger")
        c = next(r for r in current["rows"] if r["order_id"] == "c")
        self.assertEqual((c["category"], c["daily_choice"], c["manual_category"]), ("餐饮", "yes", None))
        self.assertEqual(current["outflow"]["pending"], 2)
        self.fetch("/api/daily", {"ids": [c["id"]], "choice": None})
        self.fetch("/api/daily", {"ids": [rows["a"]["id"]], "choice": "no"})
        trial(True)
        current = self.fetch("/api/ledger")
        self.assertEqual(current["groups"]["日常生活"], {"count": 1, "cents": 1200})
        self.assertEqual(current["outflow"]["pending"], 3)

    def test_known_spending_excludes_unknown_over_cap_and_loans(self):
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
        with database(self.path) as conn:
            updated = tx("sale", 8000, "收入", "收入", "买家", "闲鱼卖笔", "交易成功")
            import_statement(conn, Statement("支付宝", "2026-12-04", [updated]))
        self.assertEqual(budget()["remaining"],280200)
        self.assertEqual(self.fetch("/api/ledger", query={"budget_month":"2026-12"})["budget"]["remaining"],200000)

    def test_daily_budget_chart_and_details_follow_manual_overrides(self):
        def pay(order, amount, category, platform="支付宝"):
            return Transaction(platform, order, "2026-11-10 12:00:00", order, category, category, "支出", amount, "交易成功")
        trades = [pay("regular", 1250, "餐饮美食"), pay("gift", 20000, "生日"), pay("pen", 25900, "日用百货"),
                  pay("member", 63000, "订阅", "微信"), pay("extra", 3700, "电影票")]
        ids = self.add_trades(*trades)
        # 历史版本分别保存了上限例外和日常手动选择，升级后都应生效。
        with database(self.path) as conn:
            conn.execute("INSERT INTO included_exceptions VALUES (?)", (ids["gift"],))
            conn.execute("INSERT INTO daily_choices VALUES (?, 'yes')", (ids["pen"],))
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
        assert_totals(47150, 3)
        self.fetch("/api/daily", {"ids": [ids[k] for k in ("gift", "pen", "member")], "choice": "yes"})
        self.add_trades(*trades)
        self.app = application(self.path)
        assert_totals(110150, 4)
        wechat = report(platform="微信")
        self.assertEqual(wechat["daily_categories"], [["会员订阅", 63000]])
        self.assertEqual(wechat["budget"]["spent"], 110150)
        self.fetch("/api/daily", {"ids": [ids["gift"]], "choice": None})
        assert_totals(90150, 3)
        gift = next(r for r in report()["rows"] if r["id"] == ids["gift"])
        self.assertIsNone(gift["daily_choice"])
        self.fetch("/api/daily", {"ids": [ids["pen"]], "choice": "no"})
        assert_totals(64250, 2)

    def test_import_defaults_and_manual_review(self):
        ids = self.add_trades(
            Transaction("支付宝","meal","2026-11-10 18:00:00","刘成政餐饮店","晚餐","餐饮美食","支出",1450,"交易成功"),
            Transaction("支付宝","fund","2026-11-10 18:00:00","蚂蚁财富","某基金-定投","投资理财","不计收支",500,"交易成功"),
            Transaction("微信","transfer","2026-11-10 18:00:00","同学","/","转账","支出",500,"对方已收钱"))
        rows = {r["order_id"]:r for r in self.fetch("/api/ledger")["rows"]}
        self.assertEqual([rows[k]["daily_choice"] for k in ("meal","fund","transfer")], ["yes","no",None])
        self.assertEqual(rows["meal"]["initial_daily"],"yes")
        self.fetch("/api/daily", {"ids":[ids["meal"]],"choice":None})
        self.upload("新增.csv", alipay([("next","其他","1.00","交易成功")]))
        meal = next(r for r in self.fetch("/api/ledger")["rows"] if r["order_id"]=="meal")
        self.assertEqual((meal["initial_daily"],meal["daily_choice"]), ("pending",None))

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
        def pay(order, amount, kind):
            return Transaction("支付宝",order,"2026-11-10 11:00:00","商家",kind,kind,"支出",amount,"交易成功")
        ids = self.add_trades(pay("doctor",132051,"医疗健康"),pay("low",10000,"餐饮美食"),pay("high",10100,"餐饮美食"),
                              Transaction("微信","aa","2026-11-11 11:00:00","朋友","/","群收款","收入",200,"已存入零钱"))
        def report():
            return self.fetch("/api/ledger",query={"budget_month":"2026-11"})
        d = report()
        self.assertEqual((d["budget"]["medical"],d["budget"]["spent"],d["payments"]["cents"]), (132051,10000,152151))
        self.assertEqual(d["groups"]["日常生活"]["cents"],10000)
        self.fetch("/api/annotate",{"id":ids["high"],"category":"餐饮","note":"","rule":"keep","include_over_cap":True})
        self.assertEqual(report()["groups"]["日常生活"], {"count": 2, "cents": 20100})
        self.fetch("/api/daily",{"ids":[ids["doctor"]],"choice":"yes"},status="400 Bad Request")
        self.fetch("/api/aa",{"receipt_id":ids["aa"],"expense_id":ids["high"]})
        self.assertEqual(report()["groups"]["日常生活"]["cents"],20100)

    def test_two_consistent_manual_preferences_and_conflict(self):
        def item(order, product="团购-美团-套餐", merchant="美团"):
            return Transaction("微信",order,"2026-11-10 11:00:00",merchant,product,"商户消费","支出",1200,"支付成功")
        ids = self.add_trades(*(item(k) for k in ("a","b","c","d")),item("other","团购-美团-门票"))
        def choice(k,v):
            self.fetch("/api/daily",{"ids":[ids[k]],"choice":v})
        def rows():
            return {r["order_id"]:r for r in self.fetch("/api/ledger")["rows"]}
        choice("a","yes")
        self.assertIsNone(rows()["c"]["daily_choice"])
        choice("b","yes")
        self.assertEqual((rows()["c"]["daily_choice"],rows()["c"]["daily_source"]), ("yes","peers"))
        self.assertIsNone(rows()["other"]["daily_choice"])
        choice("d","no")
        self.assertEqual((rows()["c"]["daily_choice"],rows()["c"]["daily_source"]), (None,"conflict"))
        self.assertEqual(rows()["a"]["daily_choice"],"yes")
        choice("c",None)
        choice("d","yes")
        self.assertIsNone(rows()["c"]["daily_choice"])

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
        with database(self.path) as conn:
            import_statement(conn, Statement("微信", "2026-12-04 00:00:00", [cancelled]))
        self.assertEqual((budget("2026-11")["spent"], budget()["extra"]), (3900, 900))
        with database(self.path) as conn:
            import_statement(conn, Statement("微信", "2026-12-05 00:00:00",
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
        with database(self.path) as conn:
            import_statement(conn, Statement("微信", "2026-12-07 13:00:00", [packet("待领取")]))
        def report():
            return self.fetch("/api/ledger", query={"budget_month":"2026-12"})
        data = report()
        self.assertEqual(data["budget"]["extra"], 0)
        ident = data["rows"][0]["id"]
        with database(self.path) as conn:
            import_statement(conn, Statement("微信", "2026-12-08 08:00:00", [packet("已领取")]))
        self.assertEqual(report()["budget"]["remaining"], 200880)
        self.fetch("/api/budget/income", {"id":ident, "kind":"ignore"})
        with database(self.path) as conn:
            import_statement(conn, Statement("微信", "2026-12-09 08:00:00", [packet("已存入零钱")]))
        self.assertEqual(report()["budget"]["remaining"], 200000)
        self.fetch("/api/budget/income", {"id":ident, "kind":"auto"})
        self.assertEqual(report()["budget"]["remaining"], 200880)

    def test_daily_model_learns_across_prices_and_months_from_manual_feedback(self):
        def buy(key, cents, day):
            return Transaction("微信", key, day + " 10:00:00", "测试团购平台", "团购-订单" + key,
                               "商户消费", "支出", cents, "支付成功")
        ids = self.add_trades(buy("100001", 495, "2026-11-01"), buy("100002", 565, "2026-11-02"))
        for trade_id in ids.values():
            self.fetch("/api/daily", {"ids":[trade_id], "choice":"yes"})
        ids = self.add_trades(buy("100003", 612, "2026-12-01"), buy("100004", 2000, "2026-12-01"))
        def row(key):
            return next(r for r in self.fetch("/api/ledger")["rows"] if r["order_id"] == key)
        self.assertEqual((row("100003")["daily_choice"],row("100003")["daily_source"]), ("yes","peers"))
        self.assertIsNone(row("100004")["daily_choice"])
        self.fetch("/api/daily", {"ids":[ids["100002"]], "choice":"no"})
        self.assertEqual((row("100003")["daily_choice"],row("100003")["daily_source"]), (None,"conflict"))
        self.assertEqual(row("100002")["daily_choice"], "no")
