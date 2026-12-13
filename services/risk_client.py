import asyncio
import hashlib
import hmac
import json
import time
import uuid
from collections import deque
from typing import Any, Awaitable, Callable, Literal, cast

import aiohttp

from core.config import bs
from log import logger
from services.redis_client import rc

logger = logger.bind(name="RiskClient")

RiskMode = Literal["off", "shadow", "challenge_only", "enforce"]
RISK_MODES: set[str] = {"off", "shadow", "challenge_only", "enforce"}
EVENT_QUEUE_SIZE = 2000
CONNECT_TIMEOUT_SECONDS = 0.5
READ_TIMEOUT_SECONDS = 1.5
CIRCUIT_OPEN_SECONDS = 30
CIRCUIT_CONSECUTIVE_FAILURES = 5
CIRCUIT_WINDOW_SECONDS = 30
CIRCUIT_MIN_SAMPLES = 10
CIRCUIT_MAX_ERROR_RATE = 0.3
SIGNATURE_SKEW_MS = 30_000
NONCE_TTL_SECONDS = 60


def now_ms() -> int:
    return int(time.time() * 1000)


def normalize_risk_mode(value: str | None) -> RiskMode:
    if value in RISK_MODES:
        return cast(RiskMode, value)
    return "off"


def global_risk_mode() -> RiskMode:
    return normalize_risk_mode(bs.risk_mode)


def canonical_string(method: str, path: str, timestamp: str, nonce: str, body: bytes) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_hash}"


def sign_request(
    method: str,
    path: str,
    body: bytes,
    *,
    secret: str,
    bot_id: str,
    key_version: str,
) -> dict[str, str]:
    timestamp = str(now_ms())
    nonce = str(uuid.uuid4())
    canonical = canonical_string(method, path, timestamp, nonce, body)
    signature = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "X-Bot-Id": bot_id,
        "X-Key-Version": key_version,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature,
    }


async def verify_signed_request(
    method: str,
    path: str,
    headers: Any,
    body: bytes,
    *,
    secret: str,
    key_version: str,
    nonce_prefix: str,
) -> tuple[bool, str]:
    timestamp = headers.get("X-Timestamp", "")
    nonce = headers.get("X-Nonce", "")
    signature = headers.get("X-Signature", "")
    request_key_version = headers.get("X-Key-Version", "")
    if not timestamp or not nonce or not signature:
        return False, "missing_signature_headers"
    if request_key_version != key_version:
        return False, "key_version_mismatch"
    try:
        timestamp_ms = int(timestamp)
    except ValueError:
        return False, "invalid_timestamp"
    if abs(now_ms() - timestamp_ms) > SIGNATURE_SKEW_MS:
        return False, "timestamp_out_of_range"

    canonical = canonical_string(method, path, timestamp, nonce, body)
    expected = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        return False, "signature_mismatch"

    nonce_key = f"risk:nonce:{nonce_prefix}:{nonce}"
    stored = await rc.set(nonce_key, "1", ex=NONCE_TTL_SECONDS, nx=True)
    if not stored:
        return False, "nonce_reused"
    return True, "ok"


