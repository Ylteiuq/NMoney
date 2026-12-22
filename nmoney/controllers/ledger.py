"""将 HTTP 参数交给账本服务，并构造前端约定的响应。"""

from ..http.response import Response
from ..infrastructure.statements import parse_statement
from ..models.statement import AlipayReport


def static_file(request, *, file, mime):
    return Response(file.read_bytes(), mime)


class LedgerController:
    def __init__(self, service, inbox):
        self.service = service
        self.inbox = inbox

    def ping(self, request):
        return Response.json({"app": "NMoney", "database": self.service.database_file()})

    def ledger(self, request):
        query = request.query
        ledger = self.service.dashboard(query.get("start", ""), query.get("end", ""), query.get("platform", ""),
                                       query.get("budget_month", ""))
        return Response.json(ledger)

    def receipt_options(self, request):
        receipt_id = int(request.query["receipt_id"])
        return Response.json(self.service.receipt_options(receipt_id))

    def pending_files(self, request):
        result = {"directory": str(self.inbox.directory), "files": []}
        try:
            result["files"] = [{"id": key, "name": path.name} for key, path in self.inbox.pending().items()]
        except OSError:
            result["error"] = "无法读取本地收件目录，请检查目录权限。"
        if request.query.get("downloads") == "1":
            try:
                result["downloads"] = self.inbox.download_choices()
            except OSError:
                result["downloads"] = []
                result["download_error"] = "无法读取下载目录，可以直接拖入 ZIP。"
        return Response.json(result)

    def import_statement(self, request, *, preview=False):
        file_id = request.query.get("inbox")
        download = request.query.get("download")
        filename, data = request.query.get("filename", ""), request.body
        if file_id or download:
            if data or filename or (file_id and download):
                raise ValueError("请选择一种账单来源。")
            try:
                filename, data = "statement.zip", self.inbox.read(download or file_id, download=bool(download))
            except OSError:
                raise ValueError("无法读取本地账单，请刷新后重试。") from None
        statement = parse_statement(filename, data, request.archive_code)
        if download and not isinstance(statement, AlipayReport):
            raise ValueError("下载的文件与支付宝网页账单格式不符。")
        counts = self.service.import_statement(statement, preview=preview)
        if file_id and not preview and counts.get("web", {}).get("review"):
            counts["warning"] = "含待核对的业务，原包保留在收件箱。"
        elif file_id and not preview:
            try:
                self.inbox.archive(file_id)
            except OSError:
                counts["warning"] = "已完成导入，原压缩包未能归档。"
        return Response.json(dict(preview=preview, **counts))

    def annotate(self, request):
        data = request.json()
        self.service.annotate(data["id"], data["category"], data["note"], data["rule"])
        return Response.json({"ok": True})

    def link_receipt(self, request):
        data = request.json()
        self.service.link_receipt(data["receipt_id"], data["expense_id"])
        return Response.json({"ok": True})

    def set_cap(self, request):
        self.service.set_cap(request.json()["cents"])
        return Response.json({"ok": True})

    def mark_daily(self, request):
        data = request.json()
        changed = self.service.mark_daily(data["ids"], data["choice"], data.get("pending_only", False))
        return Response.json({"changed": changed})

    def set_allowance(self, request):
        data = request.json()
        self.service.set_allowance(data["month"], data["cents"])
        return Response.json({"ok": True})

    def set_budget_lending(self, request):
        self.service.set_budget_lending(request.json()["value"])
        return Response.json({"ok": True})

    def supplement(self, request):
        data = request.json()
        self.service.supplement(data["month"], data["id"], data.get("label"), data["cents"])
        return Response.json({"ok": True})

    def classify_income(self, request):
        data = request.json()
        self.service.classify_income(data["id"], data["kind"], data.get("supplement_id"), data.get("loan_id"))
        return Response.json({"ok": True})

    def settle_loan(self, request):
        data = request.json()
        self.service.settle_loan(data["loan_id"], data["closed"])
        return Response.json({"ok": True})
