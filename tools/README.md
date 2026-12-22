# 可选的账单收件工具

没有邮箱时，直接在「导入账单」拖入 ZIP 即可。[fetch_bills.py](fetch_bills.py) 只负责将邮件附件放入本机收件目录。它不会申请导出、读取账单解压码或写入 SQLite。

## 配置独立邮箱

可选一个支持 IMAP 和客户端专用授权码的托管邮箱，给账单子域名单独设置 MX，创建如 `ledger@bills.example.com` 的独立账号。主域名已有邮箱时保留原来的 MX。配置方式可参考 [Zoho 的子域名收件说明](https://www.zoho.com/mail/help/adminconsole/add-domains.html)。选购时确认套餐支持 IMAP，主机名和授权码以所选服务商的设置为准，例如[阿里邮箱的官方 IMAP 服务器](https://help.aliyun.com/zh/document_detail/36576.html)。

在支付应用内申请个人对账明细。先从实际收到的邮件确认发件地址和附件形式。收到的是带密码的 ZIP 附件时，在项目根目录运行以下命令。示例中的邮箱、服务器和发件人均需替换，只有一个来源就只保留一个 `--sender`。

```sh
python3 -m tools.fetch_bills --host imap.example.com \
  --account ledger@bills.example.com \
  --sender wechat-export@example.net --sender alipay-export@example.net
```

按提示输入**邮箱的客户端专用授权码**。不要把授权码写在命令、代码或项目文件中。macOS 用户也可以事先在「钥匙串访问」创建通用密码项目，项目名称为 `NMoney IMAP ` 加上完整 IMAP 主机名，账号与 `--account` 完全相同，密码为专用授权码。之后运行命令时加 `--keychain`。若使用自定义账本，在命令后附上与启动服务相同的 `--db` 路径。

## 如何核对

1. 每次命令只收取一次，使用 IMAP TLS 993、[只读收件箱](https://docs.python.org/3/library/imaplib.html#imaplib.IMAP4.select)和 [BODY.PEEK](https://www.rfc-editor.org/rfc/rfc9051.html#section-6.4.5)，不标已读、不删邮件。每个来源最多查询最新 10 封大小不超过 24 MB 的候选邮件。当前只支持账号和客户端授权码登录。
2. 仅接收含单份 XLSX 或 CSV 的加密 ZIP 附件，每个 ZIP 最多 16 MB。发件地址仅作筛选，无法证明邮件真伪。请核对来源与申请时段，勿向收件邮箱转发解压码。正文链接、未加密文件和嵌套路径均跳过。
3. 新附件使用内容摘要命名，保留在待导入目录或「已导入」中的同一附件不会再次保存。若自行移动或重命名已收文件，下次可能再次收到，账本仍会按订单去重。
4. 在「导入账单」刷新本地收件箱，选择文件，输入各自的**账单解压码**，预览后确认导入。手机端申请导出和取码仍需本人操作。

无版本号的账本可参照[升级说明](../README.md#从无版本号的账本升级)使用 [migrate_v1.py](migrate_v1.py)。日常收件无需执行迁移。
