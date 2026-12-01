"""主帖存活率熔断回归测试（2026-11-30 hwdemtv5 全吧封禁事故整改）。

覆盖：24h/72h 双窗阈值触发、楼主自删排除、触发动作（暂停绑定任务+通知）、
冷却抑制、开关关闭、账本 TTL 裁剪、闸门 blocked_ids、任务绑定解析
（accounts_json ∪ config_json.account_ids，仅 pending 可暂停）。
"""

import json
from datetime import datetime, timedelta

import pytest

from tieba_mecha.core.survival_breaker import LEDGER_KEY, SurvivalRateBreaker


async def _add_task(db, accounts: list[int], *, status: str = "pending",
                    config_account_ids: list[int] | None = None) -> int:
    config = {}
    if config_account_ids is not None:
        config["account_ids"] = config_account_ids
    task = await db.add_batch_task(
        fname="电影",
        titles_json="[]",
        contents_json="[]",
        accounts_json=json.dumps(accounts),
        config_json=json.dumps(config),
        status=status,
        total=1,
    )
    return task.id


async def _task_status(db, task_id: int) -> str:
    task = await db.get_batch_task(task_id)
    return task.status


async def _unread_count(db) -> int:
    return len(await db.get_unread_notifications())


async def _seed_ledger(db, aid: int, hours_ago_list: list[float]) -> None:
    """直接写入账本铺底：hours_ago 为各死亡事件距现在的小时数。"""
    now = datetime.now()
    payload = {
        "dead": {str(aid): [(now - timedelta(hours=h)).isoformat(timespec="seconds") for h in hours_ago_list]},
        "trips": {},
    }
    await db.set_setting(LEDGER_KEY, json.dumps(payload))


@pytest.fixture
def breaker(db):
    return SurvivalRateBreaker(db)


@pytest.mark.asyncio
async def test_below_threshold_no_trip(db, breaker):
    aid = 6
    tid = await _add_task(db, [aid])
    now = datetime.now()
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}] * 2, now=now
    )
    assert results == []
    assert await _task_status(db, tid) == "pending"
    assert await _unread_count(db) == 0
    assert await breaker.blocked_ids([aid]) == set()


@pytest.mark.asyncio
async def test_threshold_24h_trips_pauses_and_notifies(db, breaker):
    aid = 6
    tid = await _add_task(db, [aid])
    now = datetime.now()
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}] * 3, now=now
    )
    assert len(results) == 1
    assert results[0]["w24"] == 3
    assert results[0]["w72"] == 3
    assert results[0]["suppressed"] is False
    assert results[0]["paused_tasks"]
    assert await _task_status(db, tid) == "paused"
    assert await _unread_count(db) == 1
    assert await breaker.blocked_ids([aid]) == {aid}


@pytest.mark.asyncio
async def test_threshold_72h_window_trips(db, breaker):
    """死亡分散在 24h 窗外（30h 前）也逃不过 72h 长窗：6 旧 + 1 新 = 7 触发。"""
    aid = 10
    await _add_task(db, [aid])
    await _seed_ledger(db, aid, [30.0] * 6)
    now = datetime.now()
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}], now=now
    )
    assert len(results) == 1
    assert results[0]["w24"] == 1
    assert results[0]["w72"] == 7


@pytest.mark.asyncio
async def test_deleted_by_user_excluded(db, breaker):
    aid = 6
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_by_user"}] * 5, now=datetime.now()
    )
    assert results == []
    assert await breaker.blocked_ids([aid]) == set()


@pytest.mark.asyncio
async def test_cooldown_suppression(db, breaker):
    aid = 1
    await _add_task(db, [aid])
    now = datetime.now()
    first = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}] * 3, now=now
    )
    assert first[0]["suppressed"] is False
    # 冷却期内窗口仍超阈：静默，不重复暂停/通知
    second = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}] * 2,
        now=now + timedelta(hours=2),
    )
    assert len(second) == 1
    assert second[0]["suppressed"] is True
    assert "paused_tasks" not in second[0]
    assert await _unread_count(db) == 1


@pytest.mark.asyncio
async def test_disabled_key_silences(db, breaker):
    await db.set_setting("survival_breaker_enabled", "false")
    aid = 6
    tid = await _add_task(db, [aid])
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}] * 5, now=datetime.now()
    )
    assert results == []
    assert await _task_status(db, tid) == "pending"
    assert await breaker.blocked_ids([aid]) == set()


@pytest.mark.asyncio
async def test_ledger_ttl_prunes_old_deaths(db, breaker):
    """超出 72h TTL 的旧死亡被裁掉，不再参与窗口判定。"""
    aid = 6
    await _seed_ledger(db, aid, [80.0] * 10)  # 80h 前死亡 10 帖：72h 窗外
    now = datetime.now()
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}], now=now
    )
    assert results == []  # 裁剪后窗口内只有本次 1 帖
    raw = await db.get_setting(LEDGER_KEY, "")
    data = json.loads(raw)
    assert len(data["dead"][str(aid)]) == 1


@pytest.mark.asyncio
async def test_unbound_death_events_ignored(db, breaker):
    """无账号归属（posted_account_id 为空）的死亡不入账。"""
    results = await breaker.record_deaths(
        [{"account_id": None, "reason": "deleted_unknown"}] * 3, now=datetime.now()
    )
    assert results == []
    assert await db.get_setting(LEDGER_KEY, "") == ""


@pytest.mark.asyncio
async def test_pause_only_bound_pending_tasks(db, breaker):
    aid, other = 9, 6
    t_bound = await _add_task(db, [aid])
    t_other = await _add_task(db, [other])
    t_config = await _add_task(db, [other], config_account_ids=[aid])
    t_paused = await _add_task(db, [aid], status="paused")
    t_running = await _add_task(db, [aid], status="running")
    results = await breaker.record_deaths(
        [{"account_id": aid, "reason": "deleted_unknown"}] * 3, now=datetime.now()
    )
    assert results[0]["suppressed"] is False
    assert await _task_status(db, t_bound) == "paused"
    assert await _task_status(db, t_config) == "paused"
    assert await _task_status(db, t_other) == "pending"
    assert await _task_status(db, t_paused) == "paused"
    assert await _task_status(db, t_running) == "running"
