import asyncio
import base64
import hashlib
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus, ChatMembersFilter
from pyrogram.errors import UserNotParticipant
from pyrogram.types import (
    Chat,
    ChatPermissions,
    LinkPreviewOptions,
    Message,
    User,
)

from log import logger

logger = logger.bind(name="Helper")

COMMANDS = {
    "kick": "封禁用户/频道",
    "unban": "解封用户/频道",
    "raid": "防轰炸模式",
    "risk": "风控模式",
    "start": "开始",
    "help": "帮助",
}


def get_hash(text: object) -> str:
    return hashlib.md5(str(text).encode("utf-8")).hexdigest()


def get_md_chat_link(chat: User | Chat) -> str:
    name = chat.full_name or str(chat.id)

    if username := chat.username:
        return f"[{name}](https://t.me/{username})"

    if isinstance(chat, User):
        return f"[{name}](tg://user?id={chat.id})"

    chat_id = chat.id
    if str(chat_id).startswith("100"):
        chat_id = int(str(chat_id).removeprefix("100"))
    return f"[{name}](https://t.me/c/{chat_id})"


def get_chat_link(chat: Chat) -> str | None:
    if chat.username:
        return f"https://t.me/{chat.username}"
    if chat.invite_link:
        return chat.invite_link
    return None


def full_chat_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True,
        can_send_audios=True,
        can_send_documents=True,
        can_send_photos=True,
        can_send_videos=True,
        can_send_video_notes=True,
        can_send_voice_notes=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
        can_react_to_messages=True,
        can_edit_tag=True,
        can_invite_users=True,
    )


def is_user_or_anonymous_admin(msg: Message) -> bool:
    return bool(
        msg.from_user
        or (msg.chat and msg.sender_chat and msg.sender_chat.id == msg.chat.id)
    )


async def member_is_admin(cli: Client, chat_id: int, user_id: int) -> bool:
    try:
        member = await cli.get_chat_member(chat_id, user_id)
    except UserNotParticipant:
        return False
    except Exception:
        logger.exception(f"获取成员权限失败: chat_id={chat_id} | user_id={user_id}")
        return False

    return member.status in {
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    }


def joined_days(joined_date: datetime | None) -> int:
    if not joined_date:
        return 114514
    now = datetime.now(joined_date.tzinfo) if joined_date.tzinfo else datetime.now()
    return (now - joined_date).days


async def get_admin_mentions(chat: Chat) -> str:
    """获取群管理员 Markdown 链接, 一行一个"""
    return "\n".join(
        [
            f"• {get_md_chat_link(member.user)}"
            async for member in chat.get_members(
                filter=ChatMembersFilter.ADMINISTRATORS
            )
            if member.user and not member.user.is_bot
        ]
    )


async def send_ban_notice(cli: Client, chat: Chat, user_id: int, reason: str) -> None:
    """封禁后私信通知用户并附管理员联系方式, 失败仅记录日志"""
    try:
        admins = await get_admin_mentions(chat)
        await cli.send_message(
            user_id,
            f"{reason}\n如有异议请联系群组管理:\n{admins}",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception as e:
        logger.warning(f"通知被封用户失败: user_id={user_id} | {e}")


async def delete_messages(
    cli: Client, chat_id: int, message_ids: list[int], delay: int = 5
) -> None:
    try:
        if delay:
            await asyncio.sleep(delay)
        ids = list(dict.fromkeys(message_ids))
        for index in range(0, len(ids), 100):
            chunk = ids[index : index + 100]
            try:
                await cli.delete_messages(chat_id, chunk)
            except Exception:
                logger.exception(
                    f"批量删除消息失败, 尝试逐条删除: chat_id={chat_id} | ids={chunk}"
                )
                for message_id in chunk:
                    try:
                        await cli.delete_messages(chat_id, message_id)
                    except Exception as e:
                        logger.warning(
                            f"删除消息失败: chat_id={chat_id} | "
                            f"message_id={message_id} | {e}"
                        )
    except Exception:
        logger.exception(f"删除消息流程失败: chat_id={chat_id} | ids={message_ids}")


async def reply_and_delete(
    cli: Client,
    msg: Message,
    chat_id: int,
    text: str,
    link_preview_options: LinkPreviewOptions | None = None,
) -> None:
    reply = await msg.reply(text, link_preview_options=link_preview_options)
    message_ids = [msg.id]
    if reply:
        message_ids.append(reply.id)
    await delete_messages(cli, chat_id, message_ids)


def decode_start_payload(value: str) -> str:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(f"{value}{padding}").decode()


def build_start_link(cli: Client, value: object) -> str:
    username = cli.me.username if cli.me else ""
    if not username:
        raise ValueError("没有 username")
    payload = base64.urlsafe_b64encode(str(value).encode()).decode().rstrip("=")
    return f"https://t.me/{username}?start={payload}"


def build_startapp_link(cli: Client, param: str) -> str:
    username = cli.me.username if cli.me else ""
    if not username:
        raise ValueError("没有 username")
    return f"https://t.me/{username}?startapp={param}"


def as_text(data: str | bytes | None) -> str:
    """callback.data 等可能是 bytes 的值统一转 str"""
    return data.decode() if isinstance(data, bytes) else (data or "")


def schedule_delayed(
    tasks: dict[str, asyncio.Task[None]],
    key: str,
    delay: float,
    factory: Callable[[], Awaitable[None]],
    label: str,
) -> None:
    """延迟执行任务: 同 key 的旧任务取消, 完成后自动移除登记"""
    if old := tasks.get(key):
        old.cancel()

    async def runner() -> None:
        try:
            await asyncio.sleep(max(0, delay))
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"{label}执行失败: task={key}")

    task = asyncio.create_task(runner())
    tasks[key] = task
    task.add_done_callback(
        lambda t: tasks.pop(key, None) if tasks.get(key) is t else None
    )


