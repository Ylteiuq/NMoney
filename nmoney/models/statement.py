"""从平台文件中读取的原始流水与账单快照。"""

from dataclasses import dataclass


MAX_FILE = 16 * 1024 * 1024


@dataclass(frozen=True)
class Transaction:
    """平台文件中的一条流水，金额以整数分表示。平台和订单号共同标识原单。"""

    platform: str
    order_id: str
    time: str
    merchant: str
    product: str
    source_category: str
    direction: str
    cents: int
    status: str


@dataclass(frozen=True)
class Statement:
    """一次导出的完整账单，exported_at 是这批流水共享的快照时间。"""

    platform: str
    exported_at: str
    transactions: list[Transaction]


@dataclass(frozen=True)
class AlipayFlow:
    """网页账务记录。同一个业务单号可能有多条收支，尚不能直接当成订单。"""

    order: str
    time: str
    kind: str
    merchant: str
    product: str
    cents: int  # 收入为正，支出为负


@dataclass(frozen=True)
class AlipayReport:
    days: list[str]
    flows: list[AlipayFlow]
