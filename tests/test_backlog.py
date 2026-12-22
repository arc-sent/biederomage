"""Автодопарсинг истории: углубляемся, только когда кандидатов мало; дно — запоминаем."""

import asyncio

import account_source
import db
import scheduler
from conftest import make_source_db


def _account_source_with_rule(uge, tmp_path, n_videos, per_day=2, platform="tiktok"):
    path = str(tmp_path / "acc.db")
    make_source_db(path, [(f"v{i}", "nick", f"https://tiktok/v{i}", "t", 30, "2026-01-01")
                          for i in range(n_videos)])
    sid = db.add_source(uge["telegram_id"], "acc", path, None, kind="account",
                        account="nick", platform=platform)
    db.add_rule(uge["telegram_id"], sid, uge["group_id"], videos_per_day=per_day, slots="9")
    return sid


def _fake_deepen(results):
    calls = []

    def deepen(account, db_path, step, platform):
        calls.append(platform)
        return results.pop(0)
    return deepen, calls


def test_enough_backlog_no_deepen(user_group_source, tmp_path, monkeypatch):
    _account_source_with_rule(user_group_source, tmp_path, n_videos=50)   # 50 ≥ 2×3
    deepen, calls = _fake_deepen([])
    monkeypatch.setattr(account_source, "deepen_account", deepen)
    assert asyncio.run(scheduler.ensure_backlog(None)) == 0 and not calls


def test_low_backlog_deepens_and_marks_bottom(user_group_source, tmp_path, monkeypatch):
    sid = _account_source_with_rule(user_group_source, tmp_path, n_videos=1)
    deepen, calls = _fake_deepen([
        {"username": "nick", "added": 0, "exhausted": True, "can_deepen": True}])
    monkeypatch.setattr(account_source, "deepen_account", deepen)
    assert asyncio.run(scheduler.ensure_backlog(None)) == 1
    assert db.get_source(sid)["backfill_done"]
    # дно запомнено — на следующий день не трогаем
    assert asyncio.run(scheduler.ensure_backlog(None)) == 0 and len(calls) == 1


def test_deepen_stops_when_nothing_added(user_group_source, tmp_path, monkeypatch):
    _account_source_with_rule(user_group_source, tmp_path, n_videos=1)
    deepen, calls = _fake_deepen([
        {"username": "nick", "added": 0, "exhausted": False, "can_deepen": True}] * 5)
    monkeypatch.setattr(account_source, "deepen_account", deepen)
    asyncio.run(scheduler.ensure_backlog(None))
    assert len(calls) == 1                     # не долбим площадку впустую


def test_deepen_error_is_recorded(user_group_source, tmp_path, monkeypatch):
    _account_source_with_rule(user_group_source, tmp_path, n_videos=1)

    def broken(*a):
        raise RuntimeError("аккаунт закрыт")

    monkeypatch.setattr(account_source, "deepen_account", broken)
    asyncio.run(scheduler.ensure_backlog(None))
    assert any("аккаунт закрыт" in (e["message"] or "")
               for e in db.get_errors(user_group_source["telegram_id"]))