def cancel_task(
    tasks: dict[str, asyncio.Task[None]], key: str, skip_current: bool = False
) -> None:
    task = tasks.pop(key, None)
    if task and not (skip_current and task is asyncio.current_task()):
        task.cancel()


async def cancel_all_tasks(tasks: dict[str, asyncio.Task[None]]) -> None:
    pending = list(tasks.values())
    tasks.clear()
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _delete_filtered_messages(
    cli: Client,
    chat_id: int,
    message_ids: Iterable[int],
    predicate: Callable[[Message], bool],
) -> int:
    msgs = await cli.get_messages(chat_id, message_ids=list(message_ids))
    dms = [m.id for m in msgs if not m.empty and predicate(m)]
    if dms:
        await cli.delete_messages(chat_id, dms)
    return len(dms)


def is_channel_comment(msg: Message, messages_by_id: dict[int, Message]) -> bool:
    """是否频道评论消息; 直接回复频道自动转发, 或位于其评论线程内"""
    if not msg.reply_to_message_id:
        return False

    parent = msg.reply_to_message or messages_by_id.get(msg.reply_to_message_id)
    if parent and parent.automatic_forward:
        return True

    if not msg.reply_to_top_message_id:
        return False
    root = messages_by_id.get(msg.reply_to_top_message_id)
    return bool(root and root.automatic_forward)


async def channel_comment_ids(
    cli: Client, chat_id: int, messages: list[Message]
) -> set[int]:
    """批量识别频道评论消息, 必要时一次性补取线程根消息"""
    messages_by_id = {m.id: m for m in messages}
    needed = set()
    for msg in messages:
        if msg.reply_to_message_id and not msg.reply_to_message:
            needed.add(msg.reply_to_message_id)
        if msg.reply_to_top_message_id:
            needed.add(msg.reply_to_top_message_id)
    needed.difference_update(messages_by_id)

    if needed:
        try:
            needed_ids = list(needed)
            for index in range(0, len(needed_ids), 200):
                fetched = await cli.get_messages(
                    chat_id, message_ids=needed_ids[index : index + 200], replies=0
                )
                extra = fetched if isinstance(fetched, list) else [fetched]
                messages_by_id.update({m.id: m for m in extra if m and not m.empty})
        except Exception:
            logger.exception(f"补取频道评论线程消息失败: chat_id={chat_id}")

    return {m.id for m in messages if is_channel_comment(m, messages_by_id)}


async def delete_member_messages(
    cli: Client,
    chat_id: int,
    user_id: int,
    msg_id: int,
    limit: int = 100,
    preserve_channel_comments: bool = False,
) -> int:
    """
    删除最近 100 条消息中该用户发送的消息, 返回删除条数
    """
    message_ids = list(range(max(msg_id - limit // 2, 1), msg_id + limit // 2 + 1))
    msgs = await cli.get_messages(chat_id, message_ids=message_ids, replies=0)
    messages = [m for m in msgs if not m.empty]
    protected = (
        await channel_comment_ids(cli, chat_id, messages)
        if preserve_channel_comments
        else set()
    )
    dms = [
        m.id
        for m in messages
        if m.from_user and m.from_user.id == user_id and m.id not in protected
    ]
    if dms:
        await cli.delete_messages(chat_id, dms)
    return len(dms)


async def delete_bot_messages(
    cli: Client,
    chat_id: int,
    msg_id: int,
    limit: int = 30,
    delay: int = 3,
) -> int:
    """
    删除 msg_id 之后 limit 条范围内所有 bot 发送的消息, 返回删除条数
    """
    if delay:
        await asyncio.sleep(delay)
    return await _delete_filtered_messages(
        cli,
        chat_id,
        range(msg_id + 1, msg_id + limit + 1),
        lambda m: bool(m.from_user and m.from_user.is_bot),
    )
