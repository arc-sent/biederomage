"""Быстрая плашка: перекодируется только кусок ролика под ней, остальное копируется.

Плашка видна 4,5 с, а полный перекод ради неё кодирует весь ролик. Здесь видео
режется, кодируется только отрезок от начала плашки до ближайшего ключевого кадра после неё,
прочие кадры берутся из исходника байт в байт, и всё склеивается. Звук копируется.

Годится не каждый ролик (нужен H.264 с закрытыми GOP) — тогда overlay() бросает NotSuitable,
и video_processor кодирует целиком. Склейка проверяется: число кадров, их время и то, что
каждый ключевой кадр декодируется. Любое расхождение — тоже полный перекод.
"""

import bisect
import dataclasses
import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time

import banner

# Если кодировать пришлось бы больше этой доли ролика, проще перекодировать его целиком.
MAX_SHARE = 0.8
# Кусок короткий, поэтому качество выше общего: переход к нетронутому видео не заметен.
CRF = 22
MAX_SHIFT = 3.0          # с — насколько можно сдвинуть плашку, чтобы кодировать меньше
SHIFT_COST = 10          # сколько кадров должна экономить каждая секунда сдвига
EARLIEST = 0.3           # с — раньше этого плашку не показываем
TIME_BASE = 90000        # mpegts
TOLERANCE = 0.003        # с — допуск на округление времени кадра


class NotSuitable(Exception):
    """Ролик нельзя склеить без полного перекода."""


def _run(cmd: list[str], deadline: float) -> str:
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(cmd, 0)
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=left)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or "").strip().replace("\n", " ")[-300:] or f"код {res.returncode}")
    return res.stdout


def _probe(path: str, deadline: float) -> dict:
    data = json.loads(_run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,pix_fmt,field_order,sample_aspect_ratio,time_base,color_range,color_space,"
         "color_transfer,color_primaries:stream_side_data=rotation:format=start_time:packet=pts,dts,flags",
         "-of", "json", path], deadline))
    if not data.get("streams") or not data.get("packets"):
        raise NotSuitable("нет видеопотока")
    return data


def _times(data: dict) -> tuple[list[float], list[float], list[bool]]:
    """(pts, dts, ключевой ли) по пакетам, в секундах."""
    num, den = map(int, data["streams"][0]["time_base"].split("/"))
    try:
        pts = [int(p["pts"]) * num / den for p in data["packets"]]
        dts = [int(p["dts"]) * num / den for p in data["packets"]]
    except (KeyError, ValueError):
        raise NotSuitable("у кадров нет времени") from None
    return pts, dts, ["K" in p["flags"] for p in data["packets"]]


def cut_points(pts: list[float], key: list[bool]) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """(ключевые, чистые) места разреза: (номер пакета, время первого кадра после разреза).

    Чистое — все кадры до разреза показываются раньше всех кадров после: кадры ДО него можно
    скопировать. Начать копирование ПОСЛЕ разреза можно, только если он ещё и на ключевом кадре.
    """
    after = [0.0] * len(pts)
    low = float("inf")
    for i in range(len(pts) - 1, -1, -1):
        low = min(low, pts[i])
        after[i] = low
    keys, clean, high = [], [], float("-inf")
    for i, t in enumerate(pts):
        if high < after[i]:
            clean.append((i, after[i]))
            if key[i] and t == after[i]:
                keys.append((i, t))
        high = max(high, t)
    return keys, clean


def windows(keys, clean, total: int, starts: list[float], length: float) -> list[tuple[int, int]]:
    """Диапазоны пакетов [m, b), которые надо кодировать, — пересекающиеся слиты."""
    base = clean[0][1]
    key_times, clean_times = [t for _, t in keys], [t for _, t in clean]
    out: list[tuple[int, int]] = []
    for s in sorted(starts):
        # 1e-6 — чтобы округление не цепляло соседний кусок, когда край ровно на разрезе
        m = clean[max(0, bisect.bisect_right(clean_times, base + s + 1e-6) - 1)][0]
        j = bisect.bisect_left(key_times, base + s + length - 1e-6)
        b = keys[j][0] if j < len(keys) else total
        if out and m <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((m, b))
    return out


