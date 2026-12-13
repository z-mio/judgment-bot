from pyrogram import Client, enums
from pyrogram.types import BotCommand

from core.config import bs
from log import logger, setup_logging
from plugins.comment_verify import (
    cancel_all_comment_verify_tasks,
    restore_comment_verify_sessions,
)
from plugins.helpers import COMMANDS
from plugins.verify import (
    cancel_all_verify_tasks,
    check_turnstile_session,
    complete_turnstile_verify,
    handle_risk_decision,
    degrade_active_miniapp_sessions,
    restore_verify_sessions,
)
from services.redis_client import check_redis_connection, rc
from services.risk_client import risk_client
from services.verify_web import VerifyWebServer

logger = logger.bind(name="Bot")


class JudgmentBot(Client):
    def __init__(self) -> None:
        super().__init__(
            bs.bot_session_name,
            api_id=bs.api_id,
            api_hash=bs.api_hash,
            bot_token=bs.bot_token,
            plugins={"root": "plugins"},
            proxy=bs.bot_proxy,
            parse_mode=enums.ParseMode.MARKDOWN,
            workdir=bs.sessions_path,
        )
        self._verify_web: VerifyWebServer | None = None

    async def start(self, **kwargs) -> Client:
        if not await check_redis_connection():
            raise SystemExit(1)
        risk_client.set_unavailable_handler(
            lambda: degrade_active_miniapp_sessions(self)
        )
        await risk_client.start()
        await super().start(**kwargs)
        await self.set_menu()
        await restore_verify_sessions(self)
        await restore_comment_verify_sessions(self)
        if bs.turnstile_enabled or (bs.risk_api_url and bs.risk_api_secret):
            self._verify_web = VerifyWebServer(
                host=bs.verify_web_host,
                port=bs.verify_web_port,
                bot_token=bs.bot_token,
                site_key=bs.turnstile_site_key or "",
                secret_key=bs.turnstile_secret_key or "",
                expected_hostname=bs.turnstile_hostname,
                on_check_session=lambda vid, rid, uid, fetch_name: check_turnstile_session(
                    self, vid, rid, uid, fetch_chat_name=fetch_name
                ),
                on_verify_pass=lambda vid, rid, uid: complete_turnstile_verify(
                    self, vid, rid, uid
                ),
                on_risk_decision=lambda payload: handle_risk_decision(self, payload),
                risk_api_secret=bs.risk_api_secret,
                risk_key_version=bs.risk_key_version,
            )
            await self._verify_web.start()
        return self

    async def stop(self, *args, **kwargs) -> Client:
        logger.info("Bot 正在停止...")
        if self._verify_web:
            await self._verify_web.stop()
            self._verify_web = None
        await cancel_all_verify_tasks()
        await cancel_all_comment_verify_tasks()
        risk_client.set_unavailable_handler(None)
        await risk_client.stop()
        await rc.aclose()
        await super().stop(*args)
        await logger.complete()
        return self

    async def set_menu(self) -> None:
        commands = await self.get_bot_commands()
        if len(commands) == len(COMMANDS) and all(
            c.description in str(COMMANDS.values()) for c in commands
        ):
            logger.debug("菜单无变化, 跳过设置")
            return
        await self.set_bot_commands(
            [BotCommand(command=k, description=v) for k, v in COMMANDS.items()]
        )
        logger.info(f"命令菜单已设置: {COMMANDS}")


if __name__ == "__main__":
    setup_logging(debug=bs.debug)
    JudgmentBot().run()
