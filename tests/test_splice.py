"""Быстрая плашка: кодируется только кусок под ней, остальное копируется без изменений."""

import hashlib
import json
import shutil
import subprocess
import time

import pytest

import banner
import splice
import video_processor as vp

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="нет ffmpeg")


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setattr(banner, "CACHE_DIR", str(tmp_path / "banners"))
    monkeypatch.setattr(banner, "group_brand", lambda *a: ("Группа", None))


def _job(**kw):
    return banner.BannerJob(banner.parse_config(json.dumps({"enabled": True, **kw})), None, 1, "g")


def _video(path, seconds=20, extra=(), rate="30", audio=True, vf="null"):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=180x320:d={seconds}:r={rate}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=d={seconds}", "-c:a", "aac"]
    subprocess.run(cmd + ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "60",
                          *extra, str(path)], check=True)
    return str(path)


def _frames(path):
    """[(время, хэш картинки)] каждого кадра."""
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:v", "-fps_mode", "passthrough",
                          "-f", "framemd5", "-"], capture_output=True, text=True, check=True).stdout
    tb = next(line for line in out.splitlines() if line.startswith("#tb")).split()[-1].split("/")
    rows = [line.split(",") for line in out.splitlines() if not line.startswith("#")]
    return [(int(r[2]) * int(tb[0]) / int(tb[1]), r[-1].strip()) for r in rows]


def _audio_md5(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a", "-c", "copy", "-f", "adts", "-"],
                         capture_output=True, check=True).stdout
    return hashlib.md5(raw).hexdigest()


# ─── Разбиение ────────────────────────────────────────────────────────────────

def test_cut_points_skip_open_gop():
    #        I  P  B    I  B(до I)  I  P
    pts = [0.0, 3, 1.0, 5, 4.0, 6, 7]
    key = [True, False, False, True, False, True, False]
    keys, clean = splice.cut_points(pts, key)
    assert keys == [(0, 0.0), (5, 6)]
    # перед I(5.0) резать нельзя: после него ещё показывается B(4.0) из прошлого куска
    assert clean == [(0, 0.0), (1, 1.0), (3, 4.0), (5, 6), (6, 7)]


def test_windows_cover_banner_and_merge():
    clean = [(i, float(i)) for i in range(40)]
    keys = clean[::5]

    def win(*starts):
        return splice.windows(keys, clean, 40, list(starts), 4.5)
    assert win(1.0) == [(1, 10)]                 # до плашки кадры копируются
    assert win(1.0, 30.0) == [(1, 10), (30, 35)]
    assert win(1.0, 8.0) == [(1, 15)]
    assert win(36.0) == [(36, 40)]


def test_banner_is_shifted_only_when_it_saves_work():
    clean = [(i, i / 30) for i in range(900)]

    def snap(marks, *starts, end=30.0):
        return [round(s, 2) for s in splice.snap([clean[i] for i in marks], clean, 900, end, list(starts), 4.5)]
    assert snap([0, 153, 402, 639], 1.0) == [0.6]           # ключевые кадры настоящего ролика
    assert snap([0, 250], 1.0) == [3.83]                    # плашка кончается на ключевом кадре
    assert snap([0, 270], 1.0) == [1.0]                     # дальше трёх секунд не двигаем
    assert snap([0, 141, 171], 1.0) == [1.2]                # раньше 0,3 с показывать нельзя
    assert snap([0, 250], 1.0, end=9.0) == [3.83]
    one, two = snap([0, 250, 300], 1.0, 6.5)                # два показа не наезжают друг на друга
    assert two - one >= 4.5


# ─── Настоящий ffmpeg ─────────────────────────────────────────────────────────

@needs_ffmpeg
@pytest.mark.parametrize("extra,rate,audio", [
    (("-bf", "0"), "30", True),
    (("-bf", "2", "-x264-params", "b-pyramid=none"), "30", True),
    (("-bf", "3"), "30", True),
    (("-bf", "3"), "30000/1001", False),
    (("-bf", "3"), "60", True),
])
@pytest.mark.parametrize("when", ["start", "both", "end"])
def test_only_banner_part_changes(tmp_path, when, extra, rate, audio):
    src = _video(tmp_path / "v.mp4", extra=extra, rate=rate, audio=audio)
    out, status, detail, warnings = vp.render_video(src, vp.OFF, False, _job(when=when))
    assert status == "done" and "перекодировано" in detail and not warnings
    a, b = _frames(src), _frames(out)
    assert len(a) == len(b)
    assert all(abs(x[0] - y[0]) < 0.004 for x, y in zip(a, b))        # ни сдвига, ни пропусков
    starts = banner.show_times(when, 20.0)
    for (t, x), (_, y) in zip(a, b):
        if not any(s - splice.MAX_SHIFT <= t <= s + banner.CLIP_SECONDS + splice.MAX_SHIFT for s in starts):
            assert x == y, t                                          # вдали от плашки — те же кадры
    changed = sum(x != y for (_, x), (_, y) in zip(a, b)) / len(a) * 20
    assert 3.8 * len(starts) <= changed <= 5.5 * len(starts)            # только сами плашки, без запаса
    if audio:
        assert _audio_md5(src) == _audio_md5(out)
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("splice_")] == []


@needs_ffmpeg
def test_variable_frame_rate_and_late_video_start(tmp_path):
    src = _video(tmp_path / "v.mp4", vf="select='not(eq(mod(n\\,7)\\,3))',setpts=PTS+0.2/TB",
                 extra=("-fps_mode", "passthrough"))
    out, status, detail, _ = vp.render_video(src, vp.OFF, False, _job())
    assert status == "done"
    a, b = _frames(src), _frames(out)
    assert len(a) == len(b) and all(abs(x[0] - y[0]) < 0.004 for x, y in zip(a, b))


