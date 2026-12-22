# Проект: baideromega (автопостер VK: TikTok и YouTube)

Копия проекта «omega» без Instagram, `/timings` и метрики «все группы аккаунтов». Источники —
TikTok-аккаунты и YouTube-каналы (шортсы и обычные видео; готовые .db подключать больше
нельзя). Своё, чего нет
в omega: белый список, лимит групп, паузы VK на аккаунт, проверка владельца кнопок.
Лимит: не больше MAX_GROUPS_PER_USER (env, 40) VK-групп на
пользователя — проверяется в `db.add_group` (GroupLimitError)
и заранее на кнопке «➕ Добавить группу».
Мультиаккаунт (как в omega): у пользователя может быть несколько VK-аккаунтов,
число аккаунтов не ограничено. Лимит MAX_GROUPS_PER_USER (40) считается **суммарно
по всем аккаунтам пользователя** (`db.add_group` считает группы по telegram_id), а не
на каждый аккаунт. «Текущий» аккаунт хранится в `context.user_data["current_account_id"]`
(`bot._get_current_account(telegram_id, user_data)`: не выбран или удалён — первый из
списка); группы, источники и правила в меню показываются для текущего аккаунта.
Меню «Аккаунты»: список с пагинацией (`ACCOUNTS_PAGE_SIZE`), «→ Перейти» (`acc_switch_`),
✅ у текущего; удалить аккаунт с привязанными группами нельзя. Токены одного пользователя
независимы — лимиты VK (flood control) считаются по токену, семафор публикации — на аккаунт.

## Доступ к боту
Белый список `ALLOWED_IDS` (env, через запятую; в compose по умолчанию три человека):
`bot.access_gate` — `TypeHandler(Update)` в группе -1, чужие апдейты молча отбрасываются
(`ApplicationHandlerStop`). Админы из `ADMIN_IDS` допущены всегда; пустой `ALLOWED_IDS` —
только админы, `*` — открыт всем (осознанно). Фоновые джобы (планировщик) от списка не зависят.

## Подписки (subscriptions.py) и панель админа (webapp_server.py, webapp/)
- Только владелец (`scheduler.is_owner`: OWNER_ID, один человек, и он же в ADMIN_IDS), другим
  админам закрыто: панель или `/grant ID тариф дни` (общий код `grant_and_notify`). Лимиты
  копируются в `subscriptions`; правка PLANS выданное не меняет. Дни добавляются к остатку.
- Доступ (`_is_allowed`): админ → подписка (решает срок) → `ALLOWED_IDS`. Кто в белом списке и
  без подписки — без срока и лимитов тарифа; выдали подписку — белый список уже не спасает.
- Лимиты соблюдает планировщик, а не только меню: `plan_rule` считает ролики **на группу по всем
  её правилам**, после перехода на меньший тариф работают первые max_groups групп.
  `subscription_of` = None у админа и у тех, кто без подписки.
- Истекла: `_publish_job` снимает пост, НЕ отмечая ролик; парсинг пропускается; данные целы.
  Напоминания — `subscription_reminder_job` (12:00 МСК, `notified` 1/2, один раз).
- Панель: каждый `/api` проверяет подпись initData (HMAC токеном бота, не старше 12 ч) И is_owner.
  Не ослаблять. Токены VK в ответы не класть; имена в JS — только через textContent.
- Порт наружу не публикуется: Caddy ходит по docker-сети (`docker-compose.web.yml`).
- Скрипт telegram.org необязателен (из РФ бывает недоступен): initData берётся из адреса.

## Безопасность (НЕ сломать, tests/test_security.py)
- **Владелец записи** проверяется в одном месте — `bot.access_gate` → `_owns_callback_target`
  по таблице `_OWNED_CALLBACKS` (префикс кнопки → `db.get_*`). callback_data подделываем, а сами
  обработчики владельца не проверяют: новую кнопку с id записи сразу вносить в таблицу —
  иначе упадёт `test_every_id_button_is_covered_by_owner_check`.
