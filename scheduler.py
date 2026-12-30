"""Планировщик автопубликации.

Раз в сутки (DAILY_PLAN_HOUR:MINUTE МСК) и при старте бот раскладывает план:
для каждого включённого правила берёт N самых подходящих неопубликованных видео
из базы источника и ставит их на слоты времени (с джиттером). В момент слота
видео скачивается по ссылке и публикуется в VK; после успеха помечается
опубликованным (дедуп). Расписание хранится в БД и переживает рестарт.
"""

import asyncio
import ctypes
import logging
import os
import random
import threading
import traceback as tb_module
from collections import Counter
from datetime import datetime, time as dtime, timedelta
from time import monotonic

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import banner
import db
import subscriptions
import video_processor
from downloader import (
    detect_platform, download_tiktok, download_likee, download_youtube, download_vk,
    unavailable_reason, RETRY_DAYS, UNAVAILABLE_RETRY_DAYS, sweep_tmp, ensure_h264,
)
from vk import VKError, VK_RETRYABLE_ERROR_CODES, upload_to_vk

logger = logging.getLogger(__name__)
MOSCOW_TZ = pytz.timezone("Europe/Moscow")

# ─── Настройки из окружения ───────────────────────────────────────────────────
VK_PUBLISH_CONCURRENCY = int(os.getenv("VK_PUBLISH_CONCURRENCY", "1"))
VK_PUBLISH_RETRIES = max(1, int(os.getenv("VK_PUBLISH_RETRIES", "3")))
VK_RETRY_BASE_DELAY = float(os.getenv("VK_RETRY_BASE_DELAY", "3"))
VK_FLOOD_RETRY_DELAY = float(os.getenv("VK_FLOOD_RETRY_DELAY", "120"))
VK_FLOOD_RETRIES = int(os.getenv("VK_FLOOD_RETRIES", "3"))
VK_MIN_POST_INTERVAL_SECONDS = float(os.getenv("VK_MIN_POST_INTERVAL_SECONDS", "90"))
# Публикации равномерно раскладываются внутри этого окна (не постим ночью).
PUBLISH_WINDOW_START_HOUR = int(os.getenv("PUBLISH_WINDOW_START_HOUR", "9"))
PUBLISH_WINDOW_END_HOUR = int(os.getenv("PUBLISH_WINDOW_END_HOUR", "22"))
DAILY_PLAN_HOUR = int(os.getenv("DAILY_PLAN_HOUR", "0"))
DAILY_PLAN_MINUTE = int(os.getenv("DAILY_PLAN_MINUTE", "5"))
# Отчёт за день: после окна публикации, чтобы успели выйти и опоздавшие ролики.
REPORT_HOUR = int(os.getenv("REPORT_HOUR", "23"))
REPORT_MINUTE = int(os.getenv("REPORT_MINUTE", "0"))
POST_RESULTS_DAYS = 30
# Пока публикация на паузе (/stop), _publish_job не публикует, а переставляет
# сам себя на повторную проверку через этот интервал — пост не теряется из очереди.
PUBLISH_PAUSE_RECHECK_SECONDS = int(os.getenv("PUBLISH_PAUSE_RECHECK_SECONDS", "60"))
REPLACEMENT_DELAY_SECONDS = int(os.getenv("REPLACEMENT_DELAY_SECONDS", "60"))
MAX_REPLACEMENTS_IN_ROW = int(os.getenv("MAX_REPLACEMENTS_IN_ROW", "2"))
# Восстановление очереди после простоя (бот лежал, диск был полон): посты, просроченные
# больше чем на столько часов, не публикуем — их место займёт план на сегодня
# (видео не помечается опубликованным и вернётся в план). Иначе после рестарта все
# сотни просроченных постов ушли бы в VK разом: flood control и квота «N в день» × дни.
STALE_POST_HOURS = float(os.getenv("STALE_POST_HOURS", "3"))
# Недавно просроченные публикуем не залпом, а с таким интервалом друг за другом.
RESTORE_STAGGER_SECONDS = int(os.getenv("RESTORE_STAGGER_SECONDS", "90"))
_dead_streak: dict[int, int] = {}
# Автодопарсинг истории: держим запас невыложенных кандидатов на столько дневных
# норм вперёд; если меньше — углубляемся в историю (не больше N проходов за раз).
# Больше стольких роликов в сутки в одну группу не выходит ни у кого, включая админов.
MAX_VIDEOS_PER_GROUP_DAY = int(os.getenv("MAX_VIDEOS_PER_GROUP_DAY", "3"))
# «Микс» с повторами: через сколько дней ролик можно выложить в ДРУГОЙ группе.
MIX_REPEAT_DAYS = int(os.getenv("MIX_REPEAT_DAYS", "30"))
MIX_LOW_DAYS = 7   # роликов меньше чем на столько дней — предупредить в отчёте

BACKLOG_DAYS = int(os.getenv("BACKLOG_DAYS", "3"))
DEEPEN_MAX_PASSES = int(os.getenv("DEEPEN_MAX_PASSES", "3"))


# Ошибки (причины, traceback, /errors) видят только админы; остальным — нейтральный текст.
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}


def is_admin(telegram_id: int | None) -> bool:
    return telegram_id in ADMIN_IDS


# Единственный, кому доступны пользователи и подписки: панель, /users, /grant.
OWNER_ID = 968500846


def is_owner(telegram_id: int) -> bool:
    """Владелец — один человек; остальным админам панель закрыта."""
    return telegram_id == OWNER_ID and is_admin(telegram_id)


def subscription_of(telegram_id: int):
    """Подписка, чьи срок и лимиты надо соблюдать. None — ограничений нет (админ/белый список)."""
    return None if is_admin(telegram_id) else db.get_subscription(telegram_id)


def owner_active(telegram_id: int) -> bool:
    """Публиковать и парсить ли для пользователя: нет, только если его подписка истекла."""
    sub = subscription_of(telegram_id)
    return sub is None or subscriptions.is_active(sub)


def account_limit(telegram_id: int) -> int | None:
    """Сколько VK-аккаунтов можно подключить. None — без ограничения (админ)."""
    if is_admin(telegram_id):
        return None
    sub = db.get_subscription(telegram_id)
    return sub["accounts"] if sub else 1


def day_limit(telegram_id: int) -> int:
    """Роликов в день на одну группу по всем её правилам."""
    sub = subscription_of(telegram_id)
    return min(sub["videos_per_day"], MAX_VIDEOS_PER_GROUP_DAY) if sub else MAX_VIDEOS_PER_GROUP_DAY


def group_in_limit(sub, telegram_id: int, group_id: int) -> bool:
    """Работают первые оплаченные аккаунты и первые max_groups групп каждого, остальные ждут."""
    paid = [a["id"] for a in db.get_accounts(telegram_id)][:sub["accounts"]]
    group = db.get_group(group_id)
    if not group or group["account_id"] not in paid:
        return False
    groups = db.get_groups(telegram_id, account_id=group["account_id"])
    return group_id in [g["id"] for g in groups][:sub["max_groups"]]


