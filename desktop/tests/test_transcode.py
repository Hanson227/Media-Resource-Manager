# -*- coding: utf-8 -*-
"""按需转码后端测试 —— 缓存键 / 进度解析 / 失败落库 / HTTP 契约。

运行方式（不依赖 test_flow 的全局库）：
    python desktop/tests/test_transcode.py

设计原则：
- 自带临时 DB + 临时媒体目录 + 临时缓存目录，结束全部清理，绝不碰真实库；
- 绝大多数用例用假的 Popen / 纯函数，不依赖真实 ffmpeg；
- 只用 imageio-ffmpeg 生成一个 1 秒的小视频跑一次**真实**转码，
  验证端到端（生成 + 转码合计控制在 10 秒内）。
"""

import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Windows 控制台默认 GBK，打印中文/箭头会 UnicodeEncodeError，统一切到 UTF-8
if sys.stdout.encoding != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
if sys.stderr.encoding != "utf-8":
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi.testclient import TestClient

from config import AppConfig
from app.db.engine import DatabaseManager
from app.db.migrations import init_db
from app.db import queries as q
from app.services import transcode_service as ts
from app.services.dedup_gate import is_dedup_busy

# ============================================================
# 测试工具
# ============================================================

_passed = 0
_failed = 0


def check(desc: str, condition: bool) -> None:
    """记录一条断言（打印 PASS/FAIL，不抛异常，一次跑完看全貌）。"""
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  [PASS] {desc}")
    else:
        _failed += 1
        print(f"  [FAIL] {desc}")


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


# ============================================================
# 临时环境（模块级，main 结束统一清理）
# ============================================================

_TMP = Path(tempfile.mkdtemp(prefix="transcode_test_"))
_MEDIA_DIR = _TMP / "media"
_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
_CACHE_DIR = _TMP / "data" / ".thumbnails"
_CONFIG = AppConfig().with_updates(
    db_path=_TMP / "data" / "transcode_test.db",
    thumbnail_cache_dir=_CACHE_DIR,
    web_pin="",
)
_ROOT_ID = 0
_UNIT_ID = 0


def _setup_db() -> None:
    """建临时库 + 一个媒体库根/单元（MediaFile.resource_unit_id 非空 FK）。"""
    global _ROOT_ID, _UNIT_ID
    init_db(_CONFIG.db_path)
    with DatabaseManager.session() as session:
        root = q.add_library_root(session, str(_MEDIA_DIR))
        unit = q.create_unit(
            session, path=str(_MEDIA_DIR), name="转码测试单元",
            library_root_id=root.id, is_manual=True, file_count=0, total_size=0,
        )
        _ROOT_ID = root.id
        _UNIT_ID = unit.id


def _insert_file(path: Path, media_type: str = "video",
                 duration_ms=None) -> int:
    """把磁盘文件登记进临时库，返回 file_id。"""
    with DatabaseManager.session() as session:
        media = q.insert_media_file(
            session,
            path=str(path),
            filename=path.name,
            extension=path.suffix.lower().lstrip("."),
            media_type=media_type,
            size_bytes=path.stat().st_size if path.exists() else 0,
            resource_unit_id=_UNIT_ID,
            duration_ms=duration_ms,
        )
        return media.id


def _write_bytes(path: Path, data: bytes = b"not a real video") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _entry_for(file_id: int) -> ts.TranscodeCache:
    """按已登记文件推导缓存路径（测试用）。"""
    return ts.cache_entry(ts.load_source(file_id), _CONFIG)


