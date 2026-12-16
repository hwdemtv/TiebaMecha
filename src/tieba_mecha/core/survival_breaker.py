"""主帖存活率熔断器（2026-11-30 hwdemtv5 全吧封禁事故整改）。

tv5 弧线：存活检测每 12h 一轮都在产出死亡数据，但引擎侧无人消费，
11-30 账号级永久封禁全程无刹车（12-06 复核更正：tv5 实为封号时刻
一次性清扫全部历史帖，并非一周静默删帖爬坡；本熔断对一次性清扫同样
在一轮内凑满窗口阈值触发，可作事后止损，无法事前预警）。

本熔断以账号维度滑动窗口消费存活检测的死亡结论（仅平台侧死亡，排除
deleted_by_user 楼主自删——自删不是平台信号）：
  - 24h 窗口死亡 ≥ threshold_24h（默认 3）或 72h 窗口 ≥ threshold_72h（默认 7）
    → 触发：暂停该账号绑定的全部 pending 发帖任务 + 系统通知
  - 触发后 cooldown_hours（默认 24h）内不重复触发；冷却期满窗口仍超阈则再触发
  - 窗口热度期内 execute_task 候选池剔除该账号（blocked_ids 闸门），防止手动
    恢复任务后立刻把账号放回火力位

账本落 settings（survival_breaker_ledger）跨重启持久化；读账失败 fail-open
只告警不阻断（与带链首评风控账本同一容灾口径）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from ..db.crud import Database
from .logger import log_warn

ENABLED_KEY = "survival_breaker_enabled"
LEDGER_KEY = "survival_breaker_ledger"
THRESHOLD_24H_KEY = "survival_breaker_threshold_24h"
THRESHOLD_72H_KEY = "survival_breaker_threshold_72h"
COOLDOWN_HOURS_KEY = "survival_breaker_cooldown_hours"

THRESHOLD_24H_DEFAULT = 3
THRESHOLD_72H_DEFAULT = 7
COOLDOWN_HOURS_DEFAULT = 24
LEDGER_TTL_HOURS = 72  # 与最长评估窗一致：窗外的死亡事件对判定无贡献，不再保留


class SurvivalRateBreaker:
    """按账号滑动窗口统计平台侧主帖死亡，超阈值暂停任务+通知（详见模块 docstring）。"""

    def __init__(self, db: Database):
        self.db = db

    async def _params(self) -> tuple[bool, int, int, int]:
        """(enabled, threshold_24h, threshold_72h, cooldown_hours)，配置损坏回默认值。"""
        try:
            enabled = (await self.db.get_setting(ENABLED_KEY, "true")).lower() != "false"
            t24 = int(await self.db.get_setting(THRESHOLD_24H_KEY, str(THRESHOLD_24H_DEFAULT)))
            t72 = int(await self.db.get_setting(THRESHOLD_72H_KEY, str(THRESHOLD_72H_DEFAULT)))
            cooldown_h = int(await self.db.get_setting(COOLDOWN_HOURS_KEY, str(COOLDOWN_HOURS_DEFAULT)))
        except Exception:
            return True, THRESHOLD_24H_DEFAULT, THRESHOLD_72H_DEFAULT, COOLDOWN_HOURS_DEFAULT
        return enabled, max(1, t24), max(1, t72), max(1, cooldown_h)

    async def _load_ledger(self) -> dict:
        """读账本 {"dead": {aid: [ts]}, "trips": {aid: ts}}；损坏静默回空。"""
        try:
            raw = await self.db.get_setting(LEDGER_KEY, "")
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        dead: dict[str, list[str]] = {}
        dead_raw = data.get("dead")
        if isinstance(dead_raw, dict):
            for aid, ts_list in dead_raw.items():
                if isinstance(ts_list, list):
                    dead[str(aid)] = [t for t in ts_list if isinstance(t, str)]
        trips: dict[str, str] = {}
        trips_raw = data.get("trips")
        if isinstance(trips_raw, dict):
            trips = {str(k): v for k, v in trips_raw.items() if isinstance(v, str)}
        return {"dead": dead, "trips": trips}

    async def _save_ledger(self, ledger: dict, now: datetime) -> None:
        """裁剪后落账本：死亡事件与触发记录均只保留 LEDGER_TTL_HOURS 内。"""
        cutoff = now - timedelta(hours=LEDGER_TTL_HOURS)
        kept_dead: dict[str, list[str]] = {}
        for aid, ts_list in ledger["dead"].items():
            keep = []
            for t in ts_list:
                try:
                    if datetime.fromisoformat(t) >= cutoff:
                        keep.append(t)
                except (TypeError, ValueError):
                    continue
            if keep:
                kept_dead[aid] = keep
        kept_trips: dict[str, str] = {}
        for aid, t in ledger["trips"].items():
            try:
                if datetime.fromisoformat(t) >= cutoff:
                    kept_trips[aid] = t
            except (TypeError, ValueError):
                continue
        try:
            payload = json.dumps({"dead": kept_dead, "trips": kept_trips}, ensure_ascii=False)
            await self.db.set_setting(LEDGER_KEY, payload)
        except Exception as ex:
            await log_warn(f"存活率熔断账本落库失败（不影响本次动作）: {ex}")

    @staticmethod
    def _window_counts(ts_list: list[str], now: datetime) -> tuple[int, int]:
        """(24h 窗死亡数, 72h 窗死亡数)；损坏的时间戳跳过。"""
        w24 = w72 = 0
        for t in ts_list:
            try:
                ts = datetime.fromisoformat(t)
            except (TypeError, ValueError):
                continue
            if ts >= now - timedelta(hours=72):
                w72 += 1
                if ts >= now - timedelta(hours=24):
                    w24 += 1
        return w24, w72

    async def record_deaths(self, events: list[dict], now: datetime | None = None) -> list[dict]:
        """登记一轮存活检测的死亡事件并评估熔断。

        events 元素: {"account_id": int|None, "reason": str}——reason=deleted_by_user
        （楼主自删，非平台信号）或无账号归属（posted_account_id 为空的历史物料）
        的事件不计入。只对本轮有新事件的账号做判定，避免无关账号被旧数据反复触发。

        Returns:
            触发/抑制条目列表（供调用方记账）：{"account_id", "w24", "w72",
            "suppressed", "paused_tasks"(仅真实触发时)}；无触发回空。
        """
        now = now or datetime.now()
        enabled, t24, t72, cooldown_h = await self._params()
        if not enabled:
            return []
        by_aid: dict[int, int] = {}
        for e in events or []:
            if not isinstance(e, dict):
                continue
            aid = e.get("account_id")
            if not isinstance(aid, int) or e.get("reason") == "deleted_by_user":
                continue
            by_aid[aid] = by_aid.get(aid, 0) + 1
        if not by_aid:
            return []

        ledger = await self._load_ledger()
        now_iso = now.isoformat(timespec="seconds")
        results: list[dict] = []
        for aid, new_n in by_aid.items():
            ts_list = ledger["dead"].setdefault(str(aid), [])
            if not isinstance(ts_list, list):
                ts_list = ledger["dead"][str(aid)] = []
            ts_list.extend([now_iso] * new_n)
            w24, w72 = self._window_counts(ts_list, now)
            if w24 < t24 and w72 < t72:
                continue
            entry: dict = {"account_id": aid, "w24": w24, "w72": w72}
            last_trip = None
            if ledger["trips"].get(str(aid)):
                try:
                    last_trip = datetime.fromisoformat(ledger["trips"][str(aid)])
                except (TypeError, ValueError):
                    last_trip = None
            if last_trip and now < last_trip + timedelta(hours=cooldown_h):
                entry["suppressed"] = True  # 冷却期内：不重复暂停/通知，闸门仍在
            else:
                ledger["trips"][str(aid)] = now_iso
                entry["suppressed"] = False
                entry["paused_tasks"] = await self._pause_tasks(aid)
                await self._notify(aid, entry)
            results.append(entry)
        await self._save_ledger(ledger, now)
        return results

    async def _pause_tasks(self, account_id: int) -> list[str]:
        """暂停绑定该账号的 pending 发帖任务，返回任务描述（失败不抛出）。"""
        try:
            paused = await self.db.pause_batch_tasks_for_account(account_id)
        except Exception as ex:
            await log_warn(f"存活率熔断暂停任务失败（账号id={account_id}）: {ex}")
            return []
        descs = []
        for t in paused:
            try:
                names = json.loads(t.fnames_json or "[]")
                fname_desc = "/".join(str(x) for x in names[:2]) if isinstance(names, list) and names else t.fname
            except (ValueError, TypeError):
                fname_desc = t.fname
            descs.append(f"任务{t.id}({fname_desc})")
        return descs

    async def _notify(self, account_id: int, entry: dict) -> None:
        acc_name = f"id={account_id}"
        try:
            acc = await self.db.get_account(account_id)
            if acc:
                acc_name = f"{acc.user_name or acc.name}(id={account_id})"
        except Exception:
            pass  # 账号名获取失败不影响通知主体
        paused_desc = "、".join(entry.get("paused_tasks") or []) or "无绑定中的 pending 任务"
        msg = (
            f"账号 {acc_name} 主帖存活熔断：24h 内平台侧死亡 {entry['w24']} 帖 / "
            f"72h 内 {entry['w72']} 帖（排除楼主自删）。已暂停其绑定的 pending 发帖任务：{paused_desc}。"
            f"静默删帖爬坡是账号级封禁的先导信号（11-30 hwdemtv5 弧线），建议该号停发观察，人工排查后再解禁。"
        )
        await log_warn(f"⚠️ {msg}")
        try:
            await self.db.add_notification(type="warning", title="主帖存活率熔断", message=msg)
        except Exception:
            pass  # 通知失败不影响检测主流程

    async def blocked_ids(self, account_ids: list[int]) -> set[int]:
        """execute_task 候选池闸门：返回窗口热度期内应剔除的账号集合。

        只看窗口证据（不看触发史/冷却）：窗口内死亡超阈即视为账号疑似被标记，
        与是否刚触发过解耦——冷却期满后窗口仍热，闸门依旧拦着。
        读账失败 fail-open（回空集不阻断发帖）。
        """
        try:
            enabled, t24, t72, _ = await self._params()
            if not enabled or not account_ids:
                return set()
            ledger = await self._load_ledger()
            now = datetime.now()
            blocked: set[int] = set()
            for aid in account_ids:
                if not isinstance(aid, int):
                    continue
                ts_list = ledger["dead"].get(str(aid)) or []
                w24, w72 = self._window_counts(ts_list, now)
                if w24 >= t24 or w72 >= t72:
                    blocked.add(aid)
            return blocked
        except Exception as ex:
            await log_warn(f"存活率熔断闸门读账失败（fail-open 放行）: {ex}")
            return set()