def group_day_full(telegram_id: int, group_id: int) -> bool:
    """Сегодня в группу уже вышло столько, сколько можно."""
    start = int(datetime.now(MOSCOW_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    return db.count_group_posts_between(group_id, start, start + 86400,
                                        scheduled=False) >= day_limit(telegram_id)


# ─── Глобальная пауза публикации (/stop, /startBot) ───────────────────────────
# Хранится в db.settings — переживает рестарт, читается планировщиком в _publish_job.
_PUBLISHING_PAUSED_KEY = "publishing_paused"


def is_publishing_paused() -> bool:
    return db.get_setting(_PUBLISHING_PAUSED_KEY, "0") == "1"


def set_publishing_paused(paused: bool) -> None:
    db.set_setting(_PUBLISHING_PAUSED_KEY, "1" if paused else "0")

# Сколько роликов перекодируется одновременно. На VPS с 1 ядром это 1: два
# параллельных ffmpeg не ускоряют работу, а только съедают память и CPU у бота.
VIDEO_PROCESS_CONCURRENCY = int(os.getenv("VIDEO_PROCESS_CONCURRENCY", "1"))

# Семафор публикации на аккаунт: лимиты VK считаются по токену, поэтому
# запросы одного аккаунта не идут лавиной, а разные аккаунты не блокируют друг друга.
_vk_account_semaphores: dict[int, asyncio.Semaphore] = {}
_last_vk_post: dict[int, float] = {}
_vk_flood_until: dict[int, float] = {}

# Семафор обработки видео — общий на весь бот (ядро одно на всех).
_video_semaphore: asyncio.Semaphore | None = None


def _process_semaphore() -> asyncio.Semaphore:
    global _video_semaphore
    if _video_semaphore is None:
        _video_semaphore = asyncio.Semaphore(VIDEO_PROCESS_CONCURRENCY)
    return _video_semaphore


def _account_semaphore(account_id: int) -> asyncio.Semaphore:
    sem = _vk_account_semaphores.get(account_id)
    if sem is None:
        # Интервал от завершения предыдущего поста требует одного активного
        # вызова upload_to_vk на аккаунт.
        concurrency = 1 if VK_MIN_POST_INTERVAL_SECONDS > 0 else VK_PUBLISH_CONCURRENCY
        sem = asyncio.Semaphore(concurrency)
        _vk_account_semaphores[account_id] = sem
    return sem


# ─── Скачивание видео по ссылке ───────────────────────────────────────────────

async def _download(url: str, vk_token: str | None, h264: bool = True) -> tuple[str, str]:
    """h264=False — не перекодировать в H.264 при скачивании (это сделает «Обработка»)."""
    platform = detect_platform(url)
    if platform == "tiktok":
        return await download_tiktok(url, None, h264=h264)
    if platform == "likee":
        return await download_likee(url)
    if platform == "youtube":
        return await download_youtube(url, None, h264=h264)
    if platform == "vk":
        return await download_vk(url, vk_token)
    raise ValueError(f"Не удалось определить платформу по ссылке: {url}")


# ─── Обработка видео перед публикацией ────────────────────────────────────────

async def _process(file_path: str, telegram_id: int, *, url: str | None = None,
                   platform: str | None = None, vk_group_id: int | None = None,
                   vk_group_name: str | None = None, banner_job=None,
                   h264_pending: bool = False) -> tuple[str, str]:
    """Прогнать скачанный ролик через video_processor согласно настройке.

    Возвращает (путь для публикации, пометка для уведомления владельцу).
    Перекодирование блокирующее (ffmpeg), поэтому уходит в executor: бот
    продолжает отвечать на сообщения. Семафор не даёт двум роликам грузить
    единственное ядро одновременно. Любой сбой обработки НЕ срывает публикацию —
    уходит оригинал, а ошибка попадает в /errors.
    """
    path, note, done = await _render(file_path, telegram_id, url=url, platform=platform,
                                     vk_group_id=vk_group_id, vk_group_name=vk_group_name,
                                     banner_job=banner_job)
    if h264_pending and not done:
        # Скачали без перекода в H.264 в расчёте на «Обработку», а она ролик не
        # перекодировала (длинный, сбой) — догоняем, иначе VK положит его не в «Клипы».
        loop = asyncio.get_running_loop()
        path = await loop.run_in_executor(None, ensure_h264, path)
    return path, note


async def _render(file_path: str, telegram_id: int, *, url, platform, vk_group_id,
                  vk_group_name, banner_job) -> tuple[str, str, bool]:
    """(путь, пометка, перекодирован ли ролик в H.264 этим проходом)."""
    mode = db.get_setting(video_processor.SETTING_MODE, video_processor.OFF)
    if not video_processor.is_enabled(mode) and banner_job is None:
        return file_path, "", False
    downscale = db.get_setting(video_processor.SETTING_DOWNSCALE, "0") == "1"

    loop = asyncio.get_running_loop()
    try:
        async with _process_semaphore():
            new_path, status, detail, warnings = await loop.run_in_executor(
                None, video_processor.render_video, file_path, mode, downscale, banner_job
            )
    except Exception as exc:  # сам вызов не должен ронять публикацию
        logger.exception("Обработка видео: непредвиденный сбой")
        _record_error(telegram_id, exc, stage="обработка видео", platform=platform,
                      url=url, vk_group_id=vk_group_id, vk_group_name=vk_group_name)
        return file_path, "⚠️ обработка не удалась — оригинал (см. /errors)", False

    # Плашка не удалась — ролик всё равно уходит (без неё), а причина — в /errors.
    for warning in warnings:
        _record_error(telegram_id, RuntimeError(warning), stage="плашка", platform=platform,
                      url=url, vk_group_id=vk_group_id, vk_group_name=vk_group_name)
    warn_note = "\n⚠️ плашка не наложена (см. /errors)" if warnings else ""

    if status == "done":
        video_processor.cleanup(file_path)  # исходник больше не нужен
        return new_path, f"🎬 {detail}{warn_note}", True
    if status == "skipped":
        if not video_processor.is_enabled(mode):  # обработка выключена, не вышла только плашка
            return file_path, f"🎬 {detail}{warn_note}", False
        return file_path, f"🎬 без обработки ({detail}){warn_note}", False
    if status == "failed":
        _record_error(telegram_id, RuntimeError(detail), stage="обработка видео",
                      platform=platform, url=url, vk_group_id=vk_group_id,
                      vk_group_name=vk_group_name)
        return file_path, "⚠️ обработка не удалась — оригинал (см. /errors)", False
    return file_path, "", False


def _banner_job(rule_id: int, vk_token: str | None, vk_group_id: int, group_name: str):
    """BannerJob, если у правила включена плашка, иначе None."""
    try:  # настройки плашки не должны срывать публикацию
        rule = db.get_rule(rule_id)
        cfg = banner.parse_config(rule["banner"]) if rule else None
    except Exception:
        logger.exception("Плашка: не удалось прочитать настройки правила %s", rule_id)
        return None
    if not cfg:
        return None
    if not cfg["enabled"]:
        return None
    return banner.BannerJob(cfg=cfg, vk_token=vk_token, vk_group_id=vk_group_id,
                            group_name=group_name)


# ─── Публикация с семафором и ретраями ────────────────────────────────────────

async def _publish_to_vk(account_id, vk_token, vk_group_id, file_path, title, description) -> None:
    loop = asyncio.get_running_loop()
    semaphore = _account_semaphore(account_id)
    attempts = flood_attempts = 0
    while True:
        async with semaphore:
            while True:
                wait_until = max(_last_vk_post.get(account_id, float("-inf"))
                                 + VK_MIN_POST_INTERVAL_SECONDS,
                                 _vk_flood_until.get(account_id, float("-inf")))
                wait = wait_until - monotonic()
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
            try:
                await loop.run_in_executor(
                    None,
                    lambda: upload_to_vk(vk_token, vk_group_id, file_path, title, description),
                )
                _last_vk_post[account_id] = monotonic()
                return
            except VKError as exc:
                if exc.code == 9:
                    flood_attempts += 1
                    _vk_flood_until[account_id] = monotonic() + VK_FLOOD_RETRY_DELAY
                    if exc.no_retry or flood_attempts >= VK_FLOOD_RETRIES:
                        raise
                    logger.warning("VK Flood control (попытка %s/%s). Пауза аккаунта %.1f с",
                                   flood_attempts, VK_FLOOD_RETRIES, VK_FLOOD_RETRY_DELAY)
                    continue
                attempts += 1
                retryable = exc.network or exc.code in VK_RETRYABLE_ERROR_CODES
                if exc.no_retry or not retryable or attempts >= VK_PUBLISH_RETRIES:
                    raise
                last_exc = exc
        # Пауза вне семафора — другие ролики этого юзера могут публиковаться.
        delay = VK_RETRY_BASE_DELAY * (2 ** (attempts - 1)) + random.uniform(0, 2)
        logger.warning("Публикация не удалась (попытка %s/%s): %s. Повтор через %.1f c",
                       attempts, VK_PUBLISH_RETRIES, last_exc, delay)
        await asyncio.sleep(delay)


def _record_error(telegram_id, exc, *, stage=None, platform=None, url=None,
                  vk_group_id=None, vk_group_name=None) -> None:
    code = exc.code if isinstance(exc, VKError) else None
    eff_stage = stage or (exc.stage if isinstance(exc, VKError) else None)
    db.log_error(
        telegram_id, stage=eff_stage, platform=platform, url=url,
        vk_group_id=vk_group_id, vk_group_name=vk_group_name, error_code=code,
        message=str(exc),
        traceback="".join(tb_module.format_exception(type(exc), exc, exc.__traceback__)),
    )


# ─── Раскладка времени по слотам ──────────────────────────────────────────────

def parse_slots(slots_csv: str) -> list[int]:
    """'9,15,20' -> [9, 15, 20]. Отбрасывает мусор и часы вне 0..23."""
    hours = []
    for part in (slots_csv or "").split(","):
        part = part.strip()
        if part.isdigit():
            h = int(part)
            if 0 <= h <= 23 and h not in hours:
                hours.append(h)
    return sorted(hours)


def _publish_window(now: datetime) -> tuple[datetime, datetime]:
    """Окно равномерной раскладки: сегодняшнее (PUBLISH_WINDOW_START_HOUR..END_HOUR),
    если в нём ещё есть будущее время, иначе — окно завтрашнего дня целиком."""
    start_h, end_h = PUBLISH_WINDOW_START_HOUR, PUBLISH_WINDOW_END_HOUR
    if not 0 <= start_h < end_h <= 24:
        # Мусор в env (END=24 раньше ронял datetime, START>=END давал время до начала окна).
        logger.warning("Окно публикации %s..%s некорректно — беру 9..22", start_h, end_h)
        start_h, end_h = 9, 22

    def window_for(date):
        midnight = MOSCOW_TZ.localize(datetime(date.year, date.month, date.day))
        return midnight + timedelta(hours=start_h), midnight + timedelta(hours=end_h)

    today = now.date()
    start, end = window_for(today)
    floor = now + timedelta(minutes=2)
    if floor < end:
        return max(start, floor), end
    return window_for(today + timedelta(days=1))


def compute_publish_times(total: int, already: int, count: int, now: datetime) -> list[datetime]:
    """Вернуть count моментов публикации, равномерно раскиданных по окну публикации.

    Окно делится на `total` (дневная квота правила) равных интервалов; этот вызов
    забирает интервалы [already, already+count). Так несколько прогонов планирования
    за один день (рестарт + ежедневный job) не садятся в одну точку, а продолжают
    тот же ровный график — вместо кучкования вокруг нескольких фиксированных часов
    поток публикаций размазан по всему дню без резких скачков.
    """
    if count <= 0 or total <= 0:
        return []
    start, end = _publish_window(now)
    step = (end - start).total_seconds() / total
    times = []
    for i in range(already, already + count):
        offset = random.uniform(i * step, (i + 1) * step)
        times.append(start + timedelta(seconds=offset))
    return times


# ─── Планирование правила ─────────────────────────────────────────────────────

def _schedule_post_job(job_queue, post_row, when: datetime | None = None) -> None:
    """Поставить одну запланированную публикацию в job_queue (when — переопределить время)."""
    when = when or datetime.fromtimestamp(post_row["publish_at"], tz=MOSCOW_TZ)
    now = datetime.now(MOSCOW_TZ)
    if when < now:
        when = now + timedelta(seconds=5)
    job_queue.run_once(
        _publish_job,
        when=when,
        data={"scheduled_post_id": post_row["id"]},
        name=f"post_{post_row['id']}",
    )


def _used_ids(rule) -> set[str]:
    """Ролики, которые правилу больше брать нельзя.

    Обычное правило помнит только свои. «Микс» смотрит на всю историю пользователя: ролик
    не выйдет второй раз ни в одной группе. С повторами — в другой группе и не раньше
    чем через MIX_REPEAT_DAYS дней.
    """
    if rule["source_kind"] != "mix":
        return db.get_published_ids(rule["id"]) | db.get_scheduled_ids(rule["id"])
    uid = rule["telegram_id"]
    queued = db.get_user_scheduled_ids(uid)
    if not rule["allow_repost"]:
        return queued | db.get_history_ids(uid)
    since = int(datetime.now(MOSCOW_TZ).timestamp()) - MIX_REPEAT_DAYS * 86400
    return (queued | db.get_history_ids(uid, since=since)
            | db.get_history_ids(uid, vk_group_id=rule["vk_group_id"]))


def _fetch(rule, exclude: set, limit: int | None, source=None) -> list[dict]:
    from source_reader import fetch_candidates

    source = source or rule
    return fetch_candidates(
        source["db_path"], username=source["username"],
        min_duration=rule["min_duration"], max_duration=rule["max_duration"],
        order_dir=rule["order_dir"], exclude_ids=exclude, limit=limit)


def _pick_videos(rule, limit: int) -> list[dict]:
    """До limit новых роликов для правила. SourceError — читать неоткуда."""
    from source_reader import SourceError

    exclude = _used_ids(rule) | db.get_unavailable_ids()
    if rule["source_kind"] != "mix":
        return [{**v, "source_id": rule["source_id"]} for v in _fetch(rule, exclude, limit)]

    # «Микс»: случайный порядок источников, вчерашние для этой группы — в конец. По одному
    # ролику с источника по кругу; пустой или недоступный источник уступает следующему.
    yesterday = datetime.now(MOSCOW_TZ).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    recent = db.get_recent_source_ids(rule["telegram_id"], rule["vk_group_id"],
                                      int(yesterday.timestamp()))
    sources = list(db.get_mix_sources(rule["source_id"]))
    random.shuffle(sources)
    sources.sort(key=lambda s: s["id"] in recent)
    total, failed, picked = len(sources), [], []
    while sources and len(picked) < limit:
        for source in list(sources):
            if len(picked) >= limit:
                break
            try:
                found = _fetch(rule, exclude, 1, source)
            except SourceError as exc:
                logger.warning("Микс %s: источник %s недоступен: %s", rule["source_id"], source["id"], exc)
                failed.append(exc)
                found = []
            if not found:
                sources.remove(source)
                continue
            exclude.add(found[0]["tt_video_id"])
            picked.append({**found[0], "source_id": source["id"]})
    if failed and len(failed) == total:
        raise failed[0]
    return picked


def available_count(rule) -> int:
    """Сколько новых роликов осталось правилу; у «Микса» — свежих, без учёта повторов."""
    if rule["source_kind"] != "mix":
        return len(_fetch(rule, _used_ids(rule), None))
    from source_reader import SourceError

    exclude, ids = _used_ids({**dict(rule), "allow_repost": 0}), set()
    for source in db.get_mix_sources(rule["source_id"]):
        try:
            ids |= {v["tt_video_id"] for v in _fetch(rule, exclude, None, source)}
        except SourceError:
            continue   # источник ещё не собран — у остальных ролики есть
    return len(ids)


def mix_stock(rules) -> tuple[int, int | None]:
    """(свежих роликов, на сколько дней хватит) по правилам одного микса."""
    fresh = available_count(rules[0])
    cap = day_limit(rules[0]["telegram_id"])
    per_day = sum(min(r["videos_per_day"], cap) for r in rules if r["enabled"])
    return fresh, fresh // per_day if per_day else None


def _add_post(job_queue, rule, video: dict, publish_at: int) -> int | None:
    """Поставить ролик в очередь. None — он там уже есть (гонка/второй экземпляр)."""
    post_id = db.add_scheduled_post(
        telegram_id=rule["telegram_id"], rule_id=rule["id"],
        tt_video_id=video["tt_video_id"], url=video["url"], title=video["title"],
        description=rule["description"], vk_group_id=rule["vk_group_id"],
        vk_group_name=rule["group_name"], publish_at=publish_at,
        account_id=rule["account_id"], source_id=video["source_id"],
    )
    if post_id is not None:
        _schedule_post_job(job_queue, {"id": post_id, "publish_at": publish_at})
    return post_id


# План раскладывают и джобы (в потоке), и кнопки. Без общего замка две группы микса взяли бы
# один ролик, а два правила одной группы — превысили бы дневной лимит.
_plan_lock = threading.RLock()


def plan_rule(job_queue, rule) -> int:
    """Разложить план по одному правилу. Вернуть кол-во поставленных публикаций."""
    with _plan_lock:
        return _plan_rule(job_queue, rule)


def _plan_rule(job_queue, rule) -> int:
    from source_reader import SourceError

    rule_id = rule["id"]
    now = datetime.now(MOSCOW_TZ)

    # Считаем остаток квоты на дату слотов: после закрытия окна это уже завтра.
    window_start, _ = _publish_window(now)
    day_start = window_start.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    start_ts, end_ts = int(day_start.timestamp()), int(day_end.timestamp())
    already = (db.count_scheduled_between(rule_id, start_ts, end_ts)
               + db.count_published_between(rule_id, start_ts, end_ts))
    sub = subscription_of(rule["telegram_id"])
    if sub and (not subscriptions.is_active(sub) or not group_in_limit(
            sub, rule["telegram_id"], rule["group_id"])):
        return 0
    # Лимит — на группу целиком, а правил на неё может быть несколько.
    limit = day_limit(rule["telegram_id"])
    per_day = min(rule["videos_per_day"], limit)
    remaining = min(per_day - already,
                    limit - db.count_group_posts_between(rule["group_id"], start_ts, end_ts))
    if remaining <= 0:
        return 0

    # Равномерная раскладка: окно делится на videos_per_day интервалов, этот
    # прогон забирает следующие `remaining` (продолжая с индекса `already`) —
    # повторные прогоны/рестарты в пределах дня не задваивают и не кучкуются.
    times = compute_publish_times(per_day, already, remaining, now)
    if not times:
        return 0

    try:
        candidates = _pick_videos(rule, remaining)
        if not candidates and rule["allow_repost"] and rule["source_kind"] != "mix":
            # Источник исчерпан + включена перезаливка: сбрасываем историю и начинаем круг
            # заново. Стоящее в очереди остаётся исключённым — не дублируем.
            db.clear_published(rule_id)
            logger.info("Правило %s (%s → %s): источник исчерпан, сброс для перезаливки",
                        rule_id, rule["source_name"], rule["group_name"])
            candidates = _pick_videos(rule, remaining)
    except SourceError as e:
        logger.warning("Правило %s: источник недоступен: %s", rule_id, e)
        _record_error(rule["telegram_id"], e, stage="чтение источника",
                      vk_group_id=rule["vk_group_id"], vk_group_name=rule["group_name"])
        return 0

    scheduled = sum(
        _add_post(job_queue, rule, video, int(when.timestamp())) is not None
        for video, when in zip(candidates, times))
    logger.info("Правило %s (%s → %s): запланировано %s видео",
                rule_id, rule["source_name"], rule["group_name"], scheduled)
    return scheduled


def schedule_test_now(job_queue, rule_id: int) -> tuple[bool, str]:
    """Поставить ОДНО новое видео правила на публикацию прямо сейчас (тест).

    Идёт вне очереди, но в счёт дневного лимита группы: лишний плановый ролик снимет _publish_job.
    """
    from source_reader import SourceError

    rule = db.get_rule(rule_id)
    if not rule:
        return False, "Правило не найдено."
    if not rule["account_id"] or not db.get_vk_token_by_account(rule["account_id"]):
        return False, "Сначала задай VK токен для аккаунта этой группы."
    sub = subscription_of(rule["telegram_id"])
    if sub:
        if not subscriptions.is_active(sub):
            return False, "Подписка закончилась."
        if not group_in_limit(sub, rule["telegram_id"], rule["group_id"]):
            return False, "Эта группа не входит в лимит тарифа."
    if group_day_full(rule["telegram_id"], rule["group_id"]):
        return False, "Сегодня в эту группу уже вышло максимум роликов."

    try:
        publish_at = int(datetime.now(MOSCOW_TZ).timestamp()) + 5
        video, post_id = _schedule_next_video(job_queue, rule, publish_at)
    except SourceError as e:
        _record_error(rule["telegram_id"], e, stage="чтение источника",
                      vk_group_id=rule["vk_group_id"], vk_group_name=rule["group_name"])
        return False, "Источник пока недоступен. Нажми «🔄 Обновить» в источнике."
    if video is None:
        return False, "Нет доступных новых видео."
    if post_id is None:
        return False, "Это видео уже стоит в очереди на публикацию."
    return True, f"▶️ Публикую тестовое видео (~через 5 сек):\n{video['url']}"


def _schedule_next_video(job_queue, rule, publish_at: int):
    with _plan_lock:
        videos = _pick_videos(rule, 1)
        if not videos:
            return None, None
        return videos[0], _add_post(job_queue, rule, videos[0], publish_at)


def schedule_replacement(job_queue, rule_id: int) -> str | None:
    """Заполнить освободившееся место в квоте после удаления упавшего поста."""
    from source_reader import SourceError

    rule = db.get_rule(rule_id)
    if not rule or not rule["enabled"]:
        return None
    when = datetime.now(MOSCOW_TZ) + timedelta(seconds=REPLACEMENT_DELAY_SECONDS)
    day_start = when.replace(hour=0, minute=0, second=0, microsecond=0)
    start_ts = int(day_start.timestamp())
    end_ts = int((day_start + timedelta(days=1)).timestamp())
    already = (db.count_scheduled_between(rule_id, start_ts, end_ts)
               + db.count_published_between(rule_id, start_ts, end_ts))
    if already >= rule["videos_per_day"]:
        return None

    try:
        video, post_id = _schedule_next_video(job_queue, rule, int(when.timestamp()))
    except SourceError as exc:
        logger.warning("Правило %s: замену не поставить, источник недоступен: %s", rule_id, exc)
        return None
    if post_id is None:
        return None
    logger.info("Правило %s: вместо недоступного ролика ставлю %s", rule_id, video["url"])
    return video["url"]


# ─── Джобы ────────────────────────────────────────────────────────────────────

def _source_platform(source) -> str:
    """Платформа источника-аккаунта; у баз до миграции колонки нет — это TikTok."""
    return (source["platform"] if "platform" in source.keys() else None) or "tiktok"


# Один прогон по всем источникам за раз: ежедневный джоб и /reparse не накладываются.
_refresh_lock = asyncio.Lock()


def is_refreshing_sources() -> bool:
    return _refresh_lock.locked()


async def refresh_account_sources(context_or_app, on_result=None, full: bool = False) -> int:
    """До-парсить все источники-аккаунты (собрать свежие ссылки в их базы).

    Каждый прогон парсера — блокирующий (сеть/yt-dlp), поэтому уводим в executor.
    Ошибка одного аккаунта не мешает остальным и логируется в /errors владельца.
    on_result(source, index, total, res | None, exc | None) — async-колбэк после
    каждого источника (прогресс для /reparse).
    full=False (ежедневный/стартовый прогон) — у наполненных баз только верх
    (account_source.daily_limit); full=True (/reparse) — PARSE_LIMIT.
    """
    import account_source

    async with _refresh_lock:
        sources = [s for s in db.get_account_sources() if owner_active(s["telegram_id"])]
        if not sources:
            return 0
        loop = asyncio.get_running_loop()
        refreshed = 0
        for i, s in enumerate(sources, 1):
            db_path = s["db_path"] or account_source.source_db_path(s["id"])
            start = s["parse_start"] if "parse_start" in s.keys() else 1
            platform = _source_platform(s)
            res, error = None, None
            try:
                res = await loop.run_in_executor(
                    None, account_source.refresh_account, s["account"], db_path,
                    account_source.PARSE_LIMIT if full else account_source.daily_limit(db_path),
                    start, platform,
                )
                refreshed += 1
                logger.info("Источник %s (%s @%s): +%s новых",
                            s["id"], platform, res["username"], res["added"])
            except Exception as exc:
                error = exc
                logger.exception("Не удалось спарсить источник %s (%s)", s["id"], s["account"])
                _record_error(s["telegram_id"], exc, stage="парсинг аккаунта", platform=platform)
            if on_result:
                try:
                    await on_result(s, i, len(sources), res, error)
                except Exception:
                    logger.exception("Колбэк прогресса перепарсинга упал")
        _release_memory()
        return refreshed


def _min_remaining(src_rules, cap: int) -> int:
    """Минимальный запас невыложенных кандидатов среди правил источника.

    Считает по каждому правилу число видео в базе источника, не попавших ни в
    published, ни в очередь (с учётом фильтров правила), и берёт минимум —
    «слабое звено». cap ограничивает подсчёт: выше порога точное число не важно.
    """
    worst = cap
    for r in src_rules:
        worst = min(worst, len(_fetch(r, _used_ids(r), cap)))
        if worst == 0:
            break
    return worst


def _rules_by_source(rules) -> dict[int, list]:
    """Включённые правила по настоящим источникам. Норма микса делится на его источники."""
    result: dict[int, list] = {}
    mixes: dict[int, list] = {}
    for r in rules:
        (mixes if r["source_kind"] == "mix" else result).setdefault(r["source_id"], []).append(r)
    for mix_id, mix_rules in mixes.items():
        sources = db.get_mix_sources(mix_id)
        per_day = sum(r["videos_per_day"] for r in mix_rules)
        for source in sources:
            result.setdefault(source["id"], []).append({
                **dict(mix_rules[0]), "videos_per_day": -(-per_day // len(sources)),
                "db_path": source["db_path"], "username": source["username"]})
    return result


async def ensure_backlog(context_or_app) -> int:
    """Догрузить историю аккаунтов, у чьих правил кандидаты на исходе.

    Для каждого источника-аккаунта с активными правилами: если запас
    невыложенных кандидатов (минимум по его правилам) меньше BACKLOG_DAYS
    дневных норм — углубляемся в историю, пока запас не наберётся или пока не
    упрёмся в дно аккаунта (тогда ставим backfill_done, чтобы не долбить зря).
    Возвращает число выполненных проходов углубления.
    """
    import account_source
    from source_reader import SourceError

    account_sources = [s for s in db.get_account_sources() if owner_active(s["telegram_id"])]
    if not account_sources:
        return 0
    rules_by_source = _rules_by_source(db.get_enabled_rules())

    loop = asyncio.get_running_loop()
    deepened = 0
    for src in account_sources:
        if src["backfill_done"]:
            continue  # вся история собрана — новые ролики ловит обычный до-парсинг
        src_rules = rules_by_source.get(src["id"])
        if not src_rules:
            continue  # нет активных правил — нечему заканчиваться
        db_path = src["db_path"] or account_source.source_db_path(src["id"])
        # запас на столько дней по самому «прожорливому» правилу источника
        need = max(r["videos_per_day"] for r in src_rules) * BACKLOG_DAYS

        for _ in range(DEEPEN_MAX_PASSES):
            try:
                remaining = _min_remaining(src_rules, need)
            except SourceError:
                break  # базы источника ещё нет — обычный до-парсинг её создаст
            if remaining >= need:
                break  # запаса хватает
            try:
                res = await loop.run_in_executor(
                    None, account_source.deepen_account, src["account"], db_path,
                    account_source.PARSE_STEP, _source_platform(src),
                )
            except Exception as exc:
                logger.exception("Не удалось углубить источник %s (%s)",
                                 src["id"], src["account"])
                _record_error(src["telegram_id"], exc,
                              stage="допарсинг истории", platform=_source_platform(src))
                break
            deepened += 1
            logger.info("Источник %s (@%s): углубление +%s новых (запас был %s/%s)",
                        src["id"], res["username"], res["added"], remaining, need)
            if res["exhausted"]:
                db.set_backfill_done(src["id"])
                break  # дошли до самого старого ролика аккаунта
            if not res["can_deepen"] or res["added"] == 0:
                break  # embed не умеет глубже / новых не пришло — на этот прогон всё
    return deepened


def _sweep_tmp() -> None:
    try:
        n = sweep_tmp()
        if n:
            logger.info("Удалено старых временных файлов скачивания: %s", n)
    except Exception:
        logger.exception("Не удалось почистить временные файлы")


async def daily_plan_job(context) -> None:
    """Ежедневно: до-парсить аккаунты, докачать историю при нехватке, разложить план."""
    _sweep_tmp()
    await refresh_account_sources(context)
    await ensure_backlog(context)

    total = await _plan_all(context.job_queue)
    if total:
        logger.info("Ежедневный план: поставлено публикаций: %s", total)


async def _notify_post(context, telegram_id: int, text: str) -> None:
    """Сообщение о судьбе одного ролика — если пользователь их не выключил."""
    try:
        if not db.get_notify(telegram_id)[0]:
            return
        await context.bot.send_message(telegram_id, text, reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔕 Не присылать о каждом ролике", callback_data="ntf_off")]]))
    except Exception:
        logger.info("Уведомление о публикации не доставлено: %s", telegram_id)


try:
    _libc = ctypes.CDLL("libc.so.6")
    _libc.malloc_trim
except (OSError, AttributeError):   # не Linux/glibc
    _libc = None


def _release_memory() -> None:
    """Вернуть системе свободную память: сам glibc держит её за процессом сколько угодно."""
    if _libc is not None:
        _libc.malloc_trim(0)


async def _publish_job(context) -> None:
    """Публикация одного запланированного видео в момент слота."""
    post_id = context.job.data["scheduled_post_id"]

    # Публикация остановлена командой /stop: пост не публикуем и не теряем —
    # переставляем job на повторную проверку через PUBLISH_PAUSE_RECHECK_SECONDS.
    if is_publishing_paused():
        context.job_queue.run_once(
            _publish_job,
            when=timedelta(seconds=PUBLISH_PAUSE_RECHECK_SECONDS),
            data={"scheduled_post_id": post_id},
            name=f"post_{post_id}",
        )
        return

    # Актуальная строка из БД (правило могли удалить/выключить, токен сменить).
    posts = {p["id"]: p for p in db.get_scheduled_posts()}
    post = posts.get(post_id)
    if not post:
        return  # уже удалена (например, правило снесли)

    telegram_id = post["telegram_id"]
    rule_id = post["rule_id"]
    if not owner_active(telegram_id):
        # Ролик не отмечаем: после продления он снова попадёт в план.
        db.delete_scheduled_post(post_id)
        logger.info("Подписка %s закончилась — пост %s снят", telegram_id, post_id)
        return
    url = post["url"]
    account_id = post["account_id"]

    # Страховка от повторной публикации: если по этому правилу видео уже отмечено
    # опубликованным (задвоенный job, гонка, повторный запуск) — ничего не постим,
    # только убираем строку из очереди.
    if post["tt_video_id"] in db.get_published_ids(rule_id):
        logger.info("Пропуск публикации rule=%s video=%s: уже опубликовано",
                    rule_id, post["tt_video_id"])
        db.delete_scheduled_post(post_id)
        return
    # Последний рубеж дневного лимита: тест сверх плана, ролики, задержавшиеся со вчера.
    rule = db.get_rule(rule_id)
    if rule and group_day_full(telegram_id, rule["group_id"]):
        db.delete_scheduled_post(post_id)
        logger.info("Пост %s снят: дневной лимит группы уже вышел", post_id)
        return
    group_name = post["vk_group_name"]
    vk_group_id = post["vk_group_id"]
    platform = detect_platform(url)
    file_path = None
    proc_note = ""
    vk_token = None
    downloading = False

    try:
        if not account_id:
            raise VKError(None, "Аккаунт VK не привязан к группе", stage="проверка аккаунта")
        vk_token = db.get_vk_token_by_account(account_id)
        if not vk_token:
            raise VKError(None, "VK токен не задан для этого аккаунта", stage="проверка токена")

        # «Обработка» и плашка сами дают H.264: не перекодируем дважды.
        banner_job = _banner_job(rule_id, vk_token, vk_group_id, group_name)
        processing_on = banner_job is not None or video_processor.is_enabled(
            db.get_setting(video_processor.SETTING_MODE, video_processor.OFF))
        downloading = True
        file_path, title = await _download(url, vk_token, h264=not processing_on)
        downloading = False
        title = post["title"] or title
        sent_description = post["description"] or ""
        file_path, proc_note = await _process(
            file_path, telegram_id, url=url, platform=platform,
            vk_group_id=vk_group_id, vk_group_name=group_name,
            banner_job=banner_job,
            h264_pending=processing_on,
        )
        await _publish_to_vk(account_id, vk_token, vk_group_id, file_path,
                             title, sent_description)

        db.mark_published(rule_id, post["tt_video_id"], post["source_id"])
        _dead_streak.pop(rule_id, None)
        db.delete_scheduled_post(post_id)
        db.add_post_result(telegram_id, group_name, True)
        # Диагностика описания: показываем владельцу, что реально ушло в VK как
        # описание для КАЖДОГО ролика (чтобы отличить потерю на нашей стороне от
        # того, что VK не показал текст). Можно убрать после разбора.
        desc_note = f"📝 {sent_description[:60]}" if sent_description else "📝 (пусто)"
        text = f"✅ Опубликовано в «{group_name}»: {url}\n{desc_note}"
        if proc_note and ("⚠️" not in proc_note or is_admin(telegram_id)):
            text += f"\n{proc_note}"
        await _notify_post(context, telegram_id, text)
        logger.info("Опубликовано rule=%s video=%s в «%s»", rule_id, post["tt_video_id"], group_name)

    except Exception as exc:
        logger.exception("Ошибка автопубликации url=%s", url)
        stage = (exc.stage if isinstance(exc, VKError)
                 else "скачивание" if downloading else "публикация")
        _record_error(telegram_id, exc, stage=stage, platform=platform, url=url,
                      vk_group_id=vk_group_id, vk_group_name=group_name)
        reason = unavailable_reason(exc) if downloading else None
        retry_days = RETRY_DAYS.get(reason, UNAVAILABLE_RETRY_DAYS)
        if reason:
            db.mark_unavailable(post["tt_video_id"], reason, ttl_seconds=retry_days * 86400)
        db.delete_scheduled_post(post_id)
        # Единственное, что пользователь может починить сам.
        bad_token = isinstance(exc, VKError) and (exc.code == 5 or not account_id or not vk_token)
        code = exc.code if isinstance(exc, VKError) else None
        db.add_post_result(telegram_id, group_name, False, BAD_TOKEN_REASON if bad_token
                           else reason or (f"VK, код {code}" if code else stage))
        skip_note = ""
        if reason:
            skip_note = f"\n⏭ Ролик недоступен — отложил его на {retry_days} дн."
            streak = _dead_streak.get(rule_id, 0) + 1
            _dead_streak[rule_id] = streak
            if streak <= MAX_REPLACEMENTS_IN_ROW:
                replacement = schedule_replacement(context.job_queue, rule_id)
                if replacement:
                    skip_note += (f"\n🔁 Вместо него через {REPLACEMENT_DELAY_SECONDS} с "
                                  f"выложу следующий: {replacement}")
            elif streak == MAX_REPLACEMENTS_IN_ROW + 1:
                skip_note += "\n🛑 Замены остановил. Следующие ролики выйдут по расписанию."
        if is_admin(telegram_id):
            text = (f"❌ Не удалось опубликовать в «{group_name}»:\n{db.sanitize(str(exc))}\n\n"
                    f"🔗 {url}\nℹ️ Подробности — в /errors{skip_note}")
        else:
            text = f"⚠️ Ролик не вышел в «{group_name}»."
            if bad_token:
                text += f"\n{BAD_TOKEN_HINT}"
        await _notify_post(context, telegram_id, text)
    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
        _release_memory()


# ─── Отчёт за день ────────────────────────────────────────────────────────────

BAD_TOKEN_REASON = "токен VK"
BAD_TOKEN_HINT = "Проверь токен VK-аккаунта: «🔑 Аккаунт» → сменить токен."


def build_daily_report(telegram_id: int, now: datetime | None = None) -> str:
    """Итог последних 24 часов: от отчёта до отчёта, ночные ролики не теряются.

    Причины сбоев — только админам; остальным — группы и совет про токен.
    """
    now = now or datetime.now(MOSCOW_TZ)
    end = int(now.timestamp()) + 1
    rows = db.get_post_results(telegram_id, end - 86400, end)
    failed = [r for r in rows if not r["ok"]]
    ok = len(rows) - len(failed)
    lines = [f"📊 Отчёт за сутки на {now:%d.%m %H:%M} МСК", ""]
    if rows:
        lines += [f"✅ Вышло: {ok} из {len(rows)} ({_percent(ok, len(rows))}%)",
                  f"❌ Не вышло: {len(failed)} ({100 - _percent(ok, len(rows))}%)"]
    else:
        lines.append("Публикаций не было.")
    if is_publishing_paused():
        lines.append("⏸ Публикация сейчас остановлена администратором.")

    def top(title, counter):
        items = counter.most_common(10)
        lines.extend(["", title] + [f"• {name} — {n}" for name, n in items])
        if len(counter) > len(items):
            lines.append(f"…и ещё {len(counter) - len(items)}")

    if failed:
        top("Где не вышло:", Counter(r["vk_group_name"] or "—" for r in failed))
        if is_admin(telegram_id):
            top("Причины:", Counter(r["reason"] or "прочее" for r in failed))
        if any(r["reason"] == BAD_TOKEN_REASON for r in failed):
            lines += ["", f"⚠️ {BAD_TOKEN_HINT}"]
    for mix in db.get_mixes(telegram_id):
        rules = [r for r in db.get_rules(telegram_id) if r["source_id"] == mix["id"] and r["enabled"]]
        if rules and not all(r["allow_repost"] for r in rules):
            fresh, days = mix_stock(rules)
            if days < MIX_LOW_DAYS:
                lines += ["", f"⚠️ {mix['name']}: новых роликов {fresh}, хватит примерно на {days} дн. "
                              "Добавь в микс источники или включи повторы."]
    return "\n".join(lines)


def _percent(part: int, total: int) -> int:
    """Целый процент; 100 — только когда вышло всё, 0 — только когда ничего."""
    if part in (0, total):
        return 100 if part else 0
    return min(99, max(1, round(part * 100 / total)))


async def daily_report_job(context) -> None:
    """Вечером: отчёт всем, у кого он включён и есть что публиковать."""
    now = datetime.now(MOSCOW_TZ)
    for uid in sorted({r["telegram_id"] for r in db.get_enabled_rules()}):
        try:
            if db.get_notify(uid)[1] and owner_active(uid):
                await context.bot.send_message(uid, build_daily_report(uid, now))
        except Exception:
            logger.info("Отчёт за день не доставлен: %s", uid)
    db.cleanup_post_results(POST_RESULTS_DAYS)


# ─── Регистрация и восстановление ─────────────────────────────────────────────

def drop_stale_posts(now: datetime | None = None) -> tuple[list, int]:
    """Снять из очереди посты, просроченные больше чем на STALE_POST_HOURS.

    Вернуть (оставшиеся посты по времени, сколько снято). Снятые не публикуются и не
    помечаются опубликованными — видео вернутся в план.
    """
    now = now or datetime.now(MOSCOW_TZ)
    stale_before = now.timestamp() - STALE_POST_HOURS * 3600
    kept, dropped = [], 0
    for post in sorted(db.get_scheduled_posts(), key=lambda p: p["publish_at"]):
        if post["publish_at"] < stale_before:
            db.delete_scheduled_post(post["id"])
            dropped += 1
        else:
            kept.append(post)
    return kept, dropped


def restore_queue(job_queue, posts=None, now: datetime | None = None) -> tuple[int, int]:
    """Вернуть посты в job_queue. Вернуть (поставлено, снято просроченных).

    posts=None — взять очередь из БД (сначала сняв протухшие). Будущие — в своё время,
    недавно просроченные — по одному через RESTORE_STAGGER_SECONDS, начиная через 30 с.
    """
    now = now or datetime.now(MOSCOW_TZ)
    dropped = 0
    if posts is None:
        posts, dropped = drop_stale_posts(now)
    restored = overdue = 0
    for post in posts:
        when = None
        if post["publish_at"] < now.timestamp():
            when = now + timedelta(seconds=30 + overdue * RESTORE_STAGGER_SECONDS)
            overdue += 1
        _schedule_post_job(job_queue, post, when)
        restored += 1
    return restored, dropped


async def plan_user(job_queue, telegram_id: int, *, reset: bool = False) -> int:
    """Разложить план одного пользователя сразу после выдачи подписки.

    reset — лимиты уменьшились: будущие посты снимаются и ставятся заново. Те, чьё время
    подошло, не трогаем: они могут публиковаться прямо сейчас, вышел бы дубль.
    """
    if reset:
        db.delete_future_posts(telegram_id, int(datetime.now(MOSCOW_TZ).timestamp()) + 30)
    loop = asyncio.get_running_loop()
    total = 0
    for rule in db.get_enabled_rules():
        if rule["telegram_id"] == telegram_id:
            try:
                total += await loop.run_in_executor(None, plan_rule, job_queue, rule)
            except Exception:
                logger.exception("Ошибка при планировании правила %s", rule["id"])
    return total


async def subscription_reminder_job(context) -> None:
    """Раз в день: предупредить, что подписка скоро закончится или закончилась."""
    now = datetime.now(MOSCOW_TZ).timestamp()
    for sub in db.get_subscriptions():
        uid, left = sub["telegram_id"], sub["expires_at"] - now
        if is_admin(uid):
            continue
        date = f"{datetime.fromtimestamp(sub['expires_at'], MOSCOW_TZ):%d.%m.%Y}"
        if left <= 0 and sub["notified"] < 2:
            level, text = 2, ("⛔ Подписка закончилась, публикации остановлены. Группы и правила "
                              "сохранены — после продления всё продолжится: /plans")
        elif 0 < left <= subscriptions.WARN_DAYS * 86400 and sub["notified"] < 1:
            level, text = 1, f"⏳ Подписка заканчивается {date}. Чтобы публикации не встали, продли её: /plans"
        else:
            continue
        db.set_subscription_notified(uid, level)
        user = db.get_user(uid)
        who = f"{(user['name'] if user else None) or uid} (id {uid})"
        what = "закончилась" if level == 2 else f"заканчивается {date}"
        for chat, msg in [(uid, text), (OWNER_ID, f"🎫 Подписка {what}: {who}")]:
            try:
                await context.bot.send_message(chat, msg)
            except Exception:
                logger.info("Напоминание о подписке не доставлено: %s", chat)


async def _plan_all(job_queue) -> int:
    loop = asyncio.get_running_loop()
    total = 0
    for rule in db.get_enabled_rules():
        try:
            total += await loop.run_in_executor(None, plan_rule, job_queue, rule)
        except Exception:
            logger.exception("Необработанная ошибка при планировании правила %s", rule["id"])
    return total


# Через сколько секунд после старта до-парсить источники (в фоне, бот уже отвечает).
STARTUP_REFRESH_DELAY_SECONDS = int(os.getenv("STARTUP_REFRESH_DELAY_SECONDS", "60"))


async def restore_and_schedule(app) -> None:
    """post_init: быстро вернуть бота в строй, тяжёлое — в фон.

    PTB запускает polling и job_queue только ПОСЛЕ post_init. Раньше здесь шёл
    до-парсинг всех аккаунтов (минуты, при PARSE_LIMIT «все» — дольше): всё это время
    бот не отвечал в Telegram, а посты, поставленные «через 5 с», к запуску job_queue
    протухали и выбрасывались APScheduler (misfire) — строки гнили в очереди месяцами.
    Теперь: снять протухшие посты → разложить план по уже собранным базам → вернуть
    пережившую рестарт очередь → до-парсинг отдельным джобом через минуту.
    """
    _sweep_tmp()
    survivors, dropped = drop_stale_posts()
    if dropped:
        logger.info("Снято просроченных больше чем на %s ч постов: %s", STALE_POST_HOURS, dropped)

    # Новые посты plan_rule ставит в job_queue сам; возвращаем только бывшие ДО раскладки,
    # иначе второй job на тот же пост дал бы дубль публикации.
    total = await _plan_all(app.job_queue)
    if total:
        logger.info("Стартовый план: поставлено публикаций: %s", total)
    restored, _ = restore_queue(app.job_queue, survivors)
    if restored:
        logger.info("Восстановлено запланированных публикаций: %s", restored)

    app.job_queue.run_once(_startup_refresh_job, when=STARTUP_REFRESH_DELAY_SECONDS,
                           name="startup_refresh")


async def _startup_refresh_job(context) -> None:
    """Фоновый до-парсинг после старта: свежие ссылки, запас истории, догон плана."""
    try:
        await refresh_account_sources(context)
        await ensure_backlog(context)
    except Exception:
        logger.exception("Ошибка стартового до-парсинга аккаунтов")
    total = await _plan_all(context.job_queue)
    if total:
        logger.info("План после до-парсинга: поставлено публикаций: %s", total)


# Сколько секунд после назначенного времени job ещё можно выполнить. По умолчанию у
# APScheduler это 1 с: если цикл событий занят дольше (1 ядро, ffmpeg, парсинг), пост
# молча пропускался и навсегда застревал в очереди. Час — с запасом; протухшее дольше
# STALE_POST_HOURS снимается при старте.
JOB_MISFIRE_GRACE_SECONDS = int(os.getenv("JOB_MISFIRE_GRACE_SECONDS", "3600"))


def configure_job_queue(app) -> None:
    """Задать job_queue запас на опоздание (misfire) и слияние пропущенных запусков.

    configure() APScheduler перечитывает весь конфиг, поэтому передаём и то, что
    выставил PTB (таймзона, executor), иначе они сбросились бы на умолчания.
    """
    jq = app.job_queue
    jq.scheduler.configure(**jq.scheduler_configuration,
                           job_defaults={"misfire_grace_time": JOB_MISFIRE_GRACE_SECONDS,
                                         "coalesce": True})


def register_jobs(app) -> None:
    """Зарегистрировать ежедневную раскладку плана."""
    app.job_queue.run_daily(
        daily_plan_job,
        time=dtime(hour=DAILY_PLAN_HOUR, minute=DAILY_PLAN_MINUTE, tzinfo=MOSCOW_TZ),
        name="daily_plan",
    )
    app.job_queue.run_daily(subscription_reminder_job, time=dtime(hour=12, tzinfo=MOSCOW_TZ),
                            name="subscription_reminder")
    app.job_queue.run_daily(
        daily_report_job, time=dtime(hour=REPORT_HOUR, minute=REPORT_MINUTE, tzinfo=MOSCOW_TZ),
        name="daily_report")
