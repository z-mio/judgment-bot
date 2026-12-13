import hashlib
import hmac
import ipaddress
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web

from log import logger
from services.risk_client import verify_signed_request

logger = logger.bind(name="VerifyWeb")

TURNSTILE_SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
INIT_DATA_MAX_AGE_SECONDS = 210
VALIDATOR_ID_LEN = 8
RID_LEN = 11
VERIFY_HTML_PATH = Path(__file__).resolve().parent.parent / "web" / "verify.html"
SITE_KEY_PLACEHOLDER = "__TURNSTILE_SITE_KEY__"


@dataclass(slots=True)
class TelegramInitData:
    user_id: int
    validator_id: str | None
    rid: str | None
    auth_date: int


@dataclass(slots=True)
class SessionCheckResult:
    ok: bool
    code: str
    chat_name: str = ""
    remaining_seconds: int = 0


@dataclass(slots=True)
class VerifyPassResult:
    ok: bool
    code: str
    chat_name: str = ""


SessionCheckHandler = Callable[[str, str, int, bool], Awaitable[SessionCheckResult]]
VerifyPassHandler = Callable[[str, str, int], Awaitable[VerifyPassResult]]
RiskDecisionHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def parse_start_param(start_param: str) -> tuple[str, str] | None:
    if len(start_param) < VALIDATOR_ID_LEN + RID_LEN:
        return None
    validator_id = start_param[:VALIDATOR_ID_LEN]
    rid = start_param[VALIDATOR_ID_LEN : VALIDATOR_ID_LEN + RID_LEN]
    if not all(c in "0123456789abcdef" for c in validator_id):
        return None
    return validator_id, rid


def validate_init_data(
    init_data: str,
    bot_token: str,
    *,
    now: float | None = None,
    max_age: int = INIT_DATA_MAX_AGE_SECONDS,
) -> TelegramInitData | None:
    if not init_data or not bot_token:
        return None

    pairs = parse_qsl(init_data, keep_blank_values=True)
    if not pairs:
        return None

    received_hash = ""
    check_pairs: list[tuple[str, str]] = []
    params: dict[str, str] = {}
    for key, value in pairs:
        params[key] = value
        if key == "hash":
            received_hash = value
        else:
            check_pairs.append((key, value))

    if not received_hash:
        return None

    check_pairs.sort(key=lambda kv: kv[0])
    data_check_string = "\n".join(f"{k}={v}" for k, v in check_pairs)
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        return None

    try:
        auth_date = int(params.get("auth_date", ""))
    except ValueError:
        return None

    current_time = time.time() if now is None else now
    if abs(current_time - auth_date) > max_age:
        return None

    try:
        user_raw = json.loads(params.get("user", ""))
        user_id = int(user_raw["id"])
    except (ValueError, KeyError, TypeError):
        return None

    start_param = params.get("start_param", "")
    if not start_param:
        return TelegramInitData(
            user_id=user_id,
            validator_id=None,
            rid=None,
            auth_date=auth_date,
        )

    parsed = parse_start_param(start_param)
    if not parsed:
        return None
    validator_id, rid = parsed
    return TelegramInitData(
        user_id=user_id,
        validator_id=validator_id,
        rid=rid,
        auth_date=auth_date,
    )


def _parse_ip(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw.strip()))
    except ValueError:
        return None


def _is_trusted_proxy(remote: str | None) -> bool:
    if not remote:
        return False
    try:
        addr = ipaddress.ip_address(remote.strip())
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def extract_client_ip(request: web.Request) -> str | None:
    remote_ip = _parse_ip(request.remote)
    if not _is_trusted_proxy(remote_ip):
        return remote_ip

    cf_ip = _parse_ip(request.headers.get("CF-Connecting-IP"))
    if cf_ip:
        return cf_ip

    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        for part in reversed(xff.split(",")):
            ip = _parse_ip(part)
            if ip:
                return ip
    return remote_ip


