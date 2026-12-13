import asyncio
import json
import random
import re
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Self, cast

from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import MessageIdInvalid
from pyrogram.types import (
    CallbackQuery,
    Chat,
    ChatMember,
    ChatMemberUpdated,
    ChatPermissions,
    InlineKeyboardButton as Ikb,
    InlineKeyboardMarkup as Ikm,
    LinkPreviewOptions,
    Message,
)

from core.config import bs
from log import logger
from plugins.comment_verify import complete_comment_verification_for_member
from plugins.filters import new_members, start_filter
from plugins.helpers import (
    as_text,
    build_start_link,
    build_startapp_link,
    cancel_all_tasks,
    cancel_task,
    decode_start_payload,
    delete_member_messages,
    full_chat_permissions,
    get_chat_link,
    get_hash,
    get_md_chat_link,
    schedule_delayed,
)
from services.redis_client import rc
from services.raid_guard_manager import raid_guard_manager
from services.risk_client import global_risk_mode, now_ms, risk_client
from services.verify_fail_manager import verify_fail_manager
from services.verify_web import SessionCheckResult, VerifyPassResult

logger = logger.bind(name="Verify")

VERIFY_NAME = "easy_validator"
VERIFY_REFRESH_MIN_SECONDS = 5
VERIFY_REFRESH_MAX_SECONDS = 10
VERIFY_TIMEOUT_SECONDS = 30
TURNSTILE_TIMEOUT_SECONDS = 180
TURNSTILE_PROMPT_SECONDS = 30
VERIFY_RETRY_SECONDS = 60
# 兜底超时, 避免丢失定时任务后会话一直残留
VERIFY_SESSION_TTL_SECONDS = 24 * 3600
# 通过后短暂保留已通过状态, 避免成员再点旧 Mini App 按钮时误报已过期
PASSED_SESSION_GRACE_SECONDS = 300

VerifyMode = Literal["easy", "turnstile"]
MODE_EASY: VerifyMode = "easy"
MODE_TURNSTILE: VerifyMode = "turnstile"

FinalState = Literal["passed", "failed", "timeout"]
STATE_WAITING_CLICK = "waiting_click"
STATE_PASSED: FinalState = "passed"
STATE_FAILED: FinalState = "failed"
STATE_TIMEOUT: FinalState = "timeout"

TaskName = Literal["refresh", "timeout", "delete_prompt"]
VERIFY_TASKS: dict[str, asyncio.Task[None]] = {}
BACKGROUND_TASKS: set[asyncio.Task[None]] = set()
SESSION_LOCKS: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


@dataclass(slots=True)
class CQData:
    validator_id: str
    rid: str
    operate: str
    value: str

    prefix = "@"
    suffix = ":"

    @classmethod
    def parse(cls, data: str) -> Self:
        match = re.search(rf"{cls.prefix}(.*?){cls.suffix}", data)
        if not match:
            raise ValueError("invalid callback data")

        validator_id = match[1]
        parts = data.replace(f"{cls.prefix}{validator_id}{cls.suffix}", "").split(",")
        if len(parts) != 3:
            raise ValueError("invalid callback data")

        rid, operate, value = parts
        return cls(validator_id, rid, operate, value)

    def __str__(self) -> str:
        return f"{self.prefix}{self.validator_id}{self.suffix}{self.rid},{self.operate},{self.value}"


@dataclass(slots=True)
class StartData:
    validator_id: str
    rid: str
    operate: str
    value: str

    sep = "="

    @classmethod
    def parse(cls, data: str) -> Self:
        parts = data.split(cls.sep, 3)
        if len(parts) != 4:
            raise ValueError("invalid start data")

        validator_id, rid, operate, value = parts
        return cls(validator_id, rid, operate, value)

    def __str__(self) -> str:
        return self.sep.join((self.validator_id, self.rid, self.operate, self.value))


@dataclass(slots=True)
class VerifySession:
    chat_id: int
    user_id: int
    rid: str
    verify_msg_id: int | None = None
    state: str = STATE_WAITING_CLICK
    mode: VerifyMode = MODE_EASY
    # 定时任务的 Unix 时间戳, 重启后可恢复
    refresh_at: int | None = None
    timeout_at: int | None = None
    dm_msg_id: int | None = None
    join_ts_ms: int = 0
    prompt_ts_ms: int | None = None
    start_count: int = 0

    @classmethod
    def create(
        cls, chat_id: int, user_id: int, *, mode: VerifyMode = MODE_EASY
    ) -> Self:
        return cls(
            chat_id=chat_id,
            user_id=user_id,
            rid=secrets.token_urlsafe(8),
            mode=mode,
            join_ts_ms=now_ms(),
        )

    @classmethod
    def loads(cls, raw: str) -> Self:
        data = cast(dict[str, Any], json.loads(raw))
        chat_id = data["chat_id"]
        user_id = data["user_id"]
        verify_msg_id = data["verify_msg_id"]
        rid = data["rid"]
        state = data.get("state", STATE_WAITING_CLICK)
        mode = data.get("mode", MODE_EASY)
        refresh_at = data.get("refresh_at")
        timeout_at = data.get("timeout_at")
        dm_msg_id = data.get("dm_msg_id")
        join_ts_ms = data.get("join_ts_ms", 0)
        prompt_ts_ms = data.get("prompt_ts_ms")
        start_count = data.get("start_count", 0)

        if not isinstance(chat_id, int):
            raise ValueError("invalid chat_id")
        if not isinstance(user_id, int):
            raise ValueError("invalid user_id")
        if not isinstance(verify_msg_id, int):
            raise ValueError("invalid verify_msg_id")
        if not isinstance(rid, str):
            raise ValueError("invalid rid")
        if not isinstance(state, str):
            raise ValueError("invalid state")
        if mode not in {MODE_EASY, MODE_TURNSTILE}:
            raise ValueError("invalid mode")
        if refresh_at is not None and not isinstance(refresh_at, int):
            raise ValueError("invalid refresh_at")
        if timeout_at is not None and not isinstance(timeout_at, int):
            raise ValueError("invalid timeout_at")
        if dm_msg_id is not None and not isinstance(dm_msg_id, int):
            raise ValueError("invalid dm_msg_id")
        if not isinstance(join_ts_ms, int):
            raise ValueError("invalid join_ts_ms")
        if prompt_ts_ms is not None and not isinstance(prompt_ts_ms, int):
            raise ValueError("invalid prompt_ts_ms")
        if not isinstance(start_count, int):
            raise ValueError("invalid start_count")

        return cls(
            chat_id=chat_id,
            user_id=user_id,
            rid=rid,
            verify_msg_id=verify_msg_id,
            state=state,
            mode=cast(VerifyMode, mode),
            refresh_at=refresh_at,
            timeout_at=timeout_at,
            dm_msg_id=dm_msg_id,
            join_ts_ms=join_ts_ms,
            prompt_ts_ms=prompt_ts_ms,
            start_count=start_count,
        )

    @property
    def validator_id(self) -> str:
        return get_hash(f"{VERIFY_NAME}_{self.chat_id}_{self.user_id}")[:8]

    @property
    def startapp_param(self) -> str:
        return f"{self.validator_id}{self.rid}_c{self.chat_id}_u{self.user_id}"

    @property
    def current_verify_msg_id(self) -> int:
        if self.verify_msg_id is None:
            raise RuntimeError("verify message is not initialized")
        return self.verify_msg_id

    def dumps(self) -> str:
        return json.dumps(
            {
                "chat_id": self.chat_id,
                "user_id": self.user_id,
                "verify_msg_id": self.current_verify_msg_id,
                "rid": self.rid,
                "state": self.state,
                "mode": self.mode,
                "refresh_at": self.refresh_at,
                "timeout_at": self.timeout_at,
                "dm_msg_id": self.dm_msg_id,
                "join_ts_ms": self.join_ts_ms,
                "prompt_ts_ms": self.prompt_ts_ms,
                "start_count": self.start_count,
            },
            separators=(",", ":"),
        )


