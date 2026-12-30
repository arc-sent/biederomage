# Не ниже 3.11: свежие yt-dlp и yt-dlp-ejs требуют >=3.11, на 3.10 pip молча ставит старые,
# и YouTube отвечает «Requested format is not available».
FROM python:3.12-slim

# ffmpeg нужен yt-dlp для склейки видео/аудио и перекодирования в H.264
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# JS-рантайм для проверок YouTube: без него yt-dlp получает неполный список форматов.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py referrals.py terms.py splice.py db.py vk.py scheduler.py source_reader.py downloader.py \
     account_source.py parser_tiktok.py parser_youtube.py crypto.py video_processor.py \
     banner.py metrics.py vless_config.py subscriptions.py webapp_server.py ./
COPY webapp ./webapp

ENV DATA_DIR=/app/data
# glibc даёт каждому потоку свою арену памяти (до 64 МБ) и обратно почти не возвращает.
ENV MALLOC_ARENA_MAX=2
VOLUME ["/app/data"]

CMD ["python", "bot.py"]