class RiskClient:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(
            maxsize=EVENT_QUEUE_SIZE
        )
        self._worker: asyncio.Task[None] | None = None
        self._health_worker: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._service_reachable = False
        self._results: deque[tuple[float, bool]] = deque()
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._circuit_open_logged = False
        self._unavailable_handler: Callable[[], Awaitable[None]] | None = None


    def set_unavailable_handler(
        self, handler: Callable[[], Awaitable[None]] | None
    ) -> None:
        self._unavailable_handler = handler

    @property
    def configured(self) -> bool:
        return bool(bs.risk_api_url and bs.risk_api_secret)

    @property
    def available(self) -> bool:
        return self.configured and self._service_reachable and not self._circuit_open()

    async def start(self) -> None:
        if not self.configured or self._worker:
            return
        if bs.risk_api_url and bs.risk_api_url.lower().startswith("http://"):
            logger.warning(
                "RISK_API_URL 使用明文 HTTP, 上报的用户/群标识对链路观察者可见, "
                "仅在可信内网/容器网络中可接受, 公网请改用 HTTPS"
            )
        timeout = aiohttp.ClientTimeout(
            total=READ_TIMEOUT_SECONDS + CONNECT_TIMEOUT_SECONDS,
            connect=CONNECT_TIMEOUT_SECONDS,
            sock_read=READ_TIMEOUT_SECONDS,
        )
        self._session = aiohttp.ClientSession(timeout=timeout)
        self._service_reachable = await self._probe_health()
        if not self._service_reachable:
            logger.warning("风控服务启动健康检查不可用, 新验证将先回退到本地模式")
        self._worker = asyncio.create_task(self._run_worker())
        self._health_worker = asyncio.create_task(self._run_health_worker())
        logger.info("风控事件上报 worker 已启动")

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        if self._health_worker:
            self._health_worker.cancel()
            await asyncio.gather(self._health_worker, return_exceptions=True)
            self._health_worker = None
        if self._session:
            await self._session.close()
            self._session = None

    async def emit(
        self,
        event: str,
        *,
        rid: str,
        user_id: int,
        chat_id: int,
        ts_ms: int | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        if not self.configured or global_risk_mode() == "off":
            return
        payload: dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "event": event,
            "rid": rid,
            "user_id": user_id,
            "chat_id": chat_id,
            "ts_ms": ts_ms or now_ms(),
        }
        if meta:
            payload["meta"] = meta
        self._enqueue("/v1/events", payload)

    async def feedback(
        self,
        label: Literal["spam_confirmed", "false_positive"],
        *,
        user_id: int,
        chat_id: int,
        actor_type: str,
        actor_id: int | None = None,
        rid: str | None = None,
    ) -> None:
        if not self.configured or global_risk_mode() == "off":
            return
        payload: dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "label": label,
            "user_id": user_id,
            "chat_id": chat_id,
            "ts_ms": now_ms(),
            "actor_type": actor_type,
        }
        if actor_id is not None:
            payload["actor_id"] = actor_id
        if rid:
            payload["rid"] = rid
        self._enqueue("/v1/feedback", payload)

    def _enqueue(self, path: str, payload: dict[str, Any]) -> None:
        item = (path, payload)
        try:
            self._queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        try:
            self._queue.get_nowait()
            self._queue.task_done()
        except asyncio.QueueEmpty:
            pass
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.warning("风控事件队列已满, 丢弃事件")

    def _circuit_open(self) -> bool:
        return time.monotonic() < self._open_until

    def _record_result(self, ok: bool) -> None:
        was_available = self.available
        now = time.monotonic()
        self._results.append((now, ok))
        while self._results and now - self._results[0][0] > CIRCUIT_WINDOW_SECONDS:
            self._results.popleft()
        self._consecutive_failures = 0 if ok else self._consecutive_failures + 1

        samples = len(self._results)
        errors = sum(not success for _, success in self._results)
        error_rate = errors / samples if samples else 0
        should_open = self._consecutive_failures >= CIRCUIT_CONSECUTIVE_FAILURES or (
            samples >= CIRCUIT_MIN_SAMPLES and error_rate > CIRCUIT_MAX_ERROR_RATE
        )
        if should_open:
            self._open_until = now + CIRCUIT_OPEN_SECONDS
            self._results.clear()
            self._consecutive_failures = 0
            if not self._circuit_open_logged:
                logger.warning("风控事件上报熔断已开启 30s")
                self._circuit_open_logged = True
            if was_available and self._unavailable_handler:
                asyncio.create_task(self._notify_unavailable())
        elif ok and not self._circuit_open():
            self._circuit_open_logged = False


    async def _probe_health(self) -> bool:
        if not self._session or not bs.risk_api_url:
            return False
        base = bs.risk_api_url.rstrip("/")
        try:
            async with self._session.get(base + "/v1/health") as resp:
                if resp.status != 200:
                    return False
            async with self._session.get(base + "/") as resp:
                return resp.status == 200
        except Exception:
            return False

    async def _notify_unavailable(self) -> None:
        if not self._unavailable_handler:
            return
        try:
            await self._unavailable_handler()
        except Exception:
            logger.exception("风控不可用后的本地验证回退处理失败")

    async def _run_health_worker(self) -> None:
        while True:
            reachable = await self._probe_health()
            if reachable != self._service_reachable:
                message = "风控服务健康状态变化: " + (
                    "可用" if reachable else "不可用, 新验证将回退到本地模式"
                )
                if reachable:
                    logger.info(message)
                else:
                    logger.warning(message)
                self._service_reachable = reachable
                if not reachable and self._unavailable_handler:
                    asyncio.create_task(self._notify_unavailable())
            await asyncio.sleep(10)

    async def _post_once(self, path: str, payload: dict[str, Any]) -> bool:
        if not self._session or not bs.risk_api_url or not bs.risk_api_secret:
            return False
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        headers = sign_request(
            "POST",
            path,
            body,
            secret=bs.risk_api_secret,
            bot_id=bs.risk_bot_id,
            key_version=bs.risk_key_version,
        )
        headers["Content-Type"] = "application/json; charset=utf-8"
        url = bs.risk_api_url.rstrip("/") + path
        try:
            async with self._session.post(url, data=body, headers=headers) as resp:
                if resp.status in {200, 202}:
                    return True
                logger.warning(f"风控事件上报失败: status={resp.status} | path={path}")
        except Exception as e:
            logger.opt(exception=e).warning(f"风控事件上报异常: path={path}")
        return False

    async def _deliver(self, path: str, payload: dict[str, Any]) -> None:
        if self._circuit_open():
            return
        for attempt in range(2):
            ok = await self._post_once(path, payload)
            self._record_result(ok)
            if ok:
                return
            if self._circuit_open():
                return
            if attempt == 0:
                await asyncio.sleep(0.2)

    async def _run_worker(self) -> None:
        while True:
            path, payload = await self._queue.get()
            try:
                await self._deliver(path, payload)
            except Exception:
                logger.exception("风控事件 worker 异常")
            finally:
                self._queue.task_done()


risk_client = RiskClient()