- **Токены VK не класть в `context.user_data`**: он пишется в bot_state.pickle открытым текстом.
  Брать `db.get_vk_token_by_account`. Старые `pending_account_token` вычищает `bot._post_init`.
- Сообщение с токеном удаляется из чата после приёма (`_forget_secret_message`).
- `db.sanitize` маскирует токены VK/Telegram, vless и логин:пароль прокси: журнал ошибок, все логи
  (`_RedactingFormatter`), тексты исключений в сообщениях. Исключение показывать только через него.
- Подключение готовых `.db` убрано по просьбе пользователя: путь к файлу сервера не принимаем.
  `kind='db'` остался в схеме — ранее добавленные такие источники продолжают работать.
- `downloader._TIKTOK_RE` заякорен на домен: url приходит из базы источника (SSRF).
- `os.umask(0o077)` в main, `no-new-privileges` в compose; `videos_per_day` ≤ MAX_VIDEOS_PER_DAY (50).

## Ошибки (/errors, только ADMIN_IDS)
- **Обычный пользователь ошибок не видит** — ни журнала, ни текста исключения. Владельцу поста
  не-админу уходит «⚠️ Ролик не вышел в «…»» без причины (плюс совет проверить токен при коде 5
  или пустом токене — это чинит только он). Новое сообщение с `exc` — через
  `bot._user_error_text` / `scheduler.is_admin`, а сам сбой писать в журнал `_record_error`.
- Графики: кнопки «📈 7/30/90 дн» в /errors (все) и в карточке пользователя (`err_ch_<дни>_<id|0>`) →
  `metrics.build_errors_chart`: ошибки по дням, частые причины, группы.
- Журнал `error_logs` живёт ERROR_RETENTION_DAYS (5), поэтому графики считаются по `error_stats` —
  дневные счётчики, пополняются в `db.log_error`, хранятся ERROR_STATS_DAYS (90).

## Метрика групп (metrics.py, только ADMIN_IDS; владелец — 968500846)
- `/metrics` или кнопка «📊 Метрика»: свежий снимок подписчиков всех групп всех юзеров
  (`vk.fetch_groups_members` → groups.getById fields=members_count, по 500 id) + отчёт
  **PDF-файлом** (`metrics.build_pdf`, matplotlib PdfPages, A4 альбом): титул со сводкой и
  общим графиком, таблица всех групп (подписчики, Δ 1/7/30 дн, постов за 7 дн; по 22 на
  страницу), мини-графики по группам (3×3). В подписи к файлу — сводка. Кнопки:
  «📈 График 7/30/90 дн», «🔄 Обновить (PDF)», «📝 Текстом» (build_report).
- В PDF без эмодзи (шрифт DejaVu Sans их не рисует) — кириллица работает.
- Прирост за день на графиках (`daily_series`) — только по группам, у которых есть
  значения за оба дня: новая группа поднимает линию суммы, но не столбец прироста.
  `/metrics <vk_group_id> [дней]` — график одной группы.
- Снимки — таблица `group_metrics`, ключ `vk_group_id` (не строка vk_groups): история
  переживает удаление группы, общая группа у двух юзеров запрашивается один раз, а
  токен второго — запасной, если первый упал.
- Ежедневный снимок: джоб `metrics_snapshot` в METRICS_HOUR:METRICS_MINUTE МСК (23:50);
  при старте — снимок через 2 мин, если последнему больше 20 ч.
- Δ без снимка на начало периода считается от первого снимка и помечается «*».

Telegram-бот, который автоматически публикует видео из базы парсера в VK-группы
по расписанию. Пользователь только настраивает; руками ничего не выкладывает.
Родственные проекты на десктопе: «парсер» (наполняет базы) и «бот для парсинга
вк» (ручная публикация — отсюда переиспользован downloader.py и логика VK).

## Стек
- Python 3.11+ (в образе 3.12), python-telegram-bot[job-queue]==21.6, yt-dlp, requests, pytz, python-dotenv.
- ffmpeg обязателен (перекодирование в H.264).

