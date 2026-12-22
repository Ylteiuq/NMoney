"""网页账务明细只补缺少的付款。个人账单保留订单状态、分类与时间的优先权。"""

from collections import defaultdict
from dataclasses import asdict

from ..models.statement import Transaction
from .rules import payment_state, refunded_cents


WEB_CATEGORY = "网页在线支付"


def _payment(rows):
    payments = [r for r in rows if r.kind == "在线支付" and r.cents < 0]
    refunds = [r for r in rows if r.kind == "交易退款" and r.cents > 0]
    if not rows[0].order or rows[0].order in ("/", "-"):
        return None, "缺少业务流水号"
    if any("分账" in r.kind for r in rows):
        return None, "含分账，请用个人账单核对实收"
    if len(payments) != 1 or len(refunds) + 1 != len(rows):
        return None, "缺少原付款" if len(rows) == len(refunds) else "收款或其他资金变动"
    pay, refund = payments[0], sum(r.cents for r in refunds)
    amount = -pay.cents
    if refund > amount or any(r.time < pay.time for r in refunds):
        return None, "退款金额或时间异常"
    if refund == amount:
        status = "已全额退款"
    elif refund:
        status = f"已退款(￥{refund // 100}.{refund % 100:02d})"
    else:
        status = "支付成功"
    return Transaction("支付宝", pay.order, pay.time, pay.merchant, pay.product,
                       WEB_CATEGORY, "支出", amount, status), status


def reconcile(repo, report, preview):
    groups = defaultdict(list)
    for index, flow in enumerate(report.flows):
        # 缺号记录各自待核对，不能按空值合并。
        key = flow.order if flow.order not in ("", "-", "/") else index
        groups[key].append(flow)

    items = []
    added = skipped = net = 0
    for rows in groups.values():
        first = rows[0]
        expense = -sum(r.cents for r in rows if r.cents < 0)
        income = sum(r.cents for r in rows if r.cents > 0)
        old = repo.order("支付宝", first.order)
        trade, reason = _payment(rows)
        action = "review"
        if trade and old is None:
            action = "add"
            added += 1
            net += expense - income
            if not preview:
                # 网页没有个人订单的快照时间。后续个人账单仍可按同一订单号补全字段。
                repo.insert_trade(dict(asdict(trade), exported_at=""))
        elif trade:
            state = payment_state(old)
            refunded = old["cents"] if state == "已退款" else refunded_cents(old["status"]) or 0
            if state in ("支出", "已退款") and old["cents"] == expense and refunded == income:
                action, reason = "skip", "账本已有相同付款"
                skipped += 1
            else:
                reason = "原单金额或状态不同，保留账本记录"
        elif old is not None:
            reason = "已有原单，" + reason
        items.append(dict(time=first.time, title=first.product or first.merchant or first.kind,
                          expense=expense, income=income, action=action, reason=reason))

    start, end = report.days[0], report.days[-1]
    ledger = repo.trades(start, end, "支付宝")
    missing = sum(r["order_id"] not in groups for r in ledger)
    web = dict(days=len(report.days), flows=len(report.flows), items=items, net=net,
               review=len(items) - added - skipped, ledger_only=missing,
               in_ledger=sum(r["source_category"] == WEB_CATEGORY for r in ledger))
    return dict(platform="支付宝", start=start, end=end, count=len(items),
                added=added, changed=0, skipped=skipped, web=web)
