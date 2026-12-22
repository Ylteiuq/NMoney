"""支付宝网页日账单。每一天先核对明细、页尾与汇总，汇总行不产生流水。"""

from datetime import datetime, timedelta
from decimal import Decimal
import re

from ..models.statement import AlipayFlow, AlipayReport


DETAIL = "#支付宝账务明细查询"
SUMMARY = "#支付宝账务汇总查询"
ENTRY = re.compile(r"([0-9]+)_([0-9]{8})_账务明细(\(汇总\))?\.csv")
INCOME, EXPENSE = "收入金额（+元）", "支出金额（-元）"


def _amount(value):
    if not re.fullmatch(r"[+-]?[0-9]{1,12}(?:\.[0-9]{1,2})?", value):
        raise ValueError("支付宝账务金额格式异常。")
    return int(Decimal(value) * 100)


def _day(rows, summary):
    if len(rows) < 8 or rows[0] != [SUMMARY if summary else DETAIL]:
        raise ValueError("请使用支付宝网页原始账务明细或完整业务账单 ZIP。")
    account = re.fullmatch(r"#账号：\[([0-9]+)\]", rows[1][0])
    dates = re.findall(r"\[([0-9]{4}年[0-9]{2}月[0-9]{2}日) 00:00:00\]", rows[2][0])
    if not account or len(dates) != 2 or not rows[-1][0].startswith("#导出时间"):
        raise ValueError("支付宝日账单缺少账号、日期或完整页尾。")
    start, stop = (datetime.strptime(value, "%Y年%m月%d日").date() for value in dates)
    if start + timedelta(days=1) != stop:
        raise ValueError("仅支持按天导出的支付宝网页账务明细。")
    return account[1], start


def _merchant(value):
    # 该列可能为「商户名(登录邮箱)」、手机号或掩码。仅提取明确的商户名称。
    match = re.fullmatch(r"(.+)\([^()]+\)", value)
    if match and not re.search(r"[@*]|[0-9]{7}", match[1]):
        return match[1].strip()
    return ""


def _details(rows, day, seen, flows):
    columns = ("账务流水号", "业务流水号", "发生时间", "业务类型", "商品名称", "对方账号", INCOME, EXPENSE)
    if any(rows[4].count(key) != 1 for key in columns) or "账务明细列表结束" not in rows[-4][0]:
        raise ValueError(f"{day} 账务明细不完整。")
    indices = [rows[4].index(key) for key in columns]
    totals = [0, 0, 0, 0]
    for row in rows[5:-4]:
        serial, order, time, kind, product, account, inc, out = (row[i] for i in indices)
        when = datetime.strptime(time, "%Y-%m-%d %H:%M:%S")
        income, expense = _amount(inc), _amount(out)
        if not serial or serial in seen or when.date() != day:
            raise ValueError(f"{day} 存在重复账务流水号或跨日记录，请核对原文件。")
        if income < 0 or expense > 0 or bool(income) == bool(expense):
            raise ValueError(f"{day} 账务明细的收入和支出方向不明确。")
        seen.add(serial)
        index = 0 if income else 2
        totals[index] += 1
        totals[index + 1] += income + expense
        flows.append(AlipayFlow(order, time, kind, _merchant(account), product, income + expense))
    for line, label, index in ((rows[-3], "支出", 2), (rows[-2], "收入", 0)):
        match = re.fullmatch(f"#{label}合计：([0-9]+)笔，共(.+)元", line[0])
        if not match or [int(match[1]), _amount(match[2])] != totals[index:index+2]:
            raise ValueError(f"{day} 的{label}明细与页尾合计不一致。")
    return totals


def parse_web_reports(files):
    """整个 ZIP 必须属于同一账号，各天均有一对明细和汇总。也允许单独选择一天的明细。"""
    details, summaries, seen, flows = {}, {}, set(), []
    owner = None
    for name, reader in files:
        rows = [[cell.strip() for cell in row] for row in reader if row]
        match = ENTRY.fullmatch(name) if name else None
        if name and not match:
            raise ValueError("多文件 ZIP 仅支持支付宝网页导出的每日账务明细和汇总。")
        summary = bool(match and match[3])
        account, day = _day(rows, summary)
        if (owner and owner != account) or (match and (match[1] != account or match[2] != day.strftime("%Y%m%d"))):
            raise ValueError("支付宝网页账单的账号或日期不一致。")
        owner = account
        if day in (summaries if summary else details):
            raise ValueError(f"{day} 的账单文件重复。")
        if summary:
            row = rows[-3]
            if rows[4] != ["类型", "收入笔数", INCOME, "支出笔数", EXPENSE, "总金额（元）"] or row[0] != "合计":
                raise ValueError(f"{day} 的账务汇总格式不正确。")
            summaries[day] = [int(row[1]), _amount(row[2]), int(row[3]), _amount(row[4])]
            if _amount(row[5]) != summaries[day][1] + summaries[day][3]:
                raise ValueError(f"{day} 的账务汇总收支不平。")
        else:
            details[day] = _details(rows, day, seen, flows)
    if not details or (len(files) > 1 and summaries != details):
        raise ValueError("支付宝每日明细与汇总缺失或不一致，请重新下载完整 ZIP。")
    days = sorted(details)
    if (days[-1] - days[0]).days + 1 != len(days):
        raise ValueError("支付宝网页账单日期不连续，请核对是否缺少日账单。")
    return AlipayReport([day.isoformat() for day in days], sorted(flows, key=lambda row: row.time))
