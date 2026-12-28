"""FastAPI 可观测性测试（不依赖 pytest，也不需要启动完整后端）。

用法：
    .venv\\Scripts\\python.exe Test\\observability_test.py

覆盖：请求 ID 回传/生成、访问日志字段、慢请求告警、/metrics 指标、
/api/health 与 /metrics 的常规访问日志跳过、404/500 访问日志。
"""

import asyncio
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.observability import install_observability

passed = 0
failed = 0


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f"  -> {detail}" if detail and not ok else ""))
    if ok:
        passed += 1
    else:
        failed += 1


def messages(handler: ListHandler) -> list[str]:
    return [record.getMessage() for record in handler.records]


def main() -> int:
    access_logger = logging.getLogger("backend.access")
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False
    handler = ListHandler()
    access_logger.addHandler(handler)

    app = FastAPI()
    install_observability(app, slow_request_ms=30)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/echo")
    async def echo():
        return {"ok": True}

    @app.get("/api/slow")
    async def slow():
        await asyncio.sleep(0.08)
        return {"slow": True}

    @app.get("/api/boom")
    async def boom():
        raise RuntimeError("boom")

    handler.records.clear()

    with TestClient(app, raise_server_exceptions=False) as client:
        # 1. 请求 ID 回传 + 访问日志字段 + 耗时响应头
        resp = client.get("/api/echo", headers={"X-Request-ID": "test-123"})
        check("正常请求 200", resp.status_code == 200, resp.text[:200])
        check("X-Request-ID 原样回传", resp.headers.get("X-Request-ID") == "test-123", str(resp.headers))
        check("X-Process-Time-Ms 存在", resp.headers.get("X-Process-Time-Ms") is not None, str(resp.headers))
        access = messages(handler)
        check(
            "访问日志含完整字段",
            any(
                "request_id=test-123" in msg
                and "method=GET" in msg
                and "path=/api/echo" in msg
                and "status=200" in msg
                and "duration_ms=" in msg
                for msg in access
            ),
            "\n".join(access),
        )

        # 2. 非法请求 ID 时重新生成
        resp = client.get("/api/echo", headers={"X-Request-ID": "bad id!!"})
        generated = resp.headers.get("X-Request-ID", "")
        check("非法请求 ID 被替换", resp.status_code == 200 and generated != "bad id!!", generated)
        check("生成的请求 ID 非空", len(generated) > 0, generated)

        # 3. 慢请求告警
        handler.records.clear()
        resp = client.get("/api/slow")
        access = messages(handler)
        check("慢请求 200", resp.status_code == 200, resp.text[:200])
        check(
            "慢请求输出 slow_request 告警",
            any("slow_request" in msg and "threshold_ms=30" in msg for msg in access),
            "\n".join(access),
        )

        # 4. 健康检查不刷访问日志
        handler.records.clear()
        resp = client.get("/api/health")
        check("健康检查 200", resp.status_code == 200, resp.text[:200])
        check("健康检查无常规访问日志", not handler.records, "\n".join(messages(handler)))

        # 5. /metrics 暴露 Prometheus 指标，且不刷访问日志
        handler.records.clear()
        resp = client.get("/metrics")
        body = resp.text
        check("/metrics 200", resp.status_code == 200, body[:200])
        check("/metrics 含请求计数", "http_requests_total" in body, body[:500])
        check("/metrics 含延迟直方图", "http_request_duration_seconds" in body, body[:500])
        check("/metrics 含并发请求", "http_requests_inprogress" in body, body[:500])
        check("/metrics 不刷访问日志", not handler.records, "\n".join(messages(handler)))

        # 6. 404 也记录访问日志
        handler.records.clear()
        resp = client.get("/api/not-found")
        check("未路由 404", resp.status_code == 404, resp.text[:200])
        check(
            "404 访问日志",
            any("status=404" in msg and "path=/api/not-found" in msg for msg in messages(handler)),
            "\n".join(messages(handler)),
        )

        # 7. 未处理异常 500 也记录访问日志
        handler.records.clear()
        resp = client.get("/api/boom")
        check("未处理异常 500", resp.status_code == 500, resp.text[:200])
        check(
            "500 访问日志",
            any("status=500" in msg and "path=/api/boom" in msg for msg in messages(handler)),
            "\n".join(messages(handler)),
        )

    access_logger.removeHandler(handler)
    print("=" * 50)
    print(f"结果：{passed} 通过，{failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