## Архитектура (модель данных)
Связь источник↔группа — многие-ко-многим через «правила» (rules).
- `sources` — источник = путь к SQLite базе парсера + опц. фильтр по нику.
- `vk_groups` — целевые группы.
- `rules` — пара (source_id, group_id) + настройки публикации (videos_per_day,
  slots, description, min/max_duration, order_dir, enabled). UNIQUE(source_id, group_id).
- `published` — дедуп НА ПРАВИЛО: UNIQUE(rule_id, tt_video_id).
- `scheduled_posts` — очередь публикаций, переживает рестарт (публикуем по url,
  видео качается в момент слота, а не заранее).

## Ключевые инварианты (НЕ сломать)
- **Дневная квота**: `plan_rule` планирует N в день. Остаток равен videos_per_day
  за вычетом запланированного и опубликованного на дату слотов.
  См. count_scheduled_between/count_published_between.
- **Дедуп на правило**, а не глобально: одно видео может уйти в разные группы.
- Источник читается **только на чтение** (`source_reader._connect_ro`, mode=ro) —
  файл базы парсера бот не меняет.
- Видео с неизвестной длительностью фильтр по секундам НЕ отбрасывает.
- Токены маскируются в логах ошибок (db.sanitize): access_token=*** / vk1.a.***.

## Планировщик (scheduler.py)
- `restore_and_schedule` (из `bot._post_init`) — **только быстрое**: polling и job_queue стартуют
  лишь ПОСЛЕ post_init. Порядок: чистка /tmp → снять посты старше STALE_POST_HOURS (3 ч, видео
  вернутся в план) → план по собранным базам → вернуть пережившую рестарт очередь (просроченные —
  через RESTORE_STAGGER_SECONDS) → `_startup_refresh_job` через 60 с (до-парсинг, запас истории).
- **misfire**: по умолчанию у APScheduler 1 с — опоздавший джоб молча пропускался, а его строка
  навсегда блокировала видео. `configure_job_queue` (в bot.main сразу после build) ставит 3600 с.
- Квота считается по дню ОКНА (`_publish_window`): после 22:00 план уходит на завтра, и каждый
  рестарт добавлял бы на завтра ещё норму.
- «Слишком длинное» — тоже недоступность, на 30 дней (`downloader.RETRY_DAYS`).
- `register_jobs`: run_daily(daily_plan_job) в DAILY_PLAN_HOUR:MINUTE МСК.
- `_publish_job`: скачать → _publish_to_vk (семафор на аккаунт + ретраи) → mark_published
  → удалить scheduled_post. Успех — уведомление владельцу; ошибка — в /errors (см. «Ошибки»).
- `VK_MIN_POST_INTERVAL_SECONDS` (90 с) задаёт минимальную паузу после успешной
  публикации аккаунта. При включённом интервале семафор пропускает одну попытку
  публикации за раз. При нуле используется `VK_PUBLISH_CONCURRENCY`.
  Код VK 9 ставит весь аккаунт на паузу `VK_FLOOD_RETRY_DELAY` (120 с).
  `VK_FLOOD_RETRIES` (3) включает первую попытку. Остальные ретраи сохраняют
  прежний экспоненциальный бэкофф.
- При распознанной недоступности на этапе скачивания `unavailable_videos` исключает
  ролик из планирования на `UNAVAILABLE_RETRY_DAYS` (7 дней). После освобождения
  места в очереди следующий кандидат правила ставится через
  `REPLACEMENT_DELAY_SECONDS` (60 с) в рамках квоты даты замены.
  `MAX_REPLACEMENTS_IN_ROW` (2) ограничивает цепочку на правило. Первый успешный
  пост сбрасывает `_dead_streak`. Общий HTTP 403 считается ошибкой скачивания.
- `compute_publish_times`: равномерная раскладка N по окну `PUBLISH_WINDOW_START_HOUR..
  PUBLISH_WINDOW_END_HOUR` МСК (по умолчанию 9..22) — окно делится на videos_per_day
  интервалов, повторный прогон продолжает с индекса `already`, а не начинает заново.
  Настройка «слоты» на правиле в раскладке больше не участвует (осталась в БД/UI,
  но декоративна) — сделано по просьбе пользователя, чтобы избежать резких скачков
  нагрузки на VK (см. flood control, код ошибки 9) и распределить поток ровно.
