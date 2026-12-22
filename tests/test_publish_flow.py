"""Сквозные сценарии публикации: очередь → скачивание → обработка → VK → итог.

Сеть, ffmpeg и Telegram подменены: проверяется логика планировщика, а не площадки.
"""

import asyncio
import os
from datetime import datetime, timedelta

import pytest
import pytz

import db
import scheduler
from conftest import FakeJobQueue
from test_plan_rule import _make_rule_with_source
from vk import VKError

MSK = pytz.timezone("Europe/Moscow")


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)


class _Ctx:
    def __init__(self, post_id):
        self.job = type("J", (), {"data": {"scheduled_post_id": post_id}})()
        self.job_queue = FakeJobQueue()
        self.bot = _Bot()


def _queue(rid, vid="v1", publish_at=0):
    rule = db.get_rule(rid)
    return db.add_scheduled_post(
        telegram_id=rule["telegram_id"], rule_id=rid, tt_video_id=vid,
        url=f"https://tiktok/{vid}", title="t", description="описание",
        vk_group_id=rule["vk_group_id"], vk_group_name=rule["group_name"],
        publish_at=publish_at, account_id=rule["account_id"],
    )


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """Подменить скачивание/обработку/VK; вернуть журнал вызовов."""
    log = {"uploads": [], "vk_errors": []}
    video = tmp_path / "video.mp4"

    async def fake_download(url, token, **kw):
        video.write_bytes(b"x")
        return str(video), "Название из источника"

    async def fake_process(path, *a, **k):
        return path, ""

    def fake_upload(token, group_id, path, title, description):
        if log["vk_errors"]:
            raise log["vk_errors"].pop(0)
        assert os.path.exists(path)
        log["uploads"].append((group_id, title, description))

    async def no_sleep(_):
        return None

    monkeypatch.setattr(scheduler, "_download", fake_download)
    monkeypatch.setattr(scheduler, "_process", fake_process)
    monkeypatch.setattr(scheduler, "upload_to_vk", fake_upload)
    monkeypatch.setattr(scheduler.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(scheduler, "VK_RETRY_BASE_DELAY", 0)
    log["video"] = video
    scheduler._vk_account_semaphores.clear()
    scheduler._last_vk_post.clear()
    scheduler._vk_flood_until.clear()
    # Паузы VK проверяет test_scheduler; здесь сон подменён, и ожидание крутилось бы вхолостую.
    monkeypatch.setattr(scheduler, "VK_MIN_POST_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(scheduler, "VK_FLOOD_RETRY_DELAY", 0)
    scheduler._dead_streak.clear()
    return log


def test_success_publishes_marks_and_cleans_up(user_group_source, tmp_path, pipeline):
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    ctx = _Ctx(_queue(rid))
    asyncio.run(scheduler._publish_job(ctx))
    assert pipeline["uploads"] == [(555, "t", "описание")]
    assert "v1" in db.get_published_ids(rid)
    assert not db.get_scheduled_posts()
    assert not pipeline["video"].exists()            # временный файл удалён
    assert ctx.bot.sent and ctx.bot.sent[-1].startswith("✅")


def test_pause_keeps_post_and_reschedules(user_group_source, tmp_path, pipeline):
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    post_id = _queue(rid)
    scheduler.set_publishing_paused(True)
    ctx = _Ctx(post_id)
    asyncio.run(scheduler._publish_job(ctx))
    assert not pipeline["uploads"]
    assert [p["id"] for p in db.get_scheduled_posts()] == [post_id]
    assert ctx.job_queue.jobs[0]["data"] == {"scheduled_post_id": post_id}
    scheduler.set_publishing_paused(False)
    asyncio.run(scheduler._publish_job(_Ctx(post_id)))
    assert len(pipeline["uploads"]) == 1


def test_already_published_is_not_reposted(user_group_source, tmp_path, pipeline):
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    post_id = _queue(rid)
    db.mark_published(rid, "v1")
    asyncio.run(scheduler._publish_job(_Ctx(post_id)))
    assert not pipeline["uploads"] and not db.get_scheduled_posts()


def test_deleted_post_is_noop(user_group_source, tmp_path, pipeline):
    asyncio.run(scheduler._publish_job(_Ctx(999)))
    assert not pipeline["uploads"]


def test_missing_token_records_error_and_does_not_mark(user_group_source, tmp_path,
                                                       pipeline, monkeypatch):
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    post_id = _queue(rid)
    monkeypatch.setattr(db, "get_vk_token_by_account", lambda aid: None)
    ctx = _Ctx(post_id)
    asyncio.run(scheduler._publish_job(ctx))
    assert not pipeline["uploads"] and not db.get_published_ids(rid)
    assert not db.get_scheduled_posts()
    assert ctx.bot.sent[-1].startswith("⚠️") and "токен" in ctx.bot.sent[-1]
    assert db.get_errors(user_group_source["telegram_id"])


def test_vk_flood_error_is_retried(user_group_source, tmp_path, pipeline):
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    pipeline["vk_errors"] = [VKError(9, "Flood control"), VKError(None, "timeout", network=True)]
    asyncio.run(scheduler._publish_job(_Ctx(_queue(rid))))
    assert len(pipeline["uploads"]) == 1 and "v1" in db.get_published_ids(rid)


def test_vk_permanent_error_is_not_retried(user_group_source, tmp_path, pipeline):
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    pipeline["vk_errors"] = [VKError(15, "Access denied"), VKError(15, "Access denied")]
    asyncio.run(scheduler._publish_job(_Ctx(_queue(rid))))
    assert not pipeline["uploads"] and not db.get_published_ids(rid)
    assert len(pipeline["vk_errors"]) == 1               # вторая попытка не делалась


def test_lost_wall_post_response_is_not_retried(user_group_source, tmp_path, pipeline):
    """no_retry: ответ wall.post потерян — повтор мог бы задвоить запись в группе."""
    rid = _make_rule_with_source(user_group_source, str(tmp_path))
    pipeline["vk_errors"] = [VKError(None, "lost", network=True, no_retry=True)]
    asyncio.run(scheduler._publish_job(_Ctx(_queue(rid))))
    assert not pipeline["uploads"]


def test_retries_setting_never_zero(monkeypatch):
    monkeypatch.setenv("VK_PUBLISH_RETRIES", "0")
    import importlib
    mod = importlib.reload(scheduler)
    try:
        assert mod.VK_PUBLISH_RETRIES == 1
    finally:
        monkeypatch.delenv("VK_PUBLISH_RETRIES")
        importlib.reload(scheduler)


# ─── Восстановление очереди после простоя ─────────────────────────────────────

def test_restore_queue_after_downtime(user_group_source, tmp_path):
    rid = _make_rule_with_source(user_group_source, str(tmp_path), n_videos=6)
    now = datetime.now(MSK).replace(microsecond=0)   # не фиксированная дата: прошлое job_queue сдвигает на «сейчас»
    ts = now.timestamp()
    _queue(rid, "v1", int(ts - 3 * 86400))      # простой 3 дня — снять
    _queue(rid, "v2", int(ts - 10 * 3600))      # 10 ч назад — снять
    _queue(rid, "v3", int(ts - 1800))           # полчаса назад — опубликовать с интервалом
    _queue(rid, "v4", int(ts - 600))
    _queue(rid, "v5", int(ts + 3600))           # будущее — в своё время
    jq = FakeJobQueue()
    restored, dropped = scheduler.restore_queue(jq, now=now)
    assert (restored, dropped) == (3, 2)
    assert {p["tt_video_id"] for p in db.get_scheduled_posts()} == {"v3", "v4", "v5"}
    whens = sorted(j["when"] for j in jq.jobs)
    assert whens[1] - whens[0] == timedelta(seconds=scheduler.RESTORE_STAGGER_SECONDS)
    assert whens[2] == datetime.fromtimestamp(ts + 3600, tz=MSK)
    # снятые не помечены опубликованными — вернутся в план
    assert not db.get_published_ids(rid)


def test_startup_refresh_survives_parser_crash(user_group_source, tmp_path, monkeypatch):
    rid = _make_rule_with_source(user_group_source, str(tmp_path), n_videos=3)

    async def boom(ctx):
        raise RuntimeError("парсер упал")

    monkeypatch.setattr(scheduler, "refresh_account_sources", boom)
    ctx = type("C", (), {"job_queue": FakeJobQueue()})()
    asyncio.run(scheduler._startup_refresh_job(ctx))
    assert db.get_scheduled_posts()                     # план всё равно разложен


def test_daily_plan_continues_after_rule_crash(user_group_source, tmp_path, monkeypatch):
    _make_rule_with_source(user_group_source, str(tmp_path), n_videos=3)
    calls = []

    async def nothing(ctx):
        return 0

    def flaky_plan(jq, rule):
        calls.append(rule["id"])
        raise RuntimeError("сломалось")

    monkeypatch.setattr(scheduler, "refresh_account_sources", nothing)
    monkeypatch.setattr(scheduler, "ensure_backlog", nothing)
    monkeypatch.setattr(scheduler, "plan_rule", flaky_plan)
    ctx = type("C", (), {"job_queue": FakeJobQueue()})()
    asyncio.run(scheduler.daily_plan_job(ctx))
    assert calls                                        # исключение не уронило джоб


def test_startup_is_fast_and_restores_without_duplicates(user_group_source, tmp_path,
                                                          monkeypatch):
    """post_init не парсит аккаунты (бот сразу отвечает) и не ставит пост дважды."""
    rid = _make_rule_with_source(user_group_source, str(tmp_path), n_videos=6, videos_per_day=3)
    old = _queue(rid, "v1", int(datetime.now(MSK).timestamp()) - 600)   # недавно просрочен
    rotten = _queue(rid, "v2", 1)                                        # протух давно

    async def must_not_run(ctx):
        raise AssertionError("до-парсинг не должен блокировать старт")

    monkeypatch.setattr(scheduler, "refresh_account_sources", must_not_run)
    app = type("App", (), {"job_queue": FakeJobQueue()})()
    asyncio.run(scheduler.restore_and_schedule(app))
    posts = [j["data"]["scheduled_post_id"] for j in app.job_queue.jobs if j["data"]]
    assert old in posts and rotten not in posts
    assert len(posts) == len(set(posts))
    assert {p["id"] for p in db.get_scheduled_posts()} == set(posts)
    refresh = [j for j in app.job_queue.jobs if j["name"] == "startup_refresh"]
    assert refresh and refresh[0]["callback"] is scheduler._startup_refresh_job


def test_job_queue_gets_misfire_grace():
    from telegram.ext import Application
    app = Application.builder().token("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi").build()
    tz_before = app.job_queue.scheduler.timezone
    scheduler.configure_job_queue(app)
    sch = app.job_queue.scheduler
    assert sch._job_defaults["misfire_grace_time"] == scheduler.JOB_MISFIRE_GRACE_SECONDS
    assert sch._job_defaults["coalesce"] is True
    assert sch.timezone == tz_before                       # таймзона PTB не сбросилась
    assert "default" in sch._executors


def test_sweep_tmp_removes_only_old(tmp_path, monkeypatch):
    import time as _t
    import downloader
    monkeypatch.setattr(downloader, "TMP_ROOT", str(tmp_path))
    old_dir = tmp_path / "youtube_dir_old"
    (old_dir / ".cache").mkdir(parents=True)
    (old_dir / "x.part").write_bytes(b"1" * 10)
    fresh = tmp_path / "tiktok_dir_new"
    fresh.mkdir()
    past = _t.time() - 13 * 3600
    os.utime(old_dir, (past, past))
    assert downloader.sweep_tmp(12) == 1
    assert not old_dir.exists() and fresh.exists()


@pytest.mark.parametrize("status, expect_transcode", [("done", False), ("skipped", True),
                                                      ("failed", True)])
def test_no_double_transcode_but_h264_guaranteed(monkeypatch, status, expect_transcode):
    """Обработка включена: при скачивании H.264 не догоняем; не перекодировала — догоняем."""
    import video_processor
    db.set_setting(video_processor.SETTING_MODE, "superfast")
    monkeypatch.setattr(video_processor, "render_video",
                        lambda p, m, d, b: (p + ".proc" if status == "done" else p, status, "x", []))
    monkeypatch.setattr(video_processor, "cleanup", lambda p: None)
    calls = []
    monkeypatch.setattr(scheduler, "ensure_h264", lambda p: calls.append(p) or p + ".h264")
    path, _ = asyncio.run(scheduler._process("/tmp/v.mp4", 1, h264_pending=True))
    assert bool(calls) is expect_transcode
    assert path.endswith(".h264") is expect_transcode