@dataclass(slots=True)
class VerifyContext:
    session: VerifySession
    chat: Chat
    member: ChatMember


def chat_display_name(chat: Chat | None) -> str:
    if not chat:
        return "未知群组"
    return chat.full_name or str(chat.id)


def member_display_name(member: ChatMember) -> str:
    if not member.user:
        return "未知用户"
    return member.user.full_name or str(member.user.id)


def task_key(session: VerifySession, name: TaskName) -> str:
    return f"{session.validator_id}:{session.rid}:{name}"


def schedule_verify_task(
    session: VerifySession,
    name: TaskName,
    delay: int,
    task_factory: Callable[[], Awaitable[None]],
) -> None:
    schedule_delayed(
        VERIFY_TASKS, task_key(session, name), delay, task_factory, "验证任务"
    )


def cancel_verify_tasks(session: VerifySession) -> None:
    names: tuple[TaskName, ...] = ("refresh", "timeout", "delete_prompt")
    for name in names:
        cancel_task(VERIFY_TASKS, task_key(session, name))


async def cancel_all_verify_tasks() -> None:
    if VERIFY_TASKS:
        logger.info(f"正在取消 {len(VERIFY_TASKS)} 个进行中的验证任务")
    await cancel_all_tasks(VERIFY_TASKS)
    if BACKGROUND_TASKS:
        tasks = list(BACKGROUND_TASKS)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        BACKGROUND_TASKS.clear()


def verify_chat_key(chat_id: int) -> str:
    return f"verify_chat:{chat_id}"


def verify_rid_key(rid: str) -> str:
    return f"verify_rid:{rid}"


async def save_session(session: VerifySession) -> None:
    async with rc.pipeline() as pipe:
        pipe.set(session.validator_id, session.dumps(), ex=VERIFY_SESSION_TTL_SECONDS)
        pipe.set(verify_rid_key(session.rid), session.validator_id, ex=VERIFY_SESSION_TTL_SECONDS)
        pipe.sadd(verify_chat_key(session.chat_id), session.validator_id)
        await pipe.execute()


async def load_session(validator_id: str) -> VerifySession | None:
    raw = await rc.get(validator_id)
    if not raw:
        return None
    if not isinstance(raw, str):
        raise ValueError("invalid session data")
    return VerifySession.loads(raw)


async def load_session_by_rid(rid: str) -> VerifySession | None:
    validator_id = await rc.get(verify_rid_key(rid))
    if not isinstance(validator_id, str):
        return None
    session = await load_session(validator_id)
    if not session or session.rid != rid:
        return None
    return session


async def update_waiting_session(
    session: VerifySession,
    apply: Callable[[VerifySession], None],
) -> bool:
    async with SESSION_LOCKS[session.validator_id]:
        current = await load_session(session.validator_id)
        if not current:
            return False
        if current.rid != session.rid or current.state != STATE_WAITING_CLICK:
            return False

        apply(current)
        await save_session(current)
        return True


async def finish_session(session: VerifySession, final_state: FinalState) -> bool:
    def set_final_state(current: VerifySession) -> None:
        current.state = final_state

    return await update_waiting_session(session, set_final_state)


async def set_timeout_at(
    session: VerifySession, timeout_at: int, *, verify_msg_id: int | None = None
) -> bool:
    def set_timeout(current: VerifySession) -> None:
        current.timeout_at = timeout_at
        if verify_msg_id is not None:
            current.verify_msg_id = verify_msg_id

    return await update_waiting_session(session, set_timeout)


async def set_dm_msg_id(session: VerifySession, dm_msg_id: int) -> bool:
    def set_msg_id(current: VerifySession) -> None:
        current.dm_msg_id = dm_msg_id

    return await update_waiting_session(session, set_msg_id)


async def mark_session_start(session: VerifySession) -> int:
    start_count = 0

    def increment(current: VerifySession) -> None:
        nonlocal start_count
        current.start_count += 1
        start_count = current.start_count

    if not await update_waiting_session(session, increment):
        return session.start_count
    session.start_count = start_count
    return start_count


async def delete_session_if_current(session: VerifySession) -> None:
    async with SESSION_LOCKS[session.validator_id]:
        current = await load_session(session.validator_id)
        if current and current.rid == session.rid:
            async with rc.pipeline() as pipe:
                if current.state == STATE_PASSED:
                    pipe.expire(session.validator_id, PASSED_SESSION_GRACE_SECONDS)
                    pipe.expire(verify_rid_key(session.rid), PASSED_SESSION_GRACE_SECONDS)
                else:
                    pipe.delete(session.validator_id)
                    pipe.delete(verify_rid_key(session.rid))
                pipe.srem(verify_chat_key(session.chat_id), session.validator_id)
                await pipe.execute()


async def is_current_waiting(session: VerifySession) -> bool:
    current = await load_session(session.validator_id)
    return bool(
        current and current.rid == session.rid and current.state == STATE_WAITING_CLICK
    )


async def mark_verify_failed(chat_id: int, user_id: int) -> None:
    """标记验证失败用户, 失败不影响主流程"""
    try:
        await verify_fail_manager.mark_failed(chat_id, user_id)
        logger.debug(f"已写入验证失败标记: user_id={user_id} | chat_id={chat_id}")
    except Exception:
        logger.exception(f"写入验证失败标记失败: user_id={user_id} | chat_id={chat_id}")


async def record_verify_result(chat_id: int, rid: str, passed: bool) -> None:
    try:
        await raid_guard_manager.record_result(chat_id, rid, passed)
    except Exception:
        logger.exception(
            f"记录验证结果失败: chat_id={chat_id} | rid={rid} | passed={passed}"
        )