- **Глобальная пауза публикации** (`/stop`, `/startBot`, только ADMIN_IDS):
  `scheduler.is_publishing_paused()/set_publishing_paused()` — флаг в `db.settings`
  (ключ `publishing_paused`), переживает рестарт. `_publish_job` проверяет его ПЕРВЫМ
  делом (до чтения поста из БД) и, если пауза активна, не публикует и не теряет пост —
  переставляет сам себя на повтор через PUBLISH_PAUSE_RECHECK_SECONDS (60 с). Раскладка
  плана (daily_plan_job/restore_and_schedule) паузой НЕ блокируется — копится очередь,
  публикация просто не уходит в VK, пока не пришлют /startBot.

## Переиспользованный код
- `downloader.py` — копия из «бота для парсинга вк» (TikTok/Likee/YouTube/VK + H.264, один проход yt-dlp: длительность — `match_filter`,
  MAX_VIDEO_DURATION=180, ослабленный SSL для VK CDN — осознанный компромисс).
- `vk.upload_to_vk` и резолв групп — портированы оттуда же.

## Деплой (Docker)
- На сервере бот работает в Docker (`docker-compose.yml`, код в /app, данные — volume
  ./data → /app/data). **`Dockerfile` копирует модули поимённо**: новый .py-модуль
  обязательно добавить в `COPY`, иначе контейнер падает с ModuleNotFoundError.
- В контейнер попадают только переменные, перечисленные в `environment` compose-файла
  (env_file нет) — новую переменную окружения добавлять туда же.
- **Образ не ниже Python 3.11** и с **Deno**: иначе весь YouTube отвечает «Requested format is
  not available» (yt-dlp-ejs). numpy < 2.4 — CPU сервера без SSE4; matplotlib в bot.py ленивый.
- yt-dlp ставится при сборке образа; обновить его — пересобрать без кэша
  (`docker compose build --no-cache`), `pip install` на хосте контейнер не видит.

## Проверка после изменений
```bash
python -m py_compile bot.py db.py vk.py scheduler.py source_reader.py downloader.py account_source.py parser_youtube.py banner.py video_processor.py vless_config.py
python -m pytest -q
# логика без сети: DATA_DIR=$(mktemp -d), init_db, plan_rule с фейковым job_queue
```
Реальную публикацию/Telegram локально не гоняем (нужны токены). bot.py импортируется
без запуска polling — этого достаточно для smoke-теста хендлеров.

## Прокси для скачивания (TikTok, VLESS)

- `DOWNLOAD_PROXY` передаётся боту через Compose. TikTok начинает скачивание
  напрямую (`proxy=""`), при сбое повторяет через `DOWNLOAD_PROXY`.
  `proxy=None` в `_download_ytdlp_sync` выбирает `DOWNLOAD_PROXY`.
  Загрузка в VK использует свой сетевой путь.
- Для VLESS задайте в `.env` `VLESS_URL=vless://…` (или HTTPS-адрес подписки),
  `COMPOSE_PROFILES=vless` и `DOWNLOAD_PROXY=socks5h://xray:1080`. Выполните на
  хосте `python3 vless_config.py`, затем `docker compose up -d --build`.
  После смены ключа пересоберите конфиг скриптом и выполните
  `docker compose restart xray`. Xray слушает SOCKS5 внутри Docker-сети.
  Файл `xray/config.json` с ключом исключён из Git.
- `VLESS_PICK` и `VLESS_SKIP` фильтруют серверы подписки по частям имён через
  запятую. Несколько серверов собираются в `proxy-N` за балансировщиком
  leastPing с проверками observatory раз в 10 минут. До первых результатов
  применяется `fallbackTag=proxy-0`. Поддержаны tcp/ws/grpc и none/tls/reality.

## Источники-аккаунты (парсер встроен — Фаза 3 сделана)
- `sources.kind` = 'db' (внешний путь) | 'account' (бот парсит сам).
- `sources.platform` = 'tiktok' | 'youtube' (шортсы) | 'youtube_videos' (вкладка «Видео»); выбирает
  парсер в `account_source` и прокидывается из scheduler и bot (`_source_platform`).
