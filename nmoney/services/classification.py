"""初分服务。沿用相似支出模型，使用同一事务读取和保存分类。"""

from collections import Counter
import re
import unicodedata

from .clustering import clustered_rows
from .rules import SPENDING, evaluate, guess_category, is_outflow


def text_key(value):
    return re.sub(r"\d{4,}", "#", unicodedata.normalize("NFKC", value).strip().casefold())


def neighbor_category(target, group, labels):
    """隐去目标自身。先看同商户、同商品描述、同价位的订单，再看整组的一致性。"""
    peers = [r for r in group if r["id"] != target["id"] and labels.get(r["id"])]
    exact = [r for r in peers if r["merchant"] == target["merchant"] and r["cents"] == target["cents"]
             and text_key(r["product"]) == text_key(target["product"])]
    evidence = exact if len(exact) >= 2 and target["merchant"].strip(" /") else peers
    votes = {labels[r["id"]] for r in evidence}
    if len(evidence) >= 2 and len(votes) == 1:
        category = next(iter(votes))
        if category in SPENDING:
            return category
    return None


def classify(repo, start, end, apply=False):
    cap = repo.cap()
    rows = [evaluate(tx, cap) for tx in repo.trades(start, end, "") if is_outflow(tx)]
    groups = clustered_rows(rows)
    manual = {r["id"]: r["manual_category"] for r in rows if r["editable"] and r["manual_category"]}
    # 只让单笔标注或用户保存的商户规则为未知用途投票。
    anchors = {r["id"]: r["category"] for r in rows if r["editable"] and r["category"] in SPENDING
               and (r["manual_category"] or r["merchant_category"])}
    stats = Counter(manual_labels=len(manual), outflows=len(rows), clusters=sum(len(g) > 1 for g in groups))
    for group in groups:
        for row in group:
            i = row["id"]
            if i in manual:
                predicted = neighbor_category(row, group, manual)
                if predicted:
                    stats["predicted_on_holdout"] += 1
                    stats["correct_on_holdout"] += predicted == manual[i]
            inferred = None
            if (row["editable"] and not row["manual_category"] and not row["merchant_category"]
                    and guess_category(row) == "未知"
                    and not any(k in row["source_category"] for k in ("转账", "红包", "群收款"))):
                inferred = neighbor_category(row, group, anchors)
            if not row["manual_daily"]:
                stats[row["daily_choice"] or "uncertain"] += 1
            if apply and inferred != row["initial_category"]:
                repo.set_initial_category(i, inferred)
    return dict(stats)
