# 账本 HTTP 接口

[ledger.py](ledger.py) 中的 `LedgerController` 将查询字符串、JSON 或上传的文件正文转换为服务参数，并构建响应。比如 `receipt_options` 把查询字符串中的 `receipt_id` 转成整数，回款能否抵扣则由 [服务层](../services/README.md) 判断。下表的 ID 除补记编号外均为本地 `trades.id`。金额单位均为分。

| 方法与路径 | 输入 | 成功响应 |
| --- | --- | --- |
| `GET /api/ping` | 无 | `app` 和当前账本的 `database` 路径 |
| `GET /api/ledger` | 可选查询参数 `start`、`end`（含首尾日期）、`platform` | `rows` 流水、`cap` 上限、`choices` 用途选项、可选月份及各项汇总。指定 `budget_month=YYYY-MM` 同时返回不受平台筛选影响的整月 `budget` |
| `GET /api/aa-options` | 查询参数 `receipt_id` | 可关联付款的数组，按与回款的时间差排序 |
| `GET /api/inbox` | 可选 `downloads=1` | `directory` 为本地收件目录，`files` 列出待选 ZIP 的 `id` 和 `name`。请求最近下载时，`downloads` 最多返回 3 份支付宝网页账单，文件名隐藏账号 |
| `POST /api/import/preview` | 与正式导入相同 | `preview=true`、`platform`、`count`、首末交易日 `start` 与 `end`，以及预计新增 `added`、更新 `changed`、跳过 `skipped` 的笔数 |
| `POST /api/import` | 查询参数 `filename` 配合 ZIP、XLSX 或 CSV 原始字节，或 `inbox`、`download` 之一的文件 ID 配合空正文 | 返回相同统计及 `preview=false`。账本已提交但原件未能归档时附加 `warning` |
| `POST /api/annotate` | `id`、`category`、`note`、`rule`（`keep`、`set`、`remove`） | `{"ok": true}` |
| `POST /api/aa` | `receipt_id`、`expense_id`，后者传 `null` 可解除关联 | `{"ok": true}` |
| `POST /api/cap` | `cents`，非负整数。例如 `10000` 表示 100 元 | `{"ok": true}` |
| `POST /api/daily` | `ids` 为流水 ID 数组，`choice` 取 `"yes"`（含超限时手动计入）、`"no"` 或 `null`（标记待确认）。可选布尔值 `pending_only` 限定只改待确认记录 | `{"changed": n}`，其中 `n` 是实际变化的笔数 |
| `POST /api/budget/base` | `month`、`cents`，修改一个自然月的基础生活费 | `{"ok": true}` |
| `POST /api/budget/lending` | `value` 为 1 或 0，选择是否将借款往来纳入余额 | `{"ok": true}` |
| `POST /api/budget/supplement` | `id` 为客户端补记编号，`month`、`label`、`cents`。撤销时金额传 null | `{"ok": true}` |
| `POST /api/budget/income` | 流水 `id`、`kind`（auto、base、extra、repayment、ignore、matched、split）。匹配补记时需要 `supplement_id`，归还借款时必须传 `loan_id` | `{"ok": true}` |
| `POST /api/loans/settle` | 借出流水 `loan_id` 和布尔值 `closed`，结清或重新打开 | `{"ok": true}` |

POST 均需 `X-NMoney: 1` 请求头。除文件导入外，POST 正文均为 JSON。流水中的 `manual_daily` 是数据库里的人工选择，`daily_choice` 是本次计算后的有效归属，未确定时为 `null`。

支付宝网页账单按业务单号统计 `count`，额外返回 `web`。其中 `flows` 是资金流水数，`net` 是本次新增付款扣除退款后的金额，`review` 是待核对数，`items` 是逐单判断。`ledger_only` 是同期未在文件中匹配到的账本订单数，`in_ledger` 是同期已由网页补入、尚未由个人明细补全的订单数。

加密 ZIP 的解压码经 `encodeURIComponent` 后单独放入 `X-NMoney-Zip-Code` 请求头。URL 不携带解压码。上传只需要扩展名，可用 `filename=statement.zip`。本地收件接口仅接受本次列出的文件 ID，文件替换后须重新选择。

同文件里的 `static_file` 接收路由已选好的文件路径和 MIME 类型。所有 URL 在 [router.py](../http/router.py) 注册。
