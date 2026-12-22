"""所有 HTTP 入口仅在这里注册一次，按方法和路径精确匹配。"""

from functools import partial

from ..controllers.ledger import static_file
from .response import Response
from .middleware import api_middleware


def build_router(controller, web_root):
    api = {
        ("GET", "/api/ping"): controller.ping,
        ("GET", "/api/ledger"): controller.ledger,
        ("GET", "/api/aa-options"): controller.receipt_options,
        ("GET", "/api/inbox"): controller.pending_files,
        ("POST", "/api/import"): controller.import_statement,
        ("POST", "/api/import/preview"): partial(controller.import_statement, preview=True),
        ("POST", "/api/annotate"): controller.annotate,
        ("POST", "/api/aa"): controller.link_receipt,
        ("POST", "/api/cap"): controller.set_cap,
        ("POST", "/api/daily"): controller.mark_daily,
        ("POST", "/api/loans/settle"): controller.settle_loan,
        ("POST", "/api/budget/base"): controller.set_allowance,
        ("POST", "/api/budget/lending"): controller.set_budget_lending,
        ("POST", "/api/budget/supplement"): controller.supplement,
        ("POST", "/api/budget/income"): controller.classify_income,
    }
    # 只给已注册的 API 包这一层。无匹配路由直接返回 404，静态文件也无需读取请求体。
    routes = {route: api_middleware(handler) for route, handler in api.items()}
    routes.update({
        ("GET", "/"): partial(static_file, file=web_root / "index.html", mime="text/html"),
        ("GET", "/style.css"): partial(static_file, file=web_root / "style.css", mime="text/css"),
        ("GET", "/app.js"): partial(static_file, file=web_root / "app.js", mime="text/javascript"),
        ("GET", "/imports.js"): partial(static_file, file=web_root / "imports.js", mime="text/javascript"),
        ("GET", "/favicon.svg"): partial(static_file, file=web_root / "favicon.svg", mime="image/svg+xml"),
    })

    def dispatch(request):
        handler = routes.get((request.method, request.path))
        if handler is None:
            return Response.json({}, "404 Not Found")
        return handler(request)
    return dispatch