async def risk_event_meta(session: VerifySession, *, raid_mode: bool = False) -> dict[str, Any]:
    try:
        force_challenge = await raid_guard_manager.is_force_challenge(session.chat_id)
    except Exception:
        logger.exception(f"读取慢滴强制挑战状态失败: chat_id={session.chat_id}")
        force_challenge = False
    return {
        "join_ts_ms": session.join_ts_ms,
        "prompt_ts_ms": session.prompt_ts_ms,
        "start_count": session.start_count,
        "raid_mode": raid_mode,
        "force_challenge": force_challenge,
        "bot_mode": global_risk_mode(),
    }


async def emit_risk_event(
    event: str, session: VerifySession, *, raid_mode: bool = False
) -> None:
    try:
        await risk_client.emit(
            event,
            rid=session.rid,
            user_id=session.user_id,
            chat_id=session.chat_id,
            meta=await risk_event_meta(session, raid_mode=raid_mode),
        )
    except Exception:
        logger.exception(
            f"写入风控事件失败: event={event} | user_id={session.user_id} | "
            f"chat_id={session.chat_id} | rid={session.rid}"
        )


async def temp_ban(client: Client, chat_id: int, user_id: int) -> None:
    await client.ban_chat_member(
        chat_id,
        user_id,
        until_date=datetime.now() + timedelta(seconds=VERIFY_RETRY_SECONDS),
    )


async def silent_kick(client: Client, chat_id: int, user_id: int, name: str) -> None:
    await mark_verify_failed(chat_id, user_id)
    try:
        await temp_ban(client, chat_id, user_id)
    except Exception:
        logger.exception(f"防轰炸静默踢出失败: user_id={user_id} | chat_id={chat_id}")
    logger.info(f"防轰炸静默踢出: {name} | user_id={user_id} | chat_id={chat_id}")


async def send_raid_notice(client: Client, chat_id: int) -> None:
    try:
        await client.send_message(
            chat_id,
            "**已开启防轰炸模式**\n"
            "检测到异常入群, 期间新成员将被自动移出, 请稍后再加入\n\n"
            "**Anti-raid mode enabled**\n"
            "Unusual join activity detected, new members will be removed "
            "automatically, please try joining again later",
        )
    except Exception:
        logger.exception(f"发送防轰炸模式通知失败: chat_id={chat_id}")


async def clear_pending_verifies(client: Client, chat_id: int) -> None:
    index_key = verify_chat_key(chat_id)
    validator_ids = cast(set[str], await rc.smembers(index_key))
    cleared = 0
    for validator_id in validator_ids:
        session = await load_session(validator_id)
        if not session:
            await rc.srem(index_key, validator_id)
            continue
        if not await finish_session(session, STATE_TIMEOUT):
            continue

        cancel_verify_tasks(session)
        await mark_verify_failed(session.chat_id, session.user_id)
        try:
            await temp_ban(client, session.chat_id, session.user_id)
        except Exception:
            logger.exception(
                f"防轰炸清理验证用户失败: user_id={session.user_id} | "
                f"chat_id={session.chat_id}"
            )
        if session.verify_msg_id:
            try:
                await client.delete_messages(session.chat_id, session.verify_msg_id)
            except Exception:
                logger.exception(
                    f"删除防轰炸验证消息失败: user_id={session.user_id} | "
                    f"chat_id={session.chat_id}"
                )
        await verify_end(session)
        cleared += 1
    logger.info(f"防轰炸清场: 已静默处理 {cleared} 个进行中的验证 | chat_id={chat_id}")


async def clear_verify_failed(chat_id: int, user_id: int) -> None:
    """清除验证失败标记, 失败不影响主流程"""
    try:
        await verify_fail_manager.clear_failed(chat_id, user_id)
        logger.debug(f"已清除验证失败标记: user_id={user_id} | chat_id={chat_id}")
    except Exception:
        logger.exception(f"清除验证失败标记失败: user_id={user_id} | chat_id={chat_id}")


def final_state_from_value(value: str) -> FinalState | None:
    if value == "pass":
        return STATE_PASSED
    if value == "fail":
        return STATE_FAILED
    return None


def decode_callback_data(callback: CallbackQuery) -> CQData | None:
    if not callback.data:
        return None
    try:
        return CQData.parse(as_text(callback.data))
    except Exception:
        return None


def decode_start_data(message: Message) -> StartData | None:
    text = ""
    if message.text:
        parts = message.text.split(maxsplit=1)
        text = parts[1] if len(parts) > 1 else ""

    try:
        with suppress(Exception):
            text = decode_start_payload(text)
        return StartData.parse(text)
    except Exception:
        return None


async def load_current_session(validator_id: str, rid: str) -> VerifySession | None:
    session = await load_session(validator_id)
    if not session or session.rid != rid:
        return None
    return session


async def init_context(client: Client, session: VerifySession) -> VerifyContext | None:
    try:
        chat = await client.get_chat(session.chat_id)
        if not chat:
            return None
        member = await client.get_chat_member(session.chat_id, session.user_id)
    except Exception:
        logger.exception(
            f"初始化验证上下文失败: user_id={session.user_id} | chat_id={session.chat_id}"
        )
        return None

    return VerifyContext(session=session, chat=chat, member=member)


def schedule_turnstile_prompt_deletion(
    client: Client, session: VerifySession, now: int
) -> None:
    if session.timeout_at is None:
        return
    delete_at = session.timeout_at - TURNSTILE_TIMEOUT_SECONDS + TURNSTILE_PROMPT_SECONDS

    async def delete_prompt() -> None:
        with suppress(MessageIdInvalid):
            await client.delete_messages(session.chat_id, session.current_verify_msg_id)

    schedule_verify_task(session, "delete_prompt", max(0, delete_at - now), delete_prompt)