async def verify_turnstile_token(
    http_session: aiohttp.ClientSession,
    secret_key: str,
    token: str,
    *,
    remote_ip: str | None = None,
    expected_hostname: str | None = None,
) -> tuple[bool, list[str]]:
    payload: dict[str, str] = {
        "secret": secret_key,
        "response": token,
    }
    if remote_ip:
        payload["remoteip"] = remote_ip

    try:
        async with http_session.post(
            TURNSTILE_SITEVERIFY_URL,
            data=payload,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            data = await resp.json(content_type=None)
    except Exception:
        logger.exception("调用 Cloudflare Turnstile siteverify 失败")
        return False, ["siteverify-network-error"]

    if not isinstance(data, dict):
        return False, ["invalid-response"]

    error_codes = [str(c) for c in data.get("error-codes", [])]
    if not data.get("success"):
        return False, error_codes or ["verification-failed"]

    if expected_hostname and data.get("hostname") != expected_hostname:
        logger.warning(
            f"Turnstile hostname 不匹配: got={data.get('hostname')} | "
            f"expected={expected_hostname}"
        )
        return False, ["hostname-mismatch"]

    return True, []


def render_verify_html(site_key: str) -> str:
    template = VERIFY_HTML_PATH.read_text(encoding="utf-8")
    return template.replace(SITE_KEY_PLACEHOLDER, json.dumps(site_key), 1)


class VerifyWebServer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        bot_token: str,
        site_key: str,
        secret_key: str,
        expected_hostname: str | None,
        on_check_session: SessionCheckHandler,
        on_verify_pass: VerifyPassHandler,
        on_risk_decision: RiskDecisionHandler | None = None,
        risk_api_secret: str | None = None,
        risk_key_version: str = "v1",
    ) -> None:
        self._host = host
        self._port = port
        self._bot_token = bot_token
        self._site_key = site_key
        self._secret_key = secret_key
        self._expected_hostname = expected_hostname
        self._on_check_session = on_check_session
        self._on_verify_pass = on_verify_pass
        self._on_risk_decision = on_risk_decision
        self._risk_api_secret = risk_api_secret
        self._risk_key_version = risk_key_version
        self._html = render_verify_html(site_key)
        self._runner: web.AppRunner | None = None
        self._http_session: aiohttp.ClientSession | None = None

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/healthz", self._handle_healthz)
        app.router.add_get("/", self._handle_index)
        app.router.add_post("/api/session", self._handle_session)
        app.router.add_post("/api/verify", self._handle_verify)
        app.router.add_post("/internal/v1/verify-decision", self._handle_risk_decision)
        return app

    async def start(self) -> None:
        try:
            self._http_session = aiohttp.ClientSession()
            app = self.build_app()
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            site = web.TCPSite(self._runner, self._host, self._port)
            await site.start()
        except Exception:
            await self.stop()
            raise
        logger.info(f"Turnstile 验证 Web 服务已启动: http://{self._host}:{self._port}")

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._http_session:
            await self._http_session.close()
            self._http_session = None
        logger.info("Turnstile 验证 Web 服务已停止")

    async def _handle_healthz(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _handle_index(self, _request: web.Request) -> web.Response:
        return web.Response(
            text=self._html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def _parse_json_body(self, request: web.Request) -> dict[str, Any] | None:
        try:
            body = await request.json()
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    async def _handle_risk_decision(self, request: web.Request) -> web.Response:
        if not self._on_risk_decision or not self._risk_api_secret:
            return web.json_response({"ok": False, "code": "not_configured"}, status=404)
        body = await request.read()
        valid, code = await verify_signed_request(
            request.method,
            request.path,
            request.headers,
            body,
            secret=self._risk_api_secret,
            key_version=self._risk_key_version,
            nonce_prefix="in",
        )
        if not valid:
            return web.json_response({"ok": False, "code": code}, status=401)
        try:
            payload = json.loads(body)
        except Exception:
            return web.json_response({"ok": False, "code": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "code": "invalid_request"}, status=400)
        result = await self._on_risk_decision(payload)
        if result.get("ok"):
            status = 200
        elif result.get("code") in {"expired", "invalid_request"}:
            status = 410
        else:
            status = 500
        return web.json_response(result, status=status)

    async def _handle_session(self, request: web.Request) -> web.Response:
        body = await self._parse_json_body(request)
        if not body:
            return web.json_response(
                {"ok": False, "code": "invalid_request"}, status=400
            )

        init_data_raw = body.get("initData")
        if not isinstance(init_data_raw, str):
            return web.json_response(
                {"ok": False, "code": "invalid_init_data"}, status=401
            )

        init_data = validate_init_data(init_data_raw, self._bot_token)
        if not init_data:
            return web.json_response(
                {"ok": False, "code": "invalid_init_data"}, status=401
            )
        if not init_data.validator_id or not init_data.rid:
            return web.json_response(
                {"ok": False, "code": "no_session"}, status=200
            )

        result = await self._on_check_session(
            init_data.validator_id, init_data.rid, init_data.user_id, True
        )
        status = 200 if result.ok else (403 if result.code == "not_owner" else 410)
        return web.json_response(
            {
                "ok": result.ok,
                "code": result.code,
                "chat_name": result.chat_name,
                "remaining_seconds": result.remaining_seconds,
            },
            status=status,
        )

    async def _handle_verify(self, request: web.Request) -> web.Response:
        body = await self._parse_json_body(request)
        if not body:
            return web.json_response(
                {"ok": False, "code": "invalid_request"}, status=400
            )

        init_data_raw = body.get("initData")
        cf_token = body.get("cf_token")
        if not isinstance(init_data_raw, str) or not isinstance(cf_token, str) or not cf_token:
            return web.json_response(
                {"ok": False, "code": "invalid_request"}, status=400
            )

        init_data = validate_init_data(init_data_raw, self._bot_token)
        if not init_data or not init_data.validator_id or not init_data.rid:
            return web.json_response(
                {"ok": False, "code": "invalid_init_data"}, status=401
            )

        check = await self._on_check_session(
            init_data.validator_id, init_data.rid, init_data.user_id, False
        )
        if not check.ok:
            status = 403 if check.code == "not_owner" else 410
            return web.json_response({"ok": False, "code": check.code}, status=status)

        if not self._http_session:
            return web.json_response({"ok": False, "code": "server_not_ready"}, status=503)

        client_ip = extract_client_ip(request)
        cf_ok, cf_errors = await verify_turnstile_token(
            self._http_session,
            self._secret_key,
            cf_token,
            remote_ip=client_ip,
            expected_hostname=self._expected_hostname,
        )
        if not cf_ok:
            logger.info(
                f"Turnstile 校验未通过: user_id={init_data.user_id} | "
                f"rid={init_data.rid} | ip={client_ip} | errors={cf_errors}"
            )
            return web.json_response(
                {"ok": False, "code": "turnstile_failed"}, status=403
            )

        passed = await self._on_verify_pass(
            init_data.validator_id, init_data.rid, init_data.user_id
        )
        if not passed.ok:
            if passed.code == "not_owner":
                status = 403
            elif passed.code == "execution_failed":
                status = 503
            else:
                status = 410
            return web.json_response({"ok": False, "code": passed.code}, status=status)

        return web.json_response({"ok": True, "chat_name": passed.chat_name})