def snap(keys, clean, total: int, end: float, starts: list[float], length: float) -> list[float]:
    """Подвинуть показы не больше чем на MAX_SHIFT так, чтобы кодировать меньше кадров.

    Всё от начала плашки до следующего ключевого кадра приходится кодировать, поэтому выгоднее
    всего, когда плашка заканчивается ровно на нём.
    """
    base = clean[0][1]
    marks = [t - base - length for _, t in keys] + [end - length]
    out: list[float] = []
    for n, s in enumerate(starts):
        earliest = max(EARLIEST, out[-1] + length) if out else EARLIEST
        latest = (starts[n + 1] if n + 1 < len(starts) else end) - length

        def cost(t):
            frames = sum(b - m for m, b in windows(keys, clean, total, [t], length))
            return frames + SHIFT_COST * abs(t - s)
        out.append(min([s] + [t for t in marks if abs(t - s) <= MAX_SHIFT and earliest <= t <= latest + 1e-6],
                       key=cost))
    return out


def _check_source(st: dict, pts: list[float], dts: list[float], key: list[bool]) -> int:
    """Подходит ли ролик. Вернуть задержку переупорядочивания в кадрах (0–2)."""
    if st.get("codec_name") != "h264" or st.get("pix_fmt") != "yuv420p":
        raise NotSuitable("не H.264 yuv420p")
    if st.get("field_order", "progressive") not in ("progressive", "unknown"):
        raise NotSuitable("чересстрочное видео")
    if st.get("sample_aspect_ratio", "1:1") not in ("1:1", "0:1", "N/A"):
        raise NotSuitable("неквадратный пиксель")
    if any(sd.get("rotation") for sd in st.get("side_data_list", [])):
        raise NotSuitable("видео с поворотом")
    if len(pts) < 2 or not key[0]:
        raise NotSuitable("начинается не с ключевого кадра")
    ordered = sorted(pts)
    frame = statistics.median(b - a for a, b in zip(ordered, ordered[1:]))
    delay = round((pts[0] - dts[0]) / frame) if frame > 0 else -1
    if delay not in (0, 1, 2):
        raise NotSuitable("нестандартный порядок кадров")
    return delay


def _encode_args(st: dict, delay: int) -> list[str]:
    # Задержка B-кадров как у исходника, иначе на стыке время декодирования пойдёт назад.
    frames = ["-bf", str(delay), "-x264-params", "rc-lookahead=0:mbtree=0:weightp=0:b-adapt=0:b-pyramid="
              + ("normal" if delay == 2 else "none")]
    args = ["-c:v", "libx264", "-preset", "superfast", "-crf", str(CRF), "-pix_fmt", "yuv420p",
            "-profile:v", "high", "-threads", "1", *frames]
    for key, opt in (("color_range", "-color_range"), ("color_space", "-colorspace"),
                     ("color_transfer", "-color_trc"), ("color_primaries", "-color_primaries")):
        if st.get(key) not in (None, "unknown", "reserved"):
            args += [opt, st[key]]
    return args


