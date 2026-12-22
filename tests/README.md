# 运行测试

从项目根目录执行下面的命令。Python 测试会在临时目录建账本，测试中的微信、支付宝文件由样例数据构造。

```sh
python3 -m unittest discover -s tests -v
```

| 文件 | 验证范围 |
| --- | --- |
| [test_database.py](test_database.py) | 检查常规启动只读、拒绝未知版本，以及无版本号账本升级时的备份、手工选择优先级、分类归并、事务回滚和重复执行保护。 |
| [test_http.py](test_http.py) | 用 WSGI 环境直接调用 `app.application`。核对 Host、路由和写请求头的先后顺序，校验状态码、响应类型、正文长度及静态资源。另用两条本地套接字验证一个标签页的空闲连接不会阻塞另一个请求。 |
| [test_ledger.py](test_ledger.py) | 用临时 SQLite 账本跑加密 ZIP、只读预览、收件归档和标注请求，覆盖重复导入、退款、回滚、跨月 AA、理财买入、上限例外、手动日常选择和模型初分。加密样本由 zip 或 macOS 的 bsdtar 构造，缺少工具时跳过对应测试。 |
| [test_mail.py](test_mail.py) | 模拟 IMAP、钥匙串和 MIME 附件，核对只读选项、来源、重复收取和归档。不会联网或读取实际凭据。 |
| [test_alipay_web.py](test_alipay_web.py) | 模拟 GBK 文件名、多日 ZIP、无流水日、退款、分账、汇总不符、重复补记、个人账单补全及下载文件替换。 |
| [test_clustering.py](test_clustering.py) | 调用后端的 `clustered_rows`，检查相似交易成组、无文本交易独立、过滤非支出、输入倒序仍能得到相同分组。 |

如果某笔交易合计不对，先看 [test_ledger.py](test_ledger.py) 中相应的用例，它同时给出了原始账单行、写入操作和最终金额。若变更影响拒绝请求的顺序，可用 `python3 -m unittest discover -s tests -p test_http.py -v` 单独运行 HTTP 测试。
