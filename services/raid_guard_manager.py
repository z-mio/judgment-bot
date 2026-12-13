import json
import time
from dataclasses import dataclass
from typing import Literal, cast

from log import logger
from services.redis_client import rc

logger = logger.bind(name="RaidGuard")

WINDOW_SECONDS = 300  # 短窗统计窗口
JOIN_THRESHOLD = 15  # 窗口内进群数
MIN_RESULTS = 10  # 窗口内最少验证结果数
MAX_PASS_RATE = 0.2  # 通过率上限
BURST_WINDOW_SECONDS = 60
BURST_JOIN_THRESHOLD = 20  # 60s 内进群数, 纯速率兜底
AUTO_MIN_SECONDS = 600  # 自动开启后至少持续
EXIT_JOIN_THRESHOLD = 5  # 窗口内进群 < 该值才自动关闭
SLOW_WINDOW_SECONDS = 3600  # 慢滴统计窗口
SLOW_JOIN_THRESHOLD = 20
SLOW_MIN_RESULTS = 10
SLOW_MAX_PASS_RATE = 0.15
SLOW_EXIT_WINDOW_SECONDS = 1800
SLOW_EXIT_JOIN_THRESHOLD = 5


@dataclass(slots=True)
class RaidMode:
    source: Literal["auto", "manual"]
    since: float
    by: int | None = None


@dataclass(slots=True)
class RaidStats:
    joins: int
    burst_joins: int
    results: int
    passed: int
    slow_joins: int
    slow_results: int
    slow_passed: int
    recent_joins: int

    @property
    def pass_rate(self) -> float | None:
        if self.results == 0:
            return None
        return self.passed / self.results

    @property
    def slow_pass_rate(self) -> float | None:
        if self.slow_results == 0:
            return None
        return self.slow_passed / self.slow_results


