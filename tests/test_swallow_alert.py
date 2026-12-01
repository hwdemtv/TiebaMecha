"""带链首评吞评率告警回归测试（2026-12-01 hwdemtv5 封禁后补盲）。

覆盖：校验结果事件入账（confirmed/swallowed）、24h 滑窗率评估、
样本门槛、阈值触发发通知、冷却抑制、开关关闭、与可见性校验主流程的集成。
"""

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from tieba_mecha.core.batch_post import LINK_REPLY_SWALLOW_ALERT_LEDGER_KEY, AutoBumpManager
from tieba_mecha.db.models import MaterialPool


async def _add_material(db, **overrides) -> int:
    fields = {
        "title": "测试标题",
        "content": "测试正文，两百字级别的真实观影感受。",
        "status": "success",
        "posted_fname": "电影",
        "posted_tid": 123456,
        "posted_account_id": 1,
        "posted_time": datetime.now() - timedelta(hours=2),
        "link_url": "https://pan.baidu.com/s/testlink",
    }
    fields.update(overrides)
    async with db.async_session() as session:
        m = MaterialPool(**fields)
        session.add(m)
        await session.commit()
        await session.refresh(m)
        return m.id


async def _backdate_link_reply(db, mid: int, minutes: int = 10) -> None:
    """把 link_reply_at 拨早，越过校验延迟，让下一轮触发可见性校验。"""
    async with db.async_session() as session:
        m = await session.get(MaterialPool, mid)
        m.link_reply_at = datetime.now() - timedelta(minutes=minutes)
        await session.commit()


async def _read_alert_ledger(db) -> dict:
    raw = await db.get_setting(LINK_REPLY_SWALLOW_ALERT_LEDGER_KEY, "")
    return json.loads(raw) if raw else {}


async def _unread_count(db) -> int:
    return len(await db.get_unread_notifications())


@pytest.fixture
def manager(db):
    mgr = AutoBumpManager(db)
    mgr._find_link_reply = AsyncMock(return_value=("empty", None))
    return mgr


@pytest.mark.asyncio
async def test_verify_records_swallowed_event(db, manager):
    mid = await _add_material(db)
    await _backdate_link_reply(db, mid)
    confirmed = await manager._verify_link_replies(datetime.now(), 3)
    assert confirmed == 0
    ledger = await _read_alert_ledger(db)
    assert len(ledger["swallowed"]) == 1
    assert ledger["confirmed"] == []
    # 物料主状态照旧：判被吞清 link_reply_at、fail_count +1
    async with db.async_session() as session:
        m = await session.get(MaterialPool, mid)
        assert m.link_reply_at is None
        assert m.link_reply_fail_count == 1


@pytest.mark.asyncio
async def test_verify_records_confirmed_event(db, manager):
    manager._find_link_reply = AsyncMock(return_value=("found", 999))
    mid = await _add_material(db)
    await _backdate_link_reply(db, mid)
    confirmed = await manager._verify_link_replies(datetime.now(), 3)
    assert confirmed == 1
    ledger = await _read_alert_ledger(db)
    assert ledger["swallowed"] == []
    assert len(ledger["confirmed"]) == 1
    async with db.async_session() as session:
        m = await session.get(MaterialPool, mid)
        assert m.link_reply_pid == 999


@pytest.mark.asyncio
async def test_alert_fires_at_threshold(db, manager):
    now = datetime.now()
    ledger = {
        "swallowed": [(now - timedelta(hours=1)).isoformat(timespec="seconds")] * 5,
        "confirmed": [],
        "last_alert_ts": None,
    }
    await manager._evaluate_swallow_alert(ledger, now)
    assert await _unread_count(db) == 1
    saved = await _read_alert_ledger(db)
    assert saved["last_alert_ts"] is not None


@pytest.mark.asyncio
async def test_alert_min_sample_gate(db, manager):
    """样本不足（<5）不评估：3 吞 1 确认的高率也不告警。"""
    now = datetime.now()
    ts = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    ledger = {"swallowed": [ts] * 3, "confirmed": [ts], "last_alert_ts": None}
    await manager._evaluate_swallow_alert(ledger, now)
    assert await _unread_count(db) == 0


@pytest.mark.asyncio
async def test_alert_cooldown_suppresses(db, manager):
    now = datetime.now()
    ts = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    ledger = {"swallowed": [ts] * 5, "confirmed": [], "last_alert_ts": None}
    await manager._evaluate_swallow_alert(ledger, now)
    assert await _unread_count(db) == 1
    # 冷却期内（12h）窗口依旧全吞：静默
    saved = await _read_alert_ledger(db)
    await manager._evaluate_swallow_alert(saved, now + timedelta(hours=1))
    assert await _unread_count(db) == 1
    # 冷却期满：再次告警
    saved = await _read_alert_ledger(db)
    await manager._evaluate_swallow_alert(saved, now + timedelta(hours=13))
    assert await _unread_count(db) == 2


@pytest.mark.asyncio
async def test_alert_disabled_key(db, manager):
    await db.set_setting("link_reply_swallow_alert_enabled", "false")
    now = datetime.now()
    ledger = {
        "swallowed": [(now - timedelta(hours=1)).isoformat(timespec="seconds")] * 5,
        "confirmed": [],
        "last_alert_ts": None,
    }
    await manager._evaluate_swallow_alert(ledger, now)
    assert await _unread_count(db) == 0


@pytest.mark.asyncio
async def test_verify_round_triggers_alert(db, manager):
    """集成：校验轮内第 5 个被吞结论入账后，当轮评估即触发告警。"""
    now = datetime.now()
    seed = {
        "swallowed": [(now - timedelta(hours=1)).isoformat(timespec="seconds")] * 4,
        "confirmed": [],
        "last_alert_ts": None,
    }
    await db.set_setting(LINK_REPLY_SWALLOW_ALERT_LEDGER_KEY, json.dumps(seed))
    mid = await _add_material(db)
    await _backdate_link_reply(db, mid)
    await manager._verify_link_replies(now, 3)
    assert await _unread_count(db) == 1