def _generate_test_video(path: Path, seconds: float = 1.0,
                         size: str = "320x240") -> bool:
    """用自带的 ffmpeg 生成 1 秒彩色测试视频（有音频轨道，验证 AAC 分支）。"""
    exe = ts.ffmpeg_executable()
    if not exe:
        return False
    command = [
        exe, "-y", "-nostdin",
        "-f", "lavfi", "-i", f"color=c=blue:s={size}:d={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        str(path),
    ]
    try:
        proc = subprocess.run(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=ts._CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and path.is_file() and path.stat().st_size > 0


def _probe_video_size(path: Path):
    """用 ffmpeg -i 的 stderr 解析视频尺寸（环境没有 ffprobe）。"""
    exe = ts.ffmpeg_executable()
    if not exe or not path.is_file():
        return None
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-i", str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=ts._CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    import re
    for line in (proc.stderr or "").splitlines():
        if "Video:" not in line:
            continue
        match = re.search(r"(\d{2,5})x(\d{2,5})", line)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


class _FakePopen:
    """替身 Popen：伪造 ffmpeg 的 stdout（progress 协议）与 stderr。"""

    def __init__(self, returncode: int = 0, stdout_lines=None,
                 stderr_lines=None):
        self.returncode = returncode
        self.stdout = iter(list(stdout_lines or []))
        self.stderr = iter(list(stderr_lines or []))
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


class _PatchPopen:
    """临时替换 subprocess.Popen + 时长探测（退出时必定还原，不污染其他用例）。

    注意：``subprocess.run`` 内部也用 ``Popen``，只换掉 Popen 会让时长探测
    拿到假对象；所以这里同时把 ``_probe_duration`` 换成「探测不到」，
    让服务走 ``duration_ms`` 兜底。真实探测路径由真实转码用例覆盖。
    """

    def __init__(self, factory):
        self._factory = factory
        self._original_popen = None
        self._original_probe = None

    def __enter__(self):
        self._original_popen = subprocess.Popen
        self._original_probe = ts._probe_duration
        subprocess.Popen = self._factory  # type: ignore[assignment]
        ts._probe_duration = lambda executable, path: None  # type: ignore[assignment]
        return self

    def __exit__(self, *exc_info):
        subprocess.Popen = self._original_popen  # type: ignore[assignment]
        ts._probe_duration = self._original_probe  # type: ignore[assignment]
        return False


# ============================================================
# 测试 1: 纯函数（不碰磁盘/进程）
# ============================================================

def test_cache_key() -> None:
    """缓存键：{file_id}_{size}_{mtime_ns}_{画质}，目录与缩略图缓存同级。"""
    section("测试 1: 缓存键与目录")
    source = ts.TranscodeSource(
        file_id=42, path=Path("D:/media/a.mkv"), filename="a.mkv",
        size_bytes=1234567, mtime_ns=1700000000123456789,
    )
    check("缓存根目录在缩略图目录的父级下",
          ts.cache_dir(_CONFIG) == Path(_CONFIG.thumbnail_cache_dir).parent / "transcode_cache")
    entry = ts.cache_entry(source, _CONFIG)
    check("缓存 key 默认带 1080p 画质",
          entry.key == "42_1234567_1700000000123456789_1080p")
    check("默认画质为 1080", ts.normalize_max_height(None, _CONFIG) == 1080)
    check("原画画质 tag 为 orig", ts.height_tag(0) == "orig")
    check("非法画质回退默认 1080", ts.normalize_max_height(999, _CONFIG) == 1080)
    q720 = ts.cache_entry(source, _CONFIG, max_height=720)
    check("720p 与 1080p 使用不同缓存 key", q720.key != entry.key)
    check("720p 缓存 key 以 _720p 结尾", q720.key.endswith("_720p"))
    check("原画缓存 key 以 _orig 结尾",
          ts.cache_entry(source, _CONFIG, max_height=0).key.endswith("_orig"))
    check("输出文件名为 {key}.mp4", entry.output_path.name == entry.key + ".mp4")
    check("meta 文件名为 {key}.meta.json",
          entry.meta_path.name == entry.key + ".meta.json")
    check("临时文件与输出同目录（保证 os.replace 原子）",
          entry.tmp_path.parent == entry.output_path.parent)
    check("临时文件扩展名仍为 .mp4（ffmpeg 不吃未知扩展名）",
          entry.tmp_path.suffix == ".mp4")

    # 同一文件重复计算必须得到同一个 key（否则每次都重转）
    again = ts.cache_entry(source, _CONFIG)
    check("同一源文件重复计算 key 稳定", again == entry)

    # size / mtime 任一变化 -> 新 key（文件被替换后旧缓存自然失效）
    replaced = ts.TranscodeSource(
        file_id=42, path=source.path, filename=source.filename,
        size_bytes=source.size_bytes + 1, mtime_ns=source.mtime_ns,
    )
    check("文件大小变化 -> 新缓存 key",
          ts.cache_entry(replaced, _CONFIG).key != entry.key)
    touched = ts.TranscodeSource(
        file_id=42, path=source.path, filename=source.filename,
        size_bytes=source.size_bytes, mtime_ns=source.mtime_ns + 1,
    )
    check("mtime 变化 -> 新缓存 key",
          ts.cache_entry(touched, _CONFIG).key != entry.key)


def test_parse_helpers() -> None:
    """进度解析：Duration、out_time_ms（微秒）、百分比换算。"""
    section("测试 2: 进度解析纯函数")

    stderr_sample = (
        "ffmpeg version 9.0.2 Copyright (c) 2000-2025 the FFmpeg developers\n"
        "  Input #0, matroska,webm, from 'a.mkv':\n"
        "    Duration: 00:02:05.50, start: 0.000000, bitrate: 1234 kb/s\n"
        "  Stream #0:0: Video: h264\n"
    )
    check("解析 Duration: 00:02:05.50 = 125.5 秒",
          ts.parse_duration_seconds(stderr_sample) == 125.5)
    check("无 Duration 时返回 None", ts.parse_duration_seconds("no duration here") is None)
    check("空文本返回 None", ts.parse_duration_seconds("") is None)
    check("Duration 00:00:00.00 视为不可用",
          ts.parse_duration_seconds("Duration: 00:00:00.00") is None)

    check("out_time_ms 按微秒解析（1920000us = 1.92s）",
          ts.parse_out_time_us("out_time_ms=1920000") == 1920000)
    check("非 out_time_ms 行返回 None", ts.parse_out_time_us("frame=12") is None)
    check("缺值/非数字返回 None", ts.parse_out_time_us("out_time_ms=N/A") is None)

    check("50% 进度换算为 50",
          ts.compute_progress_percent(1_000_000, 2.0) == 50)
    check("进度封顶 99（100 只由 progress=end 触发）",
          ts.compute_progress_percent(9_000_000, 2.0) == 99)
    check("总时长未知时进度为 0",
          ts.compute_progress_percent(1_000_000, None) == 0)
    check("负/零输入不崩",
          ts.compute_progress_percent(0, 2.0) == 0 and
          ts.compute_progress_percent(-5, 2.0) == 0)


def test_ffmpeg_availability() -> None:
    """imageio-ffmpeg 自带的 ffmpeg 应可解析（环境事实）。"""
    section("测试 3: ffmpeg 可用性")
    exe = ts.ffmpeg_executable()
    check("ffmpeg_executable() 返回可执行路径", bool(exe))
    check("路径文件存在", bool(exe) and Path(exe).is_file())
    check("is_available() 与之一致", ts.is_available() == bool(exe))
    # 缺包降级：探测函数返回 None 时 is_available() 必须为 False（端点靠它报 available）
    import imageio_ffmpeg
    original = imageio_ffmpeg.get_ffmpeg_exe
    try:
        imageio_ffmpeg.get_ffmpeg_exe = lambda: None
        check("ffmpeg 缺失时 is_available() 为 False", ts.is_available() is False)
    finally:
        imageio_ffmpeg.get_ffmpeg_exe = original
    check("恢复后 available 为 True", ts.is_available() is True)


# ============================================================
# 测试 4: 失败 / 取消（假 Popen，不跑真实 ffmpeg）
# ============================================================

def test_transcode_failure_writes_meta() -> None:
    """ffmpeg 非零退出：返回 failed、meta 落 failed+error、tmp 清理。"""
    section("测试 4: ffmpeg 失败落库")
    bad = _write_bytes(_MEDIA_DIR / "broken.mp4", b"definitely not a video")
    file_id = _insert_file(bad, "video")
    entry = _entry_for(file_id)

    fake = _FakePopen(
        returncode=1,
        stdout_lines=["out_time_ms=500000", "progress=continue"],
        stderr_lines=["Invalid data found when processing input\n"],
    )
    with _PatchPopen(lambda command, **kwargs: fake):
        result = ts.transcode(file_id, _CONFIG)

    check("失败返回 status=failed", result.status == ts.STATUS_FAILED)
    check("失败不产出输出文件",
          not entry.output_path.exists())
    check("临时文件被清理", not entry.tmp_path.exists())
    meta = json.loads(entry.meta_path.read_text(encoding="utf-8"))
    check("meta.status = failed", meta["status"] == "failed")
    check("meta.error 含 ffmpeg 原因", "Invalid data" in meta["error"])
    check("meta 记录了源文件身份（大小/路径/mtime）",
          meta["source_size"] == bad.stat().st_size
          and meta["source_path"] == str(bad)
          and int(meta["source_mtime_ns"]) == bad.stat().st_mtime_ns)
    check("失败状态不会被误判为缓存命中", ts.is_cache_hit(ts.load_source(file_id), _CONFIG) is False)

    with DatabaseManager.session() as session:
        exists = q.get_file_by_id(session, file_id) is not None
    check("失败不影响库里的文件记录", exists)


def test_transcode_canceled() -> None:
    """协作式取消：terminate ffmpeg、返回 canceled、meta 落 canceled。"""
    section("测试 5: 取消转码")
    src = _write_bytes(_MEDIA_DIR / "cancel_me.mp4", b"garbage but never really decoded")
    file_id = _insert_file(src, "video")
    entry = _entry_for(file_id)

    fake = _FakePopen(
        returncode=0,
        stdout_lines=["out_time_ms=250000", "out_time_ms=500000", "progress=continue"],
        stderr_lines=[],
    )
    state = {"calls": 0}

    def cancel_check() -> bool:
        state["calls"] += 1
        return state["calls"] > 1  # 第一次检查放行，第二次要求取消

    with _PatchPopen(lambda command, **kwargs: fake):
        result = ts.transcode(file_id, _CONFIG, cancel_check=cancel_check)

    check("取消返回 status=canceled", result.status == ts.STATUS_CANCELED)
    check("取消时已要求 ffmpeg terminate", fake.terminated is True)
    check("取消后不产出输出文件", not entry.output_path.exists())
    meta = json.loads(entry.meta_path.read_text(encoding="utf-8"))
    check("meta.status = canceled", meta["status"] == "canceled")
    check("取消状态不会被误判为缓存命中",
          ts.is_cache_hit(ts.load_source(file_id), _CONFIG) is False)


# ============================================================
# 测试 6: 已 done 命中不重跑
# ============================================================

def test_done_cache_hit_skips_ffmpeg() -> None:
    """meta=done 且输出存在：直接命中，绝不启动 ffmpeg。"""
    section("测试 6: 命中缓存不重跑")
    src = _write_bytes(_MEDIA_DIR / "cached.mp4", b"fake source bytes for cache hit")
    file_id = _insert_file(src, "video")
    source = ts.load_source(file_id)
    entry = ts.cache_entry(source, _CONFIG)
    entry.output_path.parent.mkdir(parents=True, exist_ok=True)
    entry.output_path.write_bytes(b"FAKE_MP4_PAYLOAD")
    ts._write_meta(entry, source, status=ts.STATUS_DONE, progress=100)

    check("is_cache_hit 判定为命中", ts.is_cache_hit(source, _CONFIG) is True)
    check("get_cached_output 返回输出路径",
          ts.get_cached_output(source, _CONFIG) == entry.output_path)

    def _explode(command, **kwargs):
        raise AssertionError("命中缓存时不应启动 ffmpeg")

    with _PatchPopen(_explode):
        result = ts.transcode(file_id, _CONFIG)

    check("命中返回 status=done", result.status == ts.STATUS_DONE)
    check("命中标记 cached=True", result.cached is True)
    check("进度直接为 100", result.progress == 100)
    check("输出路径指向缓存文件", result.output_path == entry.output_path)

    # 文件被替换（size 变了）→ 缓存必须失效，不能拿旧 MP4 播新内容
    src.write_bytes(b"fake source bytes for cache hit -- now longer")
    invalidated = ts.is_cache_hit(ts.load_source(file_id), _CONFIG)
    check("源文件被替换后缓存失效", invalidated is False)


def test_clear_cache() -> None:
    """dispose 缓存：按 file_id 清掉所有历史 key。"""
    section("测试 7: 清理缓存")
    src = _write_bytes(_MEDIA_DIR / "clear_me.mp4", b"clear me source")
    file_id = _insert_file(src, "video")
    root = ts.cache_dir(_CONFIG)
    root.mkdir(parents=True, exist_ok=True)
    stale = root / f"{file_id}_999_111.mp4"
    stale.write_bytes(b"old")
    other = root / "999999_1_1.mp4"
    other.write_bytes(b"other")

    removed = ts.clear_cache(file_id, _CONFIG)
    check("返回删除条目数", removed == 1)
    check("目标文件的旧缓存被删", not stale.exists())
    check("其他文件的缓存不受影响", other.exists())
    other.unlink()

    # 分画质清理：只删指定画质，不能把另一画质的缓存一起删掉
    hd = root / f"{file_id}_999_111_1080p.mp4"
    sd = root / f"{file_id}_999_111_720p.mp4"
    hd.write_bytes(b"hd")
    sd.write_bytes(b"sd")
    check("按画质清理只删 720p", ts.clear_cache(file_id, _CONFIG, 720) == 1)
    check("720p 缓存已删", not sd.exists())
    check("1080p 缓存仍保留", hd.exists())
    hd.unlink()
    check("未知 file_id 清理返回 0", ts.clear_cache(987654, _CONFIG) == 0)


# ============================================================
# 测试 8: 真实转码（1 秒测试视频，端到端）
# ============================================================

_REAL_VIDEO_ID = 0
_REAL_ELAPSED = 0.0


def test_real_transcode() -> None:
    """用 imageio-ffmpeg 生成 1 秒视频并真实转码一次（H.264/AAC/faststart）。"""
    global _REAL_VIDEO_ID, _REAL_ELAPSED
    section("测试 8: 真实转码（1 秒测试视频）")
    video = _MEDIA_DIR / "real_clip.mp4"
    started = time.monotonic()
    generated = _generate_test_video(video, seconds=1.0)
    check("生成 1 秒测试视频", generated)
    if not generated:
        _REAL_ELAPSED = time.monotonic() - started
        return

    _REAL_VIDEO_ID = _insert_file(video, "video", duration_ms=1000)
    updates = []

    def on_progress(percent: int, message: str) -> None:
        updates.append((percent, message))

    result = ts.transcode(_REAL_VIDEO_ID, _CONFIG, on_progress=on_progress)
    _REAL_ELAPSED = time.monotonic() - started

    check("真实转码返回 done", result.status == ts.STATUS_DONE)
    check("输出文件存在且非空",
          bool(result.output_path) and result.output_path.is_file()
          and result.output_path.stat().st_size > 0)
    check("输出是 MP4（ftyp 头）",
          bool(result.output_path) and result.output_path.read_bytes()[4:8] == b"ftyp")
    check("进度回调收到多次更新", len(updates) >= 2)
    check("进度回调最终到达 100",
          bool(updates) and updates[-1][0] == 100)
    check("进度单调不回退",
          all(b[0] >= a[0] for a, b in zip(updates, updates[1:])))
    meta = json.loads(_entry_for(_REAL_VIDEO_ID).meta_path.read_text(encoding="utf-8"))
    check("meta.status = done", meta["status"] == "done")
    check("meta 记录默认画质 1080", meta.get("max_height") == 1080)
    check("meta 记录耗时 > 0", int(meta["elapsed_ms"]) > 0)
    check(f"生成+转码耗时 < 10 秒（实测 {_REAL_ELAPSED:.2f}s）", _REAL_ELAPSED < 10.0)

    # faststart：moov 应在 mdat 之前（浏览器可边下边播）
    data = result.output_path.read_bytes()
    check("moov 在 mdat 之前（faststart 生效）",
          data.find(b"moov") != -1 and data.find(b"mdat") != -1
          and data.find(b"moov") < data.find(b"mdat"))


# ============================================================
# 测试 8b: 画质缩放（只降不升）
# ============================================================

def test_quality_scaling() -> None:
    """max_height=480 时 720p 源应降到 480；原画模式保持源分辨率。"""
    section("测试 8b: 画质缩放（只降不升）")
    if not ts.ffmpeg_executable():
        check("缺少 ffmpeg，跳过画质缩放测试", True)
        return

    video = _MEDIA_DIR / "scale_clip.mp4"
    if not _generate_test_video(video, seconds=0.6, size="1280x720"):
        check("生成 720p 测试视频失败，跳过", True)
        return
    source_size = _probe_video_size(video)
    check("源视频为 1280x720", source_size == (1280, 720))
    file_id = _insert_file(video, "video", duration_ms=600)

    result_480 = ts.transcode(file_id, _CONFIG, max_height=480)
    check("480p 转码成功", result_480.status == ts.STATUS_DONE)
    size_480 = _probe_video_size(result_480.output_path)
    check("480p 输出高度为 480", bool(size_480) and size_480[1] == 480)
    check("480p 输出宽度保持偶数/比例", bool(size_480) and size_480[0] % 2 == 0)
    meta = json.loads(
        ts.cache_entry(ts.load_source(file_id), _CONFIG, 480).meta_path
        .read_text(encoding="utf-8"))
    check("meta 记录 max_height=480", meta.get("max_height") == 480)
    check("480p 与 1080p 缓存 key 不同",
          result_480.output_path != ts.cache_entry(
              ts.load_source(file_id), _CONFIG, 1080).output_path)

    result_orig = ts.transcode(file_id, _CONFIG, max_height=0)
    check("原画转码成功", result_orig.status == ts.STATUS_DONE)
    size_orig = _probe_video_size(result_orig.output_path)
    check("原画保持 1280x720", size_orig == (1280, 720))
    check("原画 meta 记录 max_height=0",
          json.loads(ts.cache_entry(ts.load_source(file_id), _CONFIG, 0).meta_path
                     .read_text(encoding="utf-8")).get("max_height") == 0)


def test_remux_fast_path_and_fallback() -> None:
    """兼容 H.264 源优先走 remux(-c:v copy) 直通封装，失败自动回退重编码。"""
    section("测试 8c: H.264 智能直通封装 (remux) 与回退")
    check("parse_probe_info 已导出", hasattr(ts, "parse_probe_info"))
    check("can_remux_video 已导出", hasattr(ts, "can_remux_video"))
    if hasattr(ts, "parse_probe_info") and hasattr(ts, "can_remux_video"):
        sample_h264 = (
            "Duration: 00:01:23.45, start: 0.000000, bitrate: 1500 kb/s\n"
            "  Stream #0:0(eng): Video: h264 (High), yuv420p(tv, bt709, progressive), 1920x1080 [SAR 1:1 DAR 16:9], 30 fps\n"
            "  Stream #0:1(eng): Audio: aac (LC), 48000 Hz, stereo, fltp\n"
        )
        p1 = ts.parse_probe_info(sample_h264)
        check("解析出视频编码 h264", p1.video_codec == "h264")
        check("解析出像素格式 yuv420p", p1.pix_fmt == "yuv420p")
        check("解析出高度 1080", p1.height == 1080)
        check("解析出音频编码 aac", p1.audio_codec == "aac")
        check("1080p 目标 1080 允许 remux", ts.can_remux_video(p1, 1080) is True)
        check("1080p 目标 0(原画) 允许 remux", ts.can_remux_video(p1, 0) is True)
        check("1080p 目标 720 需要缩放 → 不走 remux", ts.can_remux_video(p1, 720) is False)

        p_10bit = ts.parse_probe_info(
            "  Stream #0:0: Video: h264 (High 10), yuv420p10le(tv), 1280x720, 24 fps\n"
        )
        check("10-bit H.264 不走 remux", ts.can_remux_video(p_10bit, 1080) is False)

        p_hevc = ts.parse_probe_info(
            "  Stream #0:0: Video: hevc (Main), yuv420p(tv), 1280x720, 24 fps\n"
        )
        check("HEVC 不走 remux", ts.can_remux_video(p_hevc, 1080) is False)

    if not ts.ffmpeg_executable():
        check("缺少 ffmpeg，跳过真实 remux 测试", True)
        return

    mkv = _MEDIA_DIR / "remux_h264.mkv"
    if not _generate_test_video(mkv, seconds=1.0, size="640x360"):
        check("生成 360p 测试 MKV 失败，跳过", True)
        return
    fid = _insert_file(mkv, "video", duration_ms=1000)

    res_remux = ts.transcode(fid, _CONFIG, max_height=1080)
    check("MKV H.264/360p (目标 1080p) 转码成功", res_remux.status == ts.STATUS_DONE)
    check("实际走 remux 模式", getattr(res_remux, "mode", None) == "remux")
    if res_remux.output_path and res_remux.output_path.is_file():
        raw = res_remux.output_path.read_bytes()
        check("remux 输出 moov 在 mdat 之前 (faststart)",
              raw.find(b"moov") != -1 and raw.find(b"mdat") != -1
              and raw.find(b"moov") < raw.find(b"mdat"))
    meta_remux = json.loads(
        ts.cache_entry(ts.load_source(fid), _CONFIG, 1080).meta_path
        .read_text(encoding="utf-8")
    )
    check("meta 记录 mode=remux", meta_remux.get("mode") == "remux")

    # 同一 MKV 若强制降到 240/480? 用 720p MKV 降至 480p 验证走 encode
    mkv_720 = _MEDIA_DIR / "remux_720p.mkv"
    if _generate_test_video(mkv_720, seconds=0.6, size="1280x720"):
        fid_720 = _insert_file(mkv_720, "video", duration_ms=600)
        res_scale = ts.transcode(fid_720, _CONFIG, max_height=480)
        check("720p 降至 480p 走 encode 模式",
              res_scale.status == ts.STATUS_DONE and getattr(res_scale, "mode", None) == "encode")
        sz = _probe_video_size(res_scale.output_path)
        check("缩放后高度为 480", bool(sz) and sz[1] == 480)

        # 回退测试：remux 首次返回非 0 时自动回退重编码
        if hasattr(ts, "_run_ffmpeg_once"):
            ts.clear_cache(fid_720, _CONFIG, max_height=1080)
            orig_run = ts._run_ffmpeg_once
            calls = []

            def _fail_remux_first(command, *args, **kwargs):
                calls.append(list(command))
                if "-c:v" in command and command[command.index("-c:v") + 1] == "copy":
                    return (1, "simulated muxer error", False, 0)
                return orig_run(command, *args, **kwargs)

            ts._run_ffmpeg_once = _fail_remux_first
            try:
                res_fb = ts.transcode(fid_720, _CONFIG, max_height=1080)
                check("remux 失败后自动回退 encode 并成功",
                      res_fb.status == ts.STATUS_DONE and getattr(res_fb, "mode", None) == "encode")
                check("共触发 2 次 ffmpeg（remux → encode 回退）", len(calls) == 2)
            finally:
                ts._run_ffmpeg_once = orig_run


# ============================================================
# 测试 9: HTTP 契约（TestClient）
# ============================================================

def test_api_status_and_stream() -> None:
    """status / stream / start / cancel / active 的字段与状态码。"""
    section("测试 9: HTTP 契约")
    if not _REAL_VIDEO_ID:
        check("缺少真实转码产物，跳过 HTTP 契约测试", True)
        return

    from app.api.server import create_app
    client = TestClient(create_app(_CONFIG))

    data = client.get(f"/api/transcode/status?file_id={_REAL_VIDEO_ID}").json()
    check("status 返回 available", data["available"] is True)
    check("status 为 done", data["status"] == "done")
    check("progress 为 100", data["progress"] == 100)
    check("done 时 stream_url 非空且指向 /api/transcode/stream",
          isinstance(data["stream_url"], str) and data["stream_url"].startswith("/api/transcode/stream"))
    check("响应字段集稳定",
          set(data) == {"available", "status", "progress", "message",
                        "stream_url", "max_height"})
    check("status 返回当前画质 1080", data["max_height"] == 1080)
    check("status 的 stream_url 带画质参数",
          "max_height=1080" in (data["stream_url"] or ""))

    stream = client.get(f"/api/transcode/stream?file_id={_REAL_VIDEO_ID}")
    check("stream 返回 200", stream.status_code == 200)
    check("stream Content-Type 为 video/mp4",
          stream.headers.get("content-type", "").startswith("video/mp4"))
    check("stream 带 inline 处置头",
          "inline" in stream.headers.get("content-disposition", ""))
    check("stream 带私有缓存头",
          "private" in stream.headers.get("cache-control", ""))
    check("stream 返回非空字节流", len(stream.content) > 0)

    # 未转码的文件：status=none，stream 404
    pending = _write_bytes(_MEDIA_DIR / "pending.mp4", b"pending video bytes")
    pending_id = _insert_file(pending, "video")
    pending_data = client.get(f"/api/transcode/status?file_id={pending_id}").json()
    check("未转码文件 status=none", pending_data["status"] == "none")
    check("未转码文件 stream_url 为 None", pending_data["stream_url"] is None)
    check("未转码文件 stream 返回 404",
          client.get(f"/api/transcode/stream?file_id={pending_id}").status_code == 404)

    # 不存在的 file_id -> 404；非视频 -> 400（只接受媒体库内的视频记录）
    check("未知 file_id 的 status 返回 404",
          client.get("/api/transcode/status?file_id=99999999").status_code == 404)
    image = _MEDIA_DIR / "photo.jpg"
    image.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    image_id = _insert_file(image, "image")
    check("图片文件的 status 返回 400",
          client.get(f"/api/transcode/status?file_id={image_id}").status_code == 400)
    check("图片文件的 stream 返回 400",
          client.get(f"/api/transcode/stream?file_id={image_id}").status_code == 400)

    # ffmpeg 缺失时 available=False（前端据此隐藏转码入口，而不是报错）
    original = ts.ffmpeg_executable
    try:
        ts.ffmpeg_executable = lambda: None
        missing = client.get(f"/api/transcode/status?file_id={pending_id}").json()
        check("无 ffmpeg 时 available=false", missing["available"] is False)
        blocked = client.post("/api/transcode/start", json={"file_id": pending_id})
        check("无 ffmpeg 时 start 返回 503", blocked.status_code == 503)
    finally:
        ts.ffmpeg_executable = original

    # 已 done：start（非 force）直接回 done，不重复起任务
    reused = client.post("/api/transcode/start",
                         json={"file_id": _REAL_VIDEO_ID, "force": False})
    check("已转码文件 start 返回 200", reused.status_code == 200)
    reused_data = reused.json()
    check("已转码文件 start 返回 done", reused_data["status"] == "done")
    check("已转码文件 start 不新建任务（task_id 为 None）",
          reused_data["task_id"] is None)
    check("start 响应字段稳定",
          set(reused_data) == {"success", "task_id", "status", "message", "max_height"})
    check("start 回显画质 1080", reused_data["max_height"] == 1080)

    # 画质参数：请求 720p 时使用独立的缓存 key；再次请求原画不会命中 720p
    p720 = client.get(f"/api/transcode/status?file_id={_REAL_VIDEO_ID}&max_height=720").json()
    check("请求 720p 时 status 回显 720", p720["max_height"] == 720)
    check("720p 尚未转码时 status=none", p720["status"] == "none")
    p_orig = client.get(f"/api/transcode/status?file_id={_REAL_VIDEO_ID}&max_height=0").json()
    check("请求原画时 status 回显 0", p_orig["max_height"] == 0)
    check("原画尚未转码时 status=none", p_orig["status"] == "none")

    # 设置端点：画质持久化 + 非法值 400（TestClient 直接改内存 config，不写真实 config.json）
    settings = client.get("/api/settings").json()
    check("settings 返回画质字段", settings.get("transcode_max_height") == 1080)
    check("settings 返回可选画质列表",
          settings.get("transcode_height_options") == [0, 480, 720, 1080, 1440, 2160])
    changed = client.post("/api/settings/transcode", json={"max_height": 720})
    check("设置画质 720 返回 200", changed.status_code == 200)
    check("设置画质成功消息含 720p", "720p" in changed.json().get("message", ""))
    check("设置画质后运行态立即生效",
          client.get(f"/api/transcode/status?file_id={_REAL_VIDEO_ID}"
                     ).json()["max_height"] == 720)
    bad = client.post("/api/settings/transcode", json={"max_height": 12345})
    check("非法画质返回 400", bad.status_code == 400)

    # 取消：没有在跑的任务 -> success=False（不报 500）
    canceled = client.post("/api/transcode/cancel", json={"file_id": _REAL_VIDEO_ID})
    check("空闲时 cancel 返回 200", canceled.status_code == 200)
    check("空闲时 cancel success=False", canceled.json()["success"] is False)
    check("cancel 响应字段稳定",
          set(canceled.json()) == {"success", "message"})

    # active：空闲时为空列表
    active = client.get("/api/transcode/active").json()
    check("空闲时 active 返回空列表", active == {"tasks": [], "count": 0})

    # 互斥门被占用 -> 409（不能与扫描/查重同时写盘）
    from app.api.routes import transcode as transcode_routes
    original_gate = transcode_routes.acquire_dedup_gate
    try:
        transcode_routes.acquire_dedup_gate = lambda: False
        busy = client.post("/api/transcode/start",
                           json={"file_id": pending_id, "force": False})
        check("互斥门被占用时 start 返回 409", busy.status_code == 409)
        check("409 提示有其它任务在执行", "任务" in busy.json().get("detail", ""))
    finally:
        transcode_routes.acquire_dedup_gate = original_gate


def test_api_background_task() -> None:
    """force 重转走后台线程：进度可查、结束释放互斥门、stream 可播。"""
    section("测试 10: 后台任务全链路")
    if not _REAL_VIDEO_ID:
        check("缺少真实转码产物，跳过后台任务测试", True)
        return

    from app.api.server import create_app
    client = TestClient(create_app(_CONFIG))

    started = client.post("/api/transcode/start",
                          json={"file_id": _REAL_VIDEO_ID, "force": True})
    check("force 重转返回 running", started.json()["status"] == "running")
    task_id = started.json()["task_id"]
    check("返回了 task_id", isinstance(task_id, str) and task_id.startswith("transcode-"))

    deadline = time.monotonic() + 30
    final = None
    saw_running = False
    while time.monotonic() < deadline:
        data = client.get(f"/api/transcode/status?file_id={_REAL_VIDEO_ID}").json()
        if data["status"] == "running":
            saw_running = True
        if data["status"] in ("done", "failed", "canceled"):
            final = data
            break
        time.sleep(0.1)

    check("轮询期间观察到 running（或转得极快直接 done）",
          saw_running or (final is not None and final["status"] == "done"))
    check("后台任务最终 done", final is not None and final["status"] == "done")
    check("后台任务结束后互斥门已释放", is_dedup_busy() is False)
    check("后台任务结束后 active 为空",
          client.get("/api/transcode/active").json()["count"] == 0)
    check("重转后 stream 仍可播",
          client.get(f"/api/transcode/stream?file_id={_REAL_VIDEO_ID}").status_code == 200)

    with DatabaseManager.session() as session:
        still_there = q.get_file_by_id(session, _REAL_VIDEO_ID) is not None
    check("转码不改动/不删除库记录", still_there)


def test_transcode_cache_lru_and_settings_api() -> None:
    """验证转码缓存容量上限、LRU 淘汰顺序、访问时间刷新、孤儿/残片清理及设置 API。"""
    section("测试 10: 转码缓存自动容量上限与 LRU")
    import os
    from fastapi.testclient import TestClient
    from app.api.server import create_app

    root = ts.cache_dir(_CONFIG)
    root.mkdir(parents=True, exist_ok=True)
    # 先清掉前序测试遗留缓存，便于精确断言容量与数量
    ts.clear_all_cache(_CONFIG)

    now = time.time()
    valid_ids = {101, 102, 103, 104}

    def _make_fake_cache(fid: int, size_bytes: int, age_sec: int, *, status: str = "done") -> tuple[Path, Path]:
        mp4 = root / f"{fid}_100_999_1080p.mp4"
        meta = root / f"{fid}_100_999_1080p.meta.json"
        mp4.write_bytes(b"x" * size_bytes)
        meta.write_text(json.dumps({"status": status, "file_id": fid}), encoding="utf-8")
        mt = now - age_sec
        os.utime(mp4, (mt, mt))
        os.utime(meta, (mt, mt))
        return mp4, meta

    old_mp4, old_meta = _make_fake_cache(101, 4000, age_sec=7200)
    mid_mp4, mid_meta = _make_fake_cache(102, 4000, age_sec=3600)
    new_mp4, new_meta = _make_fake_cache(103, 4000, age_sec=600)
    active_mp4, _active_meta = _make_fake_cache(104, 4000, age_sec=9999)
    orphan_mp4, orphan_meta = _make_fake_cache(999999, 3000, age_sec=10)
    stale_tmp = root / "101_100_999_1080p.tmp.mp4"
    stale_tmp.write_bytes(b"t" * 500)
    os.utime(stale_tmp, (now - ts.STALE_TMP_AGE_SEC - 100, now - ts.STALE_TMP_AGE_SEC - 100))

    # 刷新最旧 101 的访问时间 → 淘汰顺序应先删 102（104 处于活跃保护中不删）
    touched = ts.touch_cache_access(old_mp4, min_interval_sec=3600)
    check("touch_cache_access 刷新较旧缓存 mtime", touched is True)
    check("节流间隔内重复 touch 返回 False",
          ts.touch_cache_access(old_mp4, min_interval_sec=3600) is False)

    # 上限设为 12500 B（最多容纳 3 个 4000 B 文件；孤儿与超时 tmp 必须先清，104 活跃免删）
    res = ts.prune_cache(
        _CONFIG,
        active_file_ids={104},
        valid_file_ids=valid_ids,
        max_bytes_override=12500,
    )
    check("孤儿缓存已成对清理", not orphan_mp4.exists() and not orphan_meta.exists())
    check("超时 .tmp.mp4 已清理", not stale_tmp.exists())
    check("活跃 file_id 即使最旧也免淘汰", active_mp4.exists())
    check("未刷新的 102 被 LRU 优先淘汰（含 meta）", not mid_mp4.exists() and not mid_meta.exists())
    check("刚刷新访问时间的 101 得以保留", old_mp4.exists() and old_meta.exists())
    check("最新 103 得以保留", new_mp4.exists() and new_meta.exists())
    check("prune_cache 返回释放统计", res["removed_files"] >= 3 and res["freed_bytes"] > 0)

    # 测试 Settings API：GET /api/settings、POST /api/settings/transcode、POST /api/settings/clear-transcode-cache
    cfg_file = _TMP / "tc_settings_config.json"
    cfg_for_api = _CONFIG.with_updates(transcode_cache_max_gb=5.0)
    app = create_app(cfg_for_api, runtime={"config_path": str(cfg_file)})
    client = TestClient(app)

    r_get = client.get("/api/settings")
    check("GET /api/settings 返回 200", r_get.status_code == 200)
    data = r_get.json()
    check("GET /api/settings 含转码缓存统计",
          data.get("transcode_cache_files") == 3
          and data.get("transcode_cache_bytes", 0) >= 12000
          and float(data.get("transcode_cache_max_gb")) == 5.0)

    r_bad = client.post("/api/settings/transcode", json={"max_cache_gb": 999})
    check("非法缓存上限返回 400", r_bad.status_code == 400)

    r_set = client.post("/api/settings/transcode", json={"max_cache_gb": 10})
    check("仅修改 max_cache_gb 返回 200", r_set.status_code == 200)
    check("config.json 已持久化 transcode_cache_max_gb=10",
          json.loads(cfg_file.read_text(encoding="utf-8")).get("transcode_cache_max_gb") == 10.0)
    check("运行态配置同步更新为 10 GB",
          app.state.config.transcode_cache_max_gb == 10.0)

    r_clear = client.post("/api/settings/clear-transcode-cache")
    check("POST /api/settings/clear-transcode-cache 返回 200", r_clear.status_code == 200)
    st_after = ts.cache_stats(app.state.config)
    check("一键清空后剩余 0 个视频缓存", st_after["file_count"] == 0 and st_after["total_bytes"] == 0)


# ============================================================
# main
# ============================================================

def main() -> int:
    global _passed, _failed
    print("=" * 70)
    print("按需转码后端测试（transcode_service / routes.transcode）")
    print(f"临时目录: {_TMP}")
    print("=" * 70)
    try:
        _setup_db()
        test_cache_key()
        test_parse_helpers()
        test_ffmpeg_availability()
        test_transcode_failure_writes_meta()
        test_transcode_canceled()
        test_done_cache_hit_skips_ffmpeg()
        test_clear_cache()
        test_real_transcode()
        test_quality_scaling()
        test_remux_fast_path_and_fallback()
        test_api_status_and_stream()
        test_api_background_task()
        test_transcode_cache_lru_and_settings_api()
    except Exception as exc:  # noqa: BLE001 — 测试异常要报出来并计失败
        import traceback
        _failed += 1
        print(f"\n[FAIL] 测试执行异常: {exc}")
        traceback.print_exc()
    finally:
        try:
            DatabaseManager.dispose()
        except Exception:
            pass
        shutil.rmtree(_TMP, ignore_errors=True)

    print("\n" + "=" * 70)
    if _failed:
        print(f"结果: {_passed} 通过, {_failed} 失败")
    else:
        print(f"结果: 全部 {_passed} 项通过 ✔")
    print("=" * 70)
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
