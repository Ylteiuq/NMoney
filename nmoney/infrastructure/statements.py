"""将两个平台不同的导出格式转换成同一种交易记录。"""

import csv
import io
import re
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from itertools import chain
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
from zlib import error as ZlibError

from ..models.statement import MAX_FILE, Statement, Transaction
from .alipay_web import DETAIL, SUMMARY, parse_web_reports
from .archives import unpack_statements


# XLSX 内的工作表以 XML 保存。只读取微信导出的第一张表和共享文本，
# 不需要处理公式、样式等通用表格功能。订单号始终保留原始文本。
NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


class _WorkbookXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("账单工作表不能包含 XML 文档类型定义。")


def _xml(book, name):
    entry = book.getinfo(name)
    if entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError("无法读取工作表，请使用微信原始明细。")
    return ET.fromstring(book.read(entry), parser=ET.XMLParser(target=_WorkbookXML()))


def _text(element):
    return "".join(node.text or "" for node in element.findall(".//x:t", NS))


def _wechat_rows(data):
    with ZipFile(io.BytesIO(data)) as book:
        if sum(item.file_size for item in book.infolist()) > 64 * 1024 * 1024:
            raise ValueError("工作簿解压后超过 64 MB，请缩短导出时段。")
        strings = []
        if "xl/sharedStrings.xml" in book.namelist():
            strings = [_text(item) for item in _xml(book, "xl/sharedStrings.xml")]
        sheet = _xml(book, "xl/worksheets/sheet1.xml")
        properties = _xml(book, "xl/workbook.xml").find("x:workbookPr", NS)
        uses_1904 = properties is not None and properties.get("date1904") in {"1", "true"}
    rows = []
    for row in sheet.findall(".//x:sheetData/x:row", NS):
        fields = []
        for cell in row.findall("x:c", NS):
            # Excel 可以省略中间的空格子。根据 A1 坐标补齐，后面的列才不会错位。
            ref = re.fullmatch(r"([A-Z]{1,3})[0-9]+", cell.attrib["r"])
            if not ref:
                raise ValueError("工作表含无效的单元格位置。")
            letters = ref[1]
            column = 0
            for char in letters:
                column = column * 26 + ord(char) - ord("A") + 1
            if not len(fields) < column <= 128:
                raise ValueError("账单列位置异常，请使用微信原始明细。")
            fields.extend([""] * (column - len(fields) - 1))
            value = cell.findtext("x:v", "", NS)
            if cell.get("t") == "s":
                if not re.fullmatch(r"[0-9]{1,9}", value):
                    raise ValueError("账单文本索引错误，请使用微信原始明细。")
                value = strings[int(value)]
            elif cell.get("t") == "inlineStr":
                value = _text(cell)
            fields.append(value)
        rows.append(fields)
    return rows, datetime(1904, 1, 1) if uses_1904 else datetime(1899, 12, 30)


def _csv_rows(data):
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("gb18030")
    return csv.reader(io.StringIO(content, newline=""))


# 映射顺序对应 Transaction 的字段。只保存记账需要的列，不保存对方账号。
COLUMNS = {
    "微信": ("交易单号", "交易时间", "交易对方", "商品", "交易类型", "收/支", "金额(元)", "当前状态"),
    "支付宝": ("交易订单号", "交易时间", "交易对方", "商品说明", "交易分类", "收/支", "金额", "交易状态"),
}
STAMP = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d")


def _trade_time(value, excel_epoch):
    if excel_epoch and re.fullmatch(r"\d+(\.\d+)?", value):
        seconds = round(Decimal(value) * 86400)
        return (excel_epoch + timedelta(seconds=seconds)).isoformat(sep=" ")
    return datetime.fromisoformat(value.replace("/", "-")).isoformat(sep=" ", timespec="seconds")


def parse_statement(filename, data, code=""):
    """找到真正的表头再读取。整份文件解析成功后，调用方才会开始写库。"""
    if len(data) > MAX_FILE:
        raise ValueError("单份账单不能超过 16 MB，请缩短导出时段。")
    try:
        if Path(filename).suffix.lower() == ".zip":
            files = unpack_statements(data, code.strip())
            if len(files) > 1:
                return parse_web_reports([(name, _csv_rows(raw)) for name, raw in files])
            (filename, data), = files
        suffix = Path(filename).suffix.lower()
        if suffix == ".xlsx":
            return _parse_rows(*_wechat_rows(data))
        if suffix == ".csv":
            rows = _csv_rows(data)
            first = next(rows, [])
            if first and first[0].strip() == SUMMARY:
                raise ValueError("这是支付宝汇总表。请选择同日的账务明细或整个业务账单 ZIP。")
            if first and first[0].strip() == DETAIL:
                return parse_web_reports([(None, chain([first], rows))])
            return _parse_rows(chain([first], rows), None)
        raise ValueError("请选择微信或支付宝的 ZIP、XLSX 或 CSV 账单。")
    except (BadZipFile, LookupError, ET.ParseError, UnicodeError, csv.Error, RuntimeError, EOFError, ZlibError) as exc:
        raise ValueError("无法读取文件，请使用支付平台导出的原始明细。") from exc


def _parse_rows(rows, epoch):
    exported_at = ""
    positions = None
    transactions = []
    for number, raw in enumerate(rows, 1):
        values = [str(value).strip() for value in raw]
        if positions is None:
            if values and values[0] == "交易时间":
                platform = "微信" if epoch or "交易单号" in values else "支付宝"
                try:
                    positions = [values.index(name) for name in COLUMNS[platform]]
                except ValueError as exc:
                    raise ValueError(f"{platform}表头不完整，请使用包含订单号的交易明细。") from exc
            elif any("导出时间" in value for value in values):
                match = STAMP.search(" ".join(values))
                if match:
                    exported_at = match.group().replace("T", " ")
            continue
        if not any(values) or (values and values[0].startswith(("-", "="))):
            continue
        try:
            order, date, merchant, product, category, direction, amount, status = (
                values[index] for index in positions
            )
            if not order or order == "/":
                raise ValueError("缺少订单号")
            when = _trade_time(date, epoch)
            amount_text = amount.replace("¥", "").replace("￥", "").replace(",", "")
            amount_cents = Decimal(amount_text) * 100
            if not 0 <= amount_cents <= 2**53 - 1 or amount_cents != int(amount_cents):
                raise ValueError("无效金额")
            cents = int(amount_cents)
            transactions.append(Transaction(platform, order, when, merchant, product, category, direction, cents, status))
        except (ValueError, IndexError, DecimalException, OverflowError) as exc:
            raise ValueError(f"第 {number} 行无法读取，请检查时间、金额和订单号。") from exc
    if positions is None:
        raise ValueError("没有找到微信或支付宝交易明细的表头。")
    return Statement(platform, exported_at, transactions)
