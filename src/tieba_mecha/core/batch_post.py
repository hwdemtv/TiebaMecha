"""批量发帖核心逻辑：反风控 + AI 变体 + 三种账号调度策略 + 多贴吧支持"""

import asyncio
import json
import logging
import random
import re
import time
import urllib.parse
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# aiotieba exceptions available via aiotieba.exception if needed

from ..db.crud import Database
from ..db.models import Account, Forum
from .account import get_account_credentials
from .client_factory import create_client
from .ai_optimizer import AIOptimizer
from .obfuscator import Obfuscator
from .logger import log_info, log_warn, log_error
from .auth import get_auth_manager, AuthStatus
from .survival_breaker import SurvivalRateBreaker

# 进程级“账号×贴吧”发帖权限黑名单：(account_id, fname) -> 原因。
# mark_forum_banned 只在 forums 表已有该行时落库，账号未在应用内关注过该吧时
# 标记会落空，导致同一组合每轮重复撞墙（实测：同一账号同一吧连续两轮报权限不足）。
# 此表作为任务内兜底，进程存活期内持续有效，选号空降回落时据此跳过；
# 跨重启持久化由 settings 黑名单账本承接（persist_permission_denied →
# forum_repo.record_permission_denied_ledger，_build_banned_pairs 读取时合并）。
_PERMISSION_DENIED: dict[tuple[int, str], str] = {}
# 同一组合的顺延次数：首次与每第 5 次记 WARN，其余降级 INFO，避免刷屏
_PERMISSION_SKIP_COUNT: dict[tuple[int, str], int] = {}

# 账号终态状态：进入调度前必须整体剔除，不参与任何取号路径
# （banned=全吧封禁 / suspended=停用 / expired=过期 / suspended_proxy=代理失效隔离）
TERMINAL_ACCOUNT_STATUSES: frozenset[str] = frozenset({"banned", "suspended", "expired", "suspended_proxy"})

# 带链首评账号级风控（2026-10-08 hwdemtv1 带链回复 4/4 秒删事故整改）：
# ① 手动剔除 link_reply_exclude_accounts——值=账号id列表，命中者全程不参与首评（自评+轮换）；
# ② 被吞熔断——可见性校验判被吞时按账本 pending 找到"实际发出账号"记一击，窗口内累计达
#    阈值即冷却退池，冷却到期自动恢复。账本落 settings（link_reply_breaker_ledger）跨重启
#    持久化；读账失败 fail-open 只告警不阻断，与权限黑名单账本同一容灾口径。
LINK_REPLY_EXCLUDE_KEY = "link_reply_exclude_accounts"
LINK_REPLY_BREAKER_ENABLED_KEY = "link_reply_breaker_enabled"
LINK_REPLY_BREAKER_LEDGER_KEY = "link_reply_breaker_ledger"
LINK_REPLY_MAX_PER_ROUND_KEY = "link_reply_max_per_round"
LINK_REPLY_DAILY_CAP_KEY = "link_reply_account_daily_cap"
LINK_REPLY_BREAKER_ESCALATE_KEY = "link_reply_breaker_escalate"
LINK_REPLY_ACCOUNT_MIN_GAP_KEY = "link_reply_account_min_gap_minutes"
LINK_REPLY_BREAKER_THRESHOLD = 2        # 窗口内被吞判定次数阈值
LINK_REPLY_BREAKER_WINDOW_HOURS = 48    # 击计数滑动窗口
LINK_REPLY_BREAKER_COOLDOWN_HOURS = 24  # 触发后基础冷却时长（渐进档在此基础上翻倍）
LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS = 168  # 渐进冷却封顶（7 天）
LINK_REPLY_LEDGER_TTL_DAYS = 7          # pending/retry 条目保留期
LINK_REPLY_LEDGER_MAX_PENDING = 200     # pending/retry FIFO 上限
LINK_REPLY_MAX_PER_ROUND_DEFAULT = 2    # 每轮发送上限（积压也不许一口气喷完）
LINK_REPLY_DAILY_CAP_DEFAULT = 5        # 单账号每日发送上限
LINK_REPLY_ACCOUNT_MIN_GAP_DEFAULT = 120  # 单账号两次首评最短间隔（分钟），0=关闭
# 被吞分级退避：键=即将进行的尝试序号，值=退避小时。被吞过的帖子本身带标记
# （10-15~22 实证同物料第 2 次尝试吞评率 26%≈首试两倍），立即同轮换号重发
# 只会白烧账号击数；超出档位的尝试沿用最大档。
LINK_REPLY_RETRY_BACKOFF_STEPS = {2: 2.0, 3: 6.0}
# 10-09 实证：1341 新格式连发 12 条（7条/5分钟），前 7 存活后 5 全吞，分界刀切=
# 单账号频控阈值——积压释放必须节流，否则每条被吞都是一击

# 带链首评吞评率告警（2026-12-01 hwdemtv5 封禁后补盲）：首评熔断只保单账号，
# 不回答"整体吞评率是否在爬坡"。以可见性校验的结果事件（confirmed/swallowed）
# 为样本，24h 滑动窗口内 被吞/(被吞+确认) 达阈值且样本足量时发系统通知；
# 冷却期内不重复告警。账本独立于风控账本（link_reply_swallow_alert_ledger），
# 读账失败 fail-open 只告警不阻断。
LINK_REPLY_SWALLOW_ALERT_ENABLED_KEY = "link_reply_swallow_alert_enabled"
LINK_REPLY_SWALLOW_ALERT_LEDGER_KEY = "link_reply_swallow_alert_ledger"
LINK_REPLY_SWALLOW_ALERT_WINDOW_HOURS = 24
LINK_REPLY_SWALLOW_ALERT_PERCENT_DEFAULT = 30
LINK_REPLY_SWALLOW_ALERT_MIN_SAMPLE_DEFAULT = 5
LINK_REPLY_SWALLOW_ALERT_COOLDOWN_HOURS_DEFAULT = 12
LINK_REPLY_SWALLOW_ALERT_LEDGER_TTL_HOURS = 48  # 保留 2×窗口，防窗口边界抖动丢样本


def record_permission_denied(account_id: int, fname: str, reason: str) -> bool:
    """记录权限不足组合，返回是否为该组合首次出现。"""
    key = (account_id, fname)
    first = key not in _PERMISSION_DENIED
    _PERMISSION_DENIED[key] = reason
    return first


def is_permission_denied(account_id: int, fname: str) -> bool:
    return (account_id, fname) in _PERMISSION_DENIED


async def persist_permission_denied(db, account_id: int, fname: str, reason: str) -> None:
    """封禁知识跨重启持久化：落 settings 黑名单账本（forum_repo）。

    空降吧（该账号无 Forum 行）的 mark_forum_banned 会落空，进程级
    _PERMISSION_DENIED 又随重启失忆——不落账本则同一组合重启后会再次撞墙。
    fail-open：落库失败只告警，不影响本次拦截。
    """
    try:
        await db.record_permission_denied_ledger(account_id, fname, reason)
    except Exception as ex:
        await log_warn(f"权限黑名单账本落库失败（不影响本次拦截）: {ex}")


async def log_permission_denied(account_id: int, acc_display: str, fname: str, reason: str):
    """权限不足日志去噪：同一组合首次与每第 5 次记 WARN，其余降级 INFO。"""
    key = (account_id, fname)
    _PERMISSION_SKIP_COUNT[key] = _PERMISSION_SKIP_COUNT.get(key, 0) + 1
    count = _PERMISSION_SKIP_COUNT[key]
    msg = f"账号 [{acc_display}] 在贴吧 [{fname}] 权限不足（{reason}），已标记靶场并顺延该物料 (第{count}次)"
    if count == 1 or count % 5 == 0:
        await log_warn(msg)
    else:
        await log_info(msg)


class PerAccountRateLimiter:
    """
    每账号独立RPM限制器。
    每个账号有独立的滑动时间窗，避免全局限流导致资源竞争。
    """
    def __init__(self, rpm: int = 5):
        """
        Args:
            rpm: 每个账号每分钟最大发帖数，默认5帖/分
        """
        self.rpm: int = rpm
        self._account_timestamps: dict[int, list[float]] = {}  # {account_id: [timestamps]}
        self._lock: asyncio.Lock = asyncio.Lock()
    
    async def wait_if_needed(self, account_id: int):
        """检查并等待该账号的限流（锁内计算等待时间，锁外执行休眠，避免阻塞其他账号）"""
        wait_time: float = 0.0
        async with self._lock:
            if account_id not in self._account_timestamps:
                self._account_timestamps[account_id] = []

            timestamps: list[float] = self._account_timestamps[account_id]
            now: float = time.time()

            # 淘汰一分钟之前的记录
            timestamps = [t for t in timestamps if now - t < 60]

            if len(timestamps) >= self.rpm:
                # 基于该账号最早时间戳计算休眠时长
                wait_time = 60 - (now - timestamps[0]) + 1
                # 先淘汰过期记录再写回（锁内），避免 sleep 回来后窗口计数偏低
                self._account_timestamps[account_id] = timestamps
                await log_warn(
                    f"账号 [{account_id}] 触发独立速率限制 ({self.rpm}帖/分)，等待 {wait_time:.1f}s..."
                )
            else:
                timestamps.append(now)
                self._account_timestamps[account_id] = timestamps

        # 在锁外执行休眠，不阻塞其他账号的限流检查
        if wait_time > 0:
            await asyncio.sleep(wait_time)
            # sleep 结束后写入本次发帖时间戳，确保窗口计数正确
            async with self._lock:
                now = time.time()
                ts = [t for t in self._account_timestamps.get(account_id, []) if now - t < 60]
                ts.append(now)
                self._account_timestamps[account_id] = ts
    
    def get_status(self, account_id: int) -> dict[str, Any]:
        """获取指定账号的限流状态"""
        if account_id not in self._account_timestamps:
            return {"account_id": account_id, "rpm": self.rpm, "recent_posts": 0, "can_post": True}
        
        now: float = time.time()
        recent: list[float] = [t for t in self._account_timestamps[account_id] if now - t < 60]
        return {
            "account_id": account_id,
            "rpm": self.rpm,
            "recent_posts": len(recent),
            "can_post": len(recent) < self.rpm
        }
    
    def reset_account(self, account_id: int):
        """重置指定账号的限流记录"""
        if account_id in self._account_timestamps:
            del self._account_timestamps[account_id]


class AccountForumCooldown:
    """
    账号-贴吧独立冷却跟踪器。
    确保每个账号在每个贴吧有独立的冷却时间，避免同一账号短时间跨多贴吧被检测。
    """
    def __init__(self, cooldown_seconds: float = 600):
        self.cooldown_seconds: float = cooldown_seconds
        self._last_post: dict[tuple[int, str], float] = {}  # {(account_id, fname): timestamp}
        self._lock: asyncio.Lock = asyncio.Lock()
    
    def can_post(self, account_id: int, fname: str) -> bool:
        """检查账号-贴吧组合是否可以发帖（未在冷却中）"""
        key: tuple[int, str] = (account_id, fname)
        last_time: float = self._last_post.get(key, 0)
        return time.time() - last_time >= self.cooldown_seconds
    
    def get_remaining_cooldown(self, account_id: int, fname: str) -> float:
        """获取剩余冷却时间（秒）"""
        key: tuple[int, str] = (account_id, fname)
        last_time: float = self._last_post.get(key, 0)
        elapsed: float = time.time() - last_time
        return max(0, self.cooldown_seconds - elapsed)
    
    async def record_post(self, account_id: int, fname: str):
        """记录一次发帖，更新冷却时间"""
        async with self._lock:
            self._last_post[(account_id, fname)] = time.time()
    
    async def get_available_forum(self, account_id: int, fnames: list[str]) -> str | None:
        """
        为指定账号找一个不在冷却中的贴吧。
        如果所有贴吧都在冷却中，返回 None。
        """
        for fname in fnames:
            if self.can_post(account_id, fname):
                return fname
        return None


class CaptchaCircuitBreaker:
    """
    验证码熔断器：检测到验证码后自动暂停该账号的发帖任务。
    验证码是百度高风险行为的强烈信号，继续发帖可能导致封号。
    """
    def __init__(self, cooldown_minutes: int = 30, db: Database | None = None):
        """
        Args:
            cooldown_minutes: 触发验证码后熔断时长，默认30分钟
            db: 数据库实例，传入后会将验证码事件持久化到 CaptchaEvent 表
        """
        self.cooldown_minutes: int = cooldown_minutes
        self._db = db
        self._captcha_triggers: dict[int, float] = {}  # {account_id: timestamp}
        self._lock: asyncio.Lock = asyncio.Lock()

    async def check_and_trigger(self, account_id: int, err_msg: str, err_code: int) -> bool:
        """
        检查是否触发验证码熔断。

        Returns:
            True 表示触发了熔断，应暂停该账号；False 表示正常
        """
        from .risk import is_captcha_error

        is_captcha = is_captcha_error(str(err_msg or ""), err_code)
        if is_captcha:
            async with self._lock:
                self._captcha_triggers[account_id] = time.time()
            await log_error(
                f"🚨 验证码熔断：账号 [{account_id}] 触发验证码，暂停发帖 {self.cooldown_minutes} 分钟。建议：手动验证账号或增加发帖间隔。"
            )
            # [Fix 1] 持久化验证码事件到数据库，供异常记录 tab 展示
            if self._db:
                try:
                    await self._db.save_captcha_event(
                        account_id=account_id,
                        event_type="captcha",
                        reason=f"验证码触发 (code={err_code}): {err_msg[:80]}",
                    )
                except Exception:
                    pass  # 非关键路径，不影响熔断逻辑
            return True
        return False
    
    def is_in_cooldown(self, account_id: int) -> bool:
        """检查账号是否处于验证码熔断中"""
        if account_id not in self._captcha_triggers:
            return False
        
        elapsed: float = time.time() - self._captcha_triggers[account_id]
        if elapsed >= self.cooldown_minutes * 60:
            # 熔断超时，自动解除
            del self._captcha_triggers[account_id]
            return False
        return True
    
    def get_remaining_cooldown(self, account_id: int) -> float:
        """获取验证码熔断剩余时间（秒）"""
        if account_id not in self._captcha_triggers:
            return 0
        elapsed: float = time.time() - self._captcha_triggers[account_id]
        remaining: float = self.cooldown_minutes * 60 - elapsed
        return max(0, remaining)

    async def load(self) -> None:
        """从 CaptchaEvent 表回种冷却中的账号，使验证码熔断跨任务/跨调用生效。

        与 FailureCircuitBreaker.load 对齐：触发时已通过 save_captcha_event 落库，
        这里只负责按冷却窗口读回最近事件；未配置 db 或查询失败时退化为纯内存模式。
        """
        if not self._db:
            return
        try:
            from datetime import datetime, timedelta
            from sqlalchemy import func, select
            from ..db.models import CaptchaEvent
            cutoff = datetime.now() - timedelta(minutes=self.cooldown_minutes)
            async with self._db.async_session() as session:
                rows = (await session.execute(
                    select(CaptchaEvent.account_id, func.max(CaptchaEvent.created_at))
                    .where(
                        CaptchaEvent.event_type == "captcha",
                        CaptchaEvent.account_id.isnot(None),
                        CaptchaEvent.created_at >= cutoff,
                    )
                    .group_by(CaptchaEvent.account_id)
                )).all()
            for account_id, latest in rows:
                self._captcha_triggers[int(account_id)] = latest.timestamp()
        except Exception as e:
            await log_warn(f"验证码熔断状态回种失败（退化为内存模式）: {e}")


class ContentSimilarityDetector:
    """
    内容重复度检测器：避免批量发送高度相似的内容被识别为机器行为。
    基于 bigram (2-gram) 字符级 Jaccard 相似度，比字符集方案对长文本更敏感。
    时间窗口扩大到 24 小时，防止跨时段重复内容被百度回溯检测。
    """
    def __init__(self, similarity_threshold: float = 0.7, window_hours: float = 24.0):
        """
        Args:
            similarity_threshold: 相似度阈值，0-1，越高越严格
            window_hours: 检测时间窗口（小时），默认24小时
        """
        self.similarity_threshold: float = similarity_threshold
        self.window_hours: float = window_hours
        self._history: list[tuple[set[str], float]] = []  # [(bigram_set, timestamp)]
        self._lock: asyncio.Lock = asyncio.Lock()

    def _normalize_text(self, text: str) -> str:
        """标准化文本：去除标点、空格、小写化"""
        import re
        text = re.sub(r'[^\w一-鿿]', '', text)  # 只保留字母数字和中文
        return text.lower()

    def _bigrams(self, text: str) -> set[str]:
        """提取文本的 bigram (2-gram) 集合"""
        normalized = self._normalize_text(text)
        if len(normalized) < 2:
            return {normalized} if normalized else set()
        return {normalized[i:i+2] for i in range(len(normalized) - 1)}

    def _compute_similarity(self, bg1: set[str], bg2: set[str]) -> float:
        """计算两个 bigram 集合的 Jaccard 相似度"""
        if not bg1 or not bg2:
            return 0.0
        intersection = len(bg1 & bg2)
        union = len(bg1 | bg2)
        return intersection / union if union > 0 else 0.0

    async def check(self, title: str, content: str) -> tuple[bool, float]:
        """
        检查内容是否与历史内容过于相似。

        Returns:
            (是否通过检查, 最高相似度)
        """
        combined_text = f"{title} {content}"
        new_bigrams = self._bigrams(combined_text)

        async with self._lock:
            max_similarity = 0.0
            # 检查时间窗口内的历史记录（默认24小时）
            cutoff = time.time() - self.window_hours * 3600
            self._history = [(bg, ts) for bg, ts in self._history if ts > cutoff]

            for history_bigrams, _ in self._history:
                similarity = self._compute_similarity(new_bigrams, history_bigrams)
                max_similarity = max(max_similarity, similarity)

            return max_similarity < self.similarity_threshold, max_similarity

    async def record(self, title: str, content: str):
        """记录本次发帖内容的 bigram"""
        combined = f"{title} {content}"
        async with self._lock:
            self._history.append((self._bigrams(combined), time.time()))
            # 只保留最近100条记录
            if len(self._history) > 100:
                self._history = self._history[-100:]

    async def seed_from_db(self, db, limit: int = 100) -> int:
        """
        从 batch_post_logs 回种历史内容（修复：状态原先仅存内存，任务结束即丢，
        "24h 回溯检测"跨任务失效）。发帖成功时会把 title/content 写入日志的
        data_json，这里重建 bigram 历史。失败静默返回 0（退化为内存模式）。

        Returns:
            回种的历史条数
        """
        try:
            from datetime import datetime, timedelta
            from sqlalchemy import select as _select
            from ..db.models import BatchPostLog
            cutoff = datetime.now() - timedelta(hours=self.window_hours)
            async with db.async_session() as session:
                result = await session.execute(
                    _select(BatchPostLog.title, BatchPostLog.data_json, BatchPostLog.created_at)
                    .where(
                        BatchPostLog.status == "success",
                        BatchPostLog.created_at >= cutoff,
                    )
                    .order_by(BatchPostLog.created_at.desc())
                    .limit(limit)
                )
                rows = result.all()
            seeded = 0
            for row in reversed(rows):
                try:
                    data = json.loads(row.data_json or "{}")
                except (json.JSONDecodeError, TypeError):
                    data = {}
                content = data.get("content", "")
                if not row.title and not content:
                    continue
                ts = row.created_at.timestamp() if row.created_at else time.time()
                async with self._lock:
                    self._history.append((self._bigrams(f"{row.title or ''} {content}"), ts))
                seeded += 1
            async with self._lock:
                # 与内存上限一致
                self._history = self._history[-100:]
            if seeded:
                await log_info(f"内容相似度检测器已回种 {seeded} 条历史发帖（{self.window_hours:.0f}h 窗口）")
            return seeded
        except Exception as e:
            await log_warn(f"相似度历史回种失败（退化为内存模式）: {e}")
            return 0