@needs_ffmpeg
@pytest.mark.parametrize("extra,reason", [
    (("-g", "9999", "-sc_threshold", "0"), "один ключевой кадр"),
    (("-pix_fmt", "yuv444p"), "не 4:2:0"),
    (("-c:v", "mpeg4"), "не H.264"),
])
def test_unsuitable_video_is_encoded_whole(tmp_path, extra, reason):
    src = _video(tmp_path / "v.mp4", seconds=5, extra=extra)
    out, status, detail, warnings = vp.render_video(src, vp.OFF, False, _job())
    assert status == "done" and banner.X264_PRESET in detail and not warnings, reason


@needs_ffmpeg
def test_bad_splice_falls_back_and_leaves_nothing(tmp_path, monkeypatch):
    src = _video(tmp_path / "v.mp4")

    def bad(*a):
        raise RuntimeError("не сошлось")
    monkeypatch.setattr(splice, "_verify", bad)
    out, status, detail, warnings = vp.render_video(src, vp.OFF, False, _job())
    assert status == "done" and banner.X264_PRESET in detail and not warnings
    assert sorted(p.name for p in tmp_path.iterdir()) == ["banners", "v.mp4", "v.mp4.proc.mp4"]


@needs_ffmpeg
def test_verify_catches_lost_frames(tmp_path):
    a, b = _video(tmp_path / "a.mp4", 4), _video(tmp_path / "b.mp4", 3)
    pts, _, _ = splice._times(splice._probe(a, time.monotonic() + 30))
    splice._verify(a, pts, 1, time.monotonic() + 30)
    with pytest.raises(RuntimeError, match="кадров"):
        splice._verify(b, pts, 1, time.monotonic() + 30)
    with pytest.raises(RuntimeError, match="время"):
        splice._verify(a, [p * 1.01 for p in pts], 1, time.monotonic() + 30)


def test_fast_banner_can_be_switched_off_and_is_not_used_with_processing(monkeypatch):
    monkeypatch.setattr(vp, "_probe", lambda p: {"duration": 20.0, "width": 360, "height": 640, "fps": 60.0,
                                                 "audio": "aac"})
    monkeypatch.setattr(vp, "_splice", lambda *a: pytest.fail("быстрый путь не нужен"))
    seen = []
    monkeypatch.setattr(vp, "_encode", lambda *a: seen.append(a) or ("o", "done", ""))

    class Job:
        def plan(self, *a):
            return banner.OverlayPlan("c.mov", 0, [1.0])
    vp.render_video("x.mp4", "superfast", False, Job())
    monkeypatch.setattr(vp, "FAST_BANNER", False)
    vp.render_video("x.mp4", vp.OFF, False, Job())
    assert [a[5] for a in seen] == [30, 30] and [a[6] for a in seen] == [None, ["-c:a", "copy"]]


@needs_ffmpeg
def test_long_group_of_pictures_costs_only_the_banner(tmp_path):
    src = _video(tmp_path / "v.mp4", extra=("-g", "9999", "-sc_threshold", "0"))      # ключевой кадр один
    out, status, detail, _ = vp.render_video(src, vp.OFF, False, _job(when="end"))
    assert status == "done" and int(detail.split()[-1].rstrip("%")) <= 25
    a, b = _frames(src), _frames(out)
    assert a[:300] == b[:300] and len(a) == len(b)


@pytest.mark.parametrize("position", list(banner.POSITIONS))
@pytest.mark.parametrize("size", list(banner.SIZES))
def test_banner_clip_is_empty_after_visible_part(position, size):
    cfg = banner.parse_config(json.dumps({"enabled": True, "position": position, "size": size}))
    sp = banner._build_sprites(cfg, "Группа", None, 360)
    geo = banner._geometry(sp, cfg, 360, 640)
    shown = [i / banner.FPS for i in range(round(banner.CLIP_SECONDS * banner.FPS))
             if banner.render_frame(sp, geo, cfg, i / banner.FPS).getbbox()]
    assert banner.VISIBLE_SECONDS - 0.2 < max(shown) < banner.VISIBLE_SECONDS - 0.03


# ─── Полный перекод ───────────────────────────────────────────────────────────

def test_full_encode_is_lighter():
    cmd = vp.build_command("i", "o", "superfast", metadata=[], fps=30, scale=(720, 1280))
    assert vp.LIGHT_X264 in cmd and cmd[cmd.index("-vf") + 1] == "fps=30,scale=720:1280"
    assert vp.LIGHT_X264 not in vp.build_command("i", "o", "faster", metadata=[])
    graph = banner.filter_graph(banner.OverlayPlan("c", 0, [1.0]), None, 30)
    assert graph.startswith("[0:v]fps=30,format=yuv420p")


@pytest.mark.parametrize("rate,fps", [("30/1", None), ("30000/1001", None), ("60/1", 30), ("0/0", None)])
def test_only_high_frame_rate_is_capped(monkeypatch, rate, fps):
    from types import SimpleNamespace
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=f"width=360\nheight=640\navg_frame_rate={rate}\nduration=10\n"))
    seen = []
    monkeypatch.setattr(vp, "_encode", lambda *a: seen.append(a) or ("o", "done", ""))
    vp.render_video("x", "superfast")
    assert seen[0][5] == fps