def overlay(src: str, plan, out: str, *, audio_args: list[str], timeout: float, prefix: list[str] = ()) -> float:
    """Наложить плашку, кодируя только нужные куски. Вернуть долю перекодированных кадров."""
    deadline = time.monotonic() + timeout
    data = _probe(src, deadline)
    st = data["streams"][0]
    pts, dts, key = _times(data)
    delay = _check_source(st, pts, dts, key)
    keys, clean = cut_points(pts, key)
    total, at = len(pts), dict(clean)          # at[i] — время первого кадра после разреза i
    ordered = sorted(pts)
    end = ordered[-1] - ordered[0] + statistics.median(b - a for a, b in zip(ordered, ordered[1:]))
    starts = snap(keys, clean, total, end, plan.starts, banner.VISIBLE_SECONDS)
    spans = windows(keys, clean, total, starts, banner.VISIBLE_SECONDS)
    share = sum(b - a for a, b in spans) / len(pts)
    if share > MAX_SHARE:
        raise NotSuitable(f"кодировать {share:.0%} ролика")

    ffmpeg = [*prefix, "ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    # Кусок для декодера начинается с ключевого кадра: [a — копия — m — кодируем — b).
    key_ids = [i for i, _ in keys]
    parts = {key_ids[bisect.bisect_right(key_ids, m) - 1]: (m, b) for m, b in spans}
    edges = sorted({i for a, (_, b) in parts.items() for i in (a, b) if 0 < i < total})
    bounds = [0, *edges, total]
    work = tempfile.mkdtemp(prefix="splice_", dir=os.path.dirname(os.path.abspath(src)))
    try:
        if edges:
            _run([*ffmpeg, "-i", src, "-map", "0:v:0", "-c", "copy", "-bsf:v", "h264_mp4toannexb",
                  "-f", "segment", "-segment_format", "mpegts", "-segment_frames", ",".join(map(str, edges)),
                  os.path.join(work, "p%d.ts")], deadline)
        else:
            _run([*ffmpeg, "-i", src, "-map", "0:v:0", "-c", "copy", "-bsf:v", "h264_mp4toannexb",
                  "-f", "mpegts", os.path.join(work, "p0.ts")], deadline)
        listing = ["ffconcat version 1.0"]
        copied_keys = 0

        def add(name, a, b):
            listing.append(f"file {name}")
            if b < total:
                listing.append(f"duration {at[b] - at[a]:.6f}")
        for n, (a, b) in enumerate(zip(bounds, bounds[1:])):
            if a not in parts:
                add(f"p{n}.ts", a, b)
                copied_keys += sum(key[a:b])
                continue
            m = parts[a][0]
            part = dataclasses.replace(plan, starts=[
                round(max(0.0, s - (at[m] - at[0])), 3) for s in starts if at[m] - 1e-6 <= at[0] + s < max(pts[a:b])])
            graph, head = banner.filter_graph(part, None), []
            if m > a:
                graph = graph.replace("[0:v]", f"[0:v]trim=start_frame={m - a},setpts=PTS-STARTPTS,", 1)
                head = ["-map", "0:v", "-c", "copy", "-frames:v", str(m - a), "-f", "mpegts",
                        os.path.join(work, f"h{n}.ts")]
                add(f"h{n}.ts", a, m)
                copied_keys += sum(key[a:m])
            _run([*ffmpeg, "-i", os.path.join(work, f"p{n}.ts"), "-i", plan.clip, "-filter_complex", graph,
                  *head, "-map", "[vout]", "-fps_mode", "passthrough", "-enc_time_base", f"1:{TIME_BASE}",
                  *_encode_args(st, delay), "-f", "mpegts", os.path.join(work, f"e{n}.ts")], deadline)
            add(f"e{n}.ts", m, b)
        list_path = os.path.join(work, "list.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            f.write("\n".join(listing) + "\n")
        shift = pts[0] - float(data.get("format", {}).get("start_time") or 0)
        _run([*ffmpeg, "-itsoffset", f"{shift:.6f}", "-f", "concat", "-safe", "0", "-i", list_path, "-i", src,
              "-map", "0:v:0", "-map", "1:a:0?", "-map_metadata", "1", "-c:v", "copy", *audio_args,
              "-video_track_timescale", str(TIME_BASE), "-movflags", "+faststart", out], deadline)
        _verify(out, pts, copied_keys + len(spans), deadline)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return share


def _verify(path: str, src_pts: list[float], min_keys: int, deadline: float) -> None:
    pts, dts, key = _times(_probe(path, deadline))
    if len(pts) != len(src_pts):
        raise RuntimeError(f"склейка: кадров {len(pts)} вместо {len(src_pts)}")
    if any(b <= a for a, b in zip(dts, dts[1:])) or any(d > p + 1e-6 for p, d in zip(pts, dts)):
        raise RuntimeError("склейка: нарушен порядок кадров")
    got, want = sorted(pts), sorted(src_pts)
    if any(abs((g - got[0]) - (w - want[0])) > TOLERANCE for g, w in zip(got, want)):
        raise RuntimeError("склейка: сдвинулось время кадров")
    if sum(key) < min_keys:
        raise RuntimeError("склейка: потеряны ключевые кадры")
    # Только ключевые кадры: дёшево, а чужой заголовок на стыке ловит (кадр не декодируется).
    _run(["ffmpeg", "-v", "error", "-xerror", "-err_detect", "explode", "-skip_frame", "nokey", "-i", path,
          "-map", "0:v:0", "-f", "null", "-"], deadline)