class FailureCircuitBreaker:
    """
    渐进式连续失败熔断器：
    - 第 1 次触发（连续 5 次失败）：暂停 30 分钟
    - 第 2 次触发（24h 内）：暂停 2 小时
    - 第 3 次触发（24h 内）：暂停 6 小时
    避免一刀切导致误杀，也防止短时间内反复触发。

    传入 db 时状态持久化到 breaker_state 表（跨任务/跨进程存续），
    每次 execute_task 开始先 await load() 回种内存；不传 db 则退化为纯内存实现（测试友好）。
    """
    def __init__(self, max_consecutive_failures: int = 5, base_cooldown: int = 30,
                 db=None, scope: str = "post"):
        """
        Args:
            max_consecutive_failures: 连续失败多少次触发熔断
            base_cooldown: 基础熔断时长（分钟），逐级倍增
            db: Database 实例（可选，用于持久化）
            scope: 熔断场景标识（post/follow/unfollow），不同场景独立计数
        """
        self.max_consecutive_failures: int = max_consecutive_failures
        self.base_cooldown: int = base_cooldown
        self.db = db
        self.scope: str = scope
        self._failure_counts: dict[int, tuple[int, float]] = {}  # {account_id: (count, last_failure_time)}
        self._trigger_history: dict[int, list[float]] = {}  # {account_id: [trigger_timestamps]}
        self._breaker_until: dict[int, float] = {}  # {account_id: breaker_until_epoch}
        self._breaker_duration: dict[int, int] = {}  # {account_id: 当前熔断期使用的冷却分钟数（续期沿用，不升级）}
        self._lock: asyncio.Lock = asyncio.Lock()

    # ---------- 持久化 ----------

    async def load(self) -> None:
        """从 breaker_state 表回种内存状态（未配置 db 时为空操作）"""
        if not self.db:
            return
        try:
            from sqlalchemy import select as _select
            from ..db.models import BreakerState
            async with self.db.async_session() as session:
                result = await session.execute(
                    _select(BreakerState).where(BreakerState.scope == self.scope)
                )
                for row in result.scalars().all():
                    last_ts = row.last_failure_at.timestamp() if row.last_failure_at else 0.0
                    self._failure_counts[row.account_id] = (row.fail_streak or 0, last_ts)
                    try:
                        triggers = json.loads(row.trigger_times_json or "[]")
                    except (json.JSONDecodeError, TypeError):
                        triggers = []
                    self._trigger_history[row.account_id] = [float(t) for t in triggers]
                    if row.breaker_until:
                        self._breaker_until[row.account_id] = row.breaker_until.timestamp()
        except Exception as e:
            await log_warn(f"熔断状态回种失败（退化为内存模式）: {e}")

    async def _persist(self, account_id: int) -> None:
        """将单账号状态写透到 breaker_state 表"""
        if not self.db:
            return
        try:
            from datetime import datetime as _dt
            from sqlalchemy import select as _select
            from ..db.models import BreakerState
            count, last_time = self._failure_counts.get(account_id, (0, 0.0))
            until_epoch = self._breaker_until.get(account_id)
            async with self.db.async_session() as session:
                row = (await session.execute(
                    _select(BreakerState).where(
                        BreakerState.account_id == account_id,
                        BreakerState.scope == self.scope,
                    )
                )).scalar_one_or_none()
                if row is None:
                    if count <= 0 and until_epoch is None:
                        return
                    row = BreakerState(account_id=account_id, scope=self.scope)
                    session.add(row)
                row.fail_streak = count
                row.last_failure_at = _dt.fromtimestamp(last_time) if last_time > 0 else None
                row.breaker_until = _dt.fromtimestamp(until_epoch) if until_epoch else None
                row.trigger_times_json = json.dumps(self._trigger_history.get(account_id, []))
                await session.commit()
        except Exception as e:
            # 持久化失败不影响内存熔断逻辑
            await log_warn(f"熔断状态持久化失败（账号 {account_id}）: {e}")

    # ---------- 熔断逻辑 ----------

    def _get_cooldown_minutes(self, account_id: int) -> int:
        """根据 24h 内触发次数计算渐进式冷却时长"""
        triggers = self._trigger_history.get(account_id, [])
        now = time.time()
        recent = [t for t in triggers if now - t < 86400]
        level = len(recent)
        multipliers = [1, 4, 12]  # 30min, 2h, 6h
        idx = min(level, len(multipliers) - 1)
        return self.base_cooldown * multipliers[idx]

    async def record_failure(self, account_id: int) -> bool:
        """
        记录一次失败。

        Returns:
            True 表示触发了熔断；False 表示正常
        """
        async with self._lock:
            now: float = time.time()
            if account_id in self._failure_counts:
                count: int
                last_time: float
                count, last_time = self._failure_counts[account_id]
                # 如果上次失败超过30分钟，重置计数
                if now - last_time > 1800:
                    count = 0
                count += 1
                self._failure_counts[account_id] = (count, now)
            else:
                self._failure_counts[account_id] = (1, now)

            count, _ = self._failure_counts[account_id]
            triggered = False
            if count >= self.max_consecutive_failures:
                # 同一段连续失败期内只登记一次触发历史：熔断期内再次失败仅续期，
                # 不升级渐进等级，避免一次事故把 24h 触发次数打满、冷却永远钉在最高档
                until = self._breaker_until.get(account_id)
                already_in_cooldown = until is not None and now < until
                if not already_in_cooldown:
                    cooldown = self._get_cooldown_minutes(account_id)
                    self._trigger_history.setdefault(account_id, []).append(now)
                    # 保留 24h 内的记录
                    self._trigger_history[account_id] = [
                        t for t in self._trigger_history[account_id] if now - t < 86400
                    ]
                    self._breaker_duration[account_id] = cooldown
                    await log_error(
                        f"🚨 渐进式熔断：账号 [{account_id}] 连续失败 {count} 次，"
                        f"暂停 {cooldown} 分钟（24h 内第 {len(self._trigger_history[account_id])} 次触发）。"
                        f"请检查账号状态或网络。"
                    )
                else:
                    # 续期沿用本段熔断期开始时的冷却时长，不重复登记触发历史
                    cooldown = self._breaker_duration.get(account_id) or self._get_cooldown_minutes(account_id)
                    await log_error(
                        f"🚨 渐进式熔断：账号 [{account_id}] 熔断期内仍连续失败（累计 {count} 次），"
                        f"冷却续期 {cooldown} 分钟。"
                    )
                self._breaker_until[account_id] = now + cooldown * 60
                triggered = True
            await self._persist(account_id)
            return triggered

    async def record_success(self, account_id: int):
        """记录一次成功，重置失败计数"""
        async with self._lock:
            self._failure_counts.pop(account_id, None)
            self._breaker_until.pop(account_id, None)
            self._breaker_duration.pop(account_id, None)
            await self._persist(account_id)

    def is_in_cooldown(self, account_id: int) -> bool:
        """检查账号是否处于熔断中"""
        until = self._breaker_until.get(account_id)
        if until is None:
            return False
        if time.time() >= until:
            # 熔断到期，清理内存标记（下次写透由 record_* 触发）
            self._breaker_until.pop(account_id, None)
            self._breaker_duration.pop(account_id, None)
            self._failure_counts.pop(account_id, None)
            return False
        return True


class TimeWindowDispatcher:
    """
    时段智能分散器：根据当前时段动态调整发帖延迟，避免在低活跃时段集中发帖。
    深夜/凌晨时段自动增加延迟，模拟正常用户作息。
    """
    def __init__(self, quiet_start: int = 1, quiet_end: int = 6):
        """
        Args:
            quiet_start: 静默开始小时（0-23）
            quiet_end: 静默结束小时（0-23）
        """
        self.quiet_start: int = quiet_start
        self.quiet_end: int = quiet_end
    
    def is_quiet_hours(self) -> bool:
        """判断是否处于静默时段"""
        current_hour = datetime.now().hour
        if self.quiet_start < self.quiet_end:
            return self.quiet_start <= current_hour < self.quiet_end
        else:  # 跨天情况如 23-5
            return current_hour >= self.quiet_start or current_hour < self.quiet_end
    
    def get_multiplier(self) -> float:
        """
        获取延迟倍率（区分工作日/周末）：
        - 凌晨 1-6 点：3.0x（风险极高）
        - 早高峰 7-10 点：1.5x
        - 周末活跃窗口更长、延迟更低
        - 工作日午休(12-14点)小高峰：0.9x
        """
        current_hour = datetime.now().hour
        is_weekend = datetime.now().weekday() >= 5

        if 1 <= current_hour < 6:
            return 3.0
        elif 7 <= current_hour < 10:
            return 1.5

        if is_weekend:
            # 周末：用户活跃时段更长，整体延迟偏低
            if 10 <= current_hour <= 22:
                return 0.8
            elif 22 < current_hour <= 24 or 0 <= current_hour < 1:
                return 1.5
            else:
                return 2.5
        else:
            # 工作日：午休和下班后有小高峰
            if 12 <= current_hour < 14:
                return 0.9
            elif 18 <= current_hour <= 22:
                return 0.85
            elif 22 < current_hour <= 24 or 0 <= current_hour < 1:
                return 2.0
            else:
                return 1.0
    
    def get_adjusted_delay(self, min_delay: float, max_delay: float) -> tuple[float, float]:
        """获取调整后的延迟范围"""
        multiplier = self.get_multiplier()
        return (min_delay * multiplier, max_delay * multiplier)


