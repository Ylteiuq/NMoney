"""初分服务。沿用相似支出模型，使用同一事务读取和保存分类。"""

from collections import Counter, defaultdict
from math import log2
import re
import unicodedata

from .clustering import clustered_rows, grams
from .rules import SPENDING, daily_default, evaluate, is_outflow, receipts_by_expense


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


class DailyNeighbors:
    """用人工标记训练近邻分类器。商户、商品文本和连续金额共同限定可比较的订单。"""

    def __init__(self, rows):
        self.samples = defaultdict(list)
        for row in rows:
            if row["manual_daily"] in ("yes", "no") and not row["daily_lock"] and not row["over_daily_cap"]:
                self.samples[self.key(row)].append((row["id"], *self.features(row), row["manual_daily"]))

    @staticmethod
    def key(row):
        return row["platform"], text_key(row["merchant"]), row["source_category"]

    @staticmethod
    def features(row):
        return set(grams(row["product"])), log2(max(1, row["cents"]))

    def predict(self, row):
        key = self.key(row)
        if not key[1].strip(" /") or any(word in key[2] for word in ("红包", "转账", "群收款")):
            return None, None
        tokens, price = self.features(row)
        neighbors = []
        for trade_id, other_tokens, other_price, label in self.samples.get(key, ()):
            if trade_id == row["id"]:
                continue
            union = tokens | other_tokens
            overlap = len(tokens & other_tokens) / len(union) if union else 1
            # 同样的商品可以有价格浮动。商品描述越不同，可接受的价格差就越小。
            distance = abs(price - other_price) + 2 * (1 - overlap)
            if distance <= 0.65:
                neighbors.append((distance, label))
        if len(neighbors) < 2:
            return None, None
        neighbors.sort()
        # 取最近五笔，边界上同距离的样本一起投票，以免同价订单的排序改变结论。
        cutoff = neighbors[min(4, len(neighbors) - 1)][0]
        votes = {label for distance, label in neighbors if distance <= cutoff}
        if len(votes) == 1:
            return next(iter(votes)), "peers"
        return None, "conflict"


def classify(repo, start, end, apply=False):
    cap = repo.cap()
    # 复算时从平台字段和人工标注重建用途，旧预测不能投票给新预测。
    rows = []
    existing = {}
    receipts = receipts_by_expense(repo.receipt_links())
    for tx in repo.trades("", "", ""):
        if is_outflow(tx):
            existing[tx["id"]] = (tx["initial_daily"], tx["initial_category"], tx["daily_source"])
            rows.append(evaluate(dict(tx, initial_category=None), cap, receipts.get(tx["id"], ())))
    daily_model = DailyNeighbors(rows)
    rows = [row for row in rows if (not start or row["time"][:10] >= start) and (not end or row["time"][:10] <= end)]
    groups = clustered_rows(rows)
    manual = {r["id"]: r["manual_category"] for r in rows if r["editable"] and r["manual_category"]}
    # 只让单笔标注或用户保存的商户规则为未知用途投票。
    anchors = {r["id"]: r["category"] for r in rows if r["editable"] and r["category"] in SPENDING
               and (r["manual_category"] or r["merchant_category"])}
    stats = Counter(manual_labels=len(manual), outflows=len(rows), clusters=sum(len(g) > 1 for g in groups),
                    daily_labels=0, daily_predicted_on_holdout=0, daily_correct_on_holdout=0)
    for group in groups:
        for row in group:
            i = row["id"]
            if i in manual:
                predicted = neighbor_category(row, group, manual)
                if predicted:
                    stats["predicted_on_holdout"] += 1
                    stats["correct_on_holdout"] += predicted == manual[i]
            category = row["category"]
            inferred = None
            if (category == "未知" and not row["manual_category"] and not row["merchant_category"]
                    and not any(k in row["source_category"] for k in ("转账", "红包", "群收款"))):
                inferred = neighbor_category(row, group, anchors)
                category = inferred or category
            prior_daily, prior_category, prior_source = existing[i]
            choice = daily_default(category)
            source = None
            if row["daily_lock"] or row["over_daily_cap"]:
                choice = "no"
            else:
                prediction, source = daily_model.predict(row)
                if source:
                    choice = prediction
                if row["manual_daily"] in ("yes", "no"):
                    stats["daily_labels"] += 1
                    if prediction:
                        stats["daily_predicted_on_holdout"] += 1
                        stats["daily_correct_on_holdout"] += prediction == row["manual_daily"]
            if not row["manual_daily"]:
                stats[choice or "uncertain"] += 1
            if prior_daily == "pending":
                choice = "pending"
            if apply and (choice, inferred, source) != (prior_daily, prior_category, prior_source):
                repo.set_initial_classification(i, choice, inferred, source)
    return dict(stats)