- Для account: `sources.account` = ник, `db_path` = data/sources/<id>.db (ведёт бот).
- `parser_tiktok.py` — копия парсера из проекта «парсер» (не редактировать по мелочи,
  синхронизировать с оригиналом при изменениях). `account_source.py` — обёртка:
  refresh_account(account, db_path) прогоняет yt-dlp→embed и пишет в базу источника.
- До-парсинг: `scheduler.refresh_account_sources` вызывается в daily_plan_job (раз в
  сутки перед раскладкой) и в _startup_refresh_job (через 60 с после старта). Плюс кнопка
  «🔄 Обновить» в источнике (bot._refresh_source). Прогон парсера — в executor (блокирующий).
- PARSE_LIMIT (compose: 200; 0 — все) — роликов при первом парсинге, «🔄 Обновить» и `/reparse`
  (админ, все источники в фоне). DAILY_PARSE_LIMIT (100) — ежедневная проверка наполненного
  источника. Старое добирает `ensure_backlog`, когда у правила кончается запас.

## YouTube (parser_youtube.py)
- Список — вкладка канала через yt-dlp, длительности — из плейлиста загрузок (`fill_durations`,
  сбой парсинг не срывает). Шортсы пишутся `shorts/<id>`, обычные — `watch?v=<id>`: по форме ссылки
  `downloader.is_youtube_long_video` выбирает лимит (180 с или YOUTUBE_VIDEO_MAX_DURATION).
- Прокси: YOUTUBE_PROXY, иначе DOWNLOAD_PROXY. Куки — `data/youtube_cookies.txt` или
  YOUTUBE_COOKIES. Язык звука — YOUTUBE_AUDIO_LANG (ru).

## Плашка «Подписаться» (banner.py)
- Настройки на правило: `rules.banner` (JSON, `banner.parse_config`). Меню: карточка правила →
  «🏷 Плашка» (`bn_*`), тексты — через rule_edit_conv (`btitle/bhint/bbtn`).
- Название и аватарка из VK кешируются в `data/banners` без срока, обновляются кнопкой.
- Накладывается в `video_processor.render_video` тем же проходом ffmpeg, что и «Обработка».
- **Инвариант**: сбой плашки публикацию не срывает — ролик уходит без неё, ошибка в /errors.

## Обработка видео (video_processor.py)
- Режим хранится в `db.settings` (kv-таблица): `video_process_mode` (off/ultrafast/
  superfast/veryfast/faster) и `video_downscale` (0/1). Читает планировщик, поэтому
  БД, а не PicklePersistence. Меню «⚙️ Обработка» / `/process` — только ADMIN_IDS.
- Встроено в `scheduler._process`, вызывается в `_publish_job` между `_download` и
  `_publish_to_vk`. Executor + общий семафор VIDEO_PROCESS_CONCURRENCY (на 1 ядре — 1)
  + `nice`, чтобы бот отвечал во время перекода.
- **Инвариант**: обработка НИКОГДА не срывает публикацию. `process_video` не бросает
  исключений, возвращает (путь, статус, деталь); при `failed` публикуется оригинал,
  ошибка идёт в /errors, в «✅ Опубликовано» добавляется пометка.
- Ролики длиннее VIDEO_PROCESS_MAX_DURATION (60 с) не обрабатываются (статус
  `skipped`); неизвестная длительность обработку не отменяет.
- Метаданные не стираются в пустоту: `-map_metadata -1` + правдоподобный набор
  «снято на телефон» (creation_time, make/model/com.android.*, аппаратный encoder).
  `-fflags/-flags +bitexact` глушит Lavf/Lavc; тег encoder потока перекрывается явно.

## Не сделано
- Лимит длительности в .env (сейчас захардкожен в downloader.py, как в исходном боте).
- Instagram как источник (без входа почти ничего не отдаёт, риск бана аккаунта).
- Публикация в «Клипы» через shortVideo.* (проверена в «adrian», в бота не перенесена).