class AutoWeightCalculator:
    """
    自动权重计算器：根据账号多维度指标自动计算推荐发帖权重。

    计算因素及默认权重：
    - 平均贴吧等级 (30%): 线性插值平滑过渡
    - 签到成功率 (25%): success/(total||1) * 10
    - 账号状态 (20%): active=10, pending=7, error=3, 其他=1
    - 代理绑定 (15%): 已绑定=10, 未绑定=5
    - 验证时效 (10%): 7天内=10, 30天内=7, 60天+=5, 从未=1
    """

    # 默认权重比例 (用户可通过 settings 表自定义)
    DEFAULT_WEIGHTS: dict[str, float] = {
        "level": 0.30,
        "sign": 0.25,
        "status": 0.20,
        "proxy": 0.15,
        "verified": 0.10,
    }

    _WEIGHT_LABELS: dict[str, str] = {
        "level": "贴吧等级",
        "sign": "签到成功率",
        "status": "账号状态",
        "proxy": "代理绑定",
        "verified": "验证时效",
    }

    @classmethod
    async def get_weight_ratios(cls, db) -> dict[str, float]:
        """从 settings 表加载自定义权重比例，若无配置或无效则返回默认值"""
        raw = await db.get_setting("auto_weight_ratios", "")
        if raw:
            try:
                ratios = json.loads(raw)
                if all(k in ratios for k in cls.DEFAULT_WEIGHTS):
                    total = sum(ratios.values())
                    if 0.95 <= total <= 1.05:
                        return {k: float(ratios[k]) for k in cls.DEFAULT_WEIGHTS}
            except (json.JSONDecodeError, TypeError, KeyError):
                pass
        return cls.DEFAULT_WEIGHTS.copy()

    @classmethod
    def calc_level_score(cls, avg_level: float) -> float:
        """根据平均等级计算得分 (1-10)，使用线性插值实现平滑过渡"""
        # 节点: (level, score) — 保留原始分档的关键点，中间线性插值
        knots = [
            (0, 1.0),
            (1, 2.0),
            (3, 3.0),
            (6, 5.0),
            (10, 7.0),
            (15, 10.0),
        ]

        if avg_level <= knots[0][0]:
            return knots[0][1]
        if avg_level >= knots[-1][0]:
            return knots[-1][1]

        for i in range(len(knots) - 1):
            lv_low, sc_low = knots[i]
            lv_high, sc_high = knots[i + 1]
            if lv_low <= avg_level <= lv_high:
                t = (avg_level - lv_low) / (lv_high - lv_low)
                return sc_low + t * (sc_high - sc_low)

        return knots[-1][1]

    @classmethod
    def calc_sign_score(cls, success: int, total: int) -> float:
        """根据签到成功率计算得分 (1-10)"""
        if total == 0:
            return 5.0  # 无历史数据，给予中等分数
        rate = success / max(total, 1)
        return min(10.0, rate * 10.0)

    @classmethod
    def calc_status_score(cls, status: str) -> float:
        """根据账号状态计算得分 (1-10)"""
        status_scores = {
            "active": 10.0,
            "pending": 7.0,
            "error": 3.0,
            "suspended_proxy": 2.0,
            "suspended": 1.0,
            "banned": 1.0,
            "expired": 1.0,
        }
        return status_scores.get(status.lower(), 1.0)

    @classmethod
    def calc_proxy_score(cls, has_proxy: bool) -> float:
        """根据代理绑定情况计算得分 (1-10)"""
        return 10.0 if has_proxy else 5.0

    @classmethod
    def calc_verified_score(cls, last_verified: datetime | None) -> float:
        """根据验证时效计算得分 (1-10)"""
        if last_verified is None:
            return 1.0  # 从未验证

        days_since = (datetime.now() - last_verified).days

        if days_since <= 7:
            return 10.0
        elif days_since <= 30:
            return 7.0
        elif days_since <= 60:
            return 5.0
        else:
            return 2.0

    @classmethod
    def calculate_sync(
        cls,
        account: Account,
        forums: list[Forum] | None = None,
        ratios: dict[str, float] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """
        同步版权重计算（供批量循环调用，避免重复 db 查询）。

        Args:
            account: Account 对象
            forums: 关联的 Forum 列表，可选
            ratios: 权重比例字典，为 None 时使用 DEFAULT_WEIGHTS

        Returns:
            (推荐权重 1-10, 详细得分字典)
        """
        if ratios is None:
            ratios = cls.DEFAULT_WEIGHTS

        # 1. 计算平均等级得分
        if forums:
            levels: list[int] = [f.level for f in forums if f.level > 0]
            avg_level: float = sum(levels) / len(levels) if levels else 0.0
        else:
            avg_level = 0.0
        level_score = cls.calc_level_score(avg_level)

        # 2. 计算签到成功率得分
        if forums:
            total_signs: int = sum(f.history_total for f in forums)
            success_signs: int = sum(f.history_success for f in forums)
        else:
            total_signs, success_signs = 0, 0
        sign_score = cls.calc_sign_score(success_signs, total_signs)

        # 3. 账号状态得分
        status_score: float = cls.calc_status_score(account.status)

        # 4. 代理绑定得分
        proxy_score: float = cls.calc_proxy_score(account.proxy_id is not None)

        # 5. 验证时效得分
        verified_score: float = cls.calc_verified_score(account.last_verified)

        # 6. 加权计算总分 (使用动态比例)
        total_score: float = (
            level_score * ratios["level"]
            + sign_score * ratios["sign"]
            + status_score * ratios["status"]
            + proxy_score * ratios["proxy"]
            + verified_score * ratios["verified"]
        )

        # 7. 映射到 1-10 范围
        final_weight: int = max(1, min(10, round(total_score)))

        # 7.5 终态账号强制下限: banned/suspended/expired 权重锁定为 1
        _TERMINAL_STATUSES = {"banned", "suspended", "expired"}
        if account.status in _TERMINAL_STATUSES:
            final_weight = 1

        # 8. 构建详细得分报告
        details: dict[str, Any] = {
            "account_id": account.id,
            "account_name": account.name,
            "avg_level": round(avg_level, 1),
            "level_score": round(level_score, 1),
            "total_signs": total_signs,
            "success_rate": round(success_signs / max(total_signs, 1) * 100, 1),
            "sign_score": round(sign_score, 1),
            "status": account.status,
            "status_score": round(status_score, 1),
            "has_proxy": account.proxy_id is not None,
            "proxy_score": round(proxy_score, 1),
            "days_since_verified": (datetime.now() - account.last_verified).days if account.last_verified else None,
            "verified_score": round(verified_score, 1),
            "total_score": round(total_score, 1),
            "recommended_weight": final_weight,
            "ratios": {k: round(v, 2) for k, v in ratios.items()},
        }
        if account.status in _TERMINAL_STATUSES:
            details["note"] = f"账号状态为 {account.status}，权重强制设为 1"

        return final_weight, details

    @classmethod
    async def calculate(
        cls,
        account: Account,
        forums: list[Forum] | None = None,
        db=None,
    ) -> tuple[int, dict[str, Any]]:
        """
        异步版权重计算：自动从 settings 加载权重比例后委托给 calculate_sync。

        Args:
            account: Account 对象
            forums: 关联的 Forum 列表，可选
            db: Database 实例，用于读取自定义权重比例

        Returns:
            (推荐权重 1-10, 详细得分字典)
        """
        ratios = cls.DEFAULT_WEIGHTS
        if db is not None:
            ratios = await cls.get_weight_ratios(db)
        return cls.calculate_sync(account, forums, ratios)


class BionicDelay:
    """拟人化随机延迟驱动器 (基于高斯分布与生物钟权重)"""
    @staticmethod
    def get_delay(min_sec: float, max_sec: float) -> float:
        # float() 归一化: 退化区间 (min==max) 时 max() 会原样返回 int, 违反 -> float 契约
        min_sec = max(1.0, float(min_sec))
        max_sec = max(min_sec, float(max_sec))
        # 1. 基础高斯采样
        mean = (min_sec + max_sec) / 2
        sigma = (max_sec - min_sec) / 6
        delay = random.gauss(mean, sigma)
        
        # 2. 昼夜生理权重注入 (凌晨1-7点反应较慢)
        hour = datetime.now().hour
        if 1 <= hour <= 7:
            delay *= random.uniform(1.5, 2.2)
            
        # 3. 追加 ±20% 的真实随机扰动 (Jitter) 以破坏机器固定节拍
        jitter = random.uniform(0.8, 1.2)
        delay *= jitter
        
        # 4. 边界裁剪 (严格限制在 [min_sec, max_sec] 范围内)
        return max(min_sec, min(delay, max_sec))

    @staticmethod
    async def sleep(min_sec: float, max_sec: float):
        delay = BionicDelay.get_delay(min_sec, max_sec)
        await log_info(f"拟人化休眠 {delay:.1f}s")
        await asyncio.sleep(delay)


@dataclass
class BatchPostTask:
    """批量发帖任务配置"""
    id: str
    # 目标贴吧（支持多个）
    fname: str                              # 兼容旧字段
    fnames: list[str] = field(default_factory=list)  # 多贴吧列表（优先）
    accounts: list[int] = field(default_factory=list)
    # 发帖策略: round_robin（轮询）/ random（随机）/ weighted（加权）
    strategy: str = "round_robin"
    # 文案组合模式: random (随机) / strict (精准匹配：物料索引与贴吧索引绑定)
    pairing_mode: str = "random"
    # 账号临时权重覆盖（key=account_id, value=权重1–10）
    # 不为空时，覆盖数据库中的全局 post_weight
    weight_override: dict[int, int] = field(default_factory=dict)
    delay_min: float = 120.0  # 保守值：降低被检测风险
    delay_max: float = 600.0  # 保守值：降低被检测风险
    use_ai: bool = False
    ai_persona: str = None  # AI 人格选择（None = 自动按时段轮换）
    # 循环模式下贴吧轮询偏移量：每轮循环从不同贴吧开始，避免总是同一贴吧先发
    forum_offset: int = 0
    status: str = "pending"
    progress: int = 0
    total: int = 0
    start_time: datetime | None = None

    def get_fnames(self) -> list[str]:
        """获取目标贴吧列表（优先使用 fnames，回落 fname）"""
        if self.fnames:
            return self.fnames
        if self.fname:
            return [self.fname]
        return []


# ── 批量关注/取关防风控节奏 ──
# 关注/取关是百度风控的高敏操作，节奏必须显著慢于发帖：
# 基准间隔还会被 TimeWindowDispatcher 的时段倍率（0.8x~3.0x）进一步缩放
FOLLOW_ACTION_RPM = 3               # 单账号每分钟关注/取关上限（兜底限流）
FOLLOW_ACTION_DELAY = (15.0, 40.0)  # 同账号相邻操作的基准拟人间隔（秒）
FOLLOW_ACCOUNT_GAP = (90.0, 180.0)  # 账号间切换冷却（秒）


class _FollowFlowGate:
    """关注/取关域级并发闸门（fail-fast，拒绝叠加执行）。

    不用 asyncio.Lock：模块级 Lock 会绑定首个使用它的事件循环，在多事件循环
    场景（单测、多运行时）下会抛 RuntimeError；单事件循环内 check-and-set
    之间无 await 点，布尔位天然原子。
    """

    __slots__ = ("_locked",)

    def __init__(self):
        self._locked = False

    def try_lock(self) -> bool:
        if self._locked:
            return False
        self._locked = True
        return True

    def unlock(self) -> None:
        self._locked = False


_follow_flow_gate = _FollowFlowGate()


def bool_resp_err(resp: Any) -> str:
    """提取 aiotieba BoolResponse 的错误信息，返回空串表示成功。

    aiotieba 的 API 失败不抛异常（handle_exception 兜底），错误挂在响应对象
    的 .err 属性上；关注/取关等 BoolResponse 接口必须据此判定成败，try/except
    只能兜住本地与网络层未预期异常。
    """
    err = getattr(resp, "err", None)
    return str(err) if err is not None else ""


class BatchPostManager:
    """管理大规模异步发帖任务，支持三种账号调度策略"""

    def __init__(self, db: Database):
        self.db: Database = db
        self._active_tasks: dict[str, Any] = {}

    def _weighted_choice(self, accounts_with_weights: list[tuple[int, int]]) -> int:
        """
        加权随机抽样。

        Args:
            accounts_with_weights: [(account_id, weight), ...]

        Returns:
            被选中的 account_id
        """
        ids = [a[0] for a in accounts_with_weights]
        weights = [a[1] for a in accounts_with_weights]
        return random.choices(ids, weights=weights, k=1)[0]

    # 应完全排除出加权池的终态状态
    _EXCLUDED_STATUSES: set[str] = {"banned", "suspended", "expired"}

    async def _build_weighted_accounts(self, task: BatchPostTask, all_accounts: list[Account] | None = None) -> list[tuple[int, int]]:
        """
        构建账号+权重列表。临时覆盖优先于数据库全局权重。
        封禁/过期/停用账号会被自动排除。

        Returns:
            [(account_id, weight), ...]

        Note:
            预构建权重列表,避免在发帖循环中重复查询数据库(N+1问题)
        """
        # 优先使用传入的账号列表，避免重复查询
        if all_accounts is None:
            all_accounts = await self.db.get_accounts()
        account_map = {acc.id: acc for acc in all_accounts}

        result: list[tuple[int, int]] = []
        for acc_id in task.accounts:
            acc_obj = account_map.get(acc_id)

            # 终态账号直接排除，不参与加权选择
            if acc_obj and acc_obj.status in self._EXCLUDED_STATUSES:
                continue

            # 优先使用临时覆盖权重
            if acc_id in task.weight_override:
                weight: int = max(1, min(10, task.weight_override[acc_id]))
            else:
                weight = acc_obj.post_weight if acc_obj else 5
            result.append((acc_id, weight))
        return result

    async def _pick_account(self, task: BatchPostTask, step: int, weights: list[tuple[int, int]]) -> int:
        """
        根据任务策略选取本次发帖使用的账号 ID。

        Args:
            task: 任务对象
            step: 当前步骤序号（从 0 开始）
            weights: [(account_id, weight), ...]

        Returns:
            account_id

        Raises:
            ValueError: 当没有可用账号时
        """
        # 检查账号列表是否为空
        if not task.accounts:
            raise ValueError("没有可用的账号，请先配置发帖账号")

        if task.strategy in ("round_robin", "strict_round_robin"):
            return task.accounts[step % len(task.accounts)]
        elif task.strategy == "random":
            return random.choice(task.accounts)
        elif task.strategy == "weighted":
            if not weights:
                # 如果权重列表为空，回退到随机选择
                return random.choice(task.accounts)
            return self._weighted_choice(weights)
        else:
            return task.accounts[step % len(task.accounts)]

    @staticmethod
    def get_tactical_advice(err_msg: str) -> dict[str, str]:
        """战术情报分析：将生硬的报错转化为实战建议"""
        advice_map: dict[str, dict[str, str]] = {
            "用户没有权限": {
                "reason": "等级不足、被封禁或未关注该吧。",
                "action": "1. 运行【全域签到】提升等级(需≥4级)；\n2. 开启【安全原初打法】优先用关注老号；\n3. 检查账号是否被该吧吧务列入黑名单。"
            },
            "由于吧务设置": {
                "reason": "触发了该贴吧吧务自定义的小号/关键字拦截规则。",
                "action": "1. 启用 AI 强力改写混淆文案特征；\n2. 使用更高等级(>7级)的账号出战；\n3. 检查文案中是否含有直链。"
            },
            "内容中含有": {
                "reason": "触发了百度平台级敏感词库拦截。",
                "action": "1. 开启 AI 深度改写；\n2. 增加零宽字符密度；\n3. 尝试将敏感关键词用拼音或谐音替换。"
            },
            "验证码": {
                "reason": "发帖频率过高或账号处于风控高度侦察态。",
                "action": "1. 显著增加发帖延迟(建议>600s)；\n2. 前往【安全本营】进行一次拟人化养号维护；\n3. 更换代理 IP。"
            },
            "贴吧升级中": {
                "reason": "目标贴吧由于后台维护暂时关闭发帖功能。",
                "action": "1. 暂时跳过该点位；\n2. 1-2小时后再试。"
            }
        }
        
        for key, info in advice_map.items():
            if key in err_msg:
                return info
        return {
            "reason": "未知干扰，可能是由于网络不稳定或百度返回了非标准代码。",
            "action": "1. 尝试对该账号进行手工登录验证；\n2. 检查代理节点是否依然存活。"
        }

    async def _build_native_account_map(self, accounts: list[int]) -> dict[str, list[int]]:
        """
        预构建 贴吧名→原生账号ID列表 映射，避免在发帖循环中逐次查库 (N+1问题)。

        Returns:
            {fname: [account_id, ...]} - 已关注且 is_post_target=True 且未封禁的账号列表
        """
        from sqlalchemy import select

        async with self.db.async_session() as session:
            stmt = select(Forum.fname, Forum.account_id).where(
                Forum.is_post_target == True,
                Forum.is_banned == False,
                Forum.account_id.in_(accounts)
            ).order_by(Forum.account_id.asc())
            result = await session.execute(stmt)
            mapping: dict[str, list[int]] = {}
            for fname, acc_id in result.all():
                mapping.setdefault(fname, []).append(acc_id)
            return mapping

    async def _build_followed_account_map(self, accounts: list[int]) -> dict[str, list[int]]:
        """
        预构建 贴吧名→普通关注账号ID列表 映射 (仅 is_post_target=False，原生号由 native_map 单独处理)。

        Returns:
            {fname: [account_id, ...]} - 已关注且未封禁的普通关注账号列表
        """
        from sqlalchemy import select

        async with self.db.async_session() as session:
            stmt = select(Forum.fname, Forum.account_id).where(
                Forum.is_banned == False,
                Forum.is_post_target == False,
                Forum.account_id.in_(accounts)
            ).order_by(Forum.account_id.asc())
            result = await session.execute(stmt)
            mapping: dict[str, list[int]] = {}
            for fname, acc_id in result.all():
                mapping.setdefault(fname, []).append(acc_id)
            return mapping

    async def _build_banned_pairs(self, accounts: list[int]) -> set[tuple[int, str]]:
        """预构建已被吧务封禁的 (账号ID, 贴吧名) 组合（forums.is_banned 单源）。

        空降回落必须避开这批组合：签到链路已实证封禁的组合再撞墙只会白耗
        请求并给风控递证据（2026-10-01 电影吧事故：签到 08:07 已标记
        is_banned，发帖任务 08:50 仍空降发射遭 220012）。
        """
        from sqlalchemy import select

        async with self.db.async_session() as session:
            stmt = select(Forum.account_id, Forum.fname).where(
                Forum.is_banned == True,
                Forum.account_id.in_(accounts)
            )
            result = await session.execute(stmt)
            pairs = {(aid, fname) for aid, fname in result.all()}
            # 跨重启兜底：合并 settings 黑名单账本（空降组合的封禁标记落不了 Forum 行，
            # 只存在于账本；读取失败不阻断任务，退化为仅 Forum 表口径）
            try:
                pairs |= set(await self.db.get_permission_denied_ledger(accounts))
            except Exception:
                pass
            return pairs

    async def _pick_optimal_account_for_target(self, task: BatchPostTask, target_fname: str, step: int, weights: list[tuple[int, int]], native_map: dict[str, list[int]], followed_map: dict[str, list[int]], banned_pairs: set[tuple[int, str]] | None = None) -> int | None:
        """
        靶场智能撮合核心：优先寻找本号已关注且 is_post_target=True 的原生号
        这极大提高了防抽几率（本土作战）。同时跳过已被该吧封禁的账号。

        Args:
            native_map: 预构建的贴吧→原生安全账号映射
            followed_map: 预构建的贴吧→关注账号映射
            banned_pairs: 预构建的已知封禁 (账号ID, 贴吧名) 组合

        Returns:
            选中的账号 ID；该贴吧全部候选均已知封禁/权限不足时返回 None，
            由调用方将物料顺延，不再空降撞墙。
        """
        _denied = banned_pairs or set()

        def _pair_blocked(aid: int, fname: str) -> bool:
            # 已知权限不足（进程内记录）或已被吧务封禁（DB 标记）的组合一律不派发
            return is_permission_denied(aid, fname) or (aid, fname) in _denied

        # 严格轮询：从轮询位置向后搜索，优先找到已关注该吧的账号
        # 搜索顺序：原生号 → 关注号 → 纯轮询（空降）
        # 既保持全局均匀分配，又最大化成功率
        if task.strategy == "strict_round_robin":
            n = len(task.accounts)
            native_accounts = native_map.get(target_fname, [])
            available_accounts = followed_map.get(target_fname, [])
            for offset in range(n):
                candidate = task.accounts[(step + offset) % n]
                if candidate in native_accounts and not _pair_blocked(candidate, target_fname):
                    return candidate
            for offset in range(n):
                candidate = task.accounts[(step + offset) % n]
                if candidate in available_accounts and not _pair_blocked(candidate, target_fname):
                    return candidate
            # 空降回落：跳过已知权限不足/已封禁的 (账号, 贴吧) 组合，轮转起点不变
            for offset in range(n):
                candidate = task.accounts[(step + offset) % n]
                if not _pair_blocked(candidate, target_fname):
                    return candidate
            return None

        # 1. 优先尝试：安全原生号 (关注了该吧且设为发布目标)
        native_accounts = native_map.get(target_fname, [])
        if native_accounts:
            if task.strategy == "round_robin":
                # 从轮询位置向后搜索，找到第一个在原生列表中的账号，保持全局均匀
                n = len(task.accounts)
                for offset in range(n):
                    candidate = task.accounts[(step + offset) % n]
                    if candidate in native_accounts and not _pair_blocked(candidate, target_fname):
                        return candidate
                # 轮询模式下，如果找不到匹配的原生账号，继续轮询而非随机选择
                candidate = task.accounts[step % len(task.accounts)]
                if not _pair_blocked(candidate, target_fname):
                    return candidate
            elif task.strategy == "weighted":
                filtered = [(a, w) for a, w in weights if a in native_accounts and not _pair_blocked(a, target_fname)]
                if filtered:
                    return self._weighted_choice(filtered)
            eligible = [a for a in native_accounts if not _pair_blocked(a, target_fname)]
            if eligible:
                return random.choice(eligible)

        # 2. 次优尝试：普通关注号 (关注了该吧但未设为目标，或未勾选安全开关)
        available_accounts = followed_map.get(target_fname, [])
        if available_accounts:
            if task.strategy == "round_robin":
                n = len(task.accounts)
                for offset in range(n):
                    candidate = task.accounts[(step + offset) % n]
                    if candidate in available_accounts and not _pair_blocked(candidate, target_fname):
                        return candidate
                # 轮询模式下，如果找不到匹配的关注账号，继续轮询而非随机选择
                candidate = task.accounts[step % len(task.accounts)]
                if not _pair_blocked(candidate, target_fname):
                    return candidate
            elif task.strategy == "weighted":
                filtered = [(a, w) for a, w in weights if a in available_accounts and not _pair_blocked(a, target_fname)]
                if filtered:
                    return self._weighted_choice(filtered)
            eligible = [a for a in available_accounts if not _pair_blocked(a, target_fname)]
            if eligible:
                return random.choice(eligible)

        # 3. 最终回退：大盘调度策略 (空降兵打法)，同样避开已知权限不足/封禁的组合；
        #    全部候选都避开不了时返回 None（调用方顺延物料），不再无条件撞墙
        candidate = await self._pick_account(task, step, weights)
        if not _pair_blocked(candidate, target_fname):
            return candidate
        n = len(task.accounts)
        for offset in range(n):
            alt = task.accounts[(step + offset) % n]
            if not _pair_blocked(alt, target_fname):
                return alt
        return None

    async def execute_task(self, task: BatchPostTask, material_ids: list[int] | None = None) -> AsyncGenerator[dict[str, Any], None]:
        """
        执行批量发帖任务。支持多贴吧、三种策略、临时权重覆盖。

        Args:
            task: 任务配置对象
            material_ids: 可选，指定要使用的物料 ID 列表。为 None 时使用全局 pending 物料。

        Yields:
            dict: {status, tid/msg, progress, total, fname, account_id}
        """
        import httpx
        task.progress = 0

        # [风控增强] 执行前时段风险评估
        time_dispatcher = TimeWindowDispatcher()
        if time_dispatcher.is_quiet_hours():
            current_hour = datetime.now().hour
            await log_warn(
                f"⚠️ 时段风险检测: 当前 {current_hour}:00 处于高风险时段 (凌晨1-6点)，系统将自动启用双倍延迟保护"
            )

        # --- 授权门控与配额限制 ---
        am = await get_auth_manager()
        # 强制在任务启动前刷新一次本地状态，避免异步加载延迟导致的权限误判 (修复 AI 开启无效问题)
        _ = await am.check_local_status()
        is_pro = (am.status == AuthStatus.PRO)
        
        if not is_pro:
            # Free 版配额限制
            if len(task.accounts) > 1:
                task.accounts = task.accounts[:1]
                await log_warn("Free 版仅支持单账号发帖，已自动截断账号列表")
            
            if task.total > 3:
                task.total = 3
                await log_warn("Free 版单次任务上限为 3 帖，请升级 Pro 解锁无限火力")
                
            if task.use_ai:
                task.use_ai = False
                await log_warn("AI 变体功能仅对 Pro 用户开放，已自动降级为原始文案")
        # ------------------------

        fnames = task.get_fnames()
        if not fnames:
            yield {"status": "failed", "msg": "未指定目标贴吧"}
            return

        # [核平级编码修复] 强制确保该异步任务线程的输出编码为 UTF-8
        import sys
        if sys.platform == "win32":
            try:
                stdout_reconfigure = getattr(sys.stdout, "reconfigure", None)
                if stdout_reconfigure:
                    stdout_reconfigure(encoding='utf-8', errors='replace')
                stderr_reconfigure = getattr(sys.stderr, "reconfigure", None)
                if stderr_reconfigure:
                    stderr_reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass

        await log_info(
            f"启动批量发帖任务: {fnames} | 策略: {task.strategy} | 目标数: {task.total}"
        )

        # 获取所有可用账号
        if not task.accounts:
            active_acc = await self.db.get_active_account()
            if not active_acc:
                yield {"status": "failed", "msg": "未找到可用账号"}
                return
            task.accounts = [active_acc.id]

        # 预加载混淆器配置
        obf = await Obfuscator.from_db(self.db)

        # 预构建权重列表（避免每次循环都查数据库）
        # 同时复用此查询结果构建 account_map，避免重复查询
        all_accounts = await self.db.get_accounts()
        account_map = {acc.id: acc for acc in all_accounts}

        # [终态账号入口过滤] strict_round_robin 等轮询取号直接按 task.accounts 下标
        # 选取，不走加权池的排除逻辑；若不在此处统一收口，封禁/停用账号会被照常派发
        # （2026-09-21 hwdemtv3 全吧封禁后仍被 20:50 任务派发的事故根因）
        dropped_accounts: list[str] = []
        usable_account_ids: list[int] = []
        for aid in task.accounts:
            acc_info = account_map.get(aid)
            if acc_info is None:
                dropped_accounts.append(f"ID:{aid}(不存在)")
            elif acc_info.status in TERMINAL_ACCOUNT_STATUSES:
                dropped_accounts.append(f"{acc_info.user_name or acc_info.name}(状态:{acc_info.status})")
            else:
                usable_account_ids.append(aid)
        if dropped_accounts:
            await log_warn(f"任务账号池剔除终态账号: {', '.join(dropped_accounts)}")
        if not usable_account_ids:
            yield {"status": "failed", "msg": "任务账号全部不可用（封禁/停用/过期），请调整任务账号池"}
            return
        task.accounts = usable_account_ids

        weighted_accounts = await self._build_weighted_accounts(task, all_accounts)

        # 预构建贴吧→账号映射，避免循环中 N+1 查询
        native_map = await self._build_native_account_map(task.accounts)
        followed_map = await self._build_followed_account_map(task.accounts)
        # 已知封禁 (账号, 贴吧) 组合：空降回落也必须避开，否则会把账号往
        # 系统已知的封禁墙上撞（2026-10-01 电影吧事故缺口）
        banned_pairs = await self._build_banned_pairs(task.accounts)

        # 从数据库拉取物料：指定 ID 列表或全局 pending 物料
        if material_ids:
            pending_materials = await self.db.get_materials_by_ids(material_ids)
            # 只保留仍为 pending 状态的（防止并发任务争抢）
            pending_materials = [m for m in pending_materials if m.status == "pending"]
        else:
            pending_materials = await self.db.get_materials(status="pending")
        if not pending_materials:
            yield {"status": "failed", "msg": "物料池为空或没有待发(pending)物料，请先录入或重置状态"}
            return

        # 调整总执行次数不超过物料上限
        if task.total <= 0:
            yield {"status": "failed", "msg": "发帖数量未设置（total=0），请在任务配置中指定发帖数量"}
            return
        actual_total = min(task.total, len(pending_materials))
        if actual_total < task.total:
            await log_warn(f"可用 pending 物料不足：需要 {task.total} 条，实际可用 {len(pending_materials)} 条，已自动调整")
        task.total = actual_total

        # 每账号独立RPM限制器：替代全局 RateLimiter，实现精细化控制
        per_account_limiter = PerAccountRateLimiter(rpm=5)  # 每账号5帖/分
        # 账号-贴吧独立冷却跟踪器：防止同账号短时间跨多贴吧被检测
        af_tracker = AccountForumCooldown(cooldown_seconds=600)  # 10分钟独立冷却
        # 验证码熔断器：检测验证码后自动暂停账号
        captcha_breaker = CaptchaCircuitBreaker(cooldown_minutes=30, db=self.db)
        # 内容重复度检测器：避免发送高度相似内容（24h窗口，从发帖日志回种历史）
        similarity_detector = ContentSimilarityDetector(similarity_threshold=0.7, window_hours=24.0)
        await similarity_detector.seed_from_db(self.db)
        # 渐进式连续失败熔断器：连续失败N次后暂停，24h内重复触发逐级加重（状态持久化跨任务存续）
        failure_breaker = FailureCircuitBreaker(max_consecutive_failures=5, base_cooldown=30, db=self.db, scope="post")
        await failure_breaker.load()
        # 主帖存活率熔断（2026-11-30 hwdemtv5 事故整改）：窗口内平台侧死亡超阈的账号
        # 全程剔除出候选，防止手动恢复任务后立刻把账号放回火力位（闸门 fail-open）
        survival_breaker = SurvivalRateBreaker(self.db)
        survival_blocked_logged: set[int] = set()
        # 根据时段调整发帖延迟（复用顶部已创建的 time_dispatcher）
        delay_min, delay_max = time_dispatcher.get_adjusted_delay(task.delay_min, task.delay_max)

        # [重构核心] 智能化调度与多账号 Failover 循环体系
        material_ptr = 0
        consecutive_no_account_skips = 0  # 连续"无可用账号"跳过计数，用于检测死锁
        consecutive_unlaunched = 0  # 连续"账号侧预检跳过、未能进入发射"的物料数（用于提前收束本轮）
        survival_example_cache: dict[str, dict] = {}  # {fname: 存活反馈样本}（存活→AI 策略闭环）
        while task.progress < actual_total and material_ptr < len(pending_materials):
            current_material = pending_materials[material_ptr]
            
            # --- [Step 0: 阵地轮替与账号精准匹配] ---
            # strict 模式：物料索引与贴吧索引严格绑定（1对1精准匹配，不允许阵地跳转）
            # random 模式：物料索引轮替贴吧（负载均衡，允许冷却时动态跳转）
            # 循环偏移：每轮循环从不同贴吧开始，避免同一贴吧总是先发
            base_target_fname = fnames[(material_ptr + task.forum_offset) % len(fnames)]
            
            # [死锁检测] 检查是否还有任何账号可用（非熔断、非封禁、非停用/过期/暂停代理）
            survival_blocked_ids = await survival_breaker.blocked_ids(task.accounts)
            if survival_blocked_ids and survival_blocked_ids != survival_blocked_logged:
                await log_warn(
                    f"存活率熔断剔除候选账号: {sorted(survival_blocked_ids)}"
                    f"（窗口内平台侧死亡超阈，任务全程不放回）"
                )
                survival_blocked_logged = survival_blocked_ids
            available_account_ids = [
                aid for aid in task.accounts
                if not captcha_breaker.is_in_cooldown(aid)
                and not failure_breaker.is_in_cooldown(aid)
                and (aid in account_map and account_map[aid].status not in TERMINAL_ACCOUNT_STATUSES)
                and aid not in survival_blocked_ids
            ]
            if not available_account_ids:
                consecutive_no_account_skips += 1
                if consecutive_no_account_skips >= 3:
                    await log_warn("⚠️ 连续3个物料无可用账号（全部熔断/封禁/暂停），提前终止任务")
                    yield {
                        "status": "error",
                        "msg": f"所有账号均不可用（熔断/封禁），任务提前终止。已成功 {task.progress}/{task.total}",
                        "progress": task.progress, "total": task.total,
                    }
                    break
                # 还没达到阈值，跳过本物料等待账号恢复
                await log_warn(f"物料 [{current_material.id}] 暂无可用账号，跳过等待恢复 ({consecutive_no_account_skips}/3)")
                material_ptr += 1
                continue
            else:
                consecutive_no_account_skips = 0  # 有可用账号则重置计数
            
            # 容灾跟踪
            tried_accounts = set()
            max_account_retries = min(3, len(available_account_ids))
            success_for_this_material = False
            forum_skip_reason = ""  # 贴吧级拦截原因（非空=该物料应顺延而非判失败）
            last_err_summary = ""  # 末次拦截摘要（供流水如实记录尝试次数与错误）
            current_target_fname = base_target_fname  # 初始化，避免循环内未绑定
            # 发射追踪：本物料是否真的向贴吧提交过发帖请求。预检阶段的账号侧跳过
            # （熔断冷却/预热期/阵地冷却/凭据缺失/取不到 TBS）一条请求都没发出去，
            # 不能记成「物料失败」并给靶场记失败——此前正是如此，取号信息被风控时会在
            # 几十秒内把整个待发池标成 failed，并给每个目标吧记失败（3 次即踢出靶场）
            # （2026-11-24 体检）。物料侧的问题（内容重复度、执行链异常）仍按失败处理，
            # 否则坏物料会永远卡在待发队列头部。
            launched_any = False
            unlaunch_reason = ""  # 非空=本轮全是账号侧预检跳过，物料应顺延而非判失败
            
            for attempt_idx in range(max_account_retries):
                # 选取账号：传入 material_ptr+attempt_idx 以保证 Failover 时的轮转顺序
                account_id = await self._pick_optimal_account_for_target(
                    task, base_target_fname, material_ptr + attempt_idx, weighted_accounts, native_map, followed_map, banned_pairs
                )
                if account_id is None:
                    # 该贴吧全部候选账号均已知封禁/权限不足：不再空降撞墙，
                    # 物料顺延由外层轮转换吧（material_ptr 由循环末尾统一前进）
                    if not forum_skip_reason:
                        forum_skip_reason = "候选账号均已被该吧封禁/权限不足"
                    break

                # 强行排除重复尝试
                if account_id in tried_accounts:
                    remaining = [aid for aid in task.accounts if aid not in tried_accounts]
                    if not remaining: break
                    account_id = random.choice(remaining)
                
                tried_accounts.add(account_id)
                current_target_fname = base_target_fname
                
                # --- [状态预检] ---
                # 以下预检跳过都是「账号侧暂时不可用」：一条发帖请求都没发，标记原因，
                # 收尾时按顺延处理（不记物料失败、不给靶场记失败）
                if captcha_breaker.is_in_cooldown(account_id) or failure_breaker.is_in_cooldown(account_id):
                    unlaunch_reason = "账号熔断冷却中"
                    continue

                # [防检测] 代理预热期检查：新绑定代理的账号在预热期内不允许发帖
                from .proxy import get_warmup_manager
                warmup_mgr = get_warmup_manager()
                if await warmup_mgr.needs_warmup(self.db, account_id):
                    remaining = await warmup_mgr.get_remaining_hours(self.db, account_id)
                    await log_warn(
                        f"账号 [{account_id}] 代理预热期中，剩余 {remaining:.1f}h，跳过发帖"
                    )
                    unlaunch_reason = "账号处于代理预热期"
                    continue

                # 阵地冷却检查与动态跳转
                if not af_tracker.can_post(account_id, current_target_fname):
                    if task.pairing_mode == "strict":
                        # 严格配对模式：不允许阵地跳转，该账号此贴吧冷却中则换号
                        unlaunch_reason = "账号-贴吧冷却中(严格配对)"
                        continue
                    alt_fname = await af_tracker.get_available_forum(account_id, fnames)
                    if alt_fname:
                        current_target_fname = alt_fname
                    else:
                        unlaunch_reason = "账号-贴吧冷却中(无可用阵地)"
                        continue # 该账号没坑位了，换下一个号尝试本物料
                
                acc = account_map.get(account_id)
                if not acc or acc.status in TERMINAL_ACCOUNT_STATUSES:
                    unlaunch_reason = "账号状态不可用"
                    continue
                
                # 独立限流等待
                await per_account_limiter.wait_if_needed(account_id)
                
                creds = await get_account_credentials(self.db, account_id)
                if not creds:
                    unlaunch_reason = "账号凭据缺失"
                    continue
                _, bduss, stoken, proxy_id, cuid, ua = creds

                # --- [Step 1: 文案重组与仿生微扰] ---
                title = current_material.title
                content = current_material.content
                
                # AI 改写
                if task.use_ai:
                    optimizer = AIOptimizer(self.db)
                    try:
                        # 存活反馈闭环：存活标题作风格正例、被系统删除标题作反例注入 prompt
                        if current_target_fname not in survival_example_cache:
                            try:
                                survival_example_cache[current_target_fname] = await self.db.get_survival_examples(
                                    fname=current_target_fname
                                )
                            except Exception as surv_err:
                                await log_warn(f"存活样本查询失败（跳过注入）: {surv_err}")
                                survival_example_cache[current_target_fname] = {"positive": [], "negative": []}
                        surv_examples = survival_example_cache[current_target_fname]
                        if not surv_examples["positive"] and not surv_examples["negative"]:
                            surv_examples = None
                        s_ai, opt_t, opt_c, _ = await asyncio.wait_for(
                            optimizer.optimize_post(title, content, persona=task.ai_persona,
                                                    survival_examples=surv_examples),
                            timeout=30.0
                        )
                        if s_ai:
                            # 只采纳正文改写；标题保持入库规范格式——片名即检索价值，
                            # 标题侧的长尾词注入是营销模式源头（2026-09-22 内容池整改口径）
                            content = opt_c
                            await self.db.update_material_ai(current_material.id, title, content)
                    except Exception as ai_err:
                        await log_warn(f"AI改写失败，使用原文: {ai_err}")
                    finally:
                        await optimizer.close()
                
                # [关键强化] 集成动态风控混淆 (注入随机符号、零宽字符、拟人化间距、语义乱序)
                safe_content = obf.obfuscate_all(content)
                
                # 重复度熔断
                passed, _ = await similarity_detector.check(title, safe_content)
                if not passed:
                    # 物料自身的问题：按失败落库（不再占待发队列），流水如实写明原因
                    # （此前日志写「已跳过」，落库却是「N个账号均失败/末次拦截:未知」）
                    last_err_summary = "历史重复度过高"
                    await log_warn(f"物料 [{current_material.id}] 历史重复度过高，本物料不再发送")
                    break # 该物料本身有问题，不再换号试，直接换物料

                # --- [Step 2: 仿真协议发射链] ---
                commit_started = False   # 提交请求是否已发出（发出后结果未知时不得换号重发）
                try:
                    async with await create_client(self.db, bduss, stoken, proxy_id=proxy_id, cuid=cuid, ua=ua) as client:
                        # 2.1 模拟个人身份获取 (产生轨迹并获取 TBS)
                        try: await client.get_self_info()
                        except Exception: pass  # 非关键操作，TBS获取失败会在后续判断中跳过
                        if not getattr(client.account, 'tbs', None):
                            unlaunch_reason = "取号信息失败，未获取到 TBS(网络/风控)"
                            continue
                        
                        # 2.2 仿生预热浏览 (模拟进入贴吧首页)
                        quoted_fname = urllib.parse.quote(current_target_fname)

                        # 代理处理：统一走 core/proxy 的单源构建
                        # （SOCKS5/HTTP 认证信息的 URL 嵌入与转义保持一致）
                        from .proxy import build_proxy_url_from_model
                        proxy_url = await build_proxy_url_from_model(self.db, proxy_id)

                        # 请求头：统一走 core/web_poster 的单源构建
                        from .web_poster import build_web_headers, normalize_web_content, build_thread_payload, prewarm_and_commit_thread
                        headers = build_web_headers(bduss, stoken, quoted_fname, ua)
                        # 安全提示：headers 中包含敏感凭证(BDUSS/STOKEN)，禁止在日志中打印此对象

                        # 统一使用 proxy_url（凭据已嵌入），不再单独传 auth 参数
                        # 使用 try-finally 确保 HTTP 客户端在所有情况下都能正确关闭
                        _http_client = httpx.AsyncClient(proxy=proxy_url)
                        async with _http_client as http_client:
                            forum_info = await client.get_forum(current_target_fname)
                            # get_forum 失败同样不抛异常（handle_exception 包装）：拿不到 fid 还继续提交，
                            # 只会用 fid=0 撞出一次注定失败的发射，并给目标吧记一次失败
                            forum_err = getattr(forum_info, "err", None)
                            if isinstance(forum_err, BaseException) or not getattr(forum_info, 'fid', 0):
                                unlaunch_reason = "获取吧信息失败(网络/风控)"
                                await log_warn(f"获取吧信息失败，本物料不进入发射 @{current_target_fname}: {forum_err or '无 fid'}")
                                continue
                            post_body = build_thread_payload(
                                current_target_fname,
                                getattr(forum_info, 'fid', 0),
                                client.account.tbs,
                                title,
                                normalize_web_content(safe_content),
                            )

                            commit_started = True
                            res_json = await prewarm_and_commit_thread(
                                http_client, headers, quoted_fname, post_body,
                                commit_timeout=25.0,
                            )
                            # 提交请求已经发出：此后无论结果如何都算「进入过发射」
                            launched_any = True
                            consecutive_unlaunched = 0

                            # 成功须同时满足 err_code 显式为 0 且带有效 tid（与手动发帖 post.py 同口径）。
                            # 此前 err_code 缺失也按 0 处理：畸形响应会被记成 success 且 posted_tid=0
                            data = res_json.get("data") if isinstance(res_json, dict) else None
                            tid = data.get("tid") if isinstance(data, dict) else 0
                            if not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
                                tid = 0
                            err_code = res_json.get("err_code") if isinstance(res_json, dict) else None

                            if err_code == 0 and tid:
                                success_for_this_material = True
                                try:
                                    task.progress += 1
                                    await failure_breaker.record_success(account_id)
                                    await af_tracker.record_post(account_id, current_target_fname)
                                    await similarity_detector.record(title, safe_content)
                                    # 物料状态落库是「已发出」的唯一凭据：写失败则下一轮会把同一物料
                                    # 再发一遍，故失败后重试一次
                                    for _write_attempt in (1, 2):
                                        try:
                                            await self.db.update_material_status(
                                                current_material.id, "success",
                                                posted_fname=current_target_fname, posted_tid=tid,
                                                posted_account_id=account_id, posted_time=datetime.now(),
                                                task_id=str(task.id)
                                            )
                                            break
                                        except Exception as write_ex:
                                            if _write_attempt == 2:
                                                raise
                                            await log_warn(f"物料 [{current_material.id}] 状态落库失败，重试一次: {write_ex}")
                                    # 进度上报紧随关键写入之后：守护进程靠这条更新落库任务进度，
                                    # 不能让它排在可能失败的记账操作后面（一旦后面抛异常就上报不出去）
                                    yield {
                                        "status": "success", "tid": tid, "fname": current_target_fname,
                                        "account_id": account_id,
                                        "account_name": acc.user_name or acc.name if acc else f"账号(ID:{account_id})",
                                        "title": title,
                                        "material_id": current_material.id,
                                        "progress": task.progress, "total": task.total,
                                    }
                                    # 以下为非关键记账，失败只记日志（帖子已发出且物料已落库）
                                    # --- 集成：流水持久化（content 供相似度检测器跨任务回种） ---
                                    await self.db.add_batch_post_log(
                                        task_id=str(task.id),
                                        account_id=account_id,
                                        account_name=acc.user_name or acc.name if acc else f"账号(ID:{account_id})",
                                        fname=current_target_fname,
                                        title=title,
                                        tid=tid,
                                        status="success",
                                        data={"progress": task.progress, "total": task.total, "content": safe_content}
                                    )
                                    acc_display = acc.user_name or acc.name if acc else f"账号(ID:{account_id})"
                                    await log_info(f"[{task.strategy}] 成功: {acc_display} @ {current_target_fname} ({task.progress}/{task.total})")
                                    # 记录靶场击穿
                                    await self.db.update_target_pool_status(current_target_fname, is_success=True)
                                    # yield 必须先于仿生休眠：休眠动辄数分钟，若放在 sleep 后
                                    # 守护进程的进度落库会滞后整整一个发帖间隔
                                    if task.progress < actual_total:
                                        await BionicDelay.sleep(delay_min, delay_max)
                                except Exception as book_ex:
                                    # 帖子已经发出：收尾落库/休眠失败绝不能当成发射失败。
                                    # 此前它落进外层「执行链异常」——给刚成功的账号记一次失败，
                                    # 并换号把同一条物料再发一遍（2026-11-24 体检）
                                    await log_error(f"发帖成功但收尾落库异常 (TID:{tid} @ {current_target_fname}): {book_ex}")
                                break  # 退出账号重试循环
                            elif err_code is None:
                                # 响应里没有 err_code（或根本不是 JSON 对象）：无法判断服务端是否已建帖
                                # （手动发帖路径同样视为失败）。不记成功，也不换号硬撞——按失败落库并提示人工核对
                                last_err_summary = "响应异常: 缺少 err_code，请到帖子管理核对是否已发出"
                                await log_error(
                                    f"发帖响应异常（缺少 err_code）@ {current_target_fname} "
                                    f"物料[{current_material.id}]: {str(res_json)[:200]}"
                                )
                                break  # 退出账号重试循环
                            elif err_code == 0:
                                # 声称成功却没有 tid：无法追踪的畸形响应。不记成功，也不敢换号重发
                                # （服务端可能已经建帖）——按失败落库并提示人工核对
                                last_err_summary = "响应异常: err_code=0 但无 tid，请到帖子管理核对是否已发出"
                                await log_error(
                                    f"发帖响应异常（err_code=0 但无 tid）@ {current_target_fname} "
                                    f"物料[{current_material.id}]: {str(res_json)[:200]}"
                                )
                                break  # 退出账号重试循环
                            else:
                                err_msg = str(res_json.get('error') or res_json)
                                acc_display = acc.user_name or acc.name if acc else f"账号(ID:{account_id})"
                                _need_vcode = ((res_json.get("data") or {}).get("vcode") or {}).get("need_vcode") or 0
                                last_err_summary = (str(res_json.get('error') or '').strip()
                                                    or (f"err_code={err_code}" if err_code else "未知拦截"))[:80]
                                # 验证码与熔断逻辑集成
                                await captcha_breaker.check_and_trigger(account_id, err_msg, err_code)
                                await failure_breaker.record_failure(account_id)

                                # 封禁逻辑识别（统一风控分类器）
                                from .risk import is_account_ban_error, is_silent_intercept_error
                                if err_code == 4 or is_account_ban_error(err_msg):
                                    if "本吧" in err_msg:
                                        await self.db.mark_forum_banned(account_id, current_target_fname, reason="发射检测吧封")
                                        await self.db.update_target_pool_status(current_target_fname, is_success=False, error_reason="发射检测吧封")
                                        # 本吧封禁与权限不足同属 (账号,吧) 组合级拦截：补进程内
                                        # 标记 + 账本落库，否则本任务内与重启后都会再撞同一堵墙
                                        record_permission_denied(account_id, current_target_fname, "发射检测吧封")
                                        await persist_permission_denied(self.db, account_id, current_target_fname, "发射检测吧封")
                                    else:
                                        await self.db.update_account_status(account_id, "banned")
                                        # 同步剔除内存态：后续物料仍会按 task.accounts/加权池
                                        # 选中该账号，只写库不清内存等于白拦（同一任务内继续撞墙）
                                        task.accounts = [a for a in task.accounts if a != account_id]
                                        account_map.pop(account_id, None)
                                        weighted_accounts = [aw for aw in weighted_accounts if aw[0] != account_id]
                                        await log_warn(f"账号 {acc_display} 已被全吧封禁，本轮任务剩余物料不再使用该账号")

                                # 权限不足识别：贴吧级限制 → 物料顺延（下轮轮转自然换吧）
                                elif "没有权限" in err_msg or "权限不足" in err_msg or "无权" in err_msg:
                                    await self.db.mark_forum_banned(account_id, current_target_fname, reason="用户没有权限")
                                    await self.db.update_target_pool_status(current_target_fname, is_success=False, error_reason="用户没有权限")
                                    record_permission_denied(account_id, current_target_fname, "用户没有权限")
                                    await persist_permission_denied(self.db, account_id, current_target_fname, "用户没有权限")
                                    await log_permission_denied(account_id, acc_display, current_target_fname, "用户没有权限")
                                    forum_skip_reason = "权限不足"
                                    break  # 退出账号重试循环，让外层顺延物料
                                elif "等级" in err_msg or "级别" in err_msg:
                                    await self.db.mark_forum_banned(account_id, current_target_fname, reason=f"等级限制: {err_msg}")
                                    await self.db.update_target_pool_status(current_target_fname, is_success=False, error_reason=f"等级限制: {err_msg}")
                                    record_permission_denied(account_id, current_target_fname, err_msg)
                                    await persist_permission_denied(self.db, account_id, current_target_fname, "等级限制")
                                    await log_permission_denied(account_id, acc_display, current_target_fname, err_msg)
                                    forum_skip_reason = "等级限制"
                                    break  # 退出账号重试循环，让外层顺延物料
                                elif is_silent_intercept_error(err_msg, err_code) and not _need_vcode:
                                    # 静默拦截（如 220012）：无错误文本的发帖拒绝，实证为账号在
                                    # 封禁状态下发帖（2026-10-01 电影吧吧务单吧封禁、2026-09-21
                                    # hwdemtv3 全吧封禁均返回此码）→ 按贴吧级拦截处置：标记该吧 +
                                    # 物料顺延，避免任务内后续账号继续撞同一堵墙。
                                    # need_vcode=1 时属验证码挑战，走下方换号重试分支。
                                    await self.db.mark_forum_banned(account_id, current_target_fname, reason=f"发帖静默拦截({err_code})疑似吧务封禁")
                                    await self.db.update_target_pool_status(current_target_fname, is_success=False, error_reason=f"发帖静默拦截({err_code})")
                                    record_permission_denied(account_id, current_target_fname, f"发帖静默拦截({err_code})")
                                    await persist_permission_denied(self.db, account_id, current_target_fname, f"发帖静默拦截({err_code})")
                                    await log_permission_denied(account_id, acc_display, current_target_fname, f"发帖静默拦截({err_code})")
                                    forum_skip_reason = f"发帖静默拦截({err_code})疑似吧务封禁"
                                    break  # 退出账号重试循环，让外层顺延物料
                                else:
                                    await log_warn(f"账号 {acc_display} 发射遭拦截: {err_msg}，准备换号重试...")
                except Exception as ex:
                    acc_info = account_map.get(account_id)
                    acc_display = acc_info.user_name or acc_info.name if acc_info else f"账号(ID:{account_id})"
                    await log_error(f"执行链异常 ({acc_display} @ {current_target_fname}): {str(ex)}")
                    last_err_summary = f"执行链异常: {str(ex)}"[:80]
                    await failure_breaker.record_failure(account_id)
                    if commit_started:
                        # 提交请求已经发出，但没拿到可解析的响应（超时 / 非 JSON）：服务端可能已经
                        # 建帖。换号重发会把同一条物料再发一遍——按失败落库并提示人工核对，不再重试
                        launched_any = True
                        consecutive_unlaunched = 0
                        last_err_summary = "提交后未收到有效响应(超时/非JSON)，请到帖子管理核对是否已发出"
                        break  # 退出账号重试循环

            # --- 本物料收尾：成功 / 贴吧级顺延 / 账号侧未发射顺延 / 真失败 ---
            if success_for_this_material:
                consecutive_unlaunched = 0
            elif forum_skip_reason:
                consecutive_unlaunched = 0
                # 贴吧级拦截（权限不足/等级限制/静默拦截/候选全封禁）：
                # 不标记物料失败，物料顺延由下轮轮转自然换吧
                await self.db.add_batch_post_log(
                    task_id=str(task.id),
                    fname=current_target_fname,
                    status="skip",
                    message=f"贴吧{forum_skip_reason}，物料顺延: {current_target_fname}",
                    title=current_material.title,
                    data={"progress": task.progress, "total": task.total}
                )
                yield {"status": "skipped", "msg": f"贴吧 [{current_target_fname}] {forum_skip_reason}，该物料已顺延至下轮", "progress": task.progress, "total": task.total}
            elif unlaunch_reason and not launched_any:
                # 账号侧预检跳过：一条发帖请求都没发出去。物料保持 pending 顺延到下一轮，
                # 不记物料失败、不给目标吧记失败（靶场连续失败 3 次会被停用）。
                consecutive_unlaunched += 1
                await self.db.add_batch_post_log(
                    task_id=str(task.id),
                    fname=base_target_fname,
                    status="skip",
                    message=f"{unlaunch_reason}，物料保持待发顺延: {base_target_fname}",
                    title=current_material.title,
                    data={"progress": task.progress, "total": task.total, "launched": False}
                )
                yield {"status": "skipped", "msg": f"[{base_target_fname}] {unlaunch_reason}，物料保持待发 ({consecutive_unlaunched}/3)", "progress": task.progress, "total": task.total}
                if consecutive_unlaunched >= 3:
                    # 连续几个物料都卡在账号侧：本轮继续扫下去只会把整个待发池逐条记一遍顺延。
                    # 提前收束，物料原样留给账号恢复后的下一轮（轮询兜底会再派发）
                    await log_warn("⚠️ 连续3个物料未能进入发射（账号冷却/凭据/取号失败），提前结束本轮，物料保持待发")
                    yield {
                        "status": "error",
                        "msg": f"连续 {consecutive_unlaunched} 个物料未能进入发射（{unlaunch_reason}），本轮提前结束。已成功 {task.progress}/{task.total}",
                        "progress": task.progress, "total": task.total,
                    }
                    break
            else:
                consecutive_unlaunched = 0
                # --- 集成：失败流水持久化（如实记录尝试账号数与末次拦截，
                # 替代"多账号均告失败"的笼统文案——单账号任务只试1次也曾写作"多账号"）---
                _tried_n = len(tried_accounts)
                await self.db.add_batch_post_log(
                    task_id=str(task.id),
                    fname=base_target_fname,
                    status="error",
                    message=f"物料经{_tried_n}个账号尝试均告失败（末次拦截: {last_err_summary or '未知'}）",
                    title=current_material.title,
                    data={"progress": task.progress, "total": task.total, "tried_accounts": _tried_n, "last_error": last_err_summary}
                )
                await self.db.update_material_status(current_material.id, "failed", last_error=f"{_tried_n}个账号 Failover 均失败: {last_err_summary or '未知'}", task_id=str(task.id))
                # 记录靶场拦截
                await self.db.update_target_pool_status(base_target_fname, is_success=False, error_reason=f"多账号尝试均失败（末次: {last_err_summary or '未知'}）")
                yield {"status": "error", "msg": f"物料发帖失败：{_tried_n}个账号尝试均被拦截（{last_err_summary or '未知'}）", "progress": task.progress, "total": task.total}

            material_ptr += 1

        task.status = "completed"
        await log_info(f"批量发帖任务完成: {fnames} | 成功: {task.progress}/{task.total}")

    async def reply_to_thread(self, account_id: int, fname: str, tid: int, content: str) -> tuple[bool, str]:
        """基础回帖/自顶实现。返回 (是否成功, 失败原因)，供自顶流水记录。"""
        from .account import get_account_credentials
        from .client_factory import create_client
        from .obfuscator import Obfuscator

        # 预构建账号名映射
        _all_accs = await self.db.get_accounts()
        _reply_acc_name = next((a.user_name or a.name or f"账号(ID:{a.id})" for a in _all_accs if a.id == account_id), f"账号(ID:{account_id})")

        creds = await get_account_credentials(self.db, account_id)
        if not creds: return False, "未找到账号凭证"

        _, bduss, stoken, proxy_id, cuid, ua = creds
        async with await create_client(self.db, bduss, stoken, proxy_id=proxy_id, cuid=cuid, ua=ua) as client:
            await client.get_self_info()
            if not getattr(client.account, 'tbs', None): return False, "获取凭证(TBS)失败"

            obf = await Obfuscator.from_db(self.db)
            safe_content = obf.obfuscate_all(content)
            try:
                resp = await client.add_post(fname, tid, safe_content)
            except Exception as e:
                # 只兜本地/网络层未预期异常：API 层错误不会抛出，而是挂在返回值的 .err 上
                resp, err_obj = None, e
            else:
                err_obj = getattr(resp, "err", None)

            # 成败以 BoolResponse 的真值为准（真 = 无 .err）。此前不看返回值直接判成功：
            # 验证码、吧内禁言、帖子已删都被记成「已发出」，3 分钟后校验不到楼层被误判为
            # 被吞并给账号记击，下方吧务封禁熔断也因此不可达（2026-11-24 体检）
            if resp:
                return True, ""

            # 识别吧务封禁（统一风控分类器）
            from .risk import extract_err_code, is_forum_ban_error
            err_str = str(err_obj) if err_obj is not None else "未知错误"
            err_code = getattr(err_obj, "code", 0)
            if not isinstance(err_code, int):
                err_code = extract_err_code(err_str)
            await log_error(f"自顶回帖失败 [TID:{tid}]: {err_str}")

            if is_forum_ban_error(err_str, err_code):
                # 标记位熔断：不再删除记录，而是设为封禁并停止发帖许可
                await self.db.mark_forum_banned(account_id, fname, reason="回帖触发吧务封禁 (3250004)")
                await self.db.update_target_pool_status(fname, is_success=False, error_reason="回帖触发吧务封禁")
                try:
                    unfollow_resp = await client.unfollow_forum(fname)
                    unfollow_err = bool_resp_err(unfollow_resp)
                    if unfollow_err:
                        await log_warn(f"回帖熔断取消关注失败: {unfollow_err}")
                except Exception as ue:
                    await log_warn(f"回帖熔断取消关注失败: {ue}")

                # 寻找关联物料并关闭自动回帖，防止持续背刺
                async with self.db.async_session() as session:
                    from ..db.models import MaterialPool
                    from sqlalchemy import update
                    _ = await session.execute(
                        update(MaterialPool).where(MaterialPool.posted_tid == tid).values(is_auto_bump=False)
                    )
                    await session.commit()
                await log_warn(f"账号 {_reply_acc_name} 在 {fname} 遭遇封禁，已转入标记熔断并紧急关闭 TID:{tid} 的自动回帖。")
                return False, f"吧务封禁: {err_str}"

            return False, err_str

    async def unfollow_forums_bulk(
        self,
        fnames: list[str],
        progress_callback=None,
        account_ids: list[int] | None = None,
    ):
        """批量取消关注入口：域级并发闸门 fail-fast，实际逻辑见 _unfollow_forums_bulk_impl。"""
        if not _follow_flow_gate.try_lock():
            result: dict[str, list[dict[str, Any]]] = {"success": [], "failed": [], "skipped": []}
            result["failed"].append({"account_id": None, "fname": None, "reason": "已有批量关注/取关任务在执行"})
            await log_warn("批量取关并发防护触发：已有关注/取关任务在执行，本次调用被拒绝")
            return result
        try:
            return await self._unfollow_forums_bulk_impl(fnames, progress_callback, account_ids)
        finally:
            _follow_flow_gate.unlock()

    async def _unfollow_forums_bulk_impl(
        self,
        fnames: list[str],
        progress_callback=None,
        account_ids: list[int] | None = None,
    ):
        """
        批量取消关注并清理数据库记录。
        内置反风控防护：PerAccountRateLimiter / CaptchaCircuitBreaker /
        FailureCircuitBreaker / BionicDelay / TimeWindowDispatcher / 账号间延迟。
        节奏参数见模块级 FOLLOW_* 常量（RPM=3、操作间隔 15~40s、账号间 90~180s）。

        Returns:
            dict: {"success": [...], "failed": [...], "skipped": [...]}，
                  结构与 follow_forums_bulk 一致；三项全空表示无账号关注（已直接清理本地记录）。
        """
        from .account import get_account_credentials
        from .risk import is_not_followed_error

        result: dict[str, list[dict[str, Any]]] = {"success": [], "failed": [], "skipped": []}

        fnames = [f for f in dict.fromkeys(fnames) if f and str(f).strip()]
        if not fnames:
            await log_warn("批量取关：目标贴吧列表为空，跳过")
            return result

        # ---- 反风控组件初始化 ----
        rate_limiter = PerAccountRateLimiter(rpm=FOLLOW_ACTION_RPM)
        captcha_breaker = CaptchaCircuitBreaker(cooldown_minutes=30, db=self.db)
        failure_breaker = FailureCircuitBreaker(max_consecutive_failures=3, base_cooldown=60, db=self.db, scope="unfollow")
        await failure_breaker.load()
        await captcha_breaker.load()
        time_window = TimeWindowDispatcher(quiet_start=1, quiet_end=6)

        # 1. 识别受影响的账号；账号详情页可限制为单个账号取关。
        all_affected_account_ids = await self.db.get_account_ids_following_forums(fnames)
        if account_ids is None:
            account_ids = all_affected_account_ids
        else:
            account_ids = [aid for aid in account_ids if aid in all_affected_account_ids]

        # 跟踪每个账号成功取关的贴吧 {(account_id, fname)}
        successful_unfollows: set[tuple[int, str]] = set()
        # 跟踪完全未尝试取关的账号（熔断/无凭证跳过）
        skipped_accounts: set[int] = set()

        # 如果没有账号关注这些吧，直接清理数据库
        if not account_ids:
            _ = await self.db.delete_forum_memberships_globally(fnames)
            _ = await self.db.delete_target_pool_by_fnames(fnames)
            await log_info(f"[{', '.join(fnames)}] 无账号关注记录，已直接清理本地数据。")
            return result

        # 预构建账号 ID -> 名称映射
        _unf_acc_list = await self.db.get_accounts()
        _unf_acc_name_map = {a.id: (a.user_name or a.name or f"账号(ID:{a.id})") for a in _unf_acc_list}

        total_actions = len(account_ids) * len(fnames)
        current_action = 0
        failed_count = 0

        for acc_idx, acc_id in enumerate(account_ids):
            # ---- 账号间延迟 ----
            if acc_idx > 0:
                account_gap = BionicDelay.get_delay(*FOLLOW_ACCOUNT_GAP)
                await log_info(f"账号切换冷却，休眠 {account_gap:.0f}s 后处理账号 {_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')}...")
                await asyncio.sleep(account_gap)

            # ---- 熔断检查 ----
            if captcha_breaker.is_in_cooldown(acc_id):
                await log_warn(f"账号 [{_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')}] 验证码熔断中，跳过取关")
                skipped_accounts.add(acc_id)
                result["skipped"].append({"account_id": acc_id, "fname": None, "reason": "验证码熔断中"})
                current_action += len(fnames)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                continue
            if failure_breaker.is_in_cooldown(acc_id):
                await log_warn(f"账号 [{_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')}] 连续失败熔断中，跳过取关")
                skipped_accounts.add(acc_id)
                result["skipped"].append({"account_id": acc_id, "fname": None, "reason": "连续失败熔断中"})
                current_action += len(fnames)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                continue

            creds = await get_account_credentials(self.db, acc_id)
            if not creds:
                skipped_accounts.add(acc_id)
                result["skipped"].append({"account_id": acc_id, "fname": None, "reason": "无法获取账号凭证"})
                current_action += len(fnames)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                continue

            _, bduss, stoken, proxy_id, cuid, ua = creds
            acc_start = current_action
            breaker_tripped = False  # 本账号内连续失败熔断触发标记（触发即中断剩余目标）
            try:
                async with await create_client(
                    self.db,
                    bduss=bduss,
                    stoken=stoken,
                    proxy_id=proxy_id,
                    cuid=cuid,
                    ua=ua
                ) as client:
                    for f_idx, fname in enumerate(fnames):
                        # ---- RPM 限流 ----
                        await rate_limiter.wait_if_needed(acc_id)

                        # ---- 熔断二次检查 ----
                        if captcha_breaker.is_in_cooldown(acc_id):
                            await log_warn(f"账号 [{_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')}] 验证码熔断，跳过 [{fname}]")
                            result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "验证码熔断"})
                            current_action += 1
                            if progress_callback:
                                await progress_callback(current_action, total_actions)
                            continue
                        if failure_breaker.is_in_cooldown(acc_id):
                            await log_warn(f"账号 [{_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')}] 连续失败熔断中，跳过 [{fname}]")
                            result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "连续失败熔断中"})
                            current_action += 1
                            if progress_callback:
                                await progress_callback(current_action, total_actions)
                            continue

                        # aiotieba 的 BoolResponse 语义：API 失败不抛异常，错误挂在 .err 上
                        try:
                            resp = await client.unfollow_forum(fname)
                            err_msg = bool_resp_err(resp)
                        except Exception as e:  # 仅兜住本地/网络层未预期异常
                            err_msg = str(e)

                        if not err_msg:
                            successful_unfollows.add((acc_id, fname))
                            result["success"].append({"account_id": acc_id, "fname": fname})
                            await log_info(f"账号 {_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')} 已成功取消关注 [{fname}]")
                            await failure_breaker.record_success(acc_id)
                        elif is_not_followed_error(err_msg):
                            # 幂等达成：服务器本就未关注（本地记录滞后），按成功处理并清理记录
                            successful_unfollows.add((acc_id, fname))
                            result["success"].append({"account_id": acc_id, "fname": fname})
                            await log_info(f"账号 {_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')} 本就未关注 [{fname}]，幂等清理本地记录")
                        else:
                            failed_count += 1
                            result["failed"].append({"account_id": acc_id, "fname": fname, "reason": err_msg[:50]})

                            # ---- 验证码熔断 ----
                            from .risk import extract_err_code
                            err_code = extract_err_code(err_msg)
                            is_captcha = await captcha_breaker.check_and_trigger(acc_id, err_msg, err_code)
                            if not is_captcha and await failure_breaker.record_failure(acc_id):
                                breaker_tripped = True
                            await log_error(f"账号 {_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')} 取消关注 [{fname}] 失败: {err_msg}")

                        current_action += 1
                        if progress_callback:
                            await progress_callback(current_action, total_actions)

                        # 熔断刚触发：立即终止该账号剩余目标，避免风控期继续打请求
                        if breaker_tripped:
                            break

                        # ---- 拟人化延迟 + 时段倍率（账号内末次操作后由账号间冷却/任务收尾接管）----
                        if f_idx < len(fnames) - 1:
                            adj_min, adj_max = time_window.get_adjusted_delay(*FOLLOW_ACTION_DELAY)
                            await BionicDelay.sleep(adj_min, adj_max)

                    # 熔断中断落账：未尝试目标计入 skipped，保证进度与结果统计一致
                    if breaker_tripped:
                        remaining = len(fnames) - (current_action - acc_start)
                        if remaining > 0:
                            result["skipped"].append({"account_id": acc_id, "fname": None, "reason": f"连续失败熔断中断（剩余 {remaining} 个未尝试）"})
                        current_action = acc_start + len(fnames)
                        if progress_callback:
                            await progress_callback(current_action, total_actions)
            except Exception as e:
                done_count = max(0, current_action - acc_start)
                current_action = acc_start + len(fnames)
                # 未尝试的 (账号, 吧) 对必须落账，保证结果统计与进度一致
                for missed_fname in fnames[done_count:]:
                    result["skipped"].append({"account_id": acc_id, "fname": missed_fname, "reason": "客户端异常中断"})
                skipped_accounts.add(acc_id)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                await log_error(f"创建客户端执行取关任务失败(ID:{_unf_acc_name_map.get(acc_id, f'账号-{acc_id}')}): {e}")

        # 2. 仅清理成功取关的数据库记录
        if successful_unfollows:
            del_membership_count = 0
            from ..db.models import Forum
            async with self.db.async_session() as session:
                from sqlalchemy import delete, or_
                conditions = [
                    (Forum.account_id == acc_id) & (Forum.fname == fname)
                    for acc_id, fname in successful_unfollows
                ]
                stmt = delete(Forum).where(or_(*conditions))
                del_result = await session.execute(stmt)
                del_membership_count = del_result.rowcount or 0
                await session.commit()

            # 仅当所有贴吧的所有账号都成功取关时，才清理靶场数据
            all_pairs = {(acc_id, fname) for acc_id in all_affected_account_ids for fname in fnames}
            if successful_unfollows == all_pairs:
                del_target_count = await self.db.delete_target_pool_by_fnames(fnames)
                await log_info(f"全局阵地清理完成：移除了 {del_membership_count} 条关注记录，移除了 {del_target_count} 个靶场目标。")
            else:
                await log_info(f"部分阵地清理完成：移除了 {del_membership_count} 条关注记录（{failed_count} 次取关失败，{len(skipped_accounts)} 个账号跳过）。")
                if failed_count > 0:
                    await log_warn(f"注意：{failed_count} 次取关失败，对应贴吧的数据库记录已保留以维持一致性。")
        elif failed_count > 0 or skipped_accounts:
            await log_warn(f"所有取关操作均未成功（失败 {failed_count} 次，跳过 {len(skipped_accounts)} 个账号），数据库记录已保留。")
        return result

    async def _record_follow_success(self, account_id: int, fname: str, fid: int = 0) -> None:
        """关注达成后同步本地记录：缺失则新增；已存在则补齐 fid 并复位滞后的隐藏/封禁标记。"""
        from sqlalchemy import select
        from ..db.models import Forum
        async with self.db.async_session() as session:
            existing = await session.execute(
                select(Forum).where(Forum.fname == fname, Forum.account_id == account_id)
            )
            forum = existing.scalar_one_or_none()
            if not forum:
                session.add(Forum(fid=fid, fname=fname, account_id=account_id))
            else:
                # 服务端已确认关注 → 复位滞后标记（is_post_target 属用户选择，保持不动）
                forum.is_hidden = False
                forum.is_banned = False
                forum.ban_reason = ""
                if fid and forum.fid != fid:
                    forum.fid = fid
            await session.commit()

    async def follow_forums_bulk(self, fnames: list[str], account_ids: list[int] | None = None, progress_callback: Any = None) -> dict[str, Any]:
        """批量关注入口：域级并发闸门 fail-fast，实际逻辑见 _follow_forums_bulk_impl。

        Returns:
            dict: {"success", "failed", "skipped"}；并发冲突时 failed 携带
                  "已有批量关注/取关任务在执行"。
        """
        if not _follow_flow_gate.try_lock():
            result: dict[str, list[dict[str, Any]]] = {"success": [], "failed": [], "skipped": []}
            result["failed"].append({"account_id": None, "fname": None, "reason": "已有批量关注/取关任务在执行"})
            await log_warn("批量关注并发防护触发：已有关注/取关任务在执行，本次调用被拒绝")
            return result
        try:
            return await self._follow_forums_bulk_impl(fnames, account_ids, progress_callback)
        finally:
            _follow_flow_gate.unlock()

    async def _follow_forums_bulk_impl(self, fnames: list[str], account_ids: list[int] | None = None, progress_callback: Any = None) -> dict[str, Any]:
        """
        批量关注贴吧并记录失败结果。
        内置6层反风控防护：PerAccountRateLimiter / CaptchaCircuitBreaker /
        FailureCircuitBreaker / BionicDelay / TimeWindowDispatcher / 账号间延迟。
        节奏参数见模块级 FOLLOW_* 常量（RPM=3、操作间隔 15~40s、账号间 90~180s）。

        Args:
            fnames: 要关注的贴吧名称列表
            account_ids: 指定账号列表，None 则使用所有活跃账号
            progress_callback: 进度回调 (current, total)

        Returns:
            dict: {
                "success": [{"account_id", "fname"}],
                "failed": [{"account_id", "fname", "reason"}],
                "skipped": [{"account_id", "fname", "reason"}]
            }
        """
        from .account import get_account_credentials

        result: dict[str, list[dict[str, Any]]] = {"success": [], "failed": [], "skipped": []}

        fnames = [f for f in dict.fromkeys(fnames) if f and str(f).strip()]
        if not fnames:
            await log_warn("批量关注：目标贴吧列表为空，跳过")
            return result

        # ---- 反风控组件初始化 ----
        rate_limiter = PerAccountRateLimiter(rpm=FOLLOW_ACTION_RPM)  # 单账号关注兜底限流
        captcha_breaker = CaptchaCircuitBreaker(cooldown_minutes=30, db=self.db)
        failure_breaker = FailureCircuitBreaker(max_consecutive_failures=3, base_cooldown=60, db=self.db, scope="follow")
        await failure_breaker.load()
        await captcha_breaker.load()
        time_window = TimeWindowDispatcher(quiet_start=1, quiet_end=6)

        # 1. 确定要操作的账号
        if account_ids is None:
            all_accounts = await self.db.get_accounts()
            account_ids = [acc.id for acc in all_accounts if acc.status in ("active", "pending")]
        else:
            all_accounts = await self.db.get_accounts()

        # 预构建账号 ID -> 名称映射（复用 all_accounts，避免重复查询）
        _fol_acc_name_map = {a.id: (a.user_name or a.name or f"账号(ID:{a.id})") for a in all_accounts}

        if not account_ids:
            result["failed"].append({"account_id": None, "fname": None, "reason": "无可用账号"})
            return result

        # 2. 预查本地关注状态：已关注的对直接跳过；已拉黑的对不重试（省配额且避免污染熔断计数）
        async with self.db.async_session() as session:
            from sqlalchemy import select
            from ..db.models import Forum
            stmt = select(Forum.fname, Forum.account_id, Forum.is_banned, Forum.is_hidden).where(
                Forum.fname.in_(fnames),
                Forum.account_id.in_(account_ids),
            )
            res = await session.execute(stmt)
            already_following: set[tuple[int, str]] = set()
            banned_pairs: set[tuple[int, str]] = set()
            for row in res:
                if row.is_hidden:
                    continue  # 服务端已取关的滞后记录（hidden），需重新走关注流程
                if row.is_banned:
                    banned_pairs.add((row.account_id, row.fname))
                else:
                    already_following.add((row.account_id, row.fname))

        total_actions = len(account_ids) * len(fnames)
        current_action = 0

        for acc_idx, acc_id in enumerate(account_ids):
            # ---- 账号间延迟（防关联核心防线）----
            if acc_idx > 0:
                account_gap = BionicDelay.get_delay(*FOLLOW_ACCOUNT_GAP)
                await log_info(f"账号切换冷却，休眠 {account_gap:.0f}s 后处理账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')}...")
                await asyncio.sleep(account_gap)

            # ---- 熔断检查 ----
            if captcha_breaker.is_in_cooldown(acc_id):
                remaining = captcha_breaker.get_remaining_cooldown(acc_id)
                await log_warn(f"账号 [{_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')}] 处于验证码熔断中（剩余 {remaining:.0f}s），跳过")
                result["skipped"].append({"account_id": acc_id, "fname": None, "reason": f"验证码熔断中（剩余 {remaining:.0f}s）"})
                current_action += len(fnames)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                continue
            if failure_breaker.is_in_cooldown(acc_id):
                result["skipped"].append({"account_id": acc_id, "fname": None, "reason": "连续失败熔断中"})
                current_action += len(fnames)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                continue

            creds = await get_account_credentials(self.db, acc_id)
            if not creds:
                result["skipped"].append({"account_id": acc_id, "fname": None, "reason": "无法获取账号凭证"})
                current_action += len(fnames)
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                continue

            _, bduss, stoken, proxy_id, cuid, ua = creds
            acc_start = current_action
            breaker_tripped = False  # 本账号内连续失败熔断触发标记（触发即中断剩余目标）
            try:
                async with await create_client(
                    self.db,
                    bduss=bduss,
                    stoken=stoken,
                    proxy_id=proxy_id,
                    cuid=cuid,
                    ua=ua
                ) as client:
                    for f_idx, fname in enumerate(fnames):
                        # 跳过未隐藏且未封禁的已关注记录（hidden 视为服务端已取关，需重新关注）
                        if (acc_id, fname) in already_following:
                            result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "已关注"})
                            current_action += 1
                            if progress_callback:
                                await progress_callback(current_action, total_actions)
                            continue

                        # 已拉黑的对不重试：重试只会再次失败，浪费配额并给熔断器计入噪声
                        if (acc_id, fname) in banned_pairs:
                            result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "该吧已拉黑，跳过重试"})
                            current_action += 1
                            if progress_callback:
                                await progress_callback(current_action, total_actions)
                            continue

                        # ---- RPM 限流 ----
                        await rate_limiter.wait_if_needed(acc_id)

                        # ---- 熔断二次检查（可能在上一步等待期间被触发）----
                        if captcha_breaker.is_in_cooldown(acc_id):
                            remaining = captcha_breaker.get_remaining_cooldown(acc_id)
                            result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": f"验证码熔断（剩余 {remaining:.0f}s）"})
                            current_action += 1
                            if progress_callback:
                                await progress_callback(current_action, total_actions)
                            continue
                        if failure_breaker.is_in_cooldown(acc_id):
                            result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "连续失败熔断中"})
                            current_action += 1
                            if progress_callback:
                                await progress_callback(current_action, total_actions)
                            continue

                        # 单次预取贴吧信息：follow_forum 传 int fid 可跳过其内部的 fid 解析查询，
                        # 落库与拉黑标记复用同一结果，避免一次动作两次查询
                        try:
                            forum_info = await client.get_forum(fname)
                        except Exception:
                            forum_info = None
                        fid = 0
                        if forum_info is not None and not getattr(forum_info, 'err', None):
                            fid = getattr(forum_info, 'fid', 0) or 0

                        # aiotieba 的 BoolResponse 语义：API 失败不抛异常，错误挂在 .err 上
                        try:
                            resp = await client.follow_forum(fid if fid else fname)
                            err_msg = bool_resp_err(resp)
                        except Exception as e:  # 仅兜住本地/网络层未预期异常
                            err_msg = str(e)

                        if not err_msg:
                            result["success"].append({"account_id": acc_id, "fname": fname})
                            await log_info(f"账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')} 成功关注 [{fname}]")

                            # 成功 → 重置失败计数
                            await failure_breaker.record_success(acc_id)

                            # 同步数据库记录（含复位滞后的隐藏/封禁标记）
                            await self._record_follow_success(acc_id, fname, fid)
                        else:
                            # ---- 错误分类：先幂等/业务性结果（不计熔断），再熔断计数，最后兜底 ----
                            from .risk import extract_err_code, is_forum_ban_error, is_already_followed_error, is_blacklisted_error
                            err_code = extract_err_code(err_msg)

                            if is_already_followed_error(err_msg):
                                # 幂等达成：服务端已关注 → 对齐本地记录（补记录/复位滞后标记），不计熔断
                                result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "已关注"})
                                await self._record_follow_success(acc_id, fname, fid)
                                await log_info(f"账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')} 已关注 [{fname}]（幂等跳过）")
                            elif is_forum_ban_error(err_msg):
                                result["skipped"].append({"account_id": acc_id, "fname": fname, "reason": "该吧拒绝关注（封禁/权限）"})
                                await log_error(f"账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')} 关注 [{fname}] 被拒: {err_msg}")
                            elif await captcha_breaker.check_and_trigger(acc_id, err_msg, err_code):
                                result["failed"].append({"account_id": acc_id, "fname": fname, "reason": "触发验证码，已熔断"})
                                await log_error(f"账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')} 关注 [{fname}] 失败: {err_msg}")
                            elif is_blacklisted_error(err_msg):
                                result["failed"].append({"account_id": acc_id, "fname": fname, "reason": "账号被该吧拉黑"})
                                # 拉黑是吧级处置而非账号风控信号，不计入连续失败熔断（避免误伤正常关注）
                                # 标记为封禁并关闭发帖许可
                                async with self.db.async_session() as session:
                                    from sqlalchemy import select
                                    from ..db.models import Forum
                                    existing = await session.execute(
                                        select(Forum).where(Forum.fname == fname, Forum.account_id == acc_id)
                                    )
                                    forum = existing.scalar_one_or_none()
                                    if forum:
                                        forum.is_banned = True
                                        forum.ban_reason = "批量关注时检测到拉黑"
                                        forum.is_post_target = False
                                        if fid and forum.fid != fid:
                                            forum.fid = fid
                                    else:
                                        session.add(Forum(
                                            fid=fid, fname=fname, account_id=acc_id,
                                            is_banned=True, ban_reason="批量关注时检测到拉黑"
                                        ))
                                    await session.commit()
                                await log_error(f"账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')} 关注 [{fname}] 失败: {err_msg}")
                            else:
                                # ---- 连续失败熔断 ----
                                if await failure_breaker.record_failure(acc_id):
                                    result["failed"].append({"account_id": acc_id, "fname": fname, "reason": "连续失败熔断"})
                                    breaker_tripped = True
                                else:
                                    result["failed"].append({"account_id": acc_id, "fname": fname, "reason": err_msg[:50]})
                                await log_error(f"账号 {_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')} 关注 [{fname}] 失败: {err_msg}")

                        current_action += 1
                        if progress_callback:
                            await progress_callback(current_action, total_actions)

                        # 熔断刚触发：立即终止该账号剩余目标，避免风控期继续打请求
                        if breaker_tripped:
                            break

                        # ---- 拟人化延迟 + 时段倍率（账号内末次操作后由账号间冷却/任务收尾接管）----
                        if f_idx < len(fnames) - 1:
                            adj_min, adj_max = time_window.get_adjusted_delay(*FOLLOW_ACTION_DELAY)
                            await BionicDelay.sleep(adj_min, adj_max)

                    # 熔断中断落账：未尝试目标计入 skipped，保证进度与结果统计一致
                    if breaker_tripped:
                        remaining = len(fnames) - (current_action - acc_start)
                        if remaining > 0:
                            result["skipped"].append({"account_id": acc_id, "fname": None, "reason": f"连续失败熔断中断（剩余 {remaining} 个未尝试）"})
                        current_action = acc_start + len(fnames)
                        if progress_callback:
                            await progress_callback(current_action, total_actions)
            except Exception as e:
                done_count = max(0, current_action - acc_start)
                current_action = acc_start + len(fnames)
                # 未尝试的 (账号, 吧) 对必须落账，保证结果统计与进度一致
                for missed_fname in fnames[done_count:]:
                    result["skipped"].append({"account_id": acc_id, "fname": missed_fname, "reason": "客户端异常中断"})
                if progress_callback:
                    await progress_callback(current_action, total_actions)
                await log_error(f"创建客户端执行关注任务失败(ID:{_fol_acc_name_map.get(acc_id, f'账号-{acc_id}')}): {e}")

        await log_info(
            f"批量关注完成：成功 {len(result['success'])}, 失败 {len(result['failed'])}, 跳过 {len(result['skipped'])}"
        )
        return result


