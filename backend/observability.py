"""FastAPI 可观测性：请求 ID、结构化访问日志、慢请求告警与 Prometheus 指标。

- 每个请求读取/生成 ``X-Request-ID``，写入 ``request.state`` 并回写响应头；
- 访问日志输出 ``request_id/method/path/status/duration_ms/client``；
- 超过 ``SLOW_REQUEST_MS`` 时额外输出 ``slow_request`` 告警；
- ``/metrics`` 暴露请求计数、延迟直方图、并发请求与进程指标；
- ``/api/health`` 与 ``/metrics`` 的常规访问日志跳过，避免巡检刷屏（慢请求仍记录）。
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Iterable

from fastapi import FastAPI, Request
from prometheus_fastapi_instrumentator import Instrumentator
from starlette.middleware.base import BaseHTTPMiddleware

from agent.core.config import SLOW_REQUEST_MS

logger = logging.getLogger("backend.access")

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SKIP_ACCESS_LOG_PATHS = frozenset({"/api/health", "/metrics"})


class RequestObservabilityMiddleware(BaseHTTPMiddleware):
    """请求级日志与耗时统计中间件。"""

    def __init__(
        self,
        app,
        slow_request_ms: float = SLOW_REQUEST_MS,
        skip_access_log_paths: Iterable[str] = _SKIP_ACCESS_LOG_PATHS,
    ) -> None:
        super().__init__(app)
        self.slow_request_ms = max(0.0, float(slow_request_ms))
        self.skip_access_log_paths = frozenset(skip_access_log_paths)

    async def dispatch(self, request: Request, call_next):
        request_id = self._get_request_id(request)
        request.state.request_id = request_id
        started_at = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception:
            # 未处理异常交给上层异常处理器生成 500，这里先留下访问日志。
            self._log_access(request, request_id, 500, started_at)
            raise

        duration_ms = (time.perf_counter() - started_at) * 1000
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Process-Time-Ms"] = f"{duration_ms:.2f}"
        self._log_access(request, request_id, response.status_code, started_at, duration_ms)
        return response

    @staticmethod
    def _get_request_id(request: Request) -> str:
        incoming = (request.headers.get("X-Request-ID") or "").strip()
        if incoming and _REQUEST_ID_PATTERN.fullmatch(incoming):
            return incoming
        return uuid.uuid4().hex

    def _log_access(
        self,
        request: Request,
        request_id: str,
        status_code: int,
        started_at: float,
        duration_ms: float | None = None,
    ) -> None:
        if duration_ms is None:
            duration_ms = (time.perf_counter() - started_at) * 1000

        path = request.url.path
        is_slow = duration_ms >= self.slow_request_ms
        if path in self.skip_access_log_paths and not is_slow:
            return

        client = request.client.host if request.client else "-"
        logger.info(
            "request_id=%s method=%s path=%s status=%s duration_ms=%.2f client=%s",
            request_id,
            request.method,
            path,
            status_code,
            duration_ms,
            client,
        )
        if is_slow:
            logger.warning(
                "slow_request request_id=%s method=%s path=%s status=%s "
                "duration_ms=%.2f threshold_ms=%.2f client=%s",
                request_id,
                request.method,
                path,
                status_code,
                duration_ms,
                self.slow_request_ms,
                client,
            )


def install_observability(
    app: FastAPI,
    *,
    slow_request_ms: float | None = None,
    skip_access_log_paths: Iterable[str] = _SKIP_ACCESS_LOG_PATHS,
) -> None:
    """为 FastAPI 应用安装请求日志中间件与 Prometheus ``/metrics``。"""
    threshold = SLOW_REQUEST_MS if slow_request_ms is None else slow_request_ms

    instrumentator = Instrumentator(
        should_group_status_codes=False,
        should_instrument_requests_inprogress=True,
    )
    instrumentator.instrument(app).expose(
        app, endpoint="/metrics", include_in_schema=False
    )
    app.add_middleware(
        RequestObservabilityMiddleware,
        slow_request_ms=threshold,
        skip_access_log_paths=skip_access_log_paths,
    )
    logger.info(
        "可观测性已启用：endpoint=/metrics slow_request_ms=%.0f", threshold
    )