async def send_start_verify_message(client: Client, context: VerifyContext) -> None:
    session = context.session
    if not context.member.user:
        return
    await client.restrict_chat_member(
        session.chat_id, session.user_id, permissions=ChatPermissions()
    )

    user_link = get_md_chat_link(context.member.user)
    wait_seconds = 0
    if session.mode == MODE_TURNSTILE:
        text = (
            f"{user_link} 请在 **{TURNSTILE_PROMPT_SECONDS}** 秒内点击下方按钮。\n\n"
            f"{user_link} Please click the button below within **{TURNSTILE_PROMPT_SECONDS}** seconds."
        )
        reply_markup = turnstile_verify_buttons(client, session)
    else:
        wait_seconds = random.randint(
            VERIFY_REFRESH_MIN_SECONDS, VERIFY_REFRESH_MAX_SECONDS
        )
        text = (
            f"{user_link} 请在 **{wait_seconds}** 秒后, 待 🥵 变成 😀 时点击 😀 进行验证, "
            f"**请勿提前点击!**\n\n"
            f"{user_link} Please wait **{wait_seconds}** seconds, "
            f"then click 😀 to verify once 🥵 changes to 😀. "
            f"**Do not click early!**"
        )
        reply_markup = verify_buttons(client, session, "one")

    try:
        verify_msg = await client.send_message(
            chat_id=session.chat_id,
            text=text,
            reply_markup=reply_markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception:
        logger.exception(
            f"发送验证提示失败: user_id={session.user_id} | "
            f"chat_id={session.chat_id} | 已临时踢出并标记"
        )
        await mark_verify_failed(session.chat_id, session.user_id)
        try:
            await temp_ban(client, session.chat_id, session.user_id)
        except Exception:
            logger.exception(
                f"临时踢出验证提示发送失败用户失败: user_id={session.user_id} | "
                f"chat_id={session.chat_id}"
            )
        return
    if not verify_msg:
        return
    session.verify_msg_id = verify_msg.id
    session.state = STATE_WAITING_CLICK
    session.prompt_ts_ms = now_ms()
    if session.mode == MODE_TURNSTILE:
        session.refresh_at = None
        session.timeout_at = int(time.time()) + TURNSTILE_TIMEOUT_SECONDS
    else:
        session.refresh_at = int(time.time()) + wait_seconds
        session.timeout_at = None
    await save_session(session)
    await emit_risk_event("prompt_sent", session)

    # 保存后立即复核外部可用性, 关闭「故障扫描时会话尚未保存」的竞态窗口:
    # 扫描先于保存发生时这里的复核兜底, 扫描晚于保存发生时扫描自身可见
    if (
        session.mode == MODE_TURNSTILE
        and miniapp_via_risk()
        and not risk_client.available
        and await downgrade_miniapp_session_to_easy(client, session)
    ):
        return

    if session.mode == MODE_TURNSTILE:
        schedule_turnstile_prompt_deletion(client, session, int(time.time()))
        logger.info(
            f"开始验证 (Turnstile): {member_display_name(context.member)} | "
            f"user_id={session.user_id} | chat_id={session.chat_id} | "
            f"chat={chat_display_name(context.chat)} | rid={session.rid} | "
            f"超时 {TURNSTILE_TIMEOUT_SECONDS}s"
        )
    else:
        logger.info(
            f"开始验证: {member_display_name(context.member)} | user_id={session.user_id} | "
            f"chat_id={session.chat_id} | chat={chat_display_name(context.chat)} | "
            f"rid={session.rid} | 等待 {wait_seconds}s"
        )

    try:
        deleted = await delete_member_messages(
            client,
            session.chat_id,
            session.user_id,
            verify_msg.id,
            preserve_channel_comments=True,
        )
        logger.debug(
            f"已清理验证用户历史消息: {deleted} 条 | user_id={session.user_id} | "
            f"chat_id={session.chat_id}"
        )
    except Exception:
        logger.exception(
            f"清理验证用户历史消息失败: user_id={session.user_id} | "
            f"chat_id={session.chat_id}"
        )

    if session.mode == MODE_TURNSTILE:
        schedule_verify_task(
            session,
            "timeout",
            TURNSTILE_TIMEOUT_SECONDS,
            lambda: verify_timeout(client, session),
        )
    else:
        schedule_verify_task(
            session,
            "refresh",
            wait_seconds,
            lambda: refresh_verify_message(client, session),
        )


async def refresh_verify_message(client: Client, session: VerifySession) -> None:
    if not await is_current_waiting(session):
        return

    context = await init_context(client, session)
    if not context:
        await verify_end(session)
        return
    if not context.member.user:
        return
    user_link = get_md_chat_link(context.member.user)
    text = (
        f"{user_link} 请在 **{VERIFY_TIMEOUT_SECONDS}** 秒内点击 😀 进行验证\n\n"
        f"{user_link} Please complete verification by clicking 😀 within "
        f"**{VERIFY_TIMEOUT_SECONDS}** seconds"
    )

    if not await set_timeout_at(session, int(time.time()) + VERIFY_TIMEOUT_SECONDS):
        return

    try:
        reply_markup = verify_buttons(client, session, "two")
        link_preview_options = LinkPreviewOptions(is_disabled=True)
        try:
            await client.edit_message_text(
                chat_id=session.chat_id,
                message_id=session.current_verify_msg_id,
                text=text,
                reply_markup=reply_markup,
                link_preview_options=link_preview_options,
            )
        except MessageIdInvalid:
            replacement = await client.send_message(
                chat_id=session.chat_id,
                text=text,
                reply_markup=reply_markup,
                link_preview_options=link_preview_options,
            )
            if replacement is None:
                raise RuntimeError("发送替代验证提示未返回消息")
            if not await set_timeout_at(
                session,
                int(time.time()) + VERIFY_TIMEOUT_SECONDS,
                verify_msg_id=replacement.id,
            ):
                with suppress(MessageIdInvalid):
                    await client.delete_messages(session.chat_id, replacement.id)
                return
            session.verify_msg_id = replacement.id
    except Exception:
        logger.exception(
            f"刷新验证提示失败: user_id={session.user_id} | chat_id={session.chat_id} | "
            f"rid={session.rid}"
        )
        await verify_timeout(client, session)
        return

    logger.debug(
        f"验证提示已刷新: user_id={session.user_id} | chat_id={session.chat_id} | "
        f"rid={session.rid}"
    )

    schedule_verify_task(
        session,
        "timeout",
        VERIFY_TIMEOUT_SECONDS,
        lambda: verify_timeout(client, session),
    )


def resume_verify_session(client: Client, session: VerifySession, now: int) -> bool:
    """恢复会话定时任务, 已过期时返回 False"""
    refresh_at = session.refresh_at
    if (
        session.timeout_at is None
        and refresh_at is not None
        and refresh_at + VERIFY_TIMEOUT_SECONDS > now
    ):
        # 验证提示尚未刷新
        schedule_verify_task(
            session,
            "refresh",
            max(0, refresh_at - now),
            lambda: refresh_verify_message(client, session),
        )
        return True

    if session.mode == MODE_TURNSTILE:
        schedule_turnstile_prompt_deletion(client, session, now)

    # 无时间戳的旧会话按已过期处理
    delay = max(0, (session.timeout_at or now) - now)
    schedule_verify_task(
        session, "timeout", delay, lambda: verify_timeout(client, session)
    )
    return delay > 0


async def restore_verify_sessions(client: Client) -> None:
    """恢复重启后丢失定时任务的验证会话"""
    now = int(time.time())
    resumed = expired = 0
    async for key in rc.scan_iter(match="[0-9a-f]" * 8, count=100):
        try:
            session = await load_session(key)
        except Exception:
            logger.warning(f"跳过无法解析的验证会话: key={key}")
            continue
        if not session or session.validator_id != key:
            continue
        if session.state != STATE_WAITING_CLICK:
            continue

        if session.mode == MODE_TURNSTILE and not miniapp_available():
            if await downgrade_miniapp_session_to_easy(client, session):
                resumed += 1
            continue

        if resume_verify_session(client, session, now):
            resumed += 1
        else:
            expired += 1

    if resumed or expired:
        logger.info(f"已恢复验证会话: 继续等待 {resumed} 个 | 按超时处理 {expired} 个")


async def downgrade_miniapp_session_to_easy(client: Client, session: VerifySession) -> bool:
    """外部 Mini App 不可用时, 将会话重置为本地按钮验证。"""
    async with SESSION_LOCKS[session.validator_id]:
        current = await load_session(session.validator_id)
        if (
            not current
            or current.rid != session.rid
            or current.state != STATE_WAITING_CLICK
            or current.mode != MODE_TURNSTILE
        ):
            return False
        cancel_verify_tasks(current)
        current.mode = MODE_EASY
        current.refresh_at = None
        current.timeout_at = None
        await save_session(current)

    await refresh_verify_message(client, current)
    if current.dm_msg_id:
        try:
            await client.edit_message_text(
                chat_id=current.user_id,
                message_id=current.dm_msg_id,
                text="网页验证暂时不可用, 请回到群组点击按钮完成验证\n"
                "Web verification is temporarily unavailable; please return to the group and use the button.",
            )
        except Exception:
            logger.debug(
                f"更新 Mini App 私聊回退提示失败: user_id={current.user_id} | rid={current.rid}"
            )
    return True


def miniapp_via_risk() -> bool:
    """Mini App 指向外部风控服务时, 网页可用性取决于风控服务而非本地 Turnstile 密钥。"""
    return risk_client.configured and global_risk_mode() != "off"


def miniapp_available() -> bool:
    if miniapp_via_risk():
        return risk_client.available
    return bs.turnstile_enabled


async def degrade_active_miniapp_sessions(client: Client) -> None:
    """风控服务故障时, 不放弃用户, 将进行中的外部验证改为本地按钮。"""
    if not miniapp_via_risk():
        return
    changed = 0
    async for key in rc.scan_iter(match="[0-9a-f]" * 8, count=100):
        try:
            session = await load_session(key)
        except Exception:
            continue
        if (
            not session
            or session.validator_id != key
            or session.state != STATE_WAITING_CLICK
            or session.mode != MODE_TURNSTILE
        ):
            continue
        try:
            changed += int(await downgrade_miniapp_session_to_easy(client, session))
        except Exception:
            logger.exception(
                f"Mini App 故障回退失败: user_id={session.user_id} | "
                f"chat_id={session.chat_id} | rid={session.rid}"
            )
    if changed:
        logger.warning(f"风控验证服务不可用, 已将 {changed} 个进行中会话回退为按钮验证")


def build_verify_markup(
    session: VerifySession, verify_button: Ikb, *, separate_row: bool = False
) -> Ikm:
    admin_pass = Ikb(
        text="✅",
        callback_data=str(CQData(session.validator_id, session.rid, "admin", "pass")),
    )
    admin_fail = Ikb(
        text="❎",
        callback_data=str(CQData(session.validator_id, session.rid, "admin", "fail")),
    )
    if separate_row:
        return Ikm([[verify_button], [admin_pass, admin_fail]])
    return Ikm([[admin_pass, verify_button, admin_fail]])


def turnstile_verify_buttons(client: Client, session: VerifySession) -> Ikm:
    return build_verify_markup(
        session,
        Ikb(
            text="🛡 点击验证 / Verify",
            url=build_start_link(
                client,
                StartData(session.validator_id, session.rid, "verify", "turnstile"),
            ),
        ),
        separate_row=True,
    )


def turnstile_dm_buttons(client: Client, session: VerifySession) -> Ikm:
    return Ikm(
        [
            [
                Ikb(
                    text="🛡 开始验证 / Verify",
                    url=build_startapp_link(client, session.startapp_param),
                )
            ]
        ]
    )


def verify_buttons(
    client: Client, session: VerifySession, step: Literal["one", "two"]
) -> Ikm:
    value = "fail" if step == "one" else "pass"
    text = "🥵" if step == "one" else "😀"
    return build_verify_markup(
        session,
        Ikb(
            text=text,
            url=build_start_link(
                client, StartData(session.validator_id, session.rid, "verify", value)
            ),
        ),
    )


async def finish_comment_verification_after_pass(
    client: Client, chat_id: int, user_id: int
) -> None:
    try:
        await complete_comment_verification_for_member(client, chat_id, user_id)
    except Exception as e:
        logger.warning(f"清理旧评论验证失败: user_id={user_id} | chat_id={chat_id} | {e}")


async def grant_verified_member(client: Client, session: VerifySession) -> bool:
    await clear_verify_failed(session.chat_id, session.user_id)
    restored = False
    for attempt in range(1, 4):
        try:
            await client.restrict_chat_member(
                session.chat_id,
                session.user_id,
                permissions=full_chat_permissions(),
            )
            restored = True
            break
        except Exception:
            if attempt == 3:
                logger.exception(
                    f"解禁新成员失败 (已重试 3 次): user_id={session.user_id} | "
                    f"chat_id={session.chat_id} | rid={session.rid}"
                )
            else:
                logger.warning(
                    f"解禁新成员失败, 准备第 {attempt + 1} 次重试: "
                    f"user_id={session.user_id} | chat_id={session.chat_id} | "
                    f"rid={session.rid}"
                )
                await asyncio.sleep(0.5)
    await record_verify_result(session.chat_id, session.rid, passed=restored)
    if restored:
        await emit_risk_event("pass", session)
        await emit_risk_event("permissions_restored", session)
        await finish_comment_verification_after_pass(
            client, session.chat_id, session.user_id
        )
    return restored


async def finish_session_with_grant(
    client: Client, session: VerifySession
) -> tuple[VerifyContext | None, str]:
    """在会话锁内恢复权限并置为通过, 避免与超时/重试回调并发交错。"""
    async with SESSION_LOCKS[session.validator_id]:
        current = await load_session(session.validator_id)
        if (
            not current
            or current.rid != session.rid
            or current.state != STATE_WAITING_CLICK
        ):
            return None, "expired"
        context = await init_context(client, current)
        if not context:
            return None, "execution_failed"
        if not await grant_verified_member(client, current):
            return context, "execution_failed"
        current.state = STATE_PASSED
        await save_session(current)
        session.state = STATE_PASSED
        return context, "ok"


async def finish_session_with_deny(
    client: Client, session: VerifySession
) -> str:
    """在会话锁内执行临时踢出并置为失败; 踢出失败时保留等待态, 回调可重试。"""
    async with SESSION_LOCKS[session.validator_id]:
        current = await load_session(session.validator_id)
        if (
            not current
            or current.rid != session.rid
            or current.state != STATE_WAITING_CLICK
        ):
            return "expired"
        try:
            await temp_ban(client, current.chat_id, current.user_id)
        except Exception:
            logger.exception(
                f"风控拒绝临时踢出失败: user_id={current.user_id} | "
                f"chat_id={current.chat_id} | rid={current.rid}"
            )
            return "execution_failed"
        current.state = STATE_FAILED
        await save_session(current)
        session.state = STATE_FAILED
        return "ok"


async def check_turnstile_session(
    client: Client,
    validator_id: str,
    rid: str,
    user_id: int,
    fetch_chat_name: bool = True,
) -> SessionCheckResult:
    session = await load_current_session(validator_id, rid)
    if not session or session.mode != MODE_TURNSTILE:
        return SessionCheckResult(ok=False, code="expired")
    if session.user_id != user_id:
        return SessionCheckResult(ok=False, code="not_owner")
    if session.state == STATE_PASSED:
        return SessionCheckResult(ok=False, code="already_passed")
    if session.state != STATE_WAITING_CLICK:
        return SessionCheckResult(ok=False, code="expired")

    if (session.timeout_at or 0) <= int(time.time()):
        return SessionCheckResult(ok=False, code="expired")

    chat_name = ""
    if fetch_chat_name:
        try:
            chat = await client.get_chat(session.chat_id)
            chat_name = chat_display_name(chat)
        except Exception:
            pass

    remaining = max(0, (session.timeout_at or 0) - int(time.time()))
    if remaining <= 0:
        return SessionCheckResult(ok=False, code="expired")

    return SessionCheckResult(
        ok=True,
        code="ok",
        chat_name=chat_name,
        remaining_seconds=remaining,
    )


async def update_turnstile_dm_passed(
    client: Client, context: VerifyContext
) -> None:
    dm_msg_id = context.session.dm_msg_id
    if not dm_msg_id:
        return
    try:
        await client.edit_message_text(
            chat_id=context.session.user_id,
            message_id=dm_msg_id,
            text=f"**{get_md_chat_link(context.chat)} 验证通过**",
            reply_markup=Ikm([[Ikb(text="返回群组", url=u)]])
            if (u := get_chat_link(context.chat))
            else None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception:
        logger.debug(
            f"更新私聊验证通过提示失败: user_id={context.session.user_id} | "
            f"dm_msg_id={dm_msg_id}"
        )


async def complete_turnstile_verify(
    client: Client, validator_id: str, rid: str, user_id: int
) -> VerifyPassResult:
    session = await load_current_session(validator_id, rid)
    if not session or session.mode != MODE_TURNSTILE:
        return VerifyPassResult(ok=False, code="expired")
    if session.user_id != user_id:
        return VerifyPassResult(ok=False, code="not_owner")
    if session.state == STATE_PASSED:
        return VerifyPassResult(ok=False, code="already_passed")
    context, grant_status = await finish_session_with_grant(client, session)
    if grant_status == "execution_failed":
        return VerifyPassResult(ok=False, code="execution_failed")
    if not context or grant_status != "ok":
        return VerifyPassResult(ok=False, code="expired")

    try:
        await update_turnstile_dm_passed(client, context)
        task = asyncio.create_task(end_text(client, context, "验证通过"))
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(BACKGROUND_TASKS.discard)
        chat_name = chat_display_name(context.chat)
        logger.info(
            f"验证通过 (Turnstile): {member_display_name(context.member)} | "
            f"user_id={session.user_id} | chat_id={session.chat_id} | "
            f"chat={chat_name} | rid={session.rid}"
        )
        return VerifyPassResult(ok=True, code="ok", chat_name=chat_name)
    finally:
        await verify_end(session)


async def verify_pass(client: Client, context: VerifyContext, message: Message) -> None:
    session = context.session
    await message.reply(
        f"**{get_md_chat_link(context.chat)} 验证通过**",
        reply_markup=Ikm([[Ikb(text="返回群组", url=u)]])
        if (u := get_chat_link(context.chat))
        else None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await end_text(client, context, "验证通过")
    logger.info(
        f"验证通过: {member_display_name(context.member)} | user_id={session.user_id} | "
        f"chat_id={session.chat_id} | chat={chat_display_name(context.chat)} | "
        f"rid={session.rid}"
    )


async def verify_fail(client: Client, context: VerifyContext, message: Message) -> None:
    session = context.session
    await record_verify_result(session.chat_id, session.rid, passed=False)
    await mark_verify_failed(session.chat_id, session.user_id)
    await temp_ban(client, session.chat_id, session.user_id)
    await message.reply(
        f"**{get_md_chat_link(context.chat)} 验证失败**\n请 1 分钟后重试",
    )
    await end_text(client, context, "验证未通过, 已击落")
    logger.info(
        f"验证失败: {member_display_name(context.member)} | user_id={session.user_id} | "
        f"chat_id={session.chat_id} | chat={chat_display_name(context.chat)} | "
        f"rid={session.rid} | 已临时踢出并标记"
    )


async def verify_timeout(client: Client, session: VerifySession) -> None:
    if not await finish_session(session, STATE_TIMEOUT):
        return

    await record_verify_result(session.chat_id, session.rid, passed=False)
    await mark_verify_failed(session.chat_id, session.user_id)
    await emit_risk_event("timeout", session)

    context = await init_context(client, session)
    if not context:
        await verify_end(session)
        return

    try:
        await temp_ban(client, session.chat_id, session.user_id)
        await end_text(client, context, "验证超时, 已击落")
        logger.info(
            f"验证超时: {member_display_name(context.member)} | "
            f"user_id={session.user_id} | chat_id={session.chat_id} | "
            f"chat={chat_display_name(context.chat)} | rid={session.rid} | 已临时踢出并标记"
        )
    finally:
        await verify_end(session)


async def admin_verify_pass(
    client: Client, context: VerifyContext, callback: CallbackQuery
) -> None:
    session = context.session
    await risk_client.feedback(
        "false_positive",
        user_id=session.user_id,
        chat_id=session.chat_id,
        actor_type="admin",
        actor_id=callback.from_user.id,
        rid=session.rid,
    )
    await update_turnstile_dm_passed(client, context)
    await callback.answer("已通过")
    await end_text(
        client,
        context,
        f"由管理 {get_md_chat_link(callback.from_user)} 手动通过",
    )
    logger.info(
        f"管理员手动通过: {member_display_name(context.member)} | "
        f"user_id={session.user_id} | chat_id={session.chat_id} | "
        f"chat={chat_display_name(context.chat)} | admin_id={callback.from_user.id}"
    )


async def admin_verify_fail(
    client: Client, context: VerifyContext, callback: CallbackQuery
) -> None:
    session = context.session
    await record_verify_result(session.chat_id, session.rid, passed=False)
    await risk_client.feedback(
        "spam_confirmed",
        user_id=session.user_id,
        chat_id=session.chat_id,
        actor_type="admin",
        actor_id=callback.from_user.id,
        rid=session.rid,
    )
    await client.ban_chat_member(session.chat_id, session.user_id)
    await callback.answer("已永久踢出")
    await end_text(
        client,
        context,
        f"由管理 {get_md_chat_link(callback.from_user)} 手动击落",
    )
    logger.info(
        f"管理员手动击落: {member_display_name(context.member)} | "
        f"user_id={session.user_id} | chat_id={session.chat_id} | "
        f"chat={chat_display_name(context.chat)} | admin_id={callback.from_user.id}"
    )


def map_risk_action(decision: str, mode: str, *, challenge_final: bool = False) -> str:
    if mode == "shadow" or mode == "off":
        return "allow"
    if mode == "challenge_only" and decision == "deny" and not challenge_final:
        return "challenge"
    return decision


async def handle_risk_decision(client: Client, payload: dict[str, Any]) -> dict[str, Any]:
    rid = payload.get("rid")
    user_id = payload.get("user_id")
    chat_id = payload.get("chat_id")
    decision = payload.get("decision")
    decision_id = payload.get("decision_id")
    if (
        not isinstance(rid, str)
        or not isinstance(user_id, int)
        or not isinstance(chat_id, int)
        or decision not in {"allow", "challenge", "deny"}
        or not isinstance(decision_id, str)
        or not decision_id
    ):
        return {"ok": False, "code": "invalid_request"}

    mode = global_risk_mode()
    action = map_risk_action(
        decision, mode, challenge_final=payload.get("challenge_final") is True
    )
    session = await load_session_by_rid(rid)
    if not session or session.user_id != user_id or session.chat_id != chat_id:
        return {"ok": False, "code": "expired", "action": "expired"}

    logger.info(
        f"收到风控决策: user_id={user_id} | chat_id={chat_id} | rid={rid} | "
        f"decision={decision} | action={action} | mode={mode} | decision_id={decision_id}"
    )

    if session.state == STATE_PASSED:
        return {"ok": True, "code": "already_passed", "action": "allow"}
    if session.state in {STATE_FAILED, STATE_TIMEOUT}:
        return {"ok": True, "code": "already_final", "action": "expired"}

    if action == "challenge":
        return {"ok": True, "code": "ok", "action": action}

    if action == "allow":
        context, grant_status = await finish_session_with_grant(client, session)
        if grant_status == "execution_failed":
            return {"ok": False, "code": "execution_failed", "action": "error"}
        if not context or grant_status != "ok":
            current = await load_session(session.validator_id)
            if current and current.state == STATE_PASSED:
                return {"ok": True, "code": "already_passed", "action": "allow"}
            return {"ok": False, "code": "expired", "action": "expired"}
        await update_turnstile_dm_passed(client, context)
        task = asyncio.create_task(end_text(client, context, "验证通过"))
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(BACKGROUND_TASKS.discard)
        await verify_end(session)
        logger.info(
            f"风控放行完成: user_id={user_id} | chat_id={chat_id} | "
            f"rid={rid} | decision_id={decision_id}"
        )
        return {"ok": True, "code": "ok", "action": action}

    deny_status = await finish_session_with_deny(client, session)
    if deny_status == "expired":
        return {"ok": False, "code": "expired", "action": "expired"}
    if deny_status != "ok":
        return {"ok": False, "code": "execution_failed", "action": "error"}

    await record_verify_result(session.chat_id, session.rid, passed=False)
    await mark_verify_failed(session.chat_id, session.user_id)
    context = await init_context(client, session)
    if context:
        task = asyncio.create_task(end_text(client, context, "验证未通过"))
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(BACKGROUND_TASKS.discard)
    await emit_risk_event("deny_applied", session)
    await verify_end(session)
    logger.info(
        f"风控拒绝完成: user_id={user_id} | chat_id={chat_id} | "
        f"rid={rid} | decision_id={decision_id}"
    )
    return {"ok": True, "code": "ok", "action": action}


async def end_text(client: Client, context: VerifyContext, text: str) -> None:
    session = context.session
    if not context.member.user:
        return
    edited = False
    try:
        await client.edit_message_text(
            chat_id=session.chat_id,
            message_id=session.current_verify_msg_id,
            text=f"{get_md_chat_link(context.member.user)} {text}",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        edited = True
    except Exception as exc:
        if session.mode == MODE_TURNSTILE and isinstance(exc, MessageIdInvalid):
            return
        logger.exception(
            f"更新验证结果消息失败: user_id={session.user_id} | chat_id={session.chat_id}"
        )

    if edited:
        await asyncio.sleep(3)

    try:
        await client.delete_messages(session.chat_id, session.current_verify_msg_id)
    except Exception:
        logger.exception(
            f"删除验证消息失败: user_id={session.user_id} | chat_id={session.chat_id}"
        )


async def verify_end(session: VerifySession) -> None:
    cancel_verify_tasks(session)
    await delete_session_if_current(session)
    logger.debug(
        f"验证会话已结束: user_id={session.user_id} | chat_id={session.chat_id} | "
        f"rid={session.rid}"
    )


async def prepare_pass_session(
    client: Client, data: CQData | StartData
) -> tuple[VerifySession | None, VerifyContext | None, str]:
    """原子完成通过态权限恢复; 执行失败时保留会话便于重试。"""
    session = await load_current_session(data.validator_id, data.rid)
    if not session:
        return None, None, "expired"
    context, result = await finish_session_with_grant(client, session)
    return session, context, result


async def take_pending_session(data: CQData | StartData) -> VerifySession | None:
    """取出待验证会话并标记最终状态, 无效或已结束返回 None"""
    session = await load_current_session(data.validator_id, data.rid)
    final_state = final_state_from_value(data.value)
    if not session or not final_state or not await finish_session(session, final_state):
        return None
    return session


async def progress_callback(
    client: Client, callback: CallbackQuery, data: CQData
) -> None:
    if data.value == "pass":
        session, context, result = await prepare_pass_session(client, data)
        if result == "execution_failed":
            await callback.answer("权限恢复失败, 请稍后重试", show_alert=True)
            return
        if not session or not context:
            await callback.answer("验证已过期", show_alert=True)
            return
        try:
            await admin_verify_pass(client, context, callback)
        finally:
            await verify_end(session)
        return

    session = await take_pending_session(data)
    if not session:
        await callback.answer("验证已过期", show_alert=True)
        return

    context = await init_context(client, session)
    if not context:
        await verify_end(session)
        return

    try:
        if data.value == "fail":
            await admin_verify_fail(client, context, callback)
    finally:
        await verify_end(session)


async def progress_start(client: Client, message: Message, data: StartData) -> None:
    if data.value == "pass":
        session, context, result = await prepare_pass_session(client, data)
        if result == "execution_failed":
            await message.reply("权限恢复失败, 请稍后重试")
            return
        if not session or not context:
            await message.reply("验证已过期")
            return
        try:
            await verify_pass(client, context, message)
        finally:
            await verify_end(session)
        return

    session = await take_pending_session(data)
    if not session:
        await message.reply("验证已过期")
        return

    context = await init_context(client, session)
    if not context:
        await verify_end(session)
        return

    try:
        if data.value == "fail":
            await verify_fail(client, context, message)
    finally:
        await verify_end(session)


@Client.on_chat_member_updated(new_members & filters.group & filters.admin)
async def verify(client: Client, event: ChatMemberUpdated) -> None:
    if not event.chat.id:
        return

    chat_id = event.chat.id
    new_chat_member = event.new_chat_member
    if not new_chat_member:
        return
    user = new_chat_member.user
    if not user:
        return

    verify_mode: VerifyMode = (
        MODE_TURNSTILE if miniapp_available() else MODE_EASY
    )
    session = VerifySession.create(chat_id, user.id, mode=verify_mode)
    try:
        await raid_guard_manager.record_join(chat_id, user.id)
        mode, newly = await raid_guard_manager.evaluate(chat_id)
    except Exception:
        logger.exception(f"防轰炸状态检查失败: user_id={user.id} | chat_id={chat_id}")
        mode, newly = None, False
    await emit_risk_event("join", session, raid_mode=bool(mode))
    if mode:
        await silent_kick(client, chat_id, user.id, user.full_name or str(user.id))
        if newly:
            await send_raid_notice(client, chat_id)
            await clear_pending_verifies(client, chat_id)
        return

    context = await init_context(client, session)
    if not context:
        return

    await send_start_verify_message(client, context)


@Client.on_callback_query(filters.regex(r"^@"))
async def verify_callback(client: Client, callback: CallbackQuery) -> None:
    data = decode_callback_data(callback)
    if not data:
        logger.debug(f"忽略验证回调: 数据无法解析 | user_id={callback.from_user.id}")
        await callback.answer("验证已过期", show_alert=True)
        return

    chat = callback.message.chat if isinstance(callback.message, Message) else None
    if not chat or chat.id is None:
        await callback.answer("验证已过期", show_alert=True)
        return

    try:
        click_user = await client.get_chat_member(chat.id, callback.from_user.id)
    except Exception:
        await callback.answer("验证已过期", show_alert=True)
        return

    session = await load_current_session(data.validator_id, data.rid)
    if not session:
        logger.debug(
            f"忽略验证回调: 会话已过期 | user_id={callback.from_user.id} | "
            f"rid={data.rid} | operate={data.operate}"
        )
        await callback.answer("验证已过期", show_alert=True)
        return
    if (
        data.operate == "verify"
        and click_user.user
        and click_user.user.id != session.user_id
    ):
        logger.debug(
            f"忽略验证回调: 非本人操作 | user_id={callback.from_user.id} | "
            f"target_user_id={session.user_id} | chat_id={session.chat_id}"
        )
        await callback.answer("这不是你的验证", show_alert=True)
        return
    if data.operate == "admin" and click_user.status not in {
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    }:
        logger.warning(
            f"忽略验证回调: 权限不足 | user_id={callback.from_user.id} | "
            f"chat_id={session.chat_id}"
        )
        await callback.answer("权限不足", show_alert=True)
        return
    if data.operate != "admin" or data.value not in {"pass", "fail"}:
        await callback.answer("验证已过期", show_alert=True)
        return

    await progress_callback(client, callback, data)


@Client.on_message(start_filter(".*"))
async def start_handler(client: Client, message: Message) -> None:
    data = decode_start_data(message)
    # 不是验证链接的参数交给普通 /start 处理
    if not data:
        return

    if not message.from_user:
        message.stop_propagation()
        return

    session = await load_current_session(data.validator_id, data.rid)
    if not session:
        logger.debug(
            f"忽略验证链接: 会话已过期 | user_id={message.from_user.id} | "
            f"rid={data.rid} | operate={data.operate}"
        )
        await message.reply("验证已过期")
        message.stop_propagation()
        return
    if data.operate == "verify" and message.from_user.id != session.user_id:
        logger.debug(
            f"忽略验证链接: 非本人操作 | user_id={message.from_user.id} | "
            f"target_user_id={session.user_id} | chat_id={session.chat_id}"
        )
        await message.reply("这不是你的验证")
        message.stop_propagation()
        return
    await mark_session_start(session)
    await emit_risk_event("start", session)
    if session.mode == MODE_TURNSTILE:
        if session.state == STATE_PASSED:
            await message.reply("你已通过验证")
            message.stop_propagation()
            return
        if (
            data.operate != "verify"
            or data.value != "turnstile"
            or session.state != STATE_WAITING_CLICK
        ):
            await message.reply("验证已过期")
            message.stop_propagation()
            return
        remaining = max(0, (session.timeout_at or 0) - int(time.time()))
        if remaining <= 0:
            await message.reply("验证已过期")
            message.stop_propagation()
            return
        chat_label = ""
        try:
            chat = await client.get_chat(session.chat_id)
            if chat:
                chat_label = f"{get_md_chat_link(chat)} "
        except Exception:
            pass
        remaining = max(0, (session.timeout_at or 0) - int(time.time()))
        if remaining <= 0:
            await message.reply("验证已过期")
            message.stop_propagation()
            return
        dm_msg = await message.reply(
            f"**{chat_label}入群验证**\n\n"
            f"请在 **{remaining}** 秒内点击下方按钮完成人机验证\n"
            f"Please click the button below within **{remaining}** seconds "
            f"to complete verification",
            reply_markup=turnstile_dm_buttons(client, session),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        if dm_msg:
            await set_dm_msg_id(session, dm_msg.id)
        message.stop_propagation()
        return

    if session.mode != MODE_EASY or data.operate != "verify" or data.value not in {
        "pass",
        "fail",
    }:
        await message.reply("验证已过期")
        message.stop_propagation()
        return

    if data.value == "pass" and session.timeout_at is None:
        logger.warning(
            f"检测到刷新前提交通过链接, 按提前点击处理: user_id={message.from_user.id} | "
            f"chat_id={session.chat_id} | rid={session.rid}"
        )
        data = StartData(data.validator_id, data.rid, data.operate, "fail")

    await progress_start(client, message, data)
    message.stop_propagation()