# 自顶兜底文案模板（AI 生成失败或固定模板模式共用）
BUMP_FALLBACK_TEMPLATES = [
    "路过", "看了", "点赞", "顶", "收藏",
    "不错的", "可以", "好贴", "来了", "路过~",
    "看了下，还行", "写得挺好的", "收藏了", "支持楼主",
    "内容不错，赞", "有意思", "帮顶一下", "可以可以",
    "这个确实可以", "路过支持", "mark一下", "看看再说",
    "内容挺充实的", "感谢分享", "不错的帖子",
    "看完了，内容挺充实的，赞一个", "写得不错，已收藏",
    "感谢楼主的整理，辛苦了", "认真看完了，支持一下",
    "👍", "✨👍", "好帖", "顶", "已阅", "mark",
]
BUMP_EMOJIS = ["[赞]", "✨", "👍", "👍👍", ""]


def make_templated_bump_content(title: str = "") -> str:
    """从兜底模板生成一条自顶内容（20% 概率带上标题关键词前缀）"""
    base_text = random.choice(BUMP_FALLBACK_TEMPLATES)
    if random.random() < 0.2 and title:
        base_text = f"{title[:8]} 还行，{base_text}"
    return f"{base_text} {random.choice(BUMP_EMOJIS)}"


class AutoBumpManager:
    """自动回帖(自顶)调度管理器"""
    def __init__(self, db):
        self.db = db
        self.post_manager = BatchPostManager(db)

    def _should_bump_this_cycle(self, material, max_bump_count: int = 20) -> tuple[bool, str]:
        """
        判断物料是否应该在本次周期执行自顶
        返回: (should_bump, reason)

        max_bump_count：once 模式的累计次数上限（来自全局配置 max_bump_count）。
        """
        from datetime import date, datetime, timedelta

        bump_mode = getattr(material, 'bump_mode', 'once') or 'once'
        today = date.today()

        def _ensure_date(val):
            """确保 bump_start_date 是 date 类型，兼容 str/None"""
            if val is None:
                return None
            if isinstance(val, date) and not isinstance(val, datetime):
                return val
            if isinstance(val, datetime):
                return val.date()
            if isinstance(val, str):
                try:
                    return date.fromisoformat(val)
                except (ValueError, TypeError):
                    return None
            return None
        
        if bump_mode == "once":
            # 模式1: 次数上限模式：累计自顶达到上限后不再执行。
            # 候选查询处已不按次数过滤（见 process_all_candidates），封顶只能在这里判断——
            # 此前本分支直接放行，帖子列表按 estimate_next_bump 显示「已达次数上限」而引擎照顶不误
            # （2026-11-24 体检）
            try:
                done_count = int(getattr(material, 'bump_count', 0) or 0)
            except (TypeError, ValueError):
                done_count = 0   # 计数缺失/损坏按 0 次处理，不因脏数据让整个巡检崩掉
            if done_count >= max_bump_count:
                return False, f"已达次数上限({max_bump_count}次)"
            return True, "once"
            
        elif bump_mode == "scheduled":
            # 模式2: 定时周期模式 - 每天指定时间执行一次
            bump_hour = getattr(material, 'bump_hour', 10) or 10
            bump_duration = getattr(material, 'bump_duration_days', 0) or 0
            bump_start = _ensure_date(getattr(material, 'bump_start_date', None))

            # 检查是否在有效期内
            if bump_start and bump_duration > 0:
                end_date = bump_start + timedelta(days=bump_duration)
                if today > end_date:
                    return False, f"已超过持续期({bump_duration}天)"

            # 检查今日是否已执行
            last_date = getattr(material, 'bump_last_date', None)
            if last_date == today:
                return False, "今日已执行"

            # 检查当前时间是否到达设定时间
            current_hour = datetime.now().hour
            if current_hour < bump_hour:
                return False, f"未到执行时间({bump_hour}点)"

            return True, "scheduled"

        elif bump_mode == "matrix_loop":
            # 模式3: 矩阵轮换循环模式 - 每日一次，账号轮换，不设上限
            bump_duration = getattr(material, 'bump_duration_days', 0) or 0
            bump_start = _ensure_date(getattr(material, 'bump_start_date', None))

            # 检查是否在有效期内 (0=永久)
            if bump_start and bump_duration > 0:
                end_date = bump_start + timedelta(days=bump_duration)
                if today > end_date:
                    return False, f"已超过持续期({bump_duration}天)"
            
            # 检查今日是否已执行
            last_date = getattr(material, 'bump_last_date', None)
            if last_date == today:
                return False, "今日已执行"
            
            # 检查当前时间是否到达设定时间
            bump_hour = getattr(material, 'bump_hour', 10) or 10
            current_hour = datetime.now().hour
            if current_hour < bump_hour:
                return False, f"未到执行时间({bump_hour}点)"
            
            return True, "matrix_loop"
        
        return False, "未知模式"

    def _select_account_for_bump(self, material: Any, matrix_pool: list[Any]) -> int | None:
        """为自顶选取合适的账号"""
        bump_mode = getattr(material, 'bump_mode', 'once') or 'once'
        
        # 过滤掉发帖原号
        potential_accounts: list[Any] = [acc for acc in matrix_pool if acc.id != material.posted_account_id]
        if not potential_accounts:
            return None
        
        if bump_mode == "matrix_loop":
            # 矩阵轮换模式：使用 bump_account_index 进行轮换
            account_ids_json = getattr(material, 'bump_account_ids', None) or "[]"
            try:
                account_ids = json.loads(account_ids_json)
                if account_ids:
                    # 使用物料自带的账号列表进行轮换
                    current_idx = getattr(material, 'bump_account_index', 0) or 0
                    target_acc_id = account_ids[current_idx % len(account_ids)]
                    # 检查该账号是否在当前活跃矩阵池中
                    if any(acc.id == target_acc_id for acc in matrix_pool):
                        return target_acc_id
            except (json.JSONDecodeError, TypeError):
                pass
            
            # 回退：使用 bump_count 进行轮换
            return potential_accounts[material.bump_count % len(potential_accounts)].id
        else:
            # 其他模式：使用 bump_count 进行轮换
            return potential_accounts[material.bump_count % len(potential_accounts)].id

    # 带链首评话术库：口语化短句随机轮换，避免多帖同文引发内容相似度风控
    LINK_REPLY_PHRASES = [
        "链接在这，自取：{link}",
        "补个链接：{link}",
        "忘了说，资源在这里 {link}",
        "需要的自取哈 {link}",
        "放这里了 {link}",
    ]

    # 删字暗号说明尾注：链接被插"删"后读者无从知晓需去掉，随机轮换口语化说明引导还原
    LINK_REPLY_DECRYPT_NOTES = [
        "（链接里的“删”字去掉就能打开）",
        "（“删”字是防屏蔽暗号，去掉即是完整链接）",
        "（用前把链接里的“删”字删掉哈）",
    ]

    # 裸 https:// 外链是回复被吞的头号触发词（实测：API 成功但楼层不可见）。
    # 去 scheme + 百度盘 ?pwd= 拆成"提取码"尾注，可读可复制但不再命中外链正则。
    _PAN_PWD_RE = re.compile(r"(pan\.baidu\.com/s/[^?\s]+)[?&]pwd=([0-9a-zA-Z]+)")

    @classmethod
    def format_link_for_share(cls, link_url: str | None) -> str:
        """链接改写：去掉 https:// 前缀；百度盘链接把 ?pwd= 拆成"提取码"尾注。"""
        link = (link_url or "").strip()
        for scheme in ("https://", "http://"):
            if link.startswith(scheme):
                link = link[len(scheme):]
                break
        m = cls._PAN_PWD_RE.match(link)
        if m:
            return f"{m.group(1)} 提取码 {m.group(2)}"
        return link

    @classmethod
    def obfuscate_link_for_reply(cls, token: str) -> str:
        """删字暗号化：在百度盘 /s/ 路径内随机一处插入"删"，打断 pan.baidu.com/s/ 特征串。

        背景：2026-10-08 晚四账号带链首评全数被吞（同格式上午存活傍晚连吞），账号级
        解释失效、pan.baidu.com 特征串疑似被拉黑——参照 09-23"去 scheme+拆 pwd"改写
        曾绕过吞评的先例再进一步。仅处理百度盘 /s/ 链接（其他网盘未被标记不陪绑），
        只插 URL 段（首个空格前）、不动"提取码"尾注；校验侧 _floor_contains_link
        比对前双侧剥"删"，随机位置不影响可见性闭环。
        """
        if not token:
            return token
        s_idx = token.find("pan.baidu.com/s/")
        if s_idx < 0:
            return token
        start = s_idx + len("pan.baidu.com/s/")
        url_end = token.find(" ")
        if url_end < 0:
            url_end = len(token)
        if start >= url_end:
            return token
        pos = random.randint(start, url_end)
        return token[:pos] + "删" + token[pos:]

    @staticmethod
    def _floor_contains_link(floor_text: str | None, link_token: str) -> bool:
        """楼层文本是否含链接 token；比对前双侧剥"删"（发送侧随机插删暗号化）。"""
        if not link_token:
            return False
        return link_token in (floor_text or "").replace("删", "")

    # ---- 带链首评账号级风控（手动剔除 + 被吞熔断，账本挂 settings 跨重启）----

    async def _breaker_params(self) -> tuple[bool, int, int, int, bool]:
        """(enabled, threshold, window_hours, cooldown_hours, escalate)，配置损坏回默认值。"""
        try:
            enabled = (await self.db.get_setting(LINK_REPLY_BREAKER_ENABLED_KEY, "true")).lower() != "false"
            threshold = int(await self.db.get_setting("link_reply_breaker_threshold", str(LINK_REPLY_BREAKER_THRESHOLD)))
            window_h = int(await self.db.get_setting("link_reply_breaker_window_hours", str(LINK_REPLY_BREAKER_WINDOW_HOURS)))
            cooldown_h = int(await self.db.get_setting("link_reply_breaker_cooldown_hours", str(LINK_REPLY_BREAKER_COOLDOWN_HOURS)))
            escalate = (await self.db.get_setting(LINK_REPLY_BREAKER_ESCALATE_KEY, "true")).lower() != "false"
        except Exception:
            return True, LINK_REPLY_BREAKER_THRESHOLD, LINK_REPLY_BREAKER_WINDOW_HOURS, LINK_REPLY_BREAKER_COOLDOWN_HOURS, True
        return enabled, max(1, threshold), max(1, window_h), max(1, cooldown_h), escalate

    @staticmethod
    def _breaker_cooldown_hours(strike_count: int, threshold: int, cooldown_h: int, escalate: bool) -> int:
        """熔断冷却时长：窗口内击数每超阈值一档冷却翻倍，封顶 LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS。

        2026-10-15~22 实证：固定 24h 冷却下硬标号（85% 吞评率）每次到期即被放回、
        立刻又吞又进最深冷却，循环烧池；escalate=False 回退固定时长。
        """
        if not escalate or strike_count <= threshold:
            return cooldown_h
        return min(
            cooldown_h * (2 ** (strike_count - threshold)),
            LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS,
        )

    async def _load_reply_ledger(self) -> dict:
        """读首评风控账本。结构：
        {"pending": {mid: {"aid","ts"}}, "strikes": {aid: [ts]},
         "sends": {aid: {"date","count","last_ts"}}, "retry": {mid: {"aids","not_before","ts"}},
         "dead_seen": {mid: ts}}
        旧账本缺 sends.last_ts / retry / dead_seen 段时回空，天然兼容。损坏静默回空。"""
        try:
            raw = await self.db.get_setting(LINK_REPLY_BREAKER_LEDGER_KEY, "")
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        pending, strikes = data.get("pending"), data.get("strikes")
        return {
            "pending": pending if isinstance(pending, dict) else {},
            "strikes": strikes if isinstance(strikes, dict) else {},
            "sends": data.get("sends") if isinstance(data.get("sends"), dict) else {},
            "retry": data.get("retry") if isinstance(data.get("retry"), dict) else {},
            "dead_seen": data.get("dead_seen") if isinstance(data.get("dead_seen"), dict) else {},
        }

    async def _save_reply_ledger(self, ledger: dict, now, window_h: int) -> None:
        """裁剪后落账本：pending/retry/dead_seen 按 TTL+FIFO，strikes 保留 max(窗口, 渐进
        冷却封顶) 内（高档冷却回看窗长于 48h 窗，击记录过早裁掉会让长档失据），
        sends 保留当日 + 近 24h 内发过 last_ts 的昨日条目（跨午夜最短间隔判定用）。"""
        from datetime import timedelta
        try:
            pending_cutoff = now - timedelta(days=LINK_REPLY_LEDGER_TTL_DAYS)
            pend = {}
            for mid, entry in ledger["pending"].items():
                try:
                    if isinstance(entry, dict) and datetime.fromisoformat(entry["ts"]) >= pending_cutoff:
                        pend[mid] = entry
                except (KeyError, TypeError, ValueError):
                    continue
            if len(pend) > LINK_REPLY_LEDGER_MAX_PENDING:
                pend = dict(sorted(pend.items(), key=lambda kv: str(kv[1].get("ts", "")))[-LINK_REPLY_LEDGER_MAX_PENDING:])
            retry = {}
            for mid, entry in ledger.get("retry", {}).items():
                try:
                    if isinstance(entry, dict) and datetime.fromisoformat(entry["ts"]) >= pending_cutoff:
                        retry[mid] = entry
                except (KeyError, TypeError, ValueError):
                    continue
            if len(retry) > LINK_REPLY_LEDGER_MAX_PENDING:
                retry = dict(sorted(retry.items(), key=lambda kv: str(kv[1].get("ts", "")))[-LINK_REPLY_LEDGER_MAX_PENDING:])
            dead_seen = {}
            for mid, ts in ledger.get("dead_seen", {}).items():
                try:
                    if datetime.fromisoformat(ts) >= pending_cutoff:
                        dead_seen[mid] = ts
                except (TypeError, ValueError):
                    continue
            strike_cutoff = now - timedelta(hours=max(window_h, LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS))
            kept_strikes = {}
            for aid, ts_list in ledger["strikes"].items():
                keep = []
                for ts in ts_list if isinstance(ts_list, list) else []:
                    try:
                        if datetime.fromisoformat(ts) >= strike_cutoff:
                            keep.append(ts)
                    except (TypeError, ValueError):
                        continue
                if keep:
                    kept_strikes[aid] = keep
            today_str = now.strftime("%Y-%m-%d")
            kept_sends = {}
            for aid, e in ledger.get("sends", {}).items():
                if not isinstance(e, dict):
                    continue
                if e.get("date") == today_str:
                    kept_sends[aid] = e
                    continue
                # 昨日条目仅当 last_ts 落在近 24h 内才保留：跨午夜后仍能判定最短间隔
                try:
                    if e.get("last_ts") and datetime.fromisoformat(e["last_ts"]) >= now - timedelta(hours=24):
                        kept_sends[aid] = e
                except (TypeError, ValueError):
                    continue
            payload = json.dumps(
                {"pending": pend, "strikes": kept_strikes, "sends": kept_sends, "retry": retry,
                 "dead_seen": dead_seen},
                ensure_ascii=False,
            )
            await self.db.set_setting(LINK_REPLY_BREAKER_LEDGER_KEY, payload)
        except Exception as ex:
            await log_warn(f"首评风控账本落库失败（不影响本次动作）: {ex}")

    @staticmethod
    def _breaker_blocked(aid: int, strikes: dict, now, threshold: int, window_h: int, cooldown_h: int, escalate: bool = True) -> tuple[bool, int, datetime | None]:
        """账号是否处于熔断冷却：返回 (冷却中, 生效档击数, 生效档末次被吞时刻)。

        渐进档（escalate=True，默认）：达阈值后窗口内击数每多一档冷却翻倍（基础
        cooldown_h → 2× → 4× → …，封顶 LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS）。
        每档回看窗取 max(window_h, 该档冷却时长)——高档冷却期内击数不因滑动窗口
        老化而洗白（否则 96h/168h 档永远落不了地：击早于 48h 窗被剔出就放号）；
        从最长档向下取首个达标档，保证已触发的长冷却不中途缩短。
        escalate=False 回固定基础时长（2026-10-22 前旧行为）。
        """
        from datetime import timedelta
        all_ts: list[datetime] = []
        for ts in strikes.get(str(aid), []) if isinstance(strikes.get(str(aid)), list) else []:
            try:
                all_ts.append(datetime.fromisoformat(ts))
            except (TypeError, ValueError):
                continue
        if not all_ts:
            return False, 0, None
        all_ts.sort()
        ladder: list[tuple[int, int]] = [(threshold, cooldown_h)]
        if escalate:
            need, hours = threshold + 1, cooldown_h * 2
            while hours < LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS:
                ladder.append((need, hours))
                need, hours = need + 1, hours * 2
            ladder.append((need, LINK_REPLY_BREAKER_COOLDOWN_CAP_HOURS))
        for min_n, hours in reversed(ladder):
            lookback = max(window_h, hours)
            ks = [t for t in all_ts if t >= now - timedelta(hours=lookback)]
            if len(ks) >= min_n:
                return now < ks[-1] + timedelta(hours=hours), len(ks), ks[-1]
        return False, 0, None

    # ---- 带链首评吞评率告警（结果事件滑窗，独立账本，只告警不阻断）----

    async def _load_swallow_alert_ledger(self) -> dict:
        """读吞评率告警账本 {"swallowed": [ts], "confirmed": [ts], "last_alert_ts"}；损坏静默回空。"""
        try:
            raw = await self.db.get_setting(LINK_REPLY_SWALLOW_ALERT_LEDGER_KEY, "")
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        out: dict = {"swallowed": [], "confirmed": [], "last_alert_ts": None}
        for kind in ("swallowed", "confirmed"):
            v = data.get(kind)
            if isinstance(v, list):
                out[kind] = [t for t in v if isinstance(t, str)]
        if isinstance(data.get("last_alert_ts"), str):
            out["last_alert_ts"] = data["last_alert_ts"]
        return out

    async def _save_swallow_alert_ledger(self, ledger: dict) -> None:
        try:
            await self.db.set_setting(
                LINK_REPLY_SWALLOW_ALERT_LEDGER_KEY, json.dumps(ledger, ensure_ascii=False)
            )
        except Exception as ex:
            await log_warn(f"吞评率告警账本落库失败（不影响本次动作）: {ex}")

    async def _evaluate_swallow_alert(self, ledger: dict, now) -> None:
        """裁剪账本并按 24h 窗口评估吞评率，达阈值发通知（冷却期内静默）。

        率 = 窗口内被吞判定数 / (被吞判定数 + 可见性确认数)；样本不足
        min_sample 不评估（小样本率高是常态，纯噪音）。配置损坏回默认值。
        """
        from datetime import timedelta
        try:
            enabled = (await self.db.get_setting(LINK_REPLY_SWALLOW_ALERT_ENABLED_KEY, "true")).lower() != "false"
            pct = int(await self.db.get_setting(
                "link_reply_swallow_alert_percent", str(LINK_REPLY_SWALLOW_ALERT_PERCENT_DEFAULT)))
            min_sample = int(await self.db.get_setting(
                "link_reply_swallow_alert_min_sample", str(LINK_REPLY_SWALLOW_ALERT_MIN_SAMPLE_DEFAULT)))
            cooldown_h = int(await self.db.get_setting(
                "link_reply_swallow_alert_cooldown_hours", str(LINK_REPLY_SWALLOW_ALERT_COOLDOWN_HOURS_DEFAULT)))
        except Exception:
            enabled = True
            pct = LINK_REPLY_SWALLOW_ALERT_PERCENT_DEFAULT
            min_sample = LINK_REPLY_SWALLOW_ALERT_MIN_SAMPLE_DEFAULT
            cooldown_h = LINK_REPLY_SWALLOW_ALERT_COOLDOWN_HOURS_DEFAULT

        ttl_cutoff = now - timedelta(hours=LINK_REPLY_SWALLOW_ALERT_LEDGER_TTL_HOURS)

        def _keep(ts_list: list[str]) -> list[str]:
            kept = []
            for t in ts_list:
                try:
                    if datetime.fromisoformat(t) >= ttl_cutoff:
                        kept.append(t)
                except (TypeError, ValueError):
                    continue
            return kept

        ledger["swallowed"] = _keep(ledger["swallowed"])
        ledger["confirmed"] = _keep(ledger["confirmed"])
        await self._save_swallow_alert_ledger(ledger)
        if not enabled:
            return

        window_cutoff = now - timedelta(hours=LINK_REPLY_SWALLOW_ALERT_WINDOW_HOURS)

        def _count(ts_list: list[str]) -> int:
            n = 0
            for t in ts_list:
                try:
                    if datetime.fromisoformat(t) >= window_cutoff:
                        n += 1
                except (TypeError, ValueError):
                    continue
            return n

        swallowed_n = _count(ledger["swallowed"])
        confirmed_n = _count(ledger["confirmed"])
        total = swallowed_n + confirmed_n
        if total < max(1, min_sample):
            return
        rate = swallowed_n / total * 100
        if rate < pct:
            return
        if ledger.get("last_alert_ts"):
            try:
                if now < datetime.fromisoformat(ledger["last_alert_ts"]) + timedelta(hours=cooldown_h):
                    return  # 冷却期内静默
            except (TypeError, ValueError):
                pass  # 损坏的历史戳视为从未告警
        ledger["last_alert_ts"] = now.isoformat(timespec="seconds")
        await self._save_swallow_alert_ledger(ledger)
        msg = (
            f"近24h带链首评结果样本 {total} 条，被吞 {swallowed_n} 条（{rate:.0f}%，阈值{pct}%）。"
            f"吞评率爬坡是账号被标记的先导信号（11-30 hwdemtv5 弧线）。"
            f"建议：核对 sender 池健康、暂停首评观察或提高退避档位。"
        )
        await log_warn(f"⚠️ {msg}")
        try:
            await self.db.add_notification(type="warning", title="首评吞评率告警", message=msg)
        except Exception:
            pass  # 通知失败不影响校验主流程

    async def process_link_first_replies(self) -> int:
        """带链首评：主帖净文化（链接不进主帖，规避外链删除），链接走首评楼层。

        两阶段（2026-09-23 吞评整改）：
        1. 发送阶段——楼主自评优先（发帖号刚在该吧验证过权重，"楼主二楼自取"最自然），
           有失败记录则轮换矩阵号；API 成功先记 link_reply_at（=已发出、待校验）。
        2. 校验阶段——API 成功≠可见（实测被吞时 reply_num 照样 +1）：
           发出超过校验延迟仍搜不到含链接的楼层即判定被吞，清空 link_reply_at
           触发下轮换号重发，fail_count 累计（API 失败+被吞共用）达上限放弃。
        返回本次发送阶段 API 成功条数。
        """
        from datetime import datetime, timedelta
        from sqlalchemy import select, and_
        from ..db.models import MaterialPool

        if (await self.db.get_setting("link_reply_enabled", "true")).lower() == "false":
            return 0
        try:
            min_delay_min = int(await self.db.get_setting("link_reply_min_delay_minutes", "5"))
            max_age_hours = int(await self.db.get_setting("link_reply_max_age_hours", "48"))
            max_fail = int(await self.db.get_setting("link_reply_max_fail", "3"))
        except Exception:
            min_delay_min, max_age_hours, max_fail = 5, 48, 3

        now = datetime.now()
        # 校验在前：被吞判定与换号重发同轮完成（重发节奏≈一个调度周期）；
        # 校验延迟过滤保证本调用刚发出的首评不会被同轮误校验
        await self._verify_link_replies(now, max_fail)
        sent = await self._send_link_replies(now, min_delay_min, max_age_hours, max_fail)
        return sent

    async def _send_link_replies(self, now, min_delay_min: int, max_age_hours: int, max_fail: int) -> int:
        from datetime import timedelta
        from sqlalchemy import select, and_
        from ..db.models import MaterialPool

        async with self.db.async_session() as session:
            stmt = select(MaterialPool).where(and_(
                MaterialPool.status == "success",
                MaterialPool.posted_tid != None,
                MaterialPool.posted_tid != 0,
                MaterialPool.link_url != None,
                MaterialPool.link_url != "",
                MaterialPool.link_reply_at == None,
                MaterialPool.link_reply_fail_count < max_fail,
                MaterialPool.posted_time != None,
                MaterialPool.posted_time <= now - timedelta(minutes=min_delay_min),
                MaterialPool.posted_time >= now - timedelta(hours=max_age_hours),
            ))
            result = await session.execute(stmt)
            candidates = list(result.scalars().all())

        if not candidates:
            return 0

        # 矩阵号池（get_matrix_accounts 已排除终态账号）
        matrix_pool = await self.db.get_matrix_accounts()
        if not matrix_pool:
            await log_warn(f"带链首评：{len(candidates)} 条物料待发，但矩阵号池为空，本轮跳过")
            return 0

        # 账号级风控剔除：手动剔除（link_reply_exclude_accounts）+ 被吞熔断冷却中
        # + 单账号当日发送达上限（10-09 实证 7条/5分钟即触发百度频控，第 8 条起全吞）。
        # 命中者全程不参与首评（楼主自评+轮换都轮不到），剔除后池空则本轮跳过。
        breaker_on, threshold, window_h, cooldown_h, escalate = await self._breaker_params()
        ledger = await self._load_reply_ledger()
        try:
            max_per_round = int(await self.db.get_setting(LINK_REPLY_MAX_PER_ROUND_KEY, str(LINK_REPLY_MAX_PER_ROUND_DEFAULT)))
            daily_cap = int(await self.db.get_setting(LINK_REPLY_DAILY_CAP_KEY, str(LINK_REPLY_DAILY_CAP_DEFAULT)))
        except Exception:
            max_per_round, daily_cap = LINK_REPLY_MAX_PER_ROUND_DEFAULT, LINK_REPLY_DAILY_CAP_DEFAULT
        max_per_round, daily_cap = max(1, max_per_round), max(1, daily_cap)
        # 单号最短发送间隔（分钟，0=关闭）：日限 5 条曾实测 90 分钟内烧完（10-22
        # 凌晨），连发是频控指纹；间隔把同号发送铺开到全天
        try:
            min_gap_min = max(0, int(await self.db.get_setting(
                LINK_REPLY_ACCOUNT_MIN_GAP_KEY, str(LINK_REPLY_ACCOUNT_MIN_GAP_DEFAULT)
            )))
        except Exception:
            min_gap_min = LINK_REPLY_ACCOUNT_MIN_GAP_DEFAULT
        today_str = now.strftime("%Y-%m-%d")

        def _sent_today(aid: int) -> int:
            e = ledger["sends"].get(str(aid))
            return e.get("count", 0) if isinstance(e, dict) and e.get("date") == today_str else 0

        def _gap_ok(aid: int) -> bool:
            if not min_gap_min:
                return True
            e = ledger["sends"].get(str(aid))
            if not isinstance(e, dict):
                return True
            try:
                last = datetime.fromisoformat(e["last_ts"])
            except (KeyError, TypeError, ValueError):
                return True  # 旧账本无 last_ts：视为无间隔记录，放行
            return now >= last + timedelta(minutes=min_gap_min)

        def _retry_entry(mid) -> dict | None:
            e = ledger["retry"].get(str(mid))
            return e if isinstance(e, dict) else None

        def _retry_not_before(mid) -> datetime | None:
            e = _retry_entry(mid)
            if not e or not e.get("not_before"):
                return None
            try:
                return datetime.fromisoformat(e["not_before"])
            except (TypeError, ValueError):
                return None

        def _failed_aids(mid) -> set[int]:
            e = _retry_entry(mid)
            if not e or not isinstance(e.get("aids"), list):
                return set()
            return {a for a in e["aids"] if isinstance(a, int)}

        try:
            _ex_raw = await self.db.get_setting(LINK_REPLY_EXCLUDE_KEY, "")
        except Exception:
            _ex_raw = ""
        manual_ids = {int(x) for x in re.findall(r"\d+", _ex_raw or "")}
        breaker_ids: set[int] = set()
        breaker_desc: list[str] = []
        if breaker_on:
            for acc_check in matrix_pool:
                if acc_check.id in manual_ids:
                    continue
                hot, cnt, last = self._breaker_blocked(
                    acc_check.id, ledger["strikes"], now, threshold, window_h, cooldown_h, escalate
                )
                if hot:
                    breaker_ids.add(acc_check.id)
                    hours = self._breaker_cooldown_hours(cnt, threshold, cooldown_h, escalate)
                    until = (last + timedelta(hours=hours)).strftime("%d日%H:%M")
                    breaker_desc.append(f"id={acc_check.id}冷却至{until}（{cnt}击）")
        quota_ids = {a.id for a in matrix_pool if a.id not in manual_ids and _sent_today(a.id) >= daily_cap}
        risk_ids = manual_ids | breaker_ids | quota_ids
        pool_before = len(matrix_pool)
        matrix_pool = [a for a in matrix_pool if a.id not in risk_ids]
        if breaker_ids or quota_ids:
            await log_info(
                f"带链首评账号风控剔除 {pool_before - len(matrix_pool)}/{pool_before} 个："
                f"手动={sorted(manual_ids) or '无'}"
                + (f"；熔断中[{'; '.join(breaker_desc)}]" if breaker_desc else "")
                + (f"；日限额满{sorted(quota_ids)}" if quota_ids else "")
            )
        if not matrix_pool:
            await log_warn(f"带链首评：{len(candidates)} 条物料待发，但风控剔除后矩阵号池为空，本轮跳过")
            return 0

        # 排除出楼主自评的账号（settings 键，值=账号id列表，空=不排除）。
        # 背景：2026-10-04 实证 hwdemtv187 楼主自评首评 4/4 被百度系统硬吞（作者视角
        # 也不可见、reply_num 留残影），同吧同内容其他矩阵号存活——其帖子首评直接轮换。
        try:
            _no_self_raw = await self.db.get_setting("link_reply_no_selfreply", "")
        except Exception:
            _no_self_raw = ""
        no_self_ids = {int(x) for x in re.findall(r"\d+", _no_self_raw or "")}

        success_count = 0
        for material in candidates:
            if success_count >= max_per_round:
                await log_info(f"带链首评本轮已达发送上限 {max_per_round} 条，剩余留待下轮（限流防频控）")
                break
            # 被吞退避中：距被吞判定不足分级退避时长的物料本轮不重试（被吞过的
            # 帖子带标记，10-15~22 实证第 2 次尝试吞评率≈首试两倍，同轮立即换号
            # 只会白烧账号击数）
            nb = _retry_not_before(material.id)
            if nb and now < nb:
                continue
            # 当日限额+最短间隔在循环内逐条复核：同一轮内连发也必须受约束
            avail_pool = [a for a in matrix_pool if _sent_today(a.id) < daily_cap and _gap_ok(a.id)]
            if not avail_pool:
                if all(_sent_today(a.id) >= daily_cap for a in matrix_pool):
                    await log_info(f"带链首评全部账号今日发送已达上限({daily_cap})，剩余留待明日")
                else:
                    await log_info(f"带链首评全部账号未到最短发送间隔({min_gap_min}分)，本轮稍后再试")
                break
            fail_count = material.link_reply_fail_count or 0
            failed_here = _failed_aids(material.id)
            poster_acc = next(
                (a for a in avail_pool if a.id == material.posted_account_id and a.id not in failed_here),
                None,
            )
            if poster_acc and poster_acc.id in no_self_ids:
                poster_acc = None  # 被排除出楼主自评：直接走矩阵号轮换
            pool_wo_poster = [
                a for a in avail_pool
                if a.id != material.posted_account_id and a.id not in failed_here
            ]
            # 楼主自评优先（首轮无失败记录时）；已有失败记录则按失败次数轮换矩阵号，
            # 不再重复押注同一个号；本物料已吞过的号一律不再上场（#743 教训：池收窄
            # 到 1 时轮换退化为同号连试，三连吞整帖废弃）
            if poster_acc and not fail_count:
                acc = poster_acc
            elif pool_wo_poster:
                acc = pool_wo_poster[fail_count % len(pool_wo_poster)]
            else:
                acc = poster_acc
            if not acc:
                await log_warn(f"物料 [{material.id}] 带链首评跳过：矩阵池无该帖可用账号")
                continue

            share_token = self.format_link_for_share(material.link_url)
            obfuscated = self.obfuscate_link_for_reply(share_token)
            reply_content = random.choice(self.LINK_REPLY_PHRASES).format(link=obfuscated)
            if obfuscated != share_token:
                # 删字暗号仅对百度盘 /s/ 生效；未插删字的链接不陪绑说明
                reply_content += random.choice(self.LINK_REPLY_DECRYPT_NOTES)
            ok, err = await self.post_manager.reply_to_thread(
                acc.id, material.posted_fname, material.posted_tid, reply_content
            )
            if ok:
                # 仅记发出时间，可见性由校验阶段确认后置 link_reply_pid；
                # 同时把 (物料→发出账号) 挂风控账本 pending，被吞判定时据此记击
                # （熔断开关关闭时不记账=纯旧行为）
                material.link_reply_at = now
                success_count += 1
                send_entry = ledger["sends"].setdefault(str(acc.id), {"date": today_str, "count": 0})
                if not isinstance(send_entry, dict) or send_entry.get("date") != today_str:
                    send_entry = ledger["sends"][str(acc.id)] = {"date": today_str, "count": 0}
                send_entry["count"] = int(send_entry.get("count", 0)) + 1
                send_entry["last_ts"] = now.isoformat(timespec="seconds")  # 最短间隔判定基准
                if breaker_on:
                    ledger["pending"][str(material.id)] = {"aid": acc.id, "ts": now.isoformat(timespec="seconds")}
                await self._save_reply_ledger(ledger, now, window_h)
                await log_info(
                    f"物料 [{material.id}] 带链首评已发出: {acc.user_name or acc.name} @ {material.posted_fname}（待可见性校验）"
                )
            else:
                material.link_reply_fail_count = fail_count + 1
                if material.link_reply_fail_count >= max_fail:
                    await log_warn(f"物料 [{material.id}] 带链首评放弃（连续 {max_fail} 次失败，末次: {err}）")
                else:
                    await log_warn(f"物料 [{material.id}] 带链首评失败({material.link_reply_fail_count}/{max_fail}): {err}")

            # 逐条即时落库，避免中途异常丢状态
            async with self.db.async_session() as session:
                m = await session.get(MaterialPool, material.id)
                if m:
                    m.link_reply_at = material.link_reply_at
                    m.link_reply_fail_count = material.link_reply_fail_count
                    await session.commit()

            await asyncio.sleep(random.uniform(20, 60))  # 首评间隔，避免批量同刻回帖
        return success_count

    async def _verify_link_replies(self, now, max_fail: int) -> int:
        """带链首评可见性校验。返回本次确认可见条数。"""
        from datetime import timedelta
        from sqlalchemy import select, and_
        from ..db.models import MaterialPool

        try:
            verify_delay_min = int(await self.db.get_setting("link_reply_verify_delay_minutes", "3"))
        except Exception:
            verify_delay_min = 3
        try:
            # 死帖复查窗：link_reply_at 超龄即退出校验。没有这个窗口，死帖物料会
            # 每 20 分钟被重新拉一次楼层+打一条日志，永无出口（10-23 整改）
            verify_max_age_h = max(1, int(await self.db.get_setting("link_reply_verify_max_age_hours", "24")))
        except Exception:
            verify_max_age_h = 24
        breaker_on, threshold, window_h, cooldown_h, escalate = await self._breaker_params()
        ledger = await self._load_reply_ledger()
        # 吞评率告警账本：本轮每个可见性结论（确认/被吞）都记一笔，函数尾部统一评估
        alert_ledger = await self._load_swallow_alert_ledger()

        async with self.db.async_session() as session:
            stmt = select(MaterialPool).where(and_(
                MaterialPool.status == "success",
                MaterialPool.posted_tid != None,
                MaterialPool.posted_tid != 0,
                MaterialPool.link_url != None,
                MaterialPool.link_url != "",
                MaterialPool.link_reply_at != None,
                MaterialPool.link_reply_pid == None,
                MaterialPool.link_reply_fail_count < max_fail,
                MaterialPool.link_reply_at <= now - timedelta(minutes=verify_delay_min),
                MaterialPool.link_reply_at >= now - timedelta(hours=verify_max_age_h),
            ))
            result = await session.execute(stmt)
            pending = list(result.scalars().all())

        confirmed = 0
        for material in pending:
            link_token = self.format_link_for_share(material.link_url)
            if not link_token:
                continue
            status, pid = await self._find_link_reply(material.posted_tid, link_token)
            if status == "dead":
                # 主帖阵亡/异常：跳过被吞判定，不动状态（fail_count 不累计），
                # 存活检测会另行落库 death_reason。同一物料只提醒一次（死帖每
                # 20 分钟重复打日志纯噪音）；窗口内仍逐轮复查（覆盖审核屏蔽
                # 临时不可见后恢复的情形），超龄随查询窗口自然退出；帖子恢复
                # （确认可见/判被吞）会清提醒记录，再死再报。
                if str(material.id) not in ledger.get("dead_seen", {}):
                    ledger.setdefault("dead_seen", {})[str(material.id)] = now.isoformat(timespec="seconds")
                    await self._save_reply_ledger(ledger, now, window_h)
                    await log_info(
                        f"物料 [{material.id}] 主帖异常（阵亡/屏蔽），首评不判被吞；"
                        f"{verify_max_age_h}h 内复查，超龄放弃校验"
                    )
                continue
            if status == "error":
                # 楼层查询异常（风控/网络）：不动状态，下轮再校验，避免误判被吞浪费重试
                await log_warn(f"物料 [{material.id}] 带链首评可见性校验查询失败，本轮跳过")
                continue
            if pid:
                async with self.db.async_session() as session:
                    m = await session.get(MaterialPool, material.id)
                    if m and m.link_reply_pid is None:
                        m.link_reply_pid = pid
                        await session.commit()
                confirmed += 1
                alert_ledger["confirmed"].append(now.isoformat(timespec="seconds"))
                ledger["pending"].pop(str(material.id), None)
                ledger["retry"].pop(str(material.id), None)  # 已闭环：已吞账号/退避记录随之作废
                ledger.get("dead_seen", {}).pop(str(material.id), None)  # 帖子已恢复：再死再提醒
                await self._save_reply_ledger(ledger, now, window_h)
                await log_info(f"物料 [{material.id}] 带链首评可见性确认 (pid:{pid})")
            else:
                # 发出已超校验延迟仍不可见 → 判定被吞；
                # 同时按账本 pending 找到实际发出账号记一击（达阈值即熔断冷却，冷却时长
                # 按窗口内击数渐进翻倍）；熔断开关关闭=纯旧行为：不记账、不记击。
                # 已吞账号入 retry 段（换号不再上场）+ 分级退避（不再同轮立即重发）。
                alert_ledger["swallowed"].append(now.isoformat(timespec="seconds"))
                sender_aid = None
                pend_entry = ledger["pending"].pop(str(material.id), None)
                ledger.get("dead_seen", {}).pop(str(material.id), None)  # 帖子已恢复：再死再提醒
                if breaker_on and isinstance(pend_entry, dict) and isinstance(pend_entry.get("aid"), int):
                    sender_aid = pend_entry["aid"]
                    strikes = ledger["strikes"].setdefault(str(sender_aid), [])
                    if not isinstance(strikes, list):
                        strikes = ledger["strikes"][str(sender_aid)] = []
                    strikes.append(now.isoformat(timespec="seconds"))
                    hot, cnt, last = self._breaker_blocked(
                        sender_aid, ledger["strikes"], now, threshold, window_h, cooldown_h, escalate
                    )
                    await self._save_reply_ledger(ledger, now, window_h)
                    if hot:
                        hours = self._breaker_cooldown_hours(cnt, threshold, cooldown_h, escalate)
                        until = (last + timedelta(hours=hours)).strftime("%d日%H:%M")
                        await log_warn(
                            f"首评熔断：账号id={sender_aid} 窗口内第{cnt}次被吞，冷却退池至 {until}（阈值{threshold}/{window_h}h）"
                        )
                    else:
                        await log_info(f"首评击记账：账号id={sender_aid} 窗口内被吞{cnt}/{threshold}次")
                elif pend_entry is not None:
                    await self._save_reply_ledger(ledger, now, window_h)
                retry_old = ledger["retry"].get(str(material.id))
                old_aids = retry_old.get("aids") if isinstance(retry_old, dict) and isinstance(retry_old.get("aids"), list) else []
                if sender_aid is not None and sender_aid not in old_aids:
                    old_aids = old_aids + [sender_aid]
                new_fail = (material.link_reply_fail_count or 0) + 1
                async with self.db.async_session() as session:
                    m = await session.get(MaterialPool, material.id)
                    if m:
                        m.link_reply_at = None
                        m.link_reply_fail_count = (m.link_reply_fail_count or 0) + 1
                        await session.commit()
                if new_fail >= max_fail:
                    ledger["retry"].pop(str(material.id), None)  # 已放弃：退避/已吞记录作废
                    await self._save_reply_ledger(ledger, now, window_h)
                    await log_warn(f"物料 [{material.id}] 带链首评判定被吞且达放弃上限({new_fail}/{max_fail})")
                else:
                    backoff_h = LINK_REPLY_RETRY_BACKOFF_STEPS.get(
                        new_fail + 1, max(LINK_REPLY_RETRY_BACKOFF_STEPS.values())
                    )
                    ledger["retry"][str(material.id)] = {
                        "aids": old_aids,
                        "not_before": (now + timedelta(hours=backoff_h)).isoformat(timespec="seconds"),
                        "ts": now.isoformat(timespec="seconds"),
                    }
                    await self._save_reply_ledger(ledger, now, window_h)
                    await log_warn(
                        f"物料 [{material.id}] 带链首评发出后楼层不可见，判定被吞({new_fail}/{max_fail})，"
                        f"退避{backoff_h:g}小时后换号重发"
                    )
        # 本轮可见性结论入账后统一评估吞评率告警（只告警不阻断，失败不影响返回值）
        try:
            await self._evaluate_swallow_alert(alert_ledger, now)
        except Exception as ex:
            await log_warn(f"吞评率告警评估失败（不影响校验主流程）: {ex}")
        return confirmed

    async def _find_link_reply(self, tid: int, link_token: str) -> tuple[str, int | None]:
        """在帖子可见楼层中搜索含链接 token 的首评。

        返回 (status, pid)：
        - "found"：命中含链楼层（pid 有效）→ 确认可见闭环
        - "empty"：查询成功但无可可见含链楼层 → 被吞判定依据
        - "dead"：主帖异常（阵亡/审核屏蔽）→ 不得判被吞（#626 误判根因：主帖阵亡
          时搜不到楼层与回复被吞同表象，误判会白耗 3 次换号重发）
        - "error"：查询异常（风控/网络）→ 不动状态下轮再校验
        """
        creds = await get_account_credentials(self.db)
        if not creds:
            return "error", None
        _, bduss, stoken, proxy_id, cuid, ua = creds
        try:
            async with await create_client(self.db, bduss, stoken, proxy_id=proxy_id, cuid=cuid, ua=ua) as client:
                res = await client.get_posts(tid, pn=1)
        except Exception as e:
            await log_warn(f"带链首评可见性校验拉取楼层失败 TID:{tid}: {e}")
            return "error", None
        # aiotieba 4.6.4 对已删帖不抛异常而是内嵌错误码（350008/4）
        if getattr(res, "err", None) is not None:
            return "dead", None
        for p in (res.objs or []):
            if self._floor_contains_link(p.text, link_token):
                return "found", p.pid
        return "empty", None

    async def process_all_candidates(self):
        """扫描并处理所有待自顶的物料"""
        from datetime import date, datetime, timedelta
        
        # 1. 读取全局配置
        try:
            _max_bump_count = int(await self.db.get_setting("max_bump_count", "20"))
            bump_cooldown_minutes = int(await self.db.get_setting("bump_cooldown_minutes", "45"))
            bump_matrix_enabled = (await self.db.get_setting("bump_matrix_enabled", "0")) == "1"
            bump_ai_content_enabled = (await self.db.get_setting("bump_ai_content", "1")) == "1"
        except Exception:
            _max_bump_count, bump_cooldown_minutes, bump_matrix_enabled, bump_ai_content_enabled = 20, 60, False, True  # 保守值
        # 上限非正数会让所有物料判为「已达上限」，按缺省处理（设置页本身钳制在 5~100）
        if _max_bump_count < 1:
            _max_bump_count = 20
        if bump_cooldown_minutes < 1:
            bump_cooldown_minutes = 60
            
        # 2. 获取开启了自动回帖、发帖成功、且满足冷却时间的物料
        async with self.db.async_session() as session:
            from ..db.models import MaterialPool
            from sqlalchemy import select, and_
            
            threshold_time = datetime.now() - timedelta(minutes=bump_cooldown_minutes)
            
            # 查询所有成功的物料 (不再在这里限制次数，改为在 _should_bump_this_cycle 中判断)
            stmt = select(MaterialPool).where(
                and_(
                    MaterialPool.status == "success",
                    MaterialPool.is_auto_bump == True,
                    MaterialPool.posted_tid != None,
                    MaterialPool.posted_tid != 0,
                    (MaterialPool.last_bumped_at == None) | (MaterialPool.last_bumped_at < threshold_time)
                )
            )
            result = await session.execute(stmt)
            all_candidates = result.scalars().all()
            
            # 过滤真正需要执行的物料
            candidates = []
            for material in all_candidates:
                should_bump, reason = self._should_bump_this_cycle(material, _max_bump_count)
                if should_bump:
                    candidates.append(material)
                else:
                    await log_info(f"物料 [{material.id}] 跳过本次自顶: {reason}")
            
            if not candidates:
                return

            await log_info(f"发现 {len(candidates)} 个物料满足自动回帖条件，开始执行...")
            
            # 运行时 Skip-List：防止在同一次扫描中反复背刺已被封的账号
            banned_pairs = set() # (account_id, fname)
            
            # 获取当前全局活跃号作为后备
            default_acc = await self.db.get_active_account()
            
            # 预加载所有可用账号池
            matrix_pool = []
            if bump_matrix_enabled:
                matrix_pool = await self.db.get_matrix_accounts()
            if not matrix_pool:
                matrix_pool = [default_acc] if default_acc else []
            # 构建账号 ID -> 名称映射，用于日志中显示可读名称
            bump_acc_name_map = {a.id: (a.name or f"账号-{a.id}") for a in matrix_pool if a}

            # 预加载 AI 人格化设定和优化器（None = 自动按时段轮换）
            ai_persona = await self.db.get_setting("ai_persona", None)
            from .ai_optimizer import AIOptimizer
            async with AIOptimizer(self.db) as optimizer:

                for material in candidates:
                    bump_mode = getattr(material, 'bump_mode', 'once') or 'once'
                    
                    # --- 账号选取策略 ---
                    target_account_id = None
                
                    if bump_mode == "matrix_loop":
                        # 矩阵轮换模式
                        target_account_id = self._select_account_for_bump(material, matrix_pool)
                    elif bump_matrix_enabled and matrix_pool:
                        # 矩阵模式
                        target_account_id = self._select_account_for_bump(material, matrix_pool)
                    else:
                        # 未开启矩阵模式时，同号自顶风险极高
                        await log_warn(
                            f"物料 [{material.id}] 跳过自顶：未开启矩阵协同模式。同号自顶极易触发风控导致封号，请在「自顶配置」中开启「矩阵协同模式」。"
                        )
                        continue
                    
                    if not target_account_id:
                        await log_warn(f"物料 [{material.id}] 跳过自顶：无可用账号")
                        continue
                    
                    # 检查动态黑名单
                    if (target_account_id, material.posted_fname) in banned_pairs:
                        continue

                    # --- 自顶内容生成 ---
                    if bump_ai_content_enabled:
                        # AI 生成模式
                        try:
                            ai_success, ai_content, ai_err = await optimizer.generate_bump_content(
                                material.title or "", ai_persona
                            )
                            if ai_success and ai_content:
                                bump_content = ai_content
                                await log_info(f"物料 [{material.id}] AI生成自顶内容: {bump_content}")
                            else:
                                # AI生成失败时使用兜底模板
                                bump_content = make_templated_bump_content(material.title or "")
                                await log_warn(f"物料 [{material.id}] AI生成失败，使用模板: {ai_err}")
                        except Exception as gen_err:
                            await log_error(f"自顶内容生成异常: {gen_err}")
                            bump_content = "路过，看了下挺好的"
                    else:
                        # 固定模板模式
                        bump_content = make_templated_bump_content(material.title or "")

                    success, reply_msg = await self.post_manager.reply_to_thread(
                        target_account_id,
                        material.posted_fname,
                        material.posted_tid,
                        bump_content
                    )

                    today = date.today()
                    # 自顶流水：逐次记录（成功/失败都记），供详情页历史与风控复盘
                    try:
                        await self.db.add_bump_log(
                            material_id=material.id,
                            tid=material.posted_tid,
                            fname=material.posted_fname or "",
                            account_id=target_account_id,
                            account_name=bump_acc_name_map.get(target_account_id, f"账号-{target_account_id}"),
                            content=bump_content,
                            success=success,
                            message="" if success else (reply_msg or "自顶请求失败"),
                        )
                    except Exception as log_ex:
                        await log_warn(f"物料 [{material.id}] 写入自顶流水异常: {log_ex}")

                    if success:
                        # 更新 bump_count 和轮换信息
                        async with self.db.async_session() as upd_session:
                            from ..db.models import MaterialPool
                            mat = await upd_session.get(MaterialPool, material.id)
                            if mat:
                                mat.bump_count = (mat.bump_count or 0) + 1
                                mat.last_bumped_at = datetime.now()
                                mat.bump_last_date = today
                                
                                # 矩阵轮换模式：更新账号索引
                                if bump_mode == "matrix_loop":
                                    account_ids_json = getattr(mat, 'bump_account_ids', None) or "[]"
                                    try:
                                        account_ids = json.loads(account_ids_json)
                                        if account_ids:
                                            mat.bump_account_index = ((mat.bump_account_index or 0) + 1) % len(account_ids)
                                    except (json.JSONDecodeError, TypeError):
                                        pass
                                
                                await upd_session.commit()
                        
                        await log_info(f"物料 [{material.id}] 自顶成功 (账号:{bump_acc_name_map.get(target_account_id, f'账号-{target_account_id}')} | TID:{material.posted_tid} | 累计:{material.bump_count + 1}次)")
                        await asyncio.sleep(random.uniform(15, 45))
                    else:
                        banned_pairs.add((target_account_id, material.posted_fname))
                        await log_warn(f"物料 [{material.id}] 自顶失败 (账号:{bump_acc_name_map.get(target_account_id, f'账号-{target_account_id}')}): {reply_msg}")