class RaidGuardManager:
    def _mode_key(self, chat_id: int) -> str:
        return f"raid_guard:mode:{chat_id}"

    def _joins_key(self, chat_id: int) -> str:
        return f"raid_guard:joins:{chat_id}"

    def _results_key(self, chat_id: int) -> str:
        return f"raid_guard:results:{chat_id}"

    def _force_challenge_key(self, chat_id: int) -> str:
        return f"raid_guard:force_challenge:{chat_id}"

    async def _record(self, key: str, member: str, now: float) -> None:
        """向滑动窗口 zset 写入一条记录并修剪过期成员"""
        async with rc.pipeline() as pipe:
            pipe.zadd(key, {member: now})
            pipe.zremrangebyscore(key, "-inf", f"({now - SLOW_WINDOW_SECONDS}")
            pipe.expire(key, SLOW_WINDOW_SECONDS * 2)
            await pipe.execute()

    async def record_join(self, chat_id: int, user_id: int) -> None:
        await self._record(
            self._joins_key(chat_id), f"{user_id}:{time.time_ns()}", time.time()
        )

    async def record_result(self, chat_id: int, rid: str, passed: bool) -> None:
        outcome = "pass" if passed else "fail"
        opposite = "fail" if passed else "pass"
        now = time.time()
        key = self._results_key(chat_id)
        async with rc.pipeline() as pipe:
            pipe.zrem(key, f"{rid}:{opposite}")
            pipe.zadd(key, {f"{rid}:{outcome}": now})
            pipe.zremrangebyscore(key, "-inf", f"({now - SLOW_WINDOW_SECONDS}")
            pipe.expire(key, SLOW_WINDOW_SECONDS * 2)
            await pipe.execute()

    async def stats(self, chat_id: int) -> RaidStats:
        now = time.time()
        joins_key = self._joins_key(chat_id)
        results_key = self._results_key(chat_id)
        async with rc.pipeline() as pipe:
            pipe.zcount(joins_key, now - WINDOW_SECONDS, "+inf")
            pipe.zcount(joins_key, now - BURST_WINDOW_SECONDS, "+inf")
            pipe.zrangebyscore(results_key, now - WINDOW_SECONDS, "+inf")
            pipe.zcount(joins_key, now - SLOW_WINDOW_SECONDS, "+inf")
            pipe.zrangebyscore(results_key, now - SLOW_WINDOW_SECONDS, "+inf")
            pipe.zcount(joins_key, now - SLOW_EXIT_WINDOW_SECONDS, "+inf")
            counts = await pipe.execute()
        result_members = cast(list[str], counts[2])
        slow_result_members = cast(list[str], counts[4])
        return RaidStats(
            joins=int(counts[0]),
            burst_joins=int(counts[1]),
            results=len(result_members),
            passed=sum(m.endswith(":pass") for m in result_members),
            slow_joins=int(counts[3]),
            slow_results=len(slow_result_members),
            slow_passed=sum(m.endswith(":pass") for m in slow_result_members),
            recent_joins=int(counts[5]),
        )

    async def get_mode(self, chat_id: int) -> RaidMode | None:
        raw = await rc.get(self._mode_key(chat_id))
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError("invalid raid mode data")
        data = json.loads(raw)
        source = data.get("source")
        since = data.get("since")
        by = data.get("by")
        if source not in {"auto", "manual"} or not isinstance(since, (int, float)):
            raise ValueError("invalid raid mode data")
        if by is not None and not isinstance(by, int):
            raise ValueError("invalid raid mode data")
        return RaidMode(source=source, since=float(since), by=by)

    async def is_force_challenge(self, chat_id: int) -> bool:
        return bool(await rc.exists(self._force_challenge_key(chat_id)))

    async def _evaluate_force_challenge(self, chat_id: int, st: RaidStats) -> None:
        key = self._force_challenge_key(chat_id)
        if await rc.exists(key):
            if st.recent_joins >= SLOW_EXIT_JOIN_THRESHOLD:
                return
            await rc.delete(key)
            logger.info(
                f"慢滴强制挑战自动关闭: chat_id={chat_id} | "
                f"近30分钟进群 {st.recent_joins}"
            )

        slow_pass_rate = st.slow_pass_rate
        should_enable = (
            st.slow_joins >= SLOW_JOIN_THRESHOLD
            and st.slow_results >= SLOW_MIN_RESULTS
            and slow_pass_rate is not None
            and slow_pass_rate <= SLOW_MAX_PASS_RATE
        )
        if not should_enable:
            return

        data = json.dumps({"since": time.time()}, separators=(",", ":"))
        enabled = await rc.set(key, data, nx=True)
        if enabled:
            logger.info(
                f"慢滴强制挑战自动开启: chat_id={chat_id} | "
                f"近60分钟进群 {st.slow_joins} | 结果 {st.slow_results} | "
                f"通过率 {slow_pass_rate:.0%}"
            )

    async def evaluate(self, chat_id: int) -> tuple[RaidMode | None, bool]:
        now = time.time()
        mode = await self.get_mode(chat_id)
        st = await self.stats(chat_id)
        await self._evaluate_force_challenge(chat_id, st)
        if (
            mode
            and mode.source == "auto"
            and now - mode.since >= AUTO_MIN_SECONDS
            and st.joins < EXIT_JOIN_THRESHOLD
        ):
            await rc.delete(self._mode_key(chat_id))
            logger.info(
                f"防轰炸模式自动关闭: chat_id={chat_id} | "
                f"持续 {int(now - mode.since)}s | 近5分钟进群 {st.joins}"
            )
            return None, False
        if mode:
            return mode, False

        reason_a = (
            st.joins >= JOIN_THRESHOLD
            and st.results >= MIN_RESULTS
            and st.pass_rate is not None
            and st.pass_rate <= MAX_PASS_RATE
        )
        reason_b = st.burst_joins >= BURST_JOIN_THRESHOLD
        if not reason_a and not reason_b:
            return None, False

        data = json.dumps(
            {"source": "auto", "since": now, "by": None},
            separators=(",", ":"),
        )
        enabled = await rc.set(self._mode_key(chat_id), data, nx=True)
        if not enabled:
            return await self.get_mode(chat_id), False

        reason = "速率+通过率" if reason_a else "突发速率"
        pass_rate = "-" if st.pass_rate is None else f"{st.pass_rate:.0%}"
        logger.info(
            f"防轰炸模式自动开启: chat_id={chat_id} | 原因={reason} | "
            f"近5分钟进群 {st.joins} | 近1分钟进群 {st.burst_joins} | "
            f"结果 {st.results} | 通过率 {pass_rate}"
        )
        return RaidMode(source="auto", since=now), True

    async def enable_manual(self, chat_id: int, by: int | None) -> None:
        data = json.dumps(
            {"source": "manual", "since": time.time(), "by": by},
            separators=(",", ":"),
        )
        await rc.set(self._mode_key(chat_id), data)

    async def disable(self, chat_id: int) -> None:
        await rc.delete(
            self._mode_key(chat_id),
            self._joins_key(chat_id),
            self._results_key(chat_id),
            self._force_challenge_key(chat_id),
        )


raid_guard_manager = RaidGuardManager()
