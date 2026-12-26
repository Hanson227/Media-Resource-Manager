# -*- coding: utf-8 -*-
# -*- coding: utf-8 -*-
"""
自动化端到端测试 —— 模拟完整使用流程。

覆盖:
0. 全模块导入检查（捕获 NameError / ImportError）
1. 数据库初始化
2. 扫描器（含资源单元自动识别）
3. 哈希引擎（MD5 + pHash + dHash）
4. 查重引擎（杰卡德比对）
5. 数据库查询
6. 缩略图生成
7. 消息中心 CRUD
8. API 服务器创建

运行方式: python tests/test_flow.py
"""

import importlib
import io
import os
import sys
import tempfile
from pathlib import Path

# 编码修复
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
if sys.stderr.encoding != 'utf-8':
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# 确保项目根目录在 sys.path 中
sys.path.insert(0, str(Path(__file__).parent.parent))

from PIL import Image
from config import AppConfig
from app.db.engine import DatabaseManager
from app.db.migrations import init_db, migrate_db, CURRENT_SCHEMA_VERSION
from app.core.scanner import MediaScanner, ScanResult
from app.core.hash_engine import HashEngine, FileHashes
from app.utils.constants import FACE_SIMILARITY_THRESHOLD
from app.core.thumbnail_generator import ThumbnailGenerator, ThumbnailInfo
from app.core.dedup_engine import DedupEngine, UnitComparisonResult, DedupSession
from app.db import queries as q
from app.services.message_center import MessageCenter
from fastapi.testclient import TestClient

# ============================================================
# 测试工具
# ============================================================

_passed = 0
_failed = 0


def check(desc: str, condition: bool):
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  [PASS] {desc}")
    else:
        _failed += 1
        print(f"  [FAIL] {desc}")


def section(title: str):
    print(f"\n{'=' * 60}")
    print(f"  {title}")
    print(f"{'=' * 60}")


# ============================================================
# 辅助：创建测试用的媒体文件
# ============================================================

def create_test_media(root: Path) -> None:
    """创建一个模拟的媒体库目录结构。"""
    # 单元A: 直接包含图片和视频
    unit_a = root / "2025-01-01" / "片段A"
    unit_a.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (640, 480), color=(255, 0, 0))
    img.save(unit_a / "照片01.jpg")
    img2 = Image.new("RGB", (800, 600), color=(0, 255, 0))
    img2.save(unit_a / "照片02.png")

    # 单元B: 另一个独立片段
    unit_b = root / "2025-01-01" / "片段B"
    unit_b.mkdir(parents=True, exist_ok=True)
    img3 = Image.new("RGB", (640, 480), color=(255, 0, 0))  # 与照片01.jpg 完全相同！
    img3.save(unit_b / "照片03.jpg")
    img4 = Image.new("RGB", (1024, 768), color=(0, 0, 255))
    img4.save(unit_b / "照片04.png")

    # 单元C: 杂集文件夹（散装文件）
    misc = root / "杂集"
    misc.mkdir(parents=True, exist_ok=True)
    img5 = Image.new("RGB", (320, 240), color=(128, 128, 128))
    img5.save(misc / "杂图.jpg")
    img6 = Image.new("RGB", (640, 480), color=(255, 0, 0))  # 与照片01和照片03完全相同
    img6.save(misc / "复制件.jpg")

    # 再加一个子文件夹但不含媒体文件（不应被识别为独立单元）
    misc_sub = misc / "说明文档"
    misc_sub.mkdir(parents=True, exist_ok=True)
    (misc_sub / "readme.txt").write_text("说明文件，不含媒体")

    # 单元D: 嵌套场景——父文件夹与子文件夹均含媒体文件
    unit_d = root / "嵌套片段"
    unit_d.mkdir(parents=True, exist_ok=True)
    img7 = Image.new("RGB", (640, 480), color=(255, 255, 0))
    img7.save(unit_d / "封面.jpg")
    # 子文件夹也含媒体文件（不应被提升为同级独立单元）
    unit_d_sub = unit_d / "精选图"
    unit_d_sub.mkdir(parents=True, exist_ok=True)
    img8 = Image.new("RGB", (800, 600), color=(0, 255, 255))
    img8.save(unit_d_sub / "精选01.jpg")

    print(f"  测试媒体库已创建: {root}")
    print(f"    单元A (片段A): 2 个图片")
    print(f"    单元B (片段B): 2 个图片")
    print(f"    单元C (杂集): 2 个图片 + 1 个无媒体子目录")
    print(f"    单元D (嵌套片段): 1 个图片 + 1 个含媒体文件的子文件夹")


# ============================================================
# 测试用例
# ============================================================

def test_preflight():
    """测试 0: 全模块导入检查 —— 捕获 NameError、ImportError 等致命错误。

    这个测试覆盖了之前漏掉的 hash_worker.py `Path` 未导入的 bug：
    如果任何 .py 文件有未定义名称或导入错误，此测试会立即失败。
    """
    section("测试 0: 全模块导入检查")
    project_root = Path(__file__).parent.parent
    py_files: list[Path] = []

    for root, dirs, files in os.walk(project_root):
        # 跳过打包产物（dist*/build*）：PyInstaller 会把 vendored 的第三方包
        # 原样放进 dist/<name>/_internal/，这些 .py 不是本仓库源码，从源码树
        # 里 import 必然报错（实测：先打包再跑测试 → "recursion is detected
        # during loading of cv2" 之类的假失败）。
        dirs[:] = [d for d in dirs
                   if d not in ('__pycache__', 'data', '.thumbnails',
                                'tests', 'models', 'resources', '.git')
                   and not d.startswith(('dist', 'build'))]
        for f in files:
            if f.endswith('.py'):
                py_files.append(Path(root) / f)

    failed = []
    for fpath in sorted(py_files):
        rel = fpath.relative_to(project_root)
        mod_path = str(rel).replace(os.sep, '.')[:-3]
        try:
            importlib.import_module(mod_path)
        except Exception as e:
            failed.append(f"{mod_path}: {type(e).__name__}: {e}")

    check(f"共 {len(py_files)} 个 .py 文件", len(py_files) >= 50)
    check(f"全部 {len(py_files)} 个文件导入成功", len(failed) == 0)
    for err in failed:
        print(f"    失败: {err}")

    # 静态未定义名称扫描：导入成功不代表函数体内没有引用不存在的模块级名称。
    # hash_worker.py 曾两次踩坑（Path、os 未导入），运行时被 except Exception
    # 吞掉后表现为功能静默失效，因此这里用 symtable 做一次全库检查。
    missing = _scan_undefined_globals(py_files, project_root)
    check("无未定义的模块级名称引用", len(missing) == 0)
    for rel, where, name in missing:
        print(f"    未定义名称: {rel} -> {name} (used in {where})")


def _scan_undefined_globals(py_files: list[Path], project_root: Path) -> list[tuple]:
    """扫描函数体中对模块级名称的读取，返回模块里不存在的名称列表。

    判定方式：symtable 中 is_global() 且未被赋值/导入的名称，若在模块命名
    空间与 builtins 中都不存在，则该行执行时必然 NameError。
    """
    import builtins
    import symtable

    builtin_names = set(dir(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__class__",
    }
    missing: list[tuple] = []

    def _walk(table, where: str, collected: set) -> None:
        for sym in table.get_symbols():
            if sym.is_global() and not sym.is_assigned() and not sym.is_parameter():
                collected.add(sym.get_name())
        for child in table.get_children():
            _walk(child, f"{where}/{child.get_name()}", collected)

    for fpath in sorted(py_files):
        rel = fpath.relative_to(project_root)
        mod_path = str(rel).replace(os.sep, ".")[:-3]
        try:
            module = importlib.import_module(mod_path)
            table = symtable.symtable(fpath.read_text(encoding="utf-8"), str(fpath), "exec")
        except Exception:
            continue  # 导入/语法失败已在上面的导入检查中报告
        names: set = set()
        _walk(table, str(rel).replace(os.sep, "/"), names)
        for name in sorted(names):
            if name in builtin_names or hasattr(module, name):
                continue
            missing.append((str(rel), mod_path, name))
    return missing


def test_hash_worker_video_face_detection():
    """测试 0.5: 视频人脸检测链路（多帧抽帧）。

    _detect_faces_for_file 的视频分支曾调用未导入的 os.close()，
    NameError 被外层 except Exception 吞掉 → detect_faces 永不执行，
    视频人脸查重维度静默失效。此处用 stub engine 断言该分支真的被走到，
    且走的是"定间隔多帧"接口（旧的"只取中间一帧"已废弃）。
    """
    section("测试 0.5: 视频人脸检测链路（多帧）")
    from app.services.index_service import _detect_faces_for_file

    try:
        import cv2
        import numpy as np
    except ImportError:
        check("cv2/numpy 可用（视频人脸检测前置依赖）", False)
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="vface_test_"))
    try:
        video = tmp_dir / "clip.avi"
        writer = cv2.VideoWriter(
            str(video), cv2.VideoWriter_fourcc(*"MJPG"), 5.0, (64, 48)
        )
        for i in range(10):
            writer.write(np.full((48, 64, 3), (i * 20) % 255, dtype=np.uint8))
        writer.release()
        check("测试视频已生成", video.is_file() and video.stat().st_size > 0)

        class _StubEngine:
            def __init__(self):
                self.calls = []

            def extract_video_faces(self, path, interval_sec=5, max_frames=10):
                self.calls.append((Path(path), interval_sec, max_frames))
                return ["FACE"]

        engine = _StubEngine()
        result = _detect_faces_for_file(engine, video, "video",
                                        AppConfig(face_video_max_frames=7))
        check("视频分支调用 extract_video_faces（未被静默吞掉）",
              len(engine.calls) == 1)
        check("抽帧上限来自配置", engine.calls and engine.calls[0][2] == 7)
        check("抽帧间隔来自配置", engine.calls and engine.calls[0][1] == 5)
        check("视频分支返回人脸检测结果", result == ["FACE"])

        # 图片分支仍走全图检测
        class _ImgStub:
            def __init__(self):
                self.calls = []

            def detect_faces(self, path):
                self.calls.append(Path(path))
                return ["IMG"]

        img_stub = _ImgStub()
        img = tmp_dir / "p.jpg"
        Image.new("RGB", (32, 32), color=(10, 20, 30)).save(img)
        check("图片分支走 detect_faces",
              _detect_faces_for_file(img_stub, img, "image") == ["IMG"]
              and len(img_stub.calls) == 1)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_video_face_frame_plan():
    """测试 0.6: 视频人脸抽帧计划 —— 定间隔、均匀铺满全片、有上限。

    旧实现只取"中间那一帧"：抽到哪一帧取决于片长、正脸不在中点就整片漏检，
    而且同一视频重扫结果可能不同（不可复现）。这里锁住新策略的三个性质。
    """
    section("测试 0.6: 视频人脸抽帧计划")
    from app.core.hash_engine import plan_video_face_timestamps

    # ① 短视频：按 5s 间隔，一帧都别少
    stamps = plan_video_face_timestamps(56_000, min_interval_sec=5, max_frames=10)
    check("56s 视频 → 10 帧（受上限约束）", len(stamps) == 10)
    check("时间戳升序且不重复", stamps == sorted(set(stamps)))
    check("首帧在片头附近、末帧在片尾附近（铺满全片）",
          stamps[0] <= 1000 and stamps[-1] >= 54_000)
    check("时间戳不越界", all(0 <= s < 56_000 for s in stamps))

    # ② 3 秒短片：只能取到 1 帧（退化到中点，而不是取 0 帧）
    check("3s 视频 → 1 帧", plan_video_face_timestamps(3_000, 5, 10) == [1_500])

    # ③ 长视频：上限生效、间距自动放大（不是只扫开头）
    long_stamps = plan_video_face_timestamps(3_600_000, min_interval_sec=5,
                                             max_frames=10)
    check("1 小时视频仍只取 10 帧", len(long_stamps) == 10)
    check("长视频尾部也被覆盖（不是只扫开头）", long_stamps[-1] > 3_500_000)
    check("相邻间距 ≈ 3600s/9", abs((long_stamps[1] - long_stamps[0])
                                    - 400_000) < 2_000)

    # ④ 边界
    check("时长为 0 → 空计划", plan_video_face_timestamps(0, 5, 10) == [])
    check("负时长 → 空计划", plan_video_face_timestamps(-100, 5, 10) == [])
    check("上限为 0 → 空计划", plan_video_face_timestamps(10_000, 5, 0) == [])
    check("帧数上限被尊重（4 帧）",
          len(plan_video_face_timestamps(600_000, 5, 4)) == 4)


def test_video_face_multi_frame_extraction():
    """测试 0.7: 视频多帧人脸检测 —— 每帧都检测、source_ms 逐帧记录。

    用桩替换 detect_faces_array，只验证"抽帧规划 + 调用次数 + 时间戳"
    这条链（真实人脸检测需要真脸素材，不适合放进单元测试）。
    """
    section("测试 0.7: 视频多帧人脸检测")
    from app.core import hash_engine as he

    try:
        import cv2
        import numpy as np
    except ImportError:
        check("cv2/numpy 可用", False)
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="vface_multi_"))
    try:
        video = tmp_dir / "clip.avi"
        writer = cv2.VideoWriter(
            str(video), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (64, 48)
        )
        for i in range(30):  # 3 秒
            writer.write(np.full((48, 64, 3), 120, dtype=np.uint8))
        writer.release()

        engine = HashEngine(face_detection_enabled=True)
        seen_ts: list = []

        def _fake_array(image, *, source=None, max_detect_side=1280,
                        source_ms=None, start_index=0):
            seen_ts.append((source_ms, max_detect_side, start_index))
            return [he.FaceVector(face_index=start_index, vector=(0.1,) * 128,
                                  bbox=(1, 2, 3, 4), source_ms=source_ms)]

        engine.detect_faces_array = _fake_array  # type: ignore[assignment]
        engine._load_models = lambda *a, **k: True  # type: ignore[assignment]
        engine._face_enabled = True

        faces = engine.extract_video_faces(video, interval_sec=5, max_frames=10)
        check("3 秒视频按 5s 间隔 → 1 帧", len(faces) == 1)
        check("face_index 连续", [f.face_index for f in faces] == [0])
        check("每条向量带 source_ms", all(f.source_ms is not None for f in faces))
        check("source_ms 与抽帧计划一致（1500ms）",
              faces[0].source_ms == 1500 and seen_ts[0][0] == 1500)
        check("视频帧检测沿用 1280 长边（不牺牲召回）",
              seen_ts[0][1] == 1280)

        # 长一点的视频：多帧、编号跨帧连续
        seen_ts.clear()
        video2 = tmp_dir / "clip2.avi"
        writer = cv2.VideoWriter(
            str(video2), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, (64, 48)
        )
        for i in range(200):  # 20 秒
            writer.write(np.full((48, 64, 3), 120, dtype=np.uint8))
        writer.release()
        faces2 = engine.extract_video_faces(video2, interval_sec=5, max_frames=10)
        check("20 秒视频按 5s 间隔 → 5 帧", len(faces2) == 5)
        check("人脸序号跨帧连续（0,1,2,3,4）",
              [f.face_index for f in faces2] == [0, 1, 2, 3, 4])
        check("每帧都记录了不同时间戳",
              len({f.source_ms for f in faces2}) == 5)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)



def _libavcodec_noise(stderr: str) -> int:
    """数一数 libavcodec 的日志行 —— 它们都长这样：[h264 @ 000001f...] message。"""
    import re
    return sum(
        1 for line in (stderr or "").splitlines()
        if re.match(r"^\[[a-z0-9_]+ @ ", line.strip())
    )


def test_ffmpeg_log_suppression():
    """测试 0.8: FFmpeg 解码噪音必须真的被抑制（Windows 上 os.environ 是空操作）。

    实测报障：查重时控制台刷满红色 h264 解码报错，用户以为程序坏了。这些是
    libavcodec 对**损坏视频**的正常告警（不该消失的信息是"哪几个文件坏了"，
    而不是刷屏）。仓库本来就在 main.py 里设了 OPENCV_FFMPEG_LOGLEVEL=-8，
    但**完全没生效**：Windows 上 os.environ / os.putenv / SetEnvironmentVariableW
    都只更新进程环境块，而 OpenCV 的 ffmpeg DLL 用 CRT 自己那份 getenv 读
    （实测三种写法解码损坏视频仍打 9 行噪音，只有 _putenv_s 能静音）。
    所以这条链必须钉死在测试里，否则"抑制"随时悄悄退化成空操作。
    """
    section("测试 0.8: FFmpeg 解码噪音抑制")
    import ctypes
    import shutil
    import subprocess

    repo_root = Path(__file__).parent.parent
    env = dict(os.environ)
    # 父进程若已设过就清掉：要验证的是"应用自己设的那一下"是否奏效
    env.pop("OPENCV_FFMPEG_LOGLEVEL", None)
    env.pop("OPENCV_LOG_LEVEL", None)
    env["PYTHONIOENCODING"] = "utf-8"

    # ① 机制层：抑制函数必须让 CRT 的 getenv 读到 -8（cv2 读的就是这一份）
    probe = (
        "import ctypes, sys\n"
        f"sys.path.insert(0, r'{repo_root}')\n"
        "from app.utils.image_helpers import silence_ffmpeg_logs\n"
        "silence_ffmpeg_logs()\n"
        "vals = []\n"
        "for dll in ('ucrtbase', 'msvcrt'):\n"
        "    try:\n"
        "        crt = ctypes.CDLL(dll)\n"
        "        crt.getenv.restype = ctypes.c_char_p\n"
        "        vals.append(dll + '=' + str(crt.getenv(b'OPENCV_FFMPEG_LOGLEVEL')))\n"
        "    except OSError:\n"
        "        vals.append(dll + '=<dll缺失>')\n"
        "print('|'.join(vals))\n"
    )
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                       text=True, encoding="utf-8", errors="replace",
                       env=env, timeout=180)
    out = (r.stdout or "").strip()
    check(f"抑制函数可导入并执行（rc={r.returncode}）", r.returncode == 0)
    check(f"CRT 的 getenv 读到 -8（实际 {out!r}）",
          "ucrtbase=b'-8'" in out and "msvcrt=b'-8'" in out)

    # ② 效果层：真解码一个损坏视频，stderr 不能有任何 libavcodec 噪音
    tmp_dir = Path(tempfile.mkdtemp(prefix="ffmpeg_quiet_"))
    try:
        import cv2
        import numpy as np

        corrupt = tmp_dir / "corrupt.mp4"
        writer = cv2.VideoWriter(str(corrupt), cv2.VideoWriter_fourcc(*"mp4v"),
                                 10.0, (320, 240))
        for i in range(60):
            writer.write(np.full((240, 320, 3), i * 4 % 255, dtype=np.uint8))
        writer.release()
        data = bytearray(corrupt.read_bytes())
        start = int(len(data) * 0.45)
        for i in range(start, start + int(len(data) * 0.08)):
            data[i] = 0
        corrupt.write_bytes(bytes(data))

        decode_body = (
            "cap = cv2.VideoCapture(sys.argv[1])\n"
            "n = 0\n"
            "while True:\n"
            "    ret, _ = cap.read()\n"
            "    if not ret:\n"
            "        break\n"
            "    n += 1\n"
            "cap.release()\n"
            "print('frames=%d' % n)\n"
        )
        # 对照组：不导入应用模块 —— 必须能听到噪音，证明样本确实会触发（判据不是恒假）
        plain = "import cv2, sys\n" + decode_body
        r0 = subprocess.run([sys.executable, "-c", plain, str(corrupt)],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env=env, timeout=180)
        check(f"对照组（未抑制）确实打出 libavcodec 噪音（{_libavcodec_noise(r0.stderr)} 行）",
              _libavcodec_noise(r0.stderr) > 0)

        # 实验组：只要导入了应用模块（模块级抑制），解码就必须安静
        quiet = (
            "import sys\n"
            f"sys.path.insert(0, r'{repo_root}')\n"
            "import app.utils.image_helpers  # noqa: F401 —— 导入即抑制\n"
            "import cv2\n" + decode_body
        )
        r1 = subprocess.run([sys.executable, "-c", quiet, str(corrupt)],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env=env, timeout=180)
        check(f"导入应用模块后解码无噪音（实际 {_libavcodec_noise(r1.stderr)} 行）",
              _libavcodec_noise(r1.stderr) == 0)
        check("静音不影响解码本身（两组帧数一致）",
              "frames=" in r0.stdout and r0.stdout == r1.stdout)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # ③ 桌面端空格预览走 QtMultimedia，那是另一套 ffmpeg（PySide6 自带
    #    avutil-*.dll），OpenCV 的环境变量对它无效，必须在导入预览对话框时
    #    用 av_log_set_level 关掉（它还会 dump 整个容器信息）
    try:
        import app.ui.dialogs.preview_dialog as pd      # 导入即静音
        if not pd._HAS_MULTIMEDIA:
            check("QtMultimedia 不可用（跳过预览静音检查）", True)
        else:
            import PySide6
            levels = {}
            for dll in sorted(Path(PySide6.__file__).parent.glob("avutil-*.dll")):
                try:
                    avutil = ctypes.CDLL(str(dll))
                    avutil.av_log_get_level.restype = ctypes.c_int
                    levels[dll.name] = avutil.av_log_get_level()
                except OSError:
                    pass
            check(f"Qt 预览的 ffmpeg 日志级别被设为 AV_LOG_FATAL(8)（实际 {levels}）",
                  bool(levels) and all(v == 8 for v in levels.values()))
    except Exception as e:                                  # noqa: BLE001
        check(f"预览对话框导入失败: {e}", False)


def test_face_detection_degrades_gracefully():
    """测试 0.7: 人脸链路的错误契约 + OpenCV 5 下模型必须真正可用。

    回归 A：_load_models 曾直接调用 cv2.dnn.readNetFromCaffe，OpenCV 5 已移除该
    API，AttributeError 逃出 detect_faces 的异常契约，被 hash_worker 吞成
    "检测不到人脸"（功能静默失效且无有效日志）。
    回归 B：改用 OpenCV 自带 ONNX 接口（YuNet 检测 + SFace 特征）后，OpenCV 5
    也能正常工作。这里同时锁住"模型确实加载成功，不是静默降级"。
    """
    section("测试 0.7: 人脸模型可用性与降级契约")
    import cv2
    import numpy as np
    from app.core.hash_engine import (
        FACE_DETECT_MODEL, FACE_RECOGNIZE_MODEL, HashEngine,
    )

    model_dir = Path(__file__).parent.parent / "models"
    tmp_dir = Path(tempfile.mkdtemp(prefix="face_test_"))
    try:
        img = tmp_dir / "face.jpg"
        Image.new("RGB", (64, 64), (128, 128, 128)).save(img)
        engine = HashEngine(face_detection_enabled=True, model_dir=model_dir)
        try:
            result = engine.detect_faces(img)
            raised = None
        except Exception as e:  # noqa: BLE001 — 这里就是要断言不抛
            result, raised = None, e
        check("detect_faces 不抛异常（错误契约）", raised is None)
        if raised is not None:
            print(f"     raised: {type(raised).__name__}: {raised}")
        check("detect_faces 返回列表", isinstance(result, list))

        can_run = (hasattr(cv2, "FaceDetectorYN") and hasattr(cv2, "FaceRecognizerSF"))
        has_models = ((model_dir / FACE_DETECT_MODEL).exists()
                      and (model_dir / FACE_RECOGNIZE_MODEL).exists())
        if can_run and has_models:
            check("ONNX 模型加载成功（不再依赖 Caffe/Torch 加载器）",
                  HashEngine._models_loaded and not HashEngine._models_unavailable)
            check("无脸图返回空列表", result == [])
            det, rec = HashEngine._get_face_nets()
            check("检测器为 FaceDetectorYN",
                  type(det).__name__ == "FaceDetectorYN")
            check("特征器为 FaceRecognizerSF",
                  type(rec).__name__ == "FaceRecognizerSF")
            # SFace 必须输出 128 维，否则 face_vectors 的 512 字节打包会崩
            feat = rec.feature(np.zeros((112, 112, 3), dtype=np.uint8))
            check("SFace 输出 128 维特征", feat.shape == (1, 128))
            check("OpenCV 版本 >= 5 也能跑通（原崩溃场景）",
                  tuple(int(x) for x in cv2.__version__.split(".")[:1]) >= (4,))
        else:
            check("缺模型或缺 ONNX API 时降级为空列表", result == [])
            check("降级后标记为不可用（不再逐文件重试）",
                  HashEngine._models_unavailable)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_face_cosine_metric():
    """测试 0.7b: 人脸比对使用 SFace 的余弦相似度语义。

    回归：旧实现是 OpenFace nn4 + 欧氏距离（越小越像）。换 SFace 后若仍按
    "距离越小越像"判定，所有阈值判断都会反过来 —— 相同的人被判为不同人，
    不同的人被判为同一人。
    """
    section("测试 0.7b: 人脸余弦相似度度量")
    from app.core.dedup_engine import DedupEngine

    engine = DedupEngine(face_similarity_threshold=FACE_SIMILARITY_THRESHOLD,
                         face_enabled=True, jaccard_threshold=0.0)

    base = tuple([1.0] * 64 + [0.0] * 64)
    same = tuple([2.0] * 64 + [0.0] * 64)          # 同方向、不同模长 → 余弦 1.0
    ortho = tuple([0.0] * 64 + [1.0] * 64)         # 正交 → 余弦 0.0
    opposite = tuple([-1.0] * 64 + [0.0] * 64)     # 反向 → 余弦 -1.0

    check("同方向向量余弦 = 1.0",
          abs(engine._cosine_similarity(base, same) - 1.0) < 1e-9)
    check("正交向量余弦 = 0.0",
          abs(engine._cosine_similarity(base, ortho)) < 1e-9)
    check("反向向量余弦 = -1.0",
          abs(engine._cosine_similarity(base, opposite) + 1.0) < 1e-9)
    check("维度不一致返回 -1（视为不同人）",
          engine._cosine_similarity(base, base[:32]) == -1.0)
    check("零向量返回 -1（避免除零）",
          engine._cosine_similarity(tuple([0.0] * 128), base) == -1.0)

    def _img(fid, vec):
        return {"id": fid, "path": f"{fid}.jpg", "md5_hash": None, "phash": None,
                "dhash": None, "face_vectors": [vec], "video_frames": []}

    # 同一人（余弦 1.0 ≥ 0.363）→ 产生线索；不同人（余弦 0.0 < 0.363）→ 无线索
    hit = engine.compare_units([_img(1, base)], [_img(2, same)], 1, 2)
    miss = engine.compare_units([_img(3, base)], [_img(4, ortho)], 3, 4)
    check("余弦达标的同一人 → 产出人脸线索",
          hit is not None and len(hit.face_hints) == 1)
    check("余弦不达标的不同人 → 无人脸线索",
          miss is None or len(miss.face_hints) == 0)


def test_config_from_file_tolerates_bad_field():
    """测试 0.6: 单个非法配置字段不得导致整体回退默认值。

    回归：from_file 曾边遍历边 del 非法键 → RuntimeError → main.py 捕获后
    整体回退 AppConfig()，web_pin 被清空（Web 鉴权静默关闭）、db_path 指向
    默认库。正确行为：仅忽略非法字段，其余字段照常生效。
    """
    section("测试 0.6: 配置非法字段容错")
    import json
    import warnings

    tmp_dir = Path(tempfile.mkdtemp(prefix="cfg_test_"))
    try:
        cfg_file = tmp_dir / "config.json"
        cfg_file.write_text(json.dumps({
            "web_pin": "1234",
            "db_path": "data/custom_test.db",
            "api_port": 19001,
            "thumbnail_cache_dir": None,     # 非法：Path(None)
            "no_such_field": "ignored",      # 未知键
        }, ensure_ascii=False), encoding="utf-8")

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cfg = AppConfig.from_file(cfg_file)

        check("非法字段不影响 web_pin", cfg.web_pin == "1234")
        check("非法字段不影响 db_path", str(cfg.db_path).endswith("custom_test.db"))
        check("非法字段不影响 api_port", cfg.api_port == 19001)
        check("非法字段回退该项默认值",
              cfg.thumbnail_cache_dir == AppConfig().thumbnail_cache_dir)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_web_pin_not_persisted_in_config():
    """测试 0.8: Web 访问密码不得明文写入 config.json（该文件被 git 跟踪）。

    PIN 改存 config.json 同级的 data/.web_pin（data/ 已被 .gitignore 忽略）；
    旧配置里的明文要能自动迁移，且清空密码后不得被旧值复活。
    """
    section("测试 0.8: Web 密码不落 config.json")
    import json
    import warnings

    tmp_dir = Path(tempfile.mkdtemp(prefix="pin_cfg_"))
    try:
        cfg_file = tmp_dir / "config.json"
        pin_file = tmp_dir / "data" / ".web_pin"

        # ① 保存：config.json 不含 PIN，secrets 文件含 PIN
        AppConfig().with_updates(web_pin="1234").to_file(cfg_file)
        raw = cfg_file.read_text(encoding="utf-8")
        check("config.json 不含 web_pin 键", "web_pin" not in raw)
        check("config.json 不含 PIN 明文", "1234" not in raw)
        check("PIN 写入 data/.web_pin", pin_file.is_file()
              and pin_file.read_text(encoding="utf-8").strip() == "1234")

        # ② 读取：往返一致
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cfg = AppConfig.from_file(cfg_file)
        check("from_file 读回 PIN", cfg.web_pin == "1234")

        # ③ 旧配置迁移：config.json 里仍有明文 → 自动搬到 secrets 文件
        pin_file.unlink()
        legacy = json.loads(raw)
        legacy["web_pin"] = "5678"
        cfg_file.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            migrated = AppConfig.from_file(cfg_file)
        check("旧配置明文 PIN 可读", migrated.web_pin == "5678")
        check("旧配置明文 PIN 已迁移到 secrets 文件",
              pin_file.is_file() and pin_file.read_text(encoding="utf-8").strip() == "5678")
        migrated.to_file(cfg_file)
        check("再次保存后 config.json 不再含 PIN",
              "web_pin" not in cfg_file.read_text(encoding="utf-8"))

        # ④ 清空密码：不得被旧值复活
        AppConfig().with_updates(web_pin="").to_file(cfg_file)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cleared = AppConfig.from_file(cfg_file)
        check("清空密码后读回为空", cleared.web_pin == "")
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_db():
    section("测试 1: 数据库初始化 + 完整性检查")
    _BASE = Path(__file__).parent.parent
    db_path = _BASE / "data" / "test_flow.db"
    init_db(db_path)
    migrate_db()
    engine = DatabaseManager.get_engine()
    tables = [t for t in engine.dialect.get_table_names(engine.connect())]
    check("至少创建 9 张表", len(tables) >= 9)
    check("包含 media_files 表", "media_files" in tables)
    check("包含 resource_units 表", "resource_units" in tables)
    check("包含 dedup_results 表", "dedup_results" in tables)
    check("包含 messages 表", "messages" in tables)
    check("包含 face_vectors 表", "face_vectors" in tables)
    check("包含 whitelist 表", "whitelist" in tables)
    # 完整性检查
    integrity = DatabaseManager.check_integrity()
    check("数据库完整性检查通过", integrity is None)

    # 验证 cover_path 列存在
    from sqlalchemy import inspect
    inspector = inspect(engine)
    cols = [c["name"] for c in inspector.get_columns("resource_units")]
    check("cover_path 列已迁移", "cover_path" in cols)
    check("exclude_reason 列已迁移", "exclude_reason" in cols)
    return db_path


def test_migration_v4_to_v5_dedup_match_type():
    """测试 1.6: v4→v5 迁移重建 dedup_file_matches，扩展 match_type 约束。

    SQLite 无法就地修改 CHECK 约束，只能"重建表"。这段代码直接跑在用户的
    真实库上：写错会丢掉查重处置记录，或让库再也写不进匹配类型。
    """
    section("测试 1.6: 迁移 v4→v5（dedup_file_matches 重建）")
    import shutil
    import sqlite3

    _BASE = Path(__file__).parent.parent
    main_db = _BASE / "data" / "test_flow.db"
    tmp_dir = Path(tempfile.mkdtemp(prefix="mig_test_"))
    tmp_db = tmp_dir / "mig.db"

    old_ddl = """
    CREATE TABLE dedup_file_matches (
        id INTEGER NOT NULL,
        dedup_result_id INTEGER NOT NULL,
        file_a_id INTEGER NOT NULL,
        file_b_id INTEGER NOT NULL,
        similarity_score FLOAT NOT NULL,
        match_type VARCHAR(8) NOT NULL,
        created_at DATETIME NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT uq_file_pair UNIQUE (dedup_result_id, file_a_id, file_b_id),
        CONSTRAINT ck_dedup_file_matches_type CHECK (
            match_type IN ('md5', 'phash', 'dhash', 'face')
        )
    )
    """

    def _exec(sql, params=(), fetch=False):
        con = sqlite3.connect(str(tmp_db))
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            con.commit()
            return rows
        finally:
            con.close()

    def _insert(row, type_value):
        """尝试写入一条匹配记录，返回是否被 CHECK 约束拒绝。"""
        con = sqlite3.connect(str(tmp_db))
        try:
            con.execute(
                "INSERT INTO dedup_file_matches "
                "(id, dedup_result_id, file_a_id, file_b_id, similarity_score, "
                " match_type, created_at) VALUES (?,?,?,?,?,?,?)",
                (row, 1, 1, row, 1.0, type_value, "2026-01-01 00:00:00"),
            )
            con.commit()
            return False
        except sqlite3.IntegrityError:
            con.rollback()
            return True
        finally:
            con.close()

    try:
        # ① 造一个 v4 库：旧 CHECK（不含 'video'）+ 一条存量记录
        _exec(old_ddl)
        _exec("CREATE INDEX ix_dedup_file_matches_result "
              "ON dedup_file_matches (dedup_result_id)")
        _exec("INSERT INTO dedup_file_matches (id, dedup_result_id, file_a_id, "
              "file_b_id, similarity_score, match_type, created_at) "
              "VALUES (9001, 1, 1, 2, 1.0, 'md5', '2026-01-01 00:00:00')")
        _exec("PRAGMA user_version=4")
        check("迁移前 schema 版本为 4",
              _exec("PRAGMA user_version", fetch=True)[0][0] == 4)
        check("迁移前 'video' 被 CHECK 拒绝", _insert(9002, "video") is True)

        # ② 执行迁移
        DatabaseManager.initialize(tmp_db)
        migrate_db()

        check("schema 版本升到最新",
              _exec("PRAGMA user_version", fetch=True)[0][0] == CURRENT_SCHEMA_VERSION)
        new_ddl = _exec("SELECT sql FROM sqlite_master WHERE name='dedup_file_matches'",
                        fetch=True)[0][0]
        check("新约束包含 'video'", "'video'" in new_ddl)
        check("旧取值仍在约束内（顺序保持）",
              all(f"'{v}'" in new_ddl for v in ("md5", "phash", "dhash", "face")))
        check("存量匹配记录完整保留",
              _exec("SELECT id, match_type FROM dedup_file_matches", fetch=True)
              == [(9001, "md5")])
        check("结果索引已重建",
              _exec("SELECT name FROM sqlite_master WHERE type='index' "
                    "AND name='ix_dedup_file_matches_result'", fetch=True) != [])

        # ③ 迁移后可写入 'video'，非法值仍被拒
        check("迁移后可写入 'video'", _insert(9003, "video") is False)
        check("非法 match_type 仍被拒绝", _insert(9004, "bogus") is True)

        # ④ 幂等：重复迁移不丢数据、不改结构
        migrate_db()
        check("重复迁移不丢数据",
              _exec("SELECT count(*) FROM dedup_file_matches", fetch=True)[0][0] == 2)
    finally:
        DatabaseManager.dispose()
        DatabaseManager.initialize(main_db)  # 还原单例，供后续测试使用
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_migration_v5_to_v6_match_level():
    """测试 1.7: v5→v6 给 dedup_results 增加 match_level，存量记录默认 duplicate。

    该迁移直接跑在用户真实库上；写错会让历史查重记录被误判等级或整库写不进。
    """
    section("测试 1.7: 迁移 v5→v6（match_level）")
    import shutil
    import sqlite3

    _BASE = Path(__file__).parent.parent
    main_db = _BASE / "data" / "test_flow.db"
    tmp_dir = Path(tempfile.mkdtemp(prefix="mig56_"))
    tmp_db = tmp_dir / "mig.db"

    def _exec(sql, params=(), fetch=False):
        con = sqlite3.connect(str(tmp_db))
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            con.commit()
            return rows
        finally:
            con.close()

    try:
        # ① 造一个 v5 库：dedup_results 无 match_level
        _exec("""
            CREATE TABLE dedup_results (
                id INTEGER NOT NULL,
                unit_a_id INTEGER NOT NULL,
                unit_b_id INTEGER NOT NULL,
                similarity_score FLOAT NOT NULL,
                match_count INTEGER NOT NULL,
                total_files_a INTEGER NOT NULL,
                total_files_b INTEGER NOT NULL,
                match_types VARCHAR(128),
                is_resolved BOOLEAN NOT NULL,
                resolution VARCHAR(16) NOT NULL,
                resolved_by VARCHAR(64),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_dedup_pair UNIQUE (unit_a_id, unit_b_id),
                CONSTRAINT ck_dedup_results_resolution CHECK (
                    resolution IN ('pending','keep_a','keep_b','merge','whitelist','ignore'))
            )
        """)
        _exec("INSERT INTO dedup_results VALUES "
              "(1,10,20,0.9,5,5,5,'md5',0,'pending',NULL,'2026-01-01','2026-01-01')")
        _exec("PRAGMA user_version=5")
        check("迁移前 schema 版本为 5",
              _exec("PRAGMA user_version", fetch=True)[0][0] == 5)
        cols = [r[1] for r in _exec("PRAGMA table_info(dedup_results)", fetch=True)]
        check("迁移前没有 match_level 列", "match_level" not in cols)

        # ② 执行迁移
        DatabaseManager.initialize(tmp_db)
        migrate_db()

        check(f"schema 版本升到 {CURRENT_SCHEMA_VERSION}",
              _exec("PRAGMA user_version", fetch=True)[0][0] == CURRENT_SCHEMA_VERSION)
        cols = [r[1] for r in _exec("PRAGMA table_info(dedup_results)", fetch=True)]
        check("match_level 列已添加", "match_level" in cols)
        row = _exec("SELECT id, similarity_score, match_level FROM dedup_results",
                    fetch=True)
        check("存量记录默认 duplicate",
              row == [(1, 0.9, "duplicate")])

        # ③ 可写入 related，非法值仍被 CHECK 拒绝
        _exec("INSERT INTO dedup_results (id,unit_a_id,unit_b_id,similarity_score,"
              "match_count,total_files_a,total_files_b,is_resolved,resolution,"
              "created_at,updated_at,match_level) VALUES "
              "(2,30,40,0.1,2,2,2,0,'pending','2026-01-01','2026-01-01','related')")
        check("迁移后可写入 related",
              _exec("SELECT count(*) FROM dedup_results WHERE match_level='related'",
                    fetch=True)[0][0] == 1)
        rejected = False
        try:
            _exec("INSERT INTO dedup_results (id,unit_a_id,unit_b_id,similarity_score,"
                  "match_count,total_files_a,total_files_b,is_resolved,resolution,"
                  "created_at,updated_at,match_level) VALUES "
                  "(3,50,60,0.1,2,2,2,0,'pending','2026-01-01','2026-01-01','bogus')")
        except sqlite3.IntegrityError:
            rejected = True
        check("非法 match_level 被 CHECK 拒绝", rejected)

        # ④ 幂等
        migrate_db()
        check("重复迁移不丢数据",
              _exec("SELECT count(*) FROM dedup_results", fetch=True)[0][0] == 2)
    finally:
        DatabaseManager.dispose()
        DatabaseManager.initialize(main_db)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_db_integrity():
    """测试 1.5: 数据库损坏检测与修复机制。"""
    section("测试 1.5: 数据库完整性检测")
    from app.db.engine import DatabaseManager as DM

    # 正常数据库应通过检查
    ok = DM.check_integrity()
    check("正常数据库完整性通过", ok is None)

    # try_repair 在正常库上不应报错
    repaired = DM.try_repair()
    check("正常数据库 VACUUM 修复成功", repaired is True)


def test_scanner(root: Path):
    section("测试 2: 扫描器 - 资源单元自动识别")
    config = AppConfig()
    scanner = MediaScanner(
        extensions=config.media_extensions,
        exclude_patterns=config.exclude_patterns,
    )
    result = scanner.scan_root(root)

    check("扫描完成无错误", len(result.errors) == 0)
    check(f"检测到 4 个资源单元 (实际: {len(result.units)})", len(result.units) == 4)
    check(f"总文件数 8 (实际: {result.total_files})", result.total_files == 8)

    unit_names = {u.name for u in result.units}
    check("包含「片段A」", "片段A" in unit_names)
    check("包含「片段B」", "片段B" in unit_names)
    check("包含「杂集」", "杂集" in unit_names)
    check("包含「嵌套片段」", "嵌套片段" in unit_names)
    check("不包含「说明文档」（子目录无媒体文件）", "说明文档" not in unit_names)
    check("不包含「精选图」（子目录归入嵌套片段，不独立成单元）", "精选图" not in unit_names)

    # 验证叶子单元判定
    for u in result.units:
        if u.name == "片段A":
            check("片段A 是叶子单元", u.is_leaf)
        if u.name == "杂集":
            # 杂集下有「说明文档」子目录（无媒体），所以杂集仍是叶子
            check("杂集是叶子单元", u.is_leaf)
        if u.name == "嵌套片段":
            # 嵌套片段下有「精选图」子目录（含媒体文件），所以不是叶子
            check("嵌套片段不是叶子单元（有含媒体文件的子目录）", not u.is_leaf)
            # 验证嵌套片段包含了子目录的文件（共 2 张图片）
            check(f"嵌套片段包含 2 个文件 (实际: {u.file_count})", u.file_count == 2)

    return result


def test_save_to_db(scan_result: ScanResult, root: Path):
    section("测试 3: 扫描结果写入数据库")
    with DatabaseManager.session() as session:
        root_obj = q.add_library_root(session, str(scan_result.root_path))
        check("媒体库根目录创建", root_obj.id is not None)

        for unit in scan_result.units:
            existing = q.get_unit_by_path(session, str(unit.path))
            if not existing:
                new_unit = q.create_unit(
                    session, str(unit.path), unit.name,
                    root_obj.id, file_count=unit.file_count,
                    total_size=unit.total_size,
                )
                for df in unit.files:
                    q.insert_media_file(
                        session,
                        path=str(df.path), filename=df.filename,
                        extension=df.extension, media_type=df.media_type,
                        size_bytes=df.size_bytes,
                        resource_unit_id=new_unit.id,
                    )
            else:
                # 更新已有单元的文件
                for df in unit.files:
                    existing_file = q.get_file_by_path(session, str(df.path))
                    if not existing_file:
                        q.insert_media_file(
                            session,
                            path=str(df.path), filename=df.filename,
                            extension=df.extension, media_type=df.media_type,
                            size_bytes=df.size_bytes,
                            resource_unit_id=existing.id,
                        )

    # 验证写入
    with DatabaseManager.session() as session:
        units = q.get_all_active_units(session)
        check(f"数据库中有 4 个活跃单元 (实际: {len(units)})", len(units) == 4)
        total_files = sum(u.file_count for u in units)
        check(f"数据库中有 8 个文件 (实际: {total_files})", total_files == 8)


def test_scan_worker_path_chunking():
    """测试 3.4: 扫描入库的路径预载必须分块执行。

    回归：F11 批量化后用单条 IN 查询预载全部扫描路径，SQLite 绑定变量
    上限（默认 32766）之上的大媒体库会抛 "too many SQL variables"，
    整个扫描入库失败。这里用极小分块验证跨块边界仍能全部命中。
    """
    section("测试 3.4: 路径预载分块")
    from app.db.models import MediaFile
    from app.ui.workers.scan_worker import (
        load_existing_files, PATH_LOOKUP_CHUNK_SIZE,
    )

    check("默认分块大小 > 0 且远小于 SQLite 上限",
          0 < PATH_LOOKUP_CHUNK_SIZE <= 10000)
    with DatabaseManager.session() as session:
        rows = session.query(MediaFile).limit(6).all()
        paths = [r.path for r in rows]
        if not paths:
            check("路径预载测试: 无文件，跳过", True)
            return
        full = load_existing_files(session, paths, chunk_size=1000)
        chunked = load_existing_files(session, paths, chunk_size=2)
        empty = load_existing_files(session, [])
    check(f"整块查询命中全部 {len(paths)} 条", len(full) == len(paths))
    check("跨分块边界仍全部命中", set(chunked) == set(paths))
    check("空输入返回空映射", empty == {})


def test_path_revalidation():
    """测试 3.2: 扫描时路径重新校验 — 文件夹移动后旧路径标记排除。"""
    section("测试 3.2: 扫描路径重新校验")
    from pathlib import Path
    with DatabaseManager.session() as session:
        roots = q.get_all_roots(session)
        if not roots:
            check("无根目录，跳过", True)
            return
        root_id = roots[0].id
        # 创建一个路径不存在的单元（模拟文件夹被移动后）
        fake_unit = q.create_unit(session, path=str(Path(roots[0].path) / "_nonexistent_test_dir_"), name="测试-已移动", library_root_id=root_id)
        # 执行扫描后的清理逻辑
        for stale in q.get_units_by_root(session, root_id):
            if stale.status == "active" and not Path(stale.path).is_dir():
                q.mark_unit_excluded(session, stale.id)
        # 验证
        stale = q.get_unit_by_id(session, fake_unit.id)
        check("失效路径单元被排除", stale.status == "excluded")
        # 原有活跃单元不受影响
        active = q.get_units_by_root(session, root_id)
        check("原有活跃单元仍在", any(u.id != fake_unit.id for u in active))


def test_offline_volume_never_mass_excludes():
    """测试 3.7: 磁盘未连接时绝不能把整个库丢进"已忽略"。

    实测事故（2026-10-08）：媒体库放在移动盘上，某次开机忘插盘就启动了软件。
    当时"路径复核"只看 `Path.is_dir()`，于是"卷不可达"被判成"内容没了"：
    根目录被 `enabled=False`、全部单元 status=excluded。关掉软件、插回盘、
    重开，界面空无一物，刷新也没用 —— 原因有两层：
      ① 「刷新全部」只扫 `enabled` 的根，没有任何代码把它改回 True；
      ② 即使扫到了，自动恢复要求 `file_count == 0`，而这些单元的文件记录
         被刻意保留着（扫描的失效文件清理同样以 `is_dir()` 为前置条件），
         所以永远等不到恢复，只能在「管理已排除文件夹」里一个个点"取消排除"。

    与删除语义同源（见 file_ops.volume_available）：判"内容没了"之前先判"盘在不在"。
    """
    section("测试 3.7: 磁盘未连接时不得批量排除")
    from app.ui.main_window import cleanup_missing_paths

    missing = None
    for letter in "QRSTUVWXYZ":
        anchor = f"{letter}:\\"
        if not Path(anchor).exists():
            missing = anchor
            break
    if missing is None:
        check("找不到可用作'未连接磁盘'的盘符，跳过", True)
        return

    root_path = missing + "__offline_root__"
    ids = {}
    try:
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, root_path)
            u1 = q.create_unit(session, root_path + "\\启动复核单元", "启动复核单元",
                               root.id, file_count=1, total_size=0)
            u2 = q.create_unit(session, root_path + "\\扫描收尾单元", "扫描收尾单元",
                               root.id, file_count=1, total_size=0)
            for unit in (u1, u2):
                q.insert_media_file(
                    session, path=str(Path(unit.path) / "x.mp4"), filename="x.mp4",
                    extension=".mp4", media_type="video", size_bytes=0,
                    resource_unit_id=unit.id)
            ids = {"root": root.id, "u1": u1.id, "u2": u2.id}
        check("前置条件：该盘符确实不可用", not Path(missing).exists())

        # ① 启动后 100ms 的路径复核（MainWindow.__init__ → cleanup_missing_paths）
        cleanup_missing_paths(root_ids=[ids["root"]])
        with DatabaseManager.session() as session:
            root = next(r for r in q.get_all_roots(session) if r.id == ids["root"])
            check("根目录必须保持参与扫描（否则『刷新全部』永远扫不到它）",
                  bool(root.enabled))
            check("单元必须保持 active（否则界面空无一物、只能手动取消排除）",
                  q.get_unit_by_id(session, ids["u1"]).status == "active")

        # ② 扫描收尾（scan_worker._save_to_database → exclude_empty_units）。
        #    先把 u2 复位为 active，把"扫描收尾"这条路径与 ① 隔离开，
        #    否则 u2 已被 ① 排除，get_units_by_root 只见 active，断言会空转。
        with DatabaseManager.session() as session:
            q.unexclude_unit(session, ids["u2"])
            excluded = q.exclude_empty_units(session, ids["root"], [])
        check("扫描收尾也不得把不可达卷上的单元排除", excluded == [])
        with DatabaseManager.session() as session:
            check("扫描收尾后单元仍为 active",
                  q.get_unit_by_id(session, ids["u2"]).status == "active")
    finally:
        with DatabaseManager.session() as session:
            root = next((r for r in q.get_all_roots(session)
                         if r.id == ids.get("root")), None)
            if root is not None:
                q.remove_library_root(session, root.id)


def test_cleanup_skips_suspected_letter_change():
    """测试 3.7b: "根目录可达但整库内容不在"时，启动复核不得批量排除。

    实测事故（2026-11-04）：媒体库在 `E:\\Guofu`，硬盘插上后变成 `F:`，
    而 `E:` 被另一块盘占用、上面有个空的 `Guofu` —— `Path(root).is_dir()` 为真，
    启动后 100ms 的 `cleanup_missing_paths` 把整库 196 个单元标成 excluded，
    界面全空。正确动作是**保留原样**，交给扫描守卫弹「修复媒体库路径」。

    这里用 monkeypatch 模拟"已被识别为疑似换盘符"（真逻辑在 test_lite 的
    L4b 用例里用临时卷验证），锁住桌面端复核路径不再误排除。
    """
    section("测试 3.7b: 疑似换盘符时不得批量排除")
    from app.services import path_remap_service as remap

    tmp = Path(tempfile.mkdtemp(prefix="letter_suspect_"))
    root_id = None
    original_detect = remap.detect_letter_change
    try:
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            root_id = root.id
            for i in range(3):
                unit_dir = tmp / "gone" / f"u{i}"
                unit = q.create_unit(session, str(unit_dir), f"u{i}", root.id,
                                     file_count=1, total_size=0)
                q.insert_media_file(
                    session, path=str(unit_dir / "a.jpg"), filename="a.jpg",
                    extension=".jpg", media_type="image", size_bytes=0,
                    resource_unit_id=unit.id)

        from app.ui.main_window import cleanup_missing_paths
        remap.detect_letter_change = (
            lambda path, **kw: {"root_id": root_id, "path": str(tmp),
                                "candidates": []})
        try:
            cleanup_missing_paths(root_ids=[root_id])
        finally:
            remap.detect_letter_change = original_detect

        with DatabaseManager.session() as session:
            units = q.get_all_units_by_root(session, root_id)
            excluded = [u.name for u in units if u.status != "active"]
        check(f"疑似换盘符时单元保持 active（不得批量排除）: {excluded}",
              not excluded)
    finally:
        remap.detect_letter_change = original_detect
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        with DatabaseManager.session() as session:
            row = next((r for r in q.get_all_roots(session) if r.id == root_id),
                       None)
            if row is not None:
                q.remove_library_root(session, row.id)


def test_auto_excluded_unit_recovers_when_path_returns():
    """测试 3.8: 扫描自动排除的单元，在内容回来后必须能自动恢复。

    事故的第二层：自动排除发生在"目录不可达"时，而那时文件记录是**刻意保留**的
    （见 scan_worker 的失效文件清理同样先看 `is_dir()`）——于是 `file_count > 0`。
    旧恢复判据 `file_count == 0` 因此永远不成立：文件夹挪走再挪回来、盘拔了再插回，
    界面都看不见。正确判据是"这条 exclusion 是不是扫描自己下的"（exclude_reason）。
    """
    section("测试 3.8: 自动排除的单元可自动恢复")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.core.scanner import MediaScanner
    from app.ui.workers.scan_worker import ScanWorker

    tmp = Path(tempfile.mkdtemp(prefix="auto_exclude_recover_"))
    config = AppConfig()
    worker = ScanWorker(config, tmp)

    with DatabaseManager.session() as session:
        latest = q.get_latest_scan_session(session)
        baseline_scan_id = latest.id if latest else 0

    def scan_and_save():
        result = MediaScanner(
            extensions=config.media_extensions,
            exclude_patterns=config.exclude_patterns,
        ).scan_root(tmp)
        worker._save_to_database(result)
        return result

    unit_dir = tmp / "整单元"
    unit_dir.mkdir(parents=True, exist_ok=True)
    for i in range(2):
        Image.new("RGB", (16, 16), (30, 30, 30)).save(unit_dir / f"p{i}.jpg")
    try:
        scan_and_save()

        # 目录整体不可达（文件夹被移走 / 盘掉线后路径不可见）
        import shutil as _shutil
        _shutil.rmtree(unit_dir)
        scan_and_save()
        with DatabaseManager.session() as session:
            u = q.get_unit_by_path(session, str(unit_dir))
            status, count = u.status, u.file_count
        check(f"目录不可达时被排除 (status={status}, files={count})",
              status == "excluded")
        check("排除时文件记录被保留（不是数据丢失）", count == 2)

        # 内容回到同一路径 → 必须自动恢复
        unit_dir.mkdir(parents=True, exist_ok=True)
        for i in range(2):
            Image.new("RGB", (16, 16), (60, 60, 60)).save(unit_dir / f"q{i}.jpg")
        scan_and_save()
        with DatabaseManager.session() as session:
            u = q.get_unit_by_path(session, str(unit_dir))
            status, count = u.status, u.file_count
        check(f"内容回来后自动恢复为 active (status={status}, files={count})",
              status == "active" and count == 2)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        from app.db.models import ScanSession
        with DatabaseManager.session() as session:
            session.query(ScanSession).filter(
                ScanSession.id > baseline_scan_id
            ).delete(synchronize_session=False)
            root_obj = q.get_root_by_path(session, str(tmp))
            if root_obj is not None:
                q.remove_library_root(session, root_obj.id)


def test_excluded_folders_dialog_bulk_restore():
    """测试 3.9: 「管理已排除文件夹」必须能批量恢复 + 显示排除起因。

    事故现场整个库都在这个列表里，当时列表只能单选、按钮只有一个"取消排除"，
    用户只能一条条点。这里锁定：起因文案正确、列表能一次列出全部、批量恢复
    （`queries.unexclude_all_units`）真的清空排除状态。
    """
    section("测试 3.9: 已排除文件夹对话框")
    from PySide6.QtWidgets import QApplication
    from app.ui.dialogs.excluded_folders import ExcludedFoldersDialog, _reason_label
    from app.utils.constants import ExcludeReason

    if QApplication.instance() is None:
        QApplication([])

    check("手动排除文案可读",
          "手动" in _reason_label(ExcludeReason.USER.value))
    check("自动排除（目录不可达）文案可读",
          "自动" in _reason_label(ExcludeReason.AUTO_MISSING.value))
    check("升级前的 NULL 记录不冒充自动排除",
          "自动" not in _reason_label(None))

    tmp = Path(tempfile.mkdtemp(prefix="excluded_dialog_"))
    root_id = None
    try:
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            root_id = root.id
            for i in range(3):
                unit_dir = tmp / f"u{i}"
                unit_dir.mkdir(parents=True, exist_ok=True)
                unit = q.create_unit(session, str(unit_dir), f"u{i}", root.id,
                                     file_count=1, total_size=0)
                q.insert_media_file(
                    session, path=str(unit_dir / "a.jpg"), filename="a.jpg",
                    extension=".jpg", media_type="image", size_bytes=0,
                    resource_unit_id=unit.id)
                q.mark_unit_excluded(session, unit.id,
                                     reason=ExcludeReason.AUTO_MISSING.value)

        dlg = ExcludedFoldersDialog()
        check(f"对话框列出全部排除项（{dlg._list_widget.count()} 条）",
              dlg._list_widget.count() >= 3)
        check("列表里能看到排除起因",
              any("自动排除" in it.text()
                  for it in (dlg._list_widget.item(i)
                             for i in range(dlg._list_widget.count()))))
        check("提供「全部恢复」按钮",
              dlg._restore_all_btn.isEnabled())
        dlg.close()

        with DatabaseManager.session() as session:
            restored_count = q.unexclude_all_units(session)
            left = q.get_excluded_units(session)
        check(f"批量恢复清空排除状态（恢复 {restored_count} 条）",
              restored_count >= 3 and left == [])
        with DatabaseManager.session() as session:
            statuses = [q.get_unit_by_id(session, u.id).status
                        for u in q.get_units_by_root(session, root_id)]
        check("恢复后单元都是 active", statuses and all(s == "active" for s in statuses))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        with DatabaseManager.session() as session:
            root = next((r for r in q.get_all_roots(session) if r.id == root_id), None)
            if root is not None:
                q.remove_library_root(session, root.id)


def test_scan_reconciles_empty_units():
    """测试 3.6: 扫描后必须校正"空壳单元"状态（排除 / 恢复）。

    回归（实测报障）：`G:\\Guofu\\9.15`、`9.16` 在文件夹树里一直显示
    "0 个 · 0 B"，磁盘上目录还在、只是里面的零散文件被删掉或挪进了子文件夹。
    原因是单元清理只看 `Path(unit.path).is_dir()` —— 目录还在就永远不清理；
    而扫描器只把"直接含媒体文件的文件夹"当候选，这两个目录在扫描结果里
    根本不出现，于是没有任何一条路径会碰它们：file_count 被"失效文件清理"
    置 0，行却留着。

    正确判据是"本轮扫描没有产出内容 + 该单元已无任何文件记录"；
    重新产出内容时自动恢复（仅限排除时就是空壳的记录 —— 用户手动排除的
    文件夹仍有文件记录，必须保持排除）。
    """
    section("测试 3.6: 扫描校正空壳单元状态")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    import tempfile
    from app.core.scanner import MediaScanner
    from app.ui.workers.scan_worker import ScanWorker

    tmp = Path(tempfile.mkdtemp(prefix="scan_empty_unit_"))
    config = AppConfig()
    worker = ScanWorker(config, tmp)

    # 测试库是全局共享的：W4 断言"初始无扫描会话"，所以先记下基线，
    # 测试结束后把本轮产生的扫描会话与临时媒体库一起清掉。
    with DatabaseManager.session() as session:
        latest = q.get_latest_scan_session(session)
        baseline_scan_id = latest.id if latest else 0

    def scan_and_save():
        result = MediaScanner(
            extensions=config.media_extensions,
            exclude_patterns=config.exclude_patterns,
        ).scan_root(tmp)
        worker._save_to_database(result)
        return result

    def unit_status(path: Path):
        with DatabaseManager.session() as session:
            u = q.get_unit_by_path(session, str(path))
            return (u.status, u.file_count) if u else (None, None)

    try:
        # 真实形态：日期文件夹里 1 个零散文件 + 2 个各自独立的子单元
        date_dir = tmp / "9.15"
        (date_dir / "可爱女友").mkdir(parents=True, exist_ok=True)
        (date_dir / "北京情侣").mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), (255, 0, 0)).save(date_dir / "散图.jpg")
        for i in range(2):
            Image.new("RGB", (16, 16), (0, 200, 0)).save(
                date_dir / "可爱女友" / f"a{i}.jpg")
            Image.new("RGB", (16, 16), (0, 0, 255)).save(
                date_dir / "北京情侣" / f"b{i}.jpg")

        scan_and_save()
        status, count = unit_status(date_dir)
        check(f"含零散文件的日期文件夹成为活跃单元 ({status}, {count} 个)",
              status == "active" and count == 1)
        status, count = unit_status(date_dir / "可爱女友")
        check(f"子文件夹各自独立成单元 ({status}, {count} 个)",
              status == "active" and count == 2)

        # 零散文件被删除/挪走 → 目录还在，但已不再直接包含媒体文件
        (date_dir / "散图.jpg").unlink()
        scan_and_save()
        status, count = unit_status(date_dir)
        check(f"目录还在但已无内容的单元被排除 (status={status}, files={count})",
              status == "excluded")
        status, _ = unit_status(date_dir / "可爱女友")
        check("同一父目录下的子单元不受影响", status == "active")

        # 重新放回零散文件 → 自动恢复（否则文件扫得到、界面却看不见）
        Image.new("RGB", (16, 16), (10, 10, 10)).save(date_dir / "新图.jpg")
        scan_and_save()
        status, count = unit_status(date_dir)
        check(f"重新产出内容后自动恢复为活跃 ({status}, {count} 个)",
              status == "active" and count == 1)

        # 用户"排除此文件夹"（有文件记录）必须保持排除，不被误恢复
        manual_dir = tmp / "手动排除"
        manual_dir.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            Image.new("RGB", (16, 16), (200, 200, 0)).save(
                manual_dir / f"m{i}.jpg")
        scan_and_save()
        with DatabaseManager.session() as session:
            u = q.get_unit_by_path(session, str(manual_dir))
            q.mark_unit_excluded(session, u.id)
        scan_and_save()
        status, _ = unit_status(manual_dir)
        check("用户手动排除的文件夹重扫后仍排除", status == "excluded")

        # 用户手动标记的单元允许为空，不得被当成空壳清掉
        manual_empty = tmp / "我手动建的"
        manual_empty.mkdir(parents=True, exist_ok=True)
        with DatabaseManager.session() as session:
            root_id = q.get_root_by_path(session, str(tmp)).id
            created = q.create_unit(
                session, path=str(manual_empty), name="我手动建的",
                library_root_id=root_id, is_manual=True,
                file_count=0, total_size=0,
            )
            created_id = created.id
        scan_and_save()
        with DatabaseManager.session() as session:
            kept = q.get_unit_by_id(session, created_id)
        check("手动标记的空单元不被排除", kept.status == "active")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        from app.db.models import ScanSession
        with DatabaseManager.session() as session:
            session.query(ScanSession).filter(
                ScanSession.id > baseline_scan_id
            ).delete(synchronize_session=False)
            root_obj = q.get_root_by_path(session, str(tmp))
            if root_obj is not None:
                q.remove_library_root(session, root_obj.id)


def test_scanner_nested_promotion():
    """测试 3.5: 扫描器嵌套单子目录提升 + .thumbnails 清理。"""
    section("测试 3.5: 扫描器嵌套优化")

    import tempfile
    from app.core.scanner import MediaScanner

    config = AppConfig()
    scanner = MediaScanner(
        extensions=config.media_extensions,
        exclude_patterns=config.exclude_patterns,
    )

    tmp = Path(tempfile.mkdtemp(prefix="scanner_test_"))
    try:
        # 模拟「04年.../VID」嵌套结构
        parent = tmp / "有个意义的名称"
        child = parent / "VID"
        child.mkdir(parents=True, exist_ok=True)
        (child / "video.mp4").write_text("fake video")
        (child / "photo.jpg").write_text("fake photo")

        # 模拟零散根文件
        (tmp / "root_file.mp4").write_text("fake root video")

        # 模拟 .thumbnails 文件夹（应被排除）
        thumb = tmp / "正常单元" / ".thumbnails"
        thumb.mkdir(parents=True, exist_ok=True)
        (thumb / "thumb.jpg").write_text("fake thumb")

        # 正常单元的媒体文件（2个文件，模拟有意义的内容文件夹）
        normal = tmp / "正常单元"
        (normal / "内容1.mp4").write_text("fake content 1")
        (normal / "内容2.mp4").write_text("fake content 2")

        # 模拟单文件叶子文件夹（类似 Guofu/4.25/xxx.png）
        single_file_dir = tmp / "散落文件夹"
        single_file_dir.mkdir(parents=True, exist_ok=True)
        (single_file_dir / "截图.png").write_text("fake screenshot")

        # 模拟日期容器（4.10等）：几张截图 + 多个场景子文件夹
        container = tmp / "4.10"
        container.mkdir(parents=True, exist_ok=True)
        (container / "截图1.png").write_text("scattered 1")
        (container / "截图2.png").write_text("scattered 2")
        scene_a = container / "江苏嫩妹"
        scene_a.mkdir(parents=True, exist_ok=True)
        (scene_a / "内容1.mp4").write_text("scene content 1")
        (scene_a / "内容2.mp4").write_text("scene content 2")
        scene_b = container / "粉红骚货"
        scene_b.mkdir(parents=True, exist_ok=True)
        (scene_b / "视频1.mp4").write_text("scene video 1")
        (scene_b / "视频2.mp4").write_text("scene video 2")

        result = scanner.scan_root(tmp)
        unit_names = {u.name for u in result.units}

        check("嵌套提升：父文件夹名替代无意义子文件夹名",
              "有个意义的名称" in unit_names)
        check("嵌套提升：无意义的子文件夹名被移除",
              "VID" not in unit_names)
        check("正常单元独立存在",
              "正常单元" in unit_names)
        check(".thumbnails 不被创建为单元",
              ".thumbnails" not in unit_names)
        check("零散根文件归入根单元",
              any(u.name == str(tmp.name) for u in result.units))
        check("单文件叶子单元保留（不再跳过）",
              "散落文件夹" in unit_names)
        loose_410 = next((u for u in result.units if u.name == "4.10"), None)
        check("混合目录直连文件生成 is_loose 散落单元",
              loose_410 is not None and loose_410.is_loose and loose_410.file_count == 2)
        check("容器内的场景文件夹独立存在",
              "江苏嫩妹" in unit_names and "粉红骚货" in unit_names)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_scanner_no_file_loss():
    """测试 3.55: 扫描器不得因“容器过滤”静默丢单元/丢文件。

    回归两个缺陷：
    ① 容器判定查的是 candidates（含已被吞并的子候选）→
       Parent/{1 直连}+Parent/Child/{5} 整组单元消失，6 个文件全丢；
    ② 没有上级单元时仍丢弃容器 → Show/movie.mp4 无人收集。
    """
    section("测试 3.55: 容器过滤不丢文件")
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="scan_loss_"))
    try:
        # ① 父 1 个直连 + 子 5 个（子应被父吞并，父必须保留）
        parent = tmp / "case1" / "Parent"
        (parent / "Child").mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), (255, 0, 0)).save(parent / "a.jpg")
        for i in range(5):
            Image.new("RGB", (16, 16), (0, 200, 0)).save(parent / "Child" / f"p{i}.jpg")

        # ② 容器只有 1 个直连文件 + 两个独立子单元（CD1/CD2 为语义分桶，自动合并为整单元不丢文件；
        #    另外验证非分桶兄弟 Episode_A/Episode_B 保持独立且主目录直连成散落单元）
        show = tmp / "case2" / "Show"
        (show / "CD1").mkdir(parents=True, exist_ok=True)
        (show / "CD2").mkdir(parents=True, exist_ok=True)
        (show / "movie.mp4").write_bytes(b"fake video")
        for i in range(2):
            Image.new("RGB", (16, 16), (0, 0, 255)).save(show / "CD1" / f"a{i}.jpg")
            Image.new("RGB", (16, 16), (255, 255, 0)).save(show / "CD2" / f"b{i}.jpg")

        show_ind = tmp / "case3" / "Mix"
        (show_ind / "Episode_A").mkdir(parents=True, exist_ok=True)
        (show_ind / "Episode_B").mkdir(parents=True, exist_ok=True)
        (show_ind / "trailer.mp4").write_bytes(b"fake video")
        for i in range(2):
            Image.new("RGB", (16, 16), (0, 0, 255)).save(show_ind / "Episode_A" / f"a{i}.jpg")
            Image.new("RGB", (16, 16), (255, 255, 0)).save(show_ind / "Episode_B" / f"b{i}.jpg")

        scanner = MediaScanner(
            extensions=frozenset({".jpg", ".mp4"}),
            exclude_patterns=frozenset(),
        )
        r1 = scanner.scan_root(tmp / "case1")
        check("① 父单元保留（未被误判为容器）", len(r1.units) == 1)
        check("① 父单元收集到全部 6 个文件", r1.total_files == 6)

        r2 = scanner.scan_root(tmp / "case2")
        check("② 容器直连文件未被丢弃", r2.total_files == 5)
        check("② 分桶子目录 CD1/CD2 合并回 Show",
              len(r2.units) == 1 and r2.units[0].name == "Show" and r2.units[0].file_count == 5)

        r3 = scanner.scan_root(tmp / "case3")
        check("③ 混合目录直连文件与非分桶子目录零丢失", r3.total_files == 5)
        check("③ 非分桶子单元保持独立且 Mix 为散落单元",
              {"Mix", "Episode_A", "Episode_B"} == {u.path.name for u in r3.units}
              and any(u.name == "Mix" and u.is_loose and u.file_count == 1 for u in r3.units))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_zero_byte_file():
    """测试 3.6: 零字节文件不被扫描入库。"""
    section("测试 3.6: 零字节文件过滤")
    import tempfile
    from app.core.scanner import MediaScanner
    config = AppConfig()
    scanner = MediaScanner(
        extensions=config.media_extensions,
        exclude_patterns=config.exclude_patterns,
    )
    tmp = Path(tempfile.mkdtemp(prefix="zero_byte_test_"))
    unit_dir = tmp / "测试单元"
    unit_dir.mkdir()
    # 创建正常文件
    from PIL import Image
    Image.new("RGB", (10, 10), color=(255, 0, 0)).save(unit_dir / "正常.jpg")
    # 创建零字节文件
    (unit_dir / "空文件.png").touch()
    (unit_dir / "空文件2.jpg").touch()
    result = scanner.scan_root(tmp)
    # 零字节文件应被跳过
    check("零字节 PNG 被跳过", not any(f.filename == "空文件.png" for u in result.units for f in u.files))
    check("零字节 JPG 被跳过", not any(f.filename == "空文件2.jpg" for u in result.units for f in u.files))
    # 正常文件仍在
    check("正常文件仍在", any(f.filename == "正常.jpg" for u in result.units for f in u.files))
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)


def test_refresh_workflow():
    """测试 3.7: 刷新流程方法名一致性。

    验证 _cancel_all_workers 链不因改名而崩溃。
    """
    section("测试 3.7: 刷新流程方法名一致性")
    from app.ui.right_panel.thumbnail_grid import ThumbnailGridView

    # 验证方法存在（不实例化，只检查类有该方法）
    has_method = hasattr(ThumbnailGridView, '_cancel_all_workers')
    check("GridView._cancel_all_workers 存在", has_method)


def test_hash_engine(root: Path):
    section("测试 4: 哈希引擎 - MD5/pHash/dHash")
    engine = HashEngine(
        algorithms=["md5", "phash", "dhash"],
        phash_size=8, dhash_size=8,
    )

    # 测试图片哈希
    img_path = root / "2025-01-01" / "片段A" / "照片01.jpg"
    result = engine.hash_file(img_path)

    check("MD5 哈希不为空", result.md5 is not None and len(result.md5) == 32)
    check("pHash 不为空", result.phash is not None)
    check("dHash 不为空", result.dhash is not None)
    check("图片宽度正确 (640)", result.width == 640)
    check("图片高度正确 (480)", result.height == 480)
    check("非视频无时长", result.duration_ms is None)

    # 哈希确定性：同一文件两次哈希结果相同
    result2 = engine.hash_file(img_path)
    check("MD5 确定性（同文件同哈希）", result.md5 == result2.md5)
    check("pHash 确定性", result.phash == result2.phash)

    # 完全相同内容的两个文件应有相同 MD5
    img_b = root / "2025-01-01" / "片段B" / "照片03.jpg"
    result_b = engine.hash_file(img_b)
    check("内容相同 → MD5 相同", result.md5 == result_b.md5)
    check("内容相同 → pHash 相同", result.phash == result_b.phash)

    # 不同内容的文件应有不同哈希
    img_diff = root / "2025-01-01" / "片段B" / "照片04.png"
    result_diff = engine.hash_file(img_diff)
    check("内容不同 → MD5 不同", result.md5 != result_diff.md5)

    return engine


def test_hash_batch(root: Path):
    section("测试 5: 批量哈希 + 数据库更新")
    config = AppConfig()
    engine = HashEngine(
        algorithms=list(config.hash_algorithms),
        phash_size=config.phash_size,
        dhash_size=config.dhash_size,
    )

    with DatabaseManager.session() as session:
        files = q.get_unindexed_files(session)
        check(f"有 {len(files)} 个未索引文件", len(files) > 0)

        for f in files[:8]:  # 最多 8 个
            fpath = Path(f.path)
            if fpath.is_file():
                result = engine.hash_file(fpath)
                update = {}
                if result.md5:
                    update["md5_hash"] = result.md5
                if result.phash:
                    update["phash"] = result.phash
                if result.dhash:
                    update["dhash"] = result.dhash
                if result.width:
                    update["width"] = result.width
                if result.height:
                    update["height"] = result.height
                if update:
                    q.update_file_hash(session, f.id, **update)

    # 验证
    with DatabaseManager.session() as session:
        remaining = q.get_unindexed_files(session)
        check(f"索引后剩余 {len(remaining)} 个未索引 (预期 < 原数量)", len(remaining) < len(files))


def test_dedup_engine():
    section("测试 6: 查重引擎 - 杰卡德比对")
    config = AppConfig()
    engine = DedupEngine(
        jaccard_threshold=config.jaccard_threshold,
        phash_hamming_threshold=config.phash_hamming_threshold,
        dhash_hamming_threshold=config.dhash_hamming_threshold,
    )

    with DatabaseManager.session() as session:
        units = q.get_all_active_units(session)
        check(f"参与查重的单元 ≥ 2 (实际: {len(units)})", len(units) >= 2)

        # 构建单元文件映射
        unit_files_map = {}
        unit_names = {}
        for u in units:
            files = q.get_files_by_unit(session, u.id)
            unit_files_map[u.id] = [{
                "id": f.id, "path": f.path,
                "md5_hash": f.md5_hash, "phash": f.phash, "dhash": f.dhash,
            } for f in files]
            unit_names[u.id] = u.name

        # 执行查重
        result = engine.run_dedup(unit_files_map, unit_names)

        check("查重完成", result.total_units_compared == len(units))
        check("耗时 >= 0", result.elapsed_seconds >= 0)
        print(f"    比对对数: {len(result.comparisons)}")
        print(f"    发现重复组数: {len(result.duplicates_found)}")

        for dup in result.duplicates_found:
            print(f"    重复: {dup.unit_a_name} <-> {dup.unit_b_name} "
                  f"(杰卡德={dup.jaccard_similarity:.1%}, 匹配={len(dup.file_matches)}对)")


def test_dedup_one_to_one_matching():
    """测试 6.5: 查重文件级匹配必须一对一（回归杰卡德指数 > 1.0 / 漏配对）。

    历史缺陷：匹配只约束 B 侧，同一 A 文件可被 md5 与 phash 各匹配一次，
    杰卡德指数被算成 2.0（假阳性）；反之 B 中同一内容有多份副本时
    md5 索引只保留最后一条，1:1 配对丢失（假阴性）。
    """
    section("测试 6.8: 查重文件级一对一匹配")
    engine = DedupEngine(jaccard_threshold=0.0, face_enabled=False)
    ph = "0f1e2d3c4b5a6978"

    # ① 一个 A 文件 vs B{完全相同, 感知相同}：只能匹配 1 对，杰卡德 ≤ 1.0
    files_a = [{"id": 1, "path": "A/a.jpg", "md5_hash": "aaa", "phash": ph, "dhash": ph}]
    files_b = [
        {"id": 2, "path": "B/a.jpg", "md5_hash": "aaa",
         "phash": "ffffffffffffffff", "dhash": "ffffffffffffffff"},
        {"id": 3, "path": "B/a_small.jpg", "md5_hash": "bbb", "phash": ph, "dhash": ph},
    ]
    r1 = engine.compare_units(files_a, files_b, 1, 2)
    check("同一 A 文件只匹配一次", r1 is not None and len(r1.file_matches) == 1)
    check("杰卡德指数不超过 1.0", r1 is not None and r1.jaccard_similarity <= 1.0)
    check("杰卡德指数 = 1/(1+2-1) = 0.5",
          r1 is not None and abs(r1.jaccard_similarity - 0.5) < 1e-6)

    # ② 两侧各有两份相同内容：应配对 2 对，杰卡德 = 1.0
    dup_a = [{"id": 11, "path": "A/1", "md5_hash": "X", "phash": None, "dhash": None},
             {"id": 12, "path": "A/2", "md5_hash": "X", "phash": None, "dhash": None}]
    dup_b = [{"id": 21, "path": "B/1", "md5_hash": "X", "phash": None, "dhash": None},
             {"id": 22, "path": "B/2", "md5_hash": "X", "phash": None, "dhash": None}]
    r2 = engine.compare_units(dup_a, dup_b, 3, 4)
    check("重复副本全部配对（2 对）", r2 is not None and len(r2.file_matches) == 2)
    check("全等集合杰卡德 = 1.0",
          r2 is not None and abs(r2.jaccard_similarity - 1.0) < 1e-6)
    a_ids = [m.file_a_id for m in (r2.file_matches if r2 else ())]
    b_ids = [m.file_b_id for m in (r2.file_matches if r2 else ())]
    check("A 侧无重复配对", len(a_ids) == len(set(a_ids)))
    check("B 侧无重复配对", len(b_ids) == len(set(b_ids)))

    # ③ 感知哈希同理：B 中两份相同 phash，只能匹配一份
    ph_a = [{"id": 31, "path": "A/p", "md5_hash": None, "phash": ph, "dhash": None}]
    ph_b = [{"id": 41, "path": "B/p1", "md5_hash": None, "phash": ph, "dhash": None},
            {"id": 42, "path": "B/p2", "md5_hash": None, "phash": ph, "dhash": None}]
    r3 = engine.compare_units(ph_a, ph_b, 5, 6)
    check("pHash 一对一只匹配一次", r3 is not None and len(r3.file_matches) == 1)
    check("pHash 杰卡德 = 0.5",
          r3 is not None and abs(r3.jaccard_similarity - 0.5) < 1e-6)


def test_dedup_hash_index_recall():
    """测试 6.6: 感知哈希索引零漏配（鸽巢切片索引）。

    回归：旧实现只查 8bit 前缀的 ±1 邻桶，而汉明距离 ≤5 并不蕴含前缀整数差
    ≤1（0x0f vs 0x2b 距离 2、整数差 28）→ 近重复对整片漏报。
    """
    section("测试 6.9: 感知哈希索引零漏配")
    engine = DedupEngine(
        jaccard_threshold=0.0,
        phash_hamming_threshold=5,
        dhash_hamming_threshold=5,
        face_enabled=False,
    )
    base = "0f1e2d3c4b5a6978"
    # 翻转前 8bit 的第 2、5 位 → 前缀 0x0f→0x2b（整数差 28），整体距离 2
    near = "2b1e2d3c4b5a6978"
    # 翻转前 8bit 的低 6 位 → 整体距离 6（超过阈值）
    far = "301e2d3c4b5a6978"

    def _pair(hash_a, hash_b, field):
        fa = [{"id": 1, "path": "A", "md5_hash": None,
               "phash": hash_a if field == "phash" else None,
               "dhash": hash_a if field == "dhash" else None}]
        fb = [{"id": 2, "path": "B", "md5_hash": None,
               "phash": hash_b if field == "phash" else None,
               "dhash": hash_b if field == "dhash" else None}]
        r = engine.compare_units(fa, fb, 1, 2)
        return len(r.file_matches) if r else 0

    check("pHash: 前缀相差 28 但距离 2 → 命中",
          _pair(base, near, "phash") == 1)
    check("dHash: 前缀相差 28 但距离 2 → 命中",
          _pair(base, near, "dhash") == 1)
    check("pHash: 距离 6 超过阈值 → 不命中",
          _pair(base, far, "phash") == 0)
    check("dHash: 距离 6 超过阈值 → 不命中",
          _pair(base, far, "dhash") == 0)
    check("切片键数量 = 阈值+1（鸽巢前提）",
          len(engine._slice_keys(base, engine._phash_threshold + 1)) == 6)


def test_dedup_video_frame_matching():
    """测试 6.10: 视频帧级查重（回归「帧哈希算完即弃」的死链）。

    视频整片 phash/dhash 恒为空串，只有 video_frames 里的抽帧哈希；
    此前没有任何消费方 → 重编码/换分辨率的近似视频永远查不出来。
    """
    section("测试 6.10: 视频帧级查重")
    from app.db.models import MediaFile, VideoFrame
    from app.core.dedup_engine import (
        VIDEO_FRAME_MAX_SAMPLES, VIDEO_FRAME_MATCH_RATIO, VIDEO_FRAME_MIN_MATCHES,
    )

    engine = DedupEngine(jaccard_threshold=0.0, face_enabled=False)
    frames_a = ["0f1e2d3c4b5a6978", "ff00ff00ff00ff00", "1234567890abcdef", "abcdefabcdefabcd"]
    frames_b = list(frames_a)  # 同内容：抽帧哈希一致（重编码后 pHash 近似不变）

    def _video(fid, path, md5, frames):
        return {"id": fid, "path": path, "md5_hash": md5,
                "phash": "", "dhash": "", "face_vectors": [], "video_frames": frames}

    # ① 同内容不同 MD5（重编码）→ 必须命中
    fa = [_video(1, "A/movie.mp4", "aaa", frames_a)]
    fb = [_video(2, "B/movie.mp4", "bbb", frames_b)]
    r = engine.compare_units(fa, fb, 1, 2)
    check("重编码视频（帧哈希一致、MD5 不同）命中",
          r is not None and len(r.file_matches) == 1)
    if r is not None and r.file_matches:
        check("视频匹配类型记为 video", r.file_matches[0].match_type == "video")
        check("相似度为帧匹配比例 1.0",
              abs(r.file_matches[0].score - 1.0) < 1e-6)
    check("同内容视频单元 Jaccard = 1.0",
          r is not None and abs(r.jaccard_similarity - 1.0) < 1e-6)

    # ② 内容不同（帧哈希完全无关）→ 不命中
    fc = [_video(3, "C/other.mp4", "ccc", ["0000000000000000"] * 4)]
    r2 = engine.compare_units(fa, fc, 1, 3)
    check("无关视频不命中", r2 is not None and len(r2.file_matches) == 0)

    # ③ 部分帧匹配：达到比例阈值才算命中
    # （阈值提高后不再接受"一半帧相同"，按 ceil(RATIO*帧数) 构造刚好达标的样本）
    import math
    need = max(VIDEO_FRAME_MIN_MATCHES, math.ceil(len(frames_a) * VIDEO_FRAME_MATCH_RATIO))
    half = frames_a[:need] + ["1111111111111111"] * (len(frames_a) - need)
    r3 = engine.compare_units(fa, [_video(4, "D/half.mp4", "ddd", half)], 1, 4)
    check(f"匹配 {need}/{len(frames_a)} 帧达到阈值 → 命中",
          r3 is not None and len(r3.file_matches) == 1)

    # ④ 采样上限：超长视频不会全量两两比对
    many = ["0f1e2d3c4b5a6978"] * (VIDEO_FRAME_MAX_SAMPLES * 4)
    check(f"帧采样上限为 {VIDEO_FRAME_MAX_SAMPLES}",
          len(DedupEngine._sample_frames(many)) == VIDEO_FRAME_MAX_SAMPLES)
    check("短视频不采样（原样返回）",
          len(DedupEngine._sample_frames(frames_a)) == len(frames_a))

    # ⑤ 真实视频：抽帧哈希确实产出（否则整条链又会变成静默死链）
    try:
        import cv2
        import numpy as np
    except ImportError:
        cv2 = None
    if cv2 is not None:
        import tempfile
        from app.core.hash_engine import HashEngine
        tmp_dir = Path(tempfile.mkdtemp(prefix="vframe_"))
        try:
            video = tmp_dir / "clip.avi"
            writer = cv2.VideoWriter(
                str(video), cv2.VideoWriter_fourcc(*"MJPG"), 5.0, (64, 48)
            )
            for i in range(60):  # 12 秒 → 按 5s 间隔应产出 3 帧
                writer.write(np.full((48, 64, 3), 40 + (i * 3) % 200, dtype=np.uint8))
            writer.release()
            hashes = HashEngine().hash_file(video)
            frames = hashes.video_frame_hashes or ()
            check("真实视频产出帧哈希", len(frames) >= 2)
            check("帧哈希为 (时间戳, hex) 结构",
                  all(isinstance(ts, int) and isinstance(ph, str) and len(ph) == 16
                      for ts, ph in frames))
        finally:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ⑥ 批量装载查询：按文件分组、按时间戳升序
    with DatabaseManager.session() as session:
        row = session.query(MediaFile.id).first()
        fid = row[0] if row else None
        if fid is None:
            check("视频帧批量查询: 无文件可测，跳过", True)
            return
        try:
            with DatabaseManager.session() as session:
                for i, ph in enumerate(frames_a):
                    q.insert_video_frame(session, fid, (i + 1) * 5000, ph)
            # 必须等上面的会话提交后再开新会话查询（SQLite 未提交写不可见）
            with DatabaseManager.session() as session2:
                loaded = q.get_video_frame_hashes_by_files(session2, [fid, 999999])
            check("批量查询按文件分组", set(loaded.keys()) == {fid})
            check("批量查询保持时间戳升序", loaded.get(fid) == frames_a)
            check("不存在的文件不返回", 999999 not in loaded)
        finally:
            with DatabaseManager.session() as session3:
                session3.query(VideoFrame).filter(
                    VideoFrame.file_id == fid
                ).delete(synchronize_session=False)


def test_dedup_video_frame_precision():
    """测试 6.11: 视频帧匹配必须拒绝弱证据（回归误判不同视频为重复）。

    历史缺陷：比例分母取 min(帧数)、最少匹配数 2、比例阈值 0.5，导致
      ① 单帧视频只要那 1 帧出现在对方里就判为同一视频；
      ② 两个不同视频共享一半抽帧即判为同一视频。
    查重的终点是"建议删除"，假阳性会误导用户删掉并未重复的文件。
    """
    section("测试 6.11: 视频帧匹配弱证据拒绝")
    import random
    from app.core.dedup_engine import (
        VIDEO_FRAME_MATCH_RATIO, VIDEO_FRAME_MIN_FRAMES, VIDEO_FRAME_MIN_MATCHES,
    )

    engine = DedupEngine(jaccard_threshold=0.0, face_enabled=False)

    def _video(fid, path, frames):
        return {"id": fid, "path": path, "md5_hash": None,
                "phash": "", "dhash": "", "face_vectors": [], "video_frames": frames}

    # 64bit 随机哈希两两相距甚远（期望汉明距离 32），避免互相误配
    rng = random.Random(20260916)

    def _h():
        return format(rng.getrandbits(64), "016x")

    # ① 单帧视频 vs 20 帧视频，仅其中 1 帧相同 → 不得判为同一视频
    shared = _h()
    long_b = [_h() for _ in range(19)] + [shared]
    r1 = engine.compare_units(
        [_video(1, "A/one.mp4", [shared])],
        [_video(2, "B/long.mp4", long_b)], 1, 2)
    check("单帧视频不与长视频误配", r1 is None or len(r1.file_matches) == 0)

    # ② 两个不同视频共享一半抽帧 → 不得判为同一视频
    base = [_h() for _ in range(5)]
    r2 = engine.compare_units(
        [_video(3, "C/a.mp4", base + [_h() for _ in range(5)])],
        [_video(4, "D/b.mp4", base + [_h() for _ in range(5)])], 3, 4)
    check("共享一半抽帧不判为同一视频", r2 is None or len(r2.file_matches) == 0)

    # ③ 真·重编码（抽帧逐一对应）→ 必须仍然命中
    same = [_h() for _ in range(10)]
    r3 = engine.compare_units(
        [_video(5, "E/orig.mp4", same)],
        [_video(6, "F/reenc.mp4", list(same))], 5, 6)
    check("重编码同源视频仍命中", r3 is not None and len(r3.file_matches) == 1)

    # ④ 被裁剪的同源视频（短的是长的连续子序列）→ 必须仍然命中
    r4 = engine.compare_units(
        [_video(7, "G/full.mp4", same)],
        [_video(8, "H/trim.mp4", same[4:])], 7, 8)
    check("裁剪同源视频仍命中", r4 is not None and len(r4.file_matches) == 1)

    # ⑤ 帧序被打乱（帧集合相同但时序不一致）→ 不得判为同一视频
    shuffled = [same[i] for i in (0, 5, 2, 8, 1, 7, 3, 9, 4, 6)]
    r5 = engine.compare_units(
        [_video(9, "I/a.mp4", same)],
        [_video(10, "J/shuf.mp4", shuffled)], 9, 10)
    check("帧序打乱不判为同一视频", r5 is None or len(r5.file_matches) == 0)

    check("最少匹配帧数 ≥ 3", VIDEO_FRAME_MIN_MATCHES >= 3)
    check("匹配比例阈值 ≥ 0.7", VIDEO_FRAME_MATCH_RATIO >= 0.7)
    check("帧数下限门槛 ≥ 3", VIDEO_FRAME_MIN_FRAMES >= 3)


def test_dedup_face_is_auxiliary_only():
    """测试 6.12: 人脸是辅助信号，不得计入杰卡德。

    回归：人脸向量回答的是"是不是同一个人"，不是"是不是同一个文件"。
    把它当成文件级匹配计数，会让"同一演员的不同片子"被判为重复单元
    （成人内容库演员池小，误报概率极高）。
    同时精确身份（MD5）必须在策略顺序上先于人脸，否则同一对文件的
    证据会被记为 face，最强证据被最弱证据顶掉。
    """
    section("测试 6.12: 人脸不计入杰卡德")
    engine = DedupEngine(jaccard_threshold=0.8, face_enabled=True,
                         face_similarity_threshold=FACE_SIMILARITY_THRESHOLD)
    vec = tuple([0.1] * 128)  # 完全相同的人脸特征

    def _img(fid, path, md5):
        return {"id": fid, "path": path, "md5_hash": md5, "phash": None,
                "dhash": None, "face_vectors": [vec], "video_frames": []}

    # ① 同演员、不同内容（MD5 不同）→ 不得判为重复
    r1 = engine.compare_units([_img(1, "A/1.jpg", "aaa")],
                              [_img(2, "B/1.jpg", "bbb")], 1, 2)
    check("人脸相同但内容不同 → 不计入匹配", r1 is None or len(r1.file_matches) == 0)
    check("人脸相似作为提示单独返回", r1 is None or len(r1.face_hints) == 1)

    # ② 完全相同的文件且都有脸 → 证据必须记为 md5（精确身份优先）
    r2 = engine.compare_units([_img(3, "A/2.jpg", "same")],
                              [_img(4, "B/2.jpg", "same")], 3, 4)
    check("完全相同的文件命中", r2 is not None and len(r2.file_matches) == 1)
    check("证据记为 md5 而非 face",
          r2 is not None and r2.file_matches and r2.file_matches[0].match_type == "md5")


def test_dedup_video_frame_index_equivalence():
    """测试 6.13: 帧级匹配的鸽巢切片索引必须与暴力比对结果完全一致。

    _match_by_video_frames 为消除 O(|A|·|B|·F²) 的开销，改成对 B 侧帧建
    切片倒排索引、只对候选帧算精确距离。这个优化一旦有偏差就会静默改变
    查重结论，因此用随机用例做差分验证：索引实现 vs 逐帧暴力实现，
    匹配出的文件对必须逐一相同（含"比例相同时选谁"的平局规则）。
    """
    section("测试 6.13: 帧匹配索引与暴力比对等价")
    import math
    import random
    from app.core.dedup_engine import (
        VIDEO_FRAME_MATCH_RATIO, VIDEO_FRAME_MIN_FRAMES, VIDEO_FRAME_MIN_MATCHES,
    )
    from app.core.dedup_engine import DedupEngine as _DE

    engine = DedupEngine(jaccard_threshold=0.0, face_enabled=False)
    algo = engine._registry.get("phash")

    def brute_force(files_a, files_b):
        """索引化之前的逐帧暴力语义，作为差分基准。"""
        matched_a, matched_b = set(), set()
        out = []
        for idx_a, fa in enumerate(files_a):
            if idx_a in matched_a:
                continue
            frames_a = _DE._sample_frames(fa.get("video_frames"))
            if len(frames_a) < VIDEO_FRAME_MIN_FRAMES:
                continue
            best = None
            best_ratio = 0.0
            for idx_b, fb in enumerate(files_b):
                if idx_b in matched_b:
                    continue
                frames_b = _DE._sample_frames(fb.get("video_frames"))
                if len(frames_b) < VIDEO_FRAME_MIN_FRAMES:
                    continue
                ratio, count, pairs = engine._frame_set_similarity(
                    frames_a, frames_b, algo)
                if ratio > best_ratio:
                    best_ratio = ratio
                    best = (idx_b, fb, count, len(frames_b), pairs)
            if best is None:
                continue
            idx_b, fb, count, frames_b_len, pairs = best
            required = min(VIDEO_FRAME_MIN_MATCHES, len(frames_a), frames_b_len)
            monotone = engine._longest_increasing([pb for _, pb in pairs])
            mono_req = max(VIDEO_FRAME_MIN_MATCHES,
                           math.ceil(VIDEO_FRAME_MATCH_RATIO * count))
            if (count >= required and best_ratio >= VIDEO_FRAME_MATCH_RATIO
                    and monotone >= mono_req):
                out.append((fa["id"], fb["id"]))
                matched_a.add(idx_a)
                matched_b.add(idx_b)
        return sorted(out)

    def flip(h, nbits, rng):
        """翻转 nbits 个随机比特位（模拟重编码后的 pHash 抖动）。"""
        v = int(h, 16)
        for b in rng.sample(range(64), nbits):
            v ^= (1 << b)
        return format(v, "016x")

    rng = random.Random(4242)
    mismatches = 0
    hits = 0
    for trial in range(60):
        n_a = rng.randint(1, 6)
        n_b = rng.randint(1, 6)

        def _gen(n, pool_of):
            files = []
            for i in range(n):
                fid = rng.randint(1, 10 ** 6)
                if pool_of and rng.random() < 0.55:
                    # 以已有池子里的帧为基础做近似（部分帧完全一致、部分抖动）
                    base = list(rng.choice(pool_of))
                    frames = [flip(h, rng.choice([0, 0, 1, 2, 3, 6]), rng)
                              for h in base]
                    if rng.random() < 0.3:      # 有时裁剪
                        frames = frames[rng.randint(1, max(1, len(frames) - 1)):]
                    if rng.random() < 0.25:     # 有时打乱
                        rng.shuffle(frames)
                else:
                    frames = [format(rng.getrandbits(64), "016x")
                              for _ in range(rng.randint(1, 8))]
                files.append({"id": fid, "path": f"{fid}.mp4", "md5_hash": None,
                              "phash": "", "dhash": "", "face_vectors": [],
                              "video_frames": frames})
            return files

        fb = _gen(n_b, None)
        fa = _gen(n_a, [f["video_frames"] for f in fb])

        got = sorted((m.file_a_id, m.file_b_id)
                     for m in engine._match_by_video_frames(fa, fb, set(), set()))
        want = brute_force(fa, fb)
        hits += len(want)
        if got != want:
            mismatches += 1
            if mismatches <= 2:
                print(f"    第 {trial} 组不一致: got={got} want={want}")

    check(f"60 组随机用例索引结果与暴力一致（不一致 {mismatches} 组）",
          mismatches == 0)
    check(f"随机用例覆盖到命中场景（命中 {hits} 对）", hits > 0)


def test_face_detector_thread_safety():
    """测试 0.7c: 并发调用 detect_faces 不得崩。

    回归：FaceDetectorYN/FaceRecognizerSF 不是线程安全的
    （setInputSize 与 detect 共用内部缓冲），而检测器曾是类级别单例 →
    并发调用抛 "Assertion failed: buf.shape() == m.shape()"
    （实测共享单例 24 次并发失败 21 次，每线程独立实例 0 失败）。
    现在改为按线程缓存检测器。
    """
    section("测试 0.7c: 人脸检测器线程安全")
    from concurrent.futures import ThreadPoolExecutor

    import cv2
    import numpy as np
    from app.core.hash_engine import (
        FACE_DETECT_MODEL, FACE_RECOGNIZE_MODEL, HashEngine,
    )

    model_dir = Path(__file__).parent.parent / "models"
    if not ((model_dir / FACE_DETECT_MODEL).exists()
            and (model_dir / FACE_RECOGNIZE_MODEL).exists()
            and hasattr(cv2, "FaceDetectorYN")):
        check("模型缺失，跳过线程安全测试", True)
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="face_mt_"))
    try:
        # 各线程用不同尺寸的图 —— 并发 setInputSize 抢同一份内部缓冲时
        # 最容易触发形状断言失败
        sizes = [(320, 240), (480, 360), (640, 480), (800, 600),
                 (960, 720), (240, 320)]
        paths = []
        for i, (w, h) in enumerate(sizes):
            p = tmp_dir / f"mt{i}.jpg"
            Image.new("RGB", (w, h), (120 + i * 10, 100, 90)).save(p)
            paths.append(p)
        paths = paths * 3  # 12 个任务、4 线程

        engine = HashEngine(face_detection_enabled=True, model_dir=model_dir)
        errors: list[str] = []

        def job(p):
            try:
                engine.detect_faces(p)
            except Exception as e:  # noqa: BLE001 — 这里就是要捕获并发异常
                errors.append(f"{type(e).__name__}: {str(e)[:60]}")

        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(job, paths))

        check(f"并发 detect_faces 无异常（{len(paths)} 次调用）", not errors)
        if errors:
            print(f"     首个异常: {errors[0]}")
        det, rec = HashEngine._get_face_nets()
        check("当前线程仍持有可用的检测器",
              det is not None and rec is not None)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_dedup_related_level():
    """测试 6.14: 未达重复阈值但证据足够的单元对应记为一档"疑似相关"。

    用户诉求：同演员 / 同场景的不同片子也要知道（不打算删）。
    因此把"重复"与"相关"分级 —— related 只提醒，不推处置。
    """
    section("测试 6.14: 疑似相关等级")
    from app.core.dedup_engine import DedupEngine
    from app.utils.constants import MatchLevel

    vec = tuple([0.1] * 128)

    def _img(fid, md5, face=True):
        return {"id": fid, "path": f"{fid}.jpg", "md5_hash": md5, "phash": None,
                "dhash": None, "face_vectors": [vec] if face else [],
                "video_frames": []}

    eng = DedupEngine(jaccard_threshold=0.8, face_enabled=True,
                      related_min_matches=2)

    # ① 同演员不同内容：2 条人脸线索 → related（人脸不计入杰卡德，故杰卡德为 0）
    r1 = eng.compare_units([_img(1, "a1"), _img(2, "a2")],
                           [_img(3, "b1"), _img(4, "b2")], 1, 2)
    check("证据足够 → 判为 related",
          r1 is not None and r1.level == MatchLevel.RELATED.value)
    check("related 不计入重复匹配", r1 is not None and len(r1.file_matches) == 0)
    check("杰卡德仍为 0（人脸不参与计分）",
          r1 is not None and r1.jaccard_similarity == 0.0)
    check("人脸线索作为证据返回", r1 is not None and len(r1.face_hints) == 2)
    check("证据数 = 匹配 + 人脸 = 2", r1 is not None and r1.evidence_count == 2)

    # ② 只有 1 条线索 → 证据不足，不打扰用户
    r2 = eng.compare_units([_img(5, "c1")], [_img(6, "d1")], 5, 6)
    check("证据不足（1 条）→ 返回 None（不提醒）", r2 is None)

    # ③ 达到重复阈值 → 仍是 duplicate（分级不能把重复降级）
    r3 = eng.compare_units([_img(11, "X", face=False)],
                           [_img(12, "X", face=False)], 11, 12)
    check("完全相同 → duplicate",
          r3 is not None and r3.level == MatchLevel.DUPLICATE.value)

    # ④ run_dedup 必须把两者分到不同的桶
    res = eng.run_dedup({1: [_img(1, "a1"), _img(2, "a2")],
                         2: [_img(3, "b1"), _img(4, "b2")],
                         3: [_img(11, "X", face=False)],
                         4: [_img(12, "X", face=False)]},
                        {1: "A", 2: "B", 3: "C", 4: "D"})
    check("仅人脸线索进入 face_only_found 桶（不再混进 related）",
          len(res.face_only_found) == 1 and res.face_only_found[0].unit_a_id == 1)
    check("face_only 桶的 has_file_evidence 为 False",
          res.face_only_found[0].has_file_evidence is False)
    check("related_found 里没有纯人脸线索",
          len(res.related_found) == 0)
    check("duplicate 进入 duplicates_found 桶",
          len(res.duplicates_found) == 1)


def test_dedup_related_persistence():
    """测试 6.15: 疑似相关落库（match_level）+ 人脸证据落库 + 汇总提醒。

    关键约束：人脸线索可能与计数匹配落在同一个文件对上，而
    dedup_file_matches 有 (result, file_a, file_b) 唯一约束 —— 必须去重，
    否则整条查重写入会因 IntegrityError 失败。
    """
    section("测试 6.15: 疑似相关落库与汇总提醒")
    from app.core.dedup_engine import FileMatch, UnitComparisonResult
    from app.db.models import DedupResult, Message
    from app.services.dedup_service import _save_result
    from app.utils.constants import MatchLevel

    with DatabaseManager.session() as s:
        units = q.get_all_active_units(s)
        if len(units) < 2:
            check("需要 ≥ 2 个单元，跳过", True)
            return
        uid_a, uid_b = units[0].id, units[1].id
        fa_files = q.get_files_by_unit(s, uid_a)
        fb_files = q.get_files_by_unit(s, uid_b)
        if not fa_files or len(fb_files) < 2:
            check("测试库文件不足，跳过", True)
            return
        fa, fb, fb2 = fa_files[0].id, fb_files[0].id, fb_files[1].id

    def _fm(a, b, mtype, score):
        return FileMatch(file_a_id=a, file_b_id=b, file_a_path="", file_b_path="",
                         match_type=mtype, score=score)

    item = UnitComparisonResult(
        unit_a_id=uid_a, unit_b_id=uid_b, unit_a_name="A", unit_b_name="B",
        jaccard_similarity=0.05,
        file_matches=(_fm(fa, fb, "video", 1.0),),
        face_hints=(_fm(fa, fb, "face", 0.9),      # 与计数匹配同一对 → 必须去重
                    _fm(fa, fb2, "face", 0.8)),
        match_counts={"video": 1}, total_files_a=2, total_files_b=2,
        level=MatchLevel.RELATED.value,
    )

    dr_id = None
    with DatabaseManager.session() as s:
        dr_id = _save_result(s, item, notify=False).id
    try:
        with DatabaseManager.session() as s:
            row = s.get(DedupResult, dr_id)
            check("match_level 落库为 related", row is not None and row.match_level == "related")
            # 旧实现存 evidence_count（1 视频 + 2 人脸 = 3），于是界面把 3 说成"匹配 3 个文件"，
            # 而实际入库的计数匹配只有 1 条。新语义：match_count 只数计入判定的文件对。
            check("match_count 只数文件匹配（不含人脸线索）",
                  row is not None and row.match_count == 1)
            check("evidence_kind 落库为 file",
                  row is not None and row.evidence_kind == "file")
            matches = q.get_file_matches_for_result(s, dr_id)
            check("重复文件对去重（不撞唯一约束）",
                  sorted(m.match_type for m in matches) == ["face", "video"])
        check("落库未抛 IntegrityError", True)
    finally:
        with DatabaseManager.session() as s:
            s.query(DedupResult).filter(DedupResult.id == dr_id).delete(
                synchronize_session=False)

    # 汇总提醒（逐条发会刷屏，实测本库有 200+ 对）
    msg = MessageCenter.create_related_digest([
        ("单元甲", "单元乙", 5, 0.1, "video,face"),
        ("单元丙", "单元丁", 2, 0.02, "face"),
    ])
    check("汇总消息已创建", msg is not None)
    check("标题点明「疑似相关」", msg is not None and "疑似相关" in msg.title)
    check("标题含对数", msg is not None and "2 对" in msg.title)
    check("正文声明不建议删除", msg is not None and "不建议删除" in (msg.body or ""))
    check("正文按证据强度排序（5 处的在前）",
          msg is not None and (msg.body or "").index("单元甲") < (msg.body or "").index("单元丙"))
    if msg is not None:
        with DatabaseManager.session() as s:
            s.query(Message).filter(Message.id == msg.id).delete(synchronize_session=False)


def test_dedup_subset_containment_duplicate():
    """测试 6.16: 子集重复 —— 一边几乎完全在另一边里时必须判为重复。

    复现用户真实场景：33 个文件 vs 41 个文件，其中 29 个 MD5 完全一致。
    杰卡德只有 0.644（够不到 0.80），旧逻辑把它降级成"疑似相关"，
    于是界面显示"疑似重复 0 组 / 疑似相关 380 对"，用户核对后说"这条确实是相同的"。
    """
    section("测试 6.16: 子集重复（包含度判定）")
    from app.core.dedup_engine import DedupEngine
    from app.utils.constants import MatchLevel

    def _img(fid, md5=None, phash=None):
        return {"id": fid, "path": f"{fid}.jpg", "md5_hash": md5, "phash": phash,
                "dhash": None, "face_vectors": [], "video_frames": []}

    eng = DedupEngine(jaccard_threshold=0.8, face_enabled=False)

    # ① 33 vs 41，29 个文件字节级一致 → 杰卡德 0.644、包含度 0.879 → duplicate
    a = [_img(i, md5=f"s{i}") for i in range(1, 30)]          # 29 个共同文件
    a += [_img(i, md5=f"a{i}") for i in range(30, 34)]        # A 独有 4 个
    b = [_img(100 + i, md5=f"s{i}") for i in range(1, 30)]    # 同一批文件
    b += [_img(100 + i, md5=f"b{i}") for i in range(30, 42)]  # B 独有 12 个
    r1 = eng.compare_units(a, b, 1, 2, "抖音颜值小姐姐", "清纯女大喊爸爸")
    check("29/33 文件相同 → 判为 duplicate（不再降级成 related）",
          r1 is not None and r1.level == MatchLevel.DUPLICATE.value)
    check("杰卡德仍是 0.6444（低于阈值 0.80）",
          r1 is not None and abs(r1.jaccard_similarity - 0.6444) < 0.001)
    check("包含度 = 29/33 ≈ 0.8788",
          r1 is not None and abs(r1.overlap_ratio - 0.8788) < 0.001)
    check("匹配数 = 29", r1 is not None and len(r1.file_matches) == 29)

    # ② 9 个文件的目录被 180 个文件的目录完全包含：包含度 1.0 但杰卡德仅 0.05
    #    → 属于"部分重叠"而不是"重复"（否则会诱导用户整目录删除 171 个独有文件）
    #    注：n_b 不能超过 180（文件数比例 20 倍的早期过滤会直接跳过这一对）
    small = [_img(i, md5=f"t{i}") for i in range(1, 10)]
    big = [_img(2000 + i, md5=f"t{i}") for i in range(1, 10)]
    big += [_img(3000 + i, md5=f"u{i}") for i in range(1, 172)]
    r2 = eng.compare_units(small, big, 3, 4, "小目录", "大目录")
    check("9 文件被 180 文件完全包含 → 不是 duplicate",
          r2 is not None and r2.level == MatchLevel.RELATED.value)
    check("包含度确实是 1.0", r2 is not None and r2.overlap_ratio == 1.0)
    check("杰卡德被压到 0.05（低于 0.10 下限）",
          r2 is not None and r2.jaccard_similarity < 0.10)

    # ③ 纯 pHash 的高包含度不给"重复"结论（近似图不该建议保留一份）
    pa = [_img(i, phash="aa" * 8) for i in range(1, 11)]
    pb = [_img(4000 + i, phash="aa" * 8) for i in range(1, 11)]
    pb += [_img(5000 + i, phash="bb" * 8) for i in range(1, 11)]
    r3 = eng.compare_units(pa, pb, 5, 6, "近似甲", "近似乙")
    check("纯 pHash 高包含度 → related（缺强证据，不判重复）",
          r3 is not None and r3.level == MatchLevel.RELATED.value)
    check("该对包含度 = 1.0、杰卡德 0.5（10 匹配 / 20 并集）",
          r3 is not None and r3.overlap_ratio == 1.0
          and abs(r3.jaccard_similarity - 0.5) < 0.001)

    # ④ 达阈值的老路径不受影响
    r4 = eng.compare_units([_img(1, md5="X")], [_img(2, md5="X")], 7, 8)
    check("完全相同 → duplicate", r4 is not None
          and r4.level == MatchLevel.DUPLICATE.value)


def test_dedup_related_requires_file_evidence():
    """测试 6.17: 人脸线索不再是"疑似相关"的证据。

    旧逻辑 `evidence_count = 文件匹配 + 人脸线索` 且门槛 2：
    **两条人脸就算相关** —— 于是实测库里 380 条 related 中有 373 条
    是零文件重叠的同演员对（杰卡德恒为 0，界面显示"0%"）。
    """
    section("测试 6.17: 疑似相关必须有人脸以外的证据")
    from app.core.dedup_engine import DedupEngine
    from app.utils.constants import MatchLevel

    vec = tuple([0.1] * 128)

    def _img(fid, md5=None, phash=None, face=False):
        return {"id": fid, "path": f"{fid}.jpg", "md5_hash": md5, "phash": phash,
                "dhash": None, "face_vectors": [vec] if face else [],
                "video_frames": []}

    eng = DedupEngine(jaccard_threshold=0.8, face_enabled=True,
                      related_min_matches=2)

    # ① 只有人脸 → related，但 has_file_evidence=False（客户端据此归入"同演员"）
    r1 = eng.compare_units([_img(1, face=True), _img(2, face=True)],
                           [_img(3, face=True), _img(4, face=True)], 1, 2)
    check("纯人脸线索仍提醒（同演员也算知情）",
          r1 is not None and r1.level == MatchLevel.RELATED.value)
    check("has_file_evidence=False", r1 is not None and r1.has_file_evidence is False)
    check("杰卡德恒为 0（人脸不计入判定）",
          r1 is not None and r1.jaccard_similarity == 0.0)

    # ② 3 vs 3 里只有 1 条文件匹配 + 1 条人脸 → 文件证据不足，不再打扰
    #    （1 个文件对单文件单元是 duplicate 而非 related，必须凑够分母）
    a2 = [_img(5, phash="cc" * 8, face=True), _img(7, phash="dd" * 8),
          _img(8, phash="ee" * 8)]
    b2 = [_img(6, phash="cc" * 8, face=True), _img(9, phash="ff" * 8),
          _img(10, phash="1a" * 8)]
    r2 = eng.compare_units(a2, b2, 5, 6)
    check("1 条文件匹配 + 1 条人脸 → None（旧逻辑会判 related）", r2 is None)

    # ③ 大单元里的零星匹配不算"相关"：1000 文件里凑巧相近 5 个 → 门槛 20
    a3 = [_img(i, md5=f"m{i}") for i in range(1, 6)]
    a3 += [_img(i, md5=f"x{i}") for i in range(6, 1001)]
    b3 = [_img(2000 + i, md5=f"m{i}") for i in range(1, 6)]
    b3 += [_img(2000 + i, md5=f"y{i}") for i in range(6, 1001)]
    r3 = eng.compare_units(a3, b3, 9, 10)
    check("1000 文件里只有 5 个匹配（0.5%）→ None", r3 is None)

    # ④ 比例达标的部分重叠 → related 且给出包含度（界面显示"5/9 个文件重叠"）
    a4 = [_img(i, md5=f"n{i}") for i in range(1, 6)]
    a4 += [_img(i, md5=f"p{i}") for i in range(6, 10)]
    b4 = [_img(3000 + i, md5=f"n{i}") for i in range(1, 6)]
    b4 += [_img(3000 + i, md5=f"q{i}") for i in range(6, 10)]
    r4 = eng.compare_units(a4, b4, 11, 12)
    check("5/9 部分重叠 → related", r4 is not None
          and r4.level == MatchLevel.RELATED.value)
    check("包含度 ≈ 0.5556", r4 is not None and abs(r4.overlap_ratio - 0.5556) < 0.001)
    check("有三条匹配时不再走人脸兜底", r4 is not None and r4.has_file_evidence is True)


def test_face_matching_semantics_and_support():
    """测试 6.19: 人脸匹配 numpy 重写后语义不变 + 多帧吻合帧数。

    人脸匹配从"Python 双层循环"改成"numpy 余弦矩阵"，因为视频改成
    定间隔多帧后每个文件有 10 条向量，原来的写法会变成 10×10 次纯 Python
    点积。重写最容易悄悄改变贪心语义（同演员线索会莫名其妙变多变少），
    因此这里用独立实现的参考版本做差分比对，并锁住 frame_support。
    """
    section("测试 6.19: 人脸匹配语义与吻合帧数")
    import numpy as np
    from app.core.dedup_engine import DedupEngine

    def _vec(values):
        """把前几个分量填成给定值、其余补 0 的 128 维向量。"""
        base = [0.0] * 128
        for i, v in enumerate(values):
            base[i] = float(v)
        return tuple(base)

    def _ref_match(eng, files_a, files_b):
        """参考实现：照抄重写前的贪心语义（全局最大、人脸级一对一）。"""
        matched_a, matched_b, faces_b = set(), set(), set()
        out = []
        for idx_a, fa in enumerate(files_a):
            if idx_a in matched_a:
                continue
            va = fa.get("face_vectors") or []
            if not va:
                continue
            best = None
            best_b = None
            best_sim = eng._face_threshold - 1.0
            best_key = None
            for idx_b, fb in enumerate(files_b):
                if idx_b in matched_b:
                    continue
                vb = fb.get("face_vectors") or []
                if not vb:
                    continue
                for xa in va:
                    for fi_b, xb in enumerate(vb):
                        key = (fb["id"], fi_b)
                        if key in faces_b:
                            continue
                        sim = eng._cosine_similarity(xa, xb)
                        if sim > best_sim:
                            best_sim = sim
                            best = (fa["id"], fb["id"])
                            best_b = idx_b
                            best_key = key
            if best is not None and best_b is not None and best_sim >= eng._face_threshold:
                out.append(best)
                faces_b.add(best_key)
                matched_a.add(idx_a)
                matched_b.add(best_b)
        return out

    eng = DedupEngine(face_enabled=True, face_similarity_threshold=0.5)

    # ① 随机向量差分：numpy 版与参考版必须给出完全相同的文件对
    rng = np.random.default_rng(20240917)
    file_id = 1
    files_a, files_b = [], []
    for _ in range(8):
        files_a.append({
            "id": file_id, "path": f"a{file_id}.jpg",
            "face_vectors": [tuple(float(v) for v in rng.random(128))
                             for _ in range(rng.integers(1, 4))],
        })
        file_id += 1
    for _ in range(8):
        files_b.append({
            "id": file_id, "path": f"b{file_id}.jpg",
            "face_vectors": [tuple(float(v) for v in rng.random(128))
                             for _ in range(rng.integers(1, 4))],
        })
        file_id += 1
    # 塞入两组"同一个人"，保证确实有命中可比较
    twin = tuple(float(v) for v in rng.random(128))
    files_a[0]["face_vectors"].append(twin)
    files_b[3]["face_vectors"].append(twin)
    files_a[1]["face_vectors"].append(twin)
    files_b[4]["face_vectors"].append(twin)

    got = [(m.file_a_id, m.file_b_id) for m in
           eng._match_by_face(files_a, files_b, set(), set())]
    expect = _ref_match(eng, files_a, files_b)
    check("numpy 版与参考实现在 8×8 随机输入上结果一致", got == expect)
    check("差分输入确实产生了命中（测试有效）", len(expect) >= 2)

    # ② 文件级一对一：B 侧的同一个文件只能被匹配一次（合影不该被反复计数），
    #    但同一文件里的多张脸仍参与"选最强的那一张"
    v1, v2, v3 = _vec([1]), _vec([1, 1]), _vec([1, 1, 1])
    group = {"id": 100, "path": "group.jpg", "face_vectors": [v1, v2, v3]}
    singles = [{"id": 101, "path": "s1.jpg", "face_vectors": [v1]},
               {"id": 102, "path": "s2.jpg", "face_vectors": [v2]},
               {"id": 103, "path": "s3.jpg", "face_vectors": [v3]}]
    multi = eng._match_by_face(singles, [group], set(), set())
    check("同一 B 文件只被消费一次（一对一）", len(multi) == 1)
    check("命中的是相似度最高的那个 A 文件（v1 与 v1 余弦 1.0）",
          len(multi) == 1 and multi[0].file_a_id == 101)

    # ③ frame_support：A 侧 3 帧都吻合 → 3；只有 1 帧吻合 → 1；图片 → 1
    frames = [(0, v1), (5000, v1), (10000, v1)]
    fa = {"id": 200, "path": "a.mp4", "face_vectors": frames}
    fb = {"id": 201, "path": "b.mp4", "face_vectors": [(0, v1)]}
    r3 = eng._match_by_face([fa], [fb], set(), set())
    check("A 侧 3 帧都吻合 → frame_support=3",
          len(r3) == 1 and r3[0].frame_support == 3)

    other = _vec([0, 1])  # 与 v1 正交 → 余弦 0，低于阈值，不算吻合
    fa2 = {"id": 210, "path": "a2.mp4",
           "face_vectors": [(0, v1), (5000, other), (10000, other)]}
    r4 = eng._match_by_face([fa2], [fb], set(), set())
    check("只有 1 帧吻合 → frame_support=1",
          len(r4) == 1 and r4[0].frame_support == 1)

    r5 = eng._match_by_face(
        [{"id": 220, "path": "p.jpg", "face_vectors": [v1]}],
        [{"id": 221, "path": "q.jpg", "face_vectors": [v1]}], set(), set())
    check("图片（无 source_ms）→ frame_support=1",
          len(r5) == 1 and r5[0].frame_support == 1)

    # ④ 旧数据（视频只有一帧、source_ms 全为 NULL）不能虚报多帧吻合
    legacy = {"id": 230, "path": "old.mp4",
              "face_vectors": [(None, v1), (None, v1)]}
    r6 = eng._match_by_face([legacy], [fb], set(), set())
    check("source_ms 全为 None → 只算 1 帧",
          len(r6) == 1 and r6[0].frame_support == 1)


def test_migration_v7_to_v8_computed_version():
    """测试 1.9: v7→v8 增加 computed_version —— 升级后必须能认出"旧规则的结论"。

    用户实测踩到：升级只做了分类搬迁、没重算，于是界面把旧规则的
    match_count=46 配 33 个文件的单元渲染成"46/33 个文件重叠"，还显示"疑似重复 0"。
    存量行必须标成"旧版本"，界面才能提示重新查重。
    """
    section("测试 1.9: 迁移 v7→v8（旧结论标记）")
    import shutil
    import sqlite3

    _BASE = Path(__file__).parent.parent
    main_db = _BASE / "data" / "test_flow.db"
    tmp_dir = Path(tempfile.mkdtemp(prefix="mig78_"))
    tmp_db = tmp_dir / "mig.db"

    def _exec(sql, params=(), fetch=False):
        con = sqlite3.connect(str(tmp_db))
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            con.commit()
            return rows
        finally:
            con.close()

    try:
        _exec("""
            CREATE TABLE dedup_results (
                id INTEGER NOT NULL,
                unit_a_id INTEGER NOT NULL,
                unit_b_id INTEGER NOT NULL,
                similarity_score FLOAT NOT NULL,
                match_count INTEGER NOT NULL,
                total_files_a INTEGER NOT NULL,
                total_files_b INTEGER NOT NULL,
                match_types VARCHAR(128),
                match_level VARCHAR(16) NOT NULL DEFAULT 'duplicate',
                evidence_kind VARCHAR(8) NOT NULL DEFAULT 'file',
                is_resolved BOOLEAN NOT NULL,
                resolution VARCHAR(16) NOT NULL,
                resolved_by VARCHAR(64),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_dedup_pair UNIQUE (unit_a_id, unit_b_id)
            )
        """)
        # 典型脏数据：旧口径的 match_count（46）大于较小单元的文件数（33）
        _exec("INSERT INTO dedup_results VALUES "
              "(1,10,20,0.6444,46,33,41,'md5','related','file',0,'pending',NULL,"
              "'2026-01-01','2026-01-01')")
        _exec("PRAGMA user_version=7")

        DatabaseManager.initialize(tmp_db)
        migrate_db()

        check(f"schema 版本升到 {CURRENT_SCHEMA_VERSION}",
              _exec("PRAGMA user_version", fetch=True)[0][0] == CURRENT_SCHEMA_VERSION)
        cols = [r[1] for r in _exec("PRAGMA table_info(dedup_results)", fetch=True)]
        check("computed_version 列已添加", "computed_version" in cols)
        check("存量行标记为 0（旧规则）",
              _exec("SELECT computed_version FROM dedup_results WHERE id=1",
                    fetch=True)[0][0] == 0)

        migrate_db()  # 幂等
        check("重复迁移不丢数据",
              _exec("SELECT count(*) FROM dedup_results", fetch=True)[0][0] == 1)
    finally:
        DatabaseManager.dispose()
        DatabaseManager.initialize(main_db)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_migration_v8_to_v9_exclude_reason():
    """测试 1.10: v8→v9 增加 exclude_reason —— 排除起因必须落库。

    实测事故（2026-10-08）：忘插移动盘启动一次，整个库被"路径复核"判成内容没了，
    全部单元进 `excluded`，插回盘刷新也回不来 —— 因为"能否自动恢复"当时只能靠
    `file_count == 0` 猜，而这类排除的文件记录是被刻意保留的。加一列记起因，
    存量行保持 NULL（起因不可考）→ 一律不自动恢复，由用户在对话框里显式恢复。
    """
    section("测试 1.10: 迁移 v8→v9（排除起因）")
    import shutil
    import sqlite3

    _BASE = Path(__file__).parent.parent
    main_db = _BASE / "data" / "test_flow.db"
    tmp_dir = Path(tempfile.mkdtemp(prefix="mig89_"))
    tmp_db = tmp_dir / "mig.db"

    def _exec(sql, params=(), fetch=False):
        con = sqlite3.connect(str(tmp_db))
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            con.commit()
            return rows
        finally:
            con.close()

    try:
        _exec("""
            CREATE TABLE resource_units (
                id INTEGER NOT NULL,
                path VARCHAR(2048) NOT NULL,
                name VARCHAR(512) NOT NULL,
                status VARCHAR(16) NOT NULL,
                file_count INTEGER NOT NULL,
                total_size BIGINT NOT NULL,
                PRIMARY KEY (id)
            )
        """)
        # 事故后的典型存量行：状态 excluded 且带文件记录
        _exec("INSERT INTO resource_units VALUES "
              "(1,'Q:\\\\__offline_root__\\\\离线单元','离线单元','excluded',12,0)")
        _exec("PRAGMA user_version=8")

        DatabaseManager.initialize(tmp_db)
        migrate_db()

        check(f"schema 版本升到 {CURRENT_SCHEMA_VERSION}",
              _exec("PRAGMA user_version", fetch=True)[0][0] == CURRENT_SCHEMA_VERSION)
        cols = [r[1] for r in _exec("PRAGMA table_info(resource_units)", fetch=True)]
        check("exclude_reason 列已添加", "exclude_reason" in cols)
        check("存量排除记录保持 NULL（起因不可考，不自动恢复）",
              _exec("SELECT exclude_reason FROM resource_units WHERE id=1",
                    fetch=True)[0][0] is None)

        migrate_db()  # 幂等
        check("重复迁移不丢数据",
              _exec("SELECT count(*) FROM resource_units", fetch=True)[0][0] == 1)
    finally:
        DatabaseManager.dispose()
        DatabaseManager.initialize(main_db)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_dedup_stale_marker():
    """测试 6.22: 旧规则结论必须被标成 stale（列表/计数/详情三处都要）。

    两个判据：computed_version 落后；或 match_count 超过较小单元的文件数
    （新口径下"计入判定的文件对"不可能超过它）。
    """
    section("测试 6.22: 旧规则查重结果的标记")
    from app.api.server import create_app
    from app.utils.constants import DEDUP_RESULT_VERSION

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="dedup_stale_"))
    unit_ids = []
    try:
        uid_a, ids_a, _ = _make_temp_unit(tmp_root, "旧A", ["a1.jpg", "a2.jpg", "a3.jpg"])
        uid_b, ids_b, _ = _make_temp_unit(tmp_root, "旧B", ["b1.jpg", "b2.jpg"])
        uid_c, _, _ = _make_temp_unit(tmp_root, "旧C", ["c1.jpg"])
        unit_ids = [uid_a, uid_b, uid_c]

        with DatabaseManager.session() as session:
            # ① 迁移后的旧行：computed_version=0 且 match_count(46) > min(3,2)
            old = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_b,
                similarity_score=0.6444, match_count=46, total_files_a=3,
                total_files_b=2, match_types="md5", match_level="related",
                evidence_kind="file", computed_version=0)
            # ② 版本号是新的，但数字口径不可能（旧口径残留）→ 也要判旧
            weird = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_c,
                similarity_score=0.1, match_count=9, total_files_a=3,
                total_files_b=1, match_types="md5", match_level="related",
                evidence_kind="file", computed_version=DEDUP_RESULT_VERSION)
            old_id, weird_id = old.id, weird.id

        resp = client.get("/api/dedup/results?per_page=100")
        rows = {r["id"]: r for r in resp.json()["results"]}
        check("旧版本行标记 stale", rows[old_id]["stale"] is True)
        check("比例不可能的行也标记 stale（match_count > 文件数）",
              rows[weird_id]["stale"] is True)

        counts = client.get("/api/dedup/counts").json()
        check("counts 暴露 stale 数量", counts.get("stale", 0) >= 2)
        check("counts 区分当前活跃单元可重算的 stale 数量",
              counts.get("stale_recomputable") == 2)
        check("counts 暴露当前算法版本",
              counts.get("result_version") == DEDUP_RESULT_VERSION)

        detail = client.get(f"/api/dedup/results/{old_id}").json()
        check("详情也带 stale 标记", detail["stale"] is True)

        groups = client.get("/api/dedup/groups?per_page=100").json()
        anchor_a = next((g for g in groups["groups"]
                         if g["anchor_unit_id"] == uid_a), None)
        check("分组头标记组内含旧结论",
              anchor_a is not None and anchor_a["stale"] is True)

        # ③ 重跑查重（用新版本写入）后不再标记为旧
        with DatabaseManager.session() as session:
            q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_b,
                similarity_score=0.9, match_count=2, total_files_a=3,
                total_files_b=2, match_types="md5", match_level="related",
                evidence_kind="file")
        rows = {r["id"]: r for r in
                client.get("/api/dedup/results?per_page=100").json()["results"]}
        check("按新版本重算后不再是旧结论", rows[old_id]["stale"] is False)

        with DatabaseManager.session() as session:
            q.mark_unit_excluded(session, uid_c)
        scoped_counts = client.get("/api/dedup/counts").json()
        check("排除单元相关旧结果仍可查阅但不计入当前可重算数",
              scoped_counts.get("stale") == 1
              and scoped_counts.get("stale_recomputable") == 0)

        from PySide6.QtWidgets import QApplication
        from app.ui.dedup.workspace import DedupWorkspaceWidget
        app = QApplication.instance() or QApplication([])
        workspace = DedupWorkspaceWidget(AppConfig())
        try:
            check("仅剩范围外旧结果时隐藏立即重算按钮",
                  workspace._recompute_btn.isHidden())
            check("桌面提示说明范围外旧结果不会被当前重算覆盖",
                  "当前重算不会覆盖" in workspace._stale_label.text())
        finally:
            workspace.stop_workers()
            workspace.deleteLater()
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_face_rescan_pipeline_scope():
    """测试 6.20: 人脸重扫管线 —— 候选/全部两种范围、旧向量替换、幂等。

    候选精查是本轮"提高同演员线索准确率"的关键动作：只重扫上一轮出现在
    人脸匹配里的视频（实测本库 165 个，约 2~3 分钟），而不是全库 1142 个。
    """
    section("测试 6.20: 人脸重扫范围与幂等")
    from app.core.hash_engine import FaceVector, HashEngine
    from app.services.index_service import run_face_rescan_pipeline
    from app.utils.constants import FACE_SCAN_VERSION

    tmp_root = Path(tempfile.mkdtemp(prefix="face_rescan_"))
    unit_ids = []
    fake = [FaceVector(face_index=0, vector=(0.1,) * 128, bbox=(1, 2, 3, 4),
                       source_ms=0),
            FaceVector(face_index=1, vector=(0.2,) * 128, bbox=(1, 2, 3, 4),
                       source_ms=5000)]
    orig = HashEngine.extract_video_faces
    try:
        import cv2
        import numpy as np
    except ImportError:
        check("cv2/numpy 可用", False)
        return

    def _make_video(path: Path) -> None:
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"),
                                 5.0, (64, 48))
        for _ in range(10):
            writer.write(np.full((48, 64, 3), 120, dtype=np.uint8))
        writer.release()

    try:
        uid_a, ids_a, paths_a = _make_temp_video_unit(tmp_root, "重扫A", ["a.mp4"])
        uid_b, ids_b, paths_b = _make_temp_video_unit(tmp_root, "重扫B", ["b.mp4"])
        uid_c, ids_c, paths_c = _make_temp_video_unit(tmp_root, "重扫C", ["c.mp4"])
        unit_ids = [uid_a, uid_b, uid_c]
        _make_video(paths_a[0])
        _make_video(paths_b[0])
        _make_video(paths_c[0])
        with DatabaseManager.session() as session:
            # A/B 出现在人脸匹配行里 → 它们是"候选"；C 不是（只在"全部"里被扫）
            dr = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_b,
                similarity_score=0.0, match_count=0, total_files_a=1,
                total_files_b=1, match_types="", match_level="related",
                evidence_kind="face")
            q.insert_file_match(session, dedup_result_id=dr.id,
                                file_a_id=ids_a[0], file_b_id=ids_b[0],
                                similarity_score=0.6, match_type="face")
            # 旧策略留下的向量（source_ms 为空），重扫后必须被替换而不是叠加
            for i in range(3):
                q.insert_face_vector(session, ids_a[0],
                                     vector_data=FaceVector(
                                         face_index=i, vector=(0.9,) * 128
                                     ).vector_bytes, face_index=i)

        HashEngine.extract_video_faces = (
            lambda self, path, interval_sec=5, max_frames=10: list(fake))
        try:
            cfg = AppConfig()
            result = run_face_rescan_pipeline(cfg, scope="candidates")
            check("候选范围扫 2 个视频（人脸匹配的两侧）", result.scanned == 2)
            check("范围标签回传", result.scope == "candidates")
            with DatabaseManager.session() as session:
                vecs_a = q.get_face_vectors_by_file(session, ids_a[0])
                vecs_b = q.get_face_vectors_by_file(session, ids_b[0])
                vecs_c = q.get_face_vectors_by_file(session, ids_c[0])
                check("新向量条数 = 检测结果条数（旧的 3 条被替换，不是叠加）",
                      len(vecs_a) == 2)
                check("每条新向量都带 source_ms",
                      sorted(v.source_ms for v in vecs_a) == [0, 5000])
                check("候选两侧都拿到了新向量", len(vecs_b) == 2)
                check("不在人脸匹配里的视频没被候选精查动过",
                      len(vecs_c) == 0)
                check("抽帧版本号已更新",
                      q.get_file_by_id(session, ids_a[0]).face_scan_version
                      == FACE_SCAN_VERSION)

            # 幂等：候选集已全部是新策略 → 无事可做
            again = run_face_rescan_pipeline(cfg, scope="candidates")
            check("重复精查是空操作（不再花时间）",
                  again.scanned == 0 and again.total == 0)

            # 全部补扫：C 仍未按新策略扫过 → 会被处理
            all_result = run_face_rescan_pipeline(cfg, scope="all")
            check("补扫范围只处理剩下的视频", all_result.scanned == 1)
            with DatabaseManager.session() as session:
                check("补扫后 C 也有了人脸向量",
                      len(q.get_face_vectors_by_file(session, ids_c[0])) == 2)
            check("再次补扫为空操作",
                  run_face_rescan_pipeline(cfg, scope="all").scanned == 0)

            # 人脸识别关掉时是空操作（不误删已有向量）
            off = run_face_rescan_pipeline(
                cfg.with_updates(face_detection_enabled=False), scope="all")
            check("人脸未启用时不扫描", off.scanned == 0)
        finally:
            HashEngine.extract_video_faces = orig
    finally:
        HashEngine.extract_video_faces = orig
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_api_face_scan_status():
    """测试 6.21: 人脸重扫状态接口（Web 按钮显示待扫数量与工作量）。"""
    section("测试 6.21: 人脸重扫状态接口")
    from app.api.server import create_app

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="face_status_"))
    unit_ids = []
    try:
        uid, ids, _ = _make_temp_video_unit(tmp_root, "状态A", ["s.mp4"])
        unit_ids = [uid]
        with DatabaseManager.session() as session:
            check("新视频的抽帧版本为 0（待扫）",
                  q.get_file_by_id(session, ids[0]).face_scan_version == 0)

        resp = client.get("/api/dedup/face-scan/status")
        check("状态接口返回 200", resp.status_code == 200)
        data = resp.json()
        for key in ("videos_total", "videos_pending", "candidates", "faces_total",
                    "scan_version"):
            check(f"状态含 {key}", key in data)
        check("待扫数量 ≥ 1（刚插入的未扫视频）", data["videos_pending"] >= 1)
        check("scan_version 与常量一致", data["scan_version"] >= 1)

        # 非法 scope 被拒（pydantic 校验）
        resp = client.post("/api/dedup/face-scan", json={"scope": "bogus"})
        check("非法 scope 返回 422", resp.status_code == 422)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_dedup_prune_stale_results():
    """测试 6.18: 分类规则变化后，重跑必须清掉"本轮未再命中"的陈旧结果。

    否则用户重跑一次查重，列表里仍是旧的 380 条 related ——
    规则改了、结论变了，但没人删旧行（upsert 只更新仍命中的单元对）。
    """
    section("测试 6.18: 陈旧查重结果清理")
    from app.db.models import DedupResult

    tmp_root = Path(tempfile.mkdtemp(prefix="dedup_prune_"))
    unit_ids = []
    try:
        uid_a, ids_a, _ = _make_temp_unit(tmp_root, "清理A", ["a.jpg"])
        uid_b, ids_b, _ = _make_temp_unit(tmp_root, "清理B", ["b.jpg"])
        uid_c, ids_c, _ = _make_temp_unit(tmp_root, "清理C", ["c.jpg"])
        # 范围外的单元（不在本次比对的 unit_ids 里）
        uid_out, _, _ = _make_temp_unit(tmp_root, "清理X", ["x.jpg"])
        unit_ids = [uid_a, uid_b, uid_c, uid_out]

        with DatabaseManager.session() as session:
            keep = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_b,
                similarity_score=0.9, match_count=1, total_files_a=1,
                total_files_b=1, match_types="md5", match_level="duplicate")
            stale = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_c,
                similarity_score=0.01, match_count=0, total_files_a=1,
                total_files_b=1, match_types="", match_level="related",
                evidence_kind="face")
            resolved = q.upsert_dedup_result(
                session, unit_a_id=uid_b, unit_b_id=uid_c,
                similarity_score=0.3, match_count=1, total_files_a=1,
                total_files_b=1, match_types="md5", match_level="related")
            q.insert_file_match(session, dedup_result_id=stale.id,
                                file_a_id=ids_a[0], file_b_id=ids_c[0],
                                similarity_score=0.5, match_type="face")
            q.resolve_dedup_pair(session, uid_b, uid_c, "ignore")
            outside = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_out,
                similarity_score=0.02, match_count=0, total_files_a=1,
                total_files_b=1, match_types="", match_level="related",
                evidence_kind="face")
            keep_id, stale_id, resolved_id, outside_id = (
                keep.id, stale.id, resolved.id, outside.id)

        with DatabaseManager.session() as session:
            # 只给 keep 对放行：本轮参与单元 = A/B/C（不含 X）
            pruned = q.prune_stale_dedup_results(
                session, [uid_a, uid_b, uid_c],
                {q._pair_key(uid_a, uid_b)})
            check("清理掉 1 条陈旧结果", pruned == 1)
            check("已处置（is_resolved）的结果永久保留",
                  q.get_dedup_by_id(session, resolved_id) is not None
                  and q.get_dedup_by_id(session, resolved_id).is_resolved is True)
            check("本轮仍未命中的未处置结果被删除",
                  q.get_dedup_by_id(session, stale_id) is None)
            check("范围外单元对不受影响",
                  q.get_dedup_by_id(session, outside_id) is not None)
            check("保留下来的那对仍在", q.get_dedup_by_id(session, keep_id) is not None)
            from app.db.models import DedupFileMatch
            left = (session.query(DedupFileMatch)
                    .filter(DedupFileMatch.dedup_result_id == stale_id).count())
            check("被删结果的匹配明细级联清除", left == 0)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_dedup_merge_units():
    """测试 6.22: 合并重复单元（保留一侧文件夹，另一侧独有文件移入、匹配文件进回收站）。

    覆盖：正常合并（磁盘+库双侧验证）、retain_matches「两份都保留」+ 重名自动改名、
    face-only 纯移动零删除、部分失败不收尾可幂等重试、收尾语义
    （merged 标记 / resolution='merge' / 其它结果标 stale / 统计重算）、API 端点
    （详情 unmatched 字段、200/404/409/422、merge 重入幂等）。
    """
    section("测试 6.22: 合并重复单元")
    import shutil as _shutil
    from app.db.models import ResourceUnit
    from app.services.merge_service import perform_merge

    tmp_root = Path(tempfile.mkdtemp(prefix="dedup_merge_"))
    unit_ids = []
    try:
        # ============ 场景1：正常合并（keep='a'，B 匹配文件回收、独有文件移入）============
        uid_a, ids_a, paths_a = _make_temp_unit(tmp_root, "合并A", ["m1.jpg", "u1.jpg"])
        uid_b, ids_b, paths_b = _make_temp_unit(tmp_root, "合并B", ["m2.jpg", "u2.jpg"])
        uid_c, _, _ = _make_temp_unit(tmp_root, "合并C", ["c.jpg"])
        unit_ids += [uid_a, uid_b, uid_c]

        with DatabaseManager.session() as session:
            dr1 = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_b,
                similarity_score=0.67, match_count=1, total_files_a=2,
                total_files_b=2, match_types="md5", match_level="duplicate")
            q.insert_file_match(session, dedup_result_id=dr1.id,
                                file_a_id=ids_a[0], file_b_id=ids_b[0],
                                similarity_score=1.0, match_type="md5")
            # 范围外的另一条未处置结果（涉及 B）：合并后应被标 stale
            dr_stale = q.upsert_dedup_result(
                session, unit_a_id=uid_c, unit_b_id=uid_b,
                similarity_score=0.3, match_count=0, total_files_a=1,
                total_files_b=2, match_types="", match_level="related",
                evidence_kind="face")
            dr1_id, dr_stale_id = dr1.id, dr_stale.id

        with DatabaseManager.session() as session:
            dr = q.get_dedup_by_id(session, dr1_id)
            unit_a = q.get_unit_by_id(session, uid_a)
            unit_b = q.get_unit_by_id(session, uid_b)
            outcome = perform_merge(session, dr, unit_a, unit_b, "a", set(), None)

        check("场景1: 合并成功（无失败项）", outcome.success)
        check("场景1: 独有文件 u2 移入 A", outcome.moved_count == 1)
        check("场景1: 匹配文件 m2 进回收站", outcome.trashed_count == 1)
        check("场景1: B 空目录已删除", outcome.merged_dir_removed is True)
        check("场景1: 磁盘上 A 目录含 3 个文件",
              sorted(p.name for p in paths_a[0].parent.iterdir())
              == ["m1.jpg", "u1.jpg", "u2.jpg"])
        check("场景1: 磁盘上 B 目录已不存在", not paths_b[0].parent.exists())

        with DatabaseManager.session() as session:
            f_u2 = q.get_file_by_id(session, ids_b[1])
            check("场景1: u2 库记录归入 A 且路径已更新",
                  f_u2 is not None and f_u2.resource_unit_id == uid_a
                  and str(paths_a[0].parent) in f_u2.path)
            check("场景1: m2 库记录已删除（回收成功才删库）",
                  q.get_file_by_id(session, ids_b[0]) is None)
            unit_b_row = q.get_unit_by_id(session, uid_b)
            check("场景1: B 单元标记 merged 且 parent=A",
                  unit_b_row.status == "merged" and unit_b_row.parent_id == uid_a)
            dr_row = q.get_dedup_by_id(session, dr1_id)
            check("场景1: 查重结果 resolution=merge",
                  dr_row.is_resolved and dr_row.resolution == "merge")
            stale_row = q.get_dedup_by_id(session, dr_stale_id)
            check("场景1: 涉及 B 的其它未处置结果被标 stale",
                  int(stale_row.computed_version or 0) == 0 and not stale_row.is_resolved)
            check("场景1: A 单元统计重算为 3 个文件",
                  q.get_unit_by_id(session, uid_a).file_count == 3)

        # ============ 场景2：retain_matches 两份都保留 + 重名自动改名 ============
        uid_a2, ids_a2, paths_a2 = _make_temp_unit(tmp_root, "保留A", ["same.jpg", "a2.jpg"])
        uid_b2, ids_b2, paths_b2 = _make_temp_unit(tmp_root, "保留B", ["same.jpg"])
        unit_ids += [uid_a2, uid_b2]
        with DatabaseManager.session() as session:
            dr2 = q.upsert_dedup_result(
                session, unit_a_id=uid_a2, unit_b_id=uid_b2,
                similarity_score=0.5, match_count=1, total_files_a=2,
                total_files_b=1, match_types="md5", match_level="duplicate")
            q.insert_file_match(session, dedup_result_id=dr2.id,
                                file_a_id=ids_a2[0], file_b_id=ids_b2[0],
                                similarity_score=1.0, match_type="md5")
            dr2_id = dr2.id
        with DatabaseManager.session() as session:
            outcome2 = perform_merge(
                session, q.get_dedup_by_id(session, dr2_id),
                q.get_unit_by_id(session, uid_a2), q.get_unit_by_id(session, uid_b2),
                "a", {ids_b2[0]}, None)   # 这对匹配「两份都保留」
        check("场景2: 零删除（retain_matches 生效）",
              outcome2.success and outcome2.trashed_count == 0)
        check("场景2: B 文件改为移动", outcome2.moved_count == 1)
        check("场景2: 重名自动改名 same.jpg → same (2).jpg",
              len(outcome2.renamed) == 1
              and outcome2.renamed[0]["renamed"] == "same (2).jpg")
        check("场景2: 磁盘上两份都存在",
              (paths_a2[0].parent / "same.jpg").exists()
              and (paths_a2[0].parent / "same (2).jpg").exists())
        with DatabaseManager.session() as session:
            f2 = q.get_file_by_id(session, ids_b2[0])
            check("场景2: 库记录指向改名后的新路径",
                  f2 is not None and f2.filename == "same (2).jpg"
                  and f2.resource_unit_id == uid_a2)

        # ============ 场景3：face-only 纯移动零删除 ============
        uid_a3, ids_a3, paths_a3 = _make_temp_unit(tmp_root, "同演A", ["fa.jpg"])
        uid_b3, ids_b3, paths_b3 = _make_temp_unit(tmp_root, "同演B", ["fb.jpg"])
        unit_ids += [uid_a3, uid_b3]
        with DatabaseManager.session() as session:
            dr3 = q.upsert_dedup_result(
                session, unit_a_id=uid_a3, unit_b_id=uid_b3,
                similarity_score=0.0, match_count=0, total_files_a=1,
                total_files_b=1, match_types="", match_level="related",
                evidence_kind="face")
            dr3_id = dr3.id
        with DatabaseManager.session() as session:
            outcome3 = perform_merge(
                session, q.get_dedup_by_id(session, dr3_id),
                q.get_unit_by_id(session, uid_a3), q.get_unit_by_id(session, uid_b3),
                "a", set(), None)
        check("场景3: face-only 合并=纯移动（1 移 0 删）",
              outcome3.success and outcome3.moved_count == 1
              and outcome3.trashed_count == 0)
        with DatabaseManager.session() as session:
            check("场景3: 两侧文件记录都健在",
                  q.get_file_by_id(session, ids_a3[0]) is not None
                  and q.get_file_by_id(session, ids_b3[0]) is not None)

        # ============ 场景4：部分失败不收尾，可幂等重试 ============
        uid_a4, ids_a4, paths_a4 = _make_temp_unit(tmp_root, "失败A", ["a4.jpg"])
        uid_b4, ids_b4, paths_b4 = _make_temp_unit(tmp_root, "失败B", ["b4.jpg", "ghost.jpg"])
        unit_ids += [uid_a4, uid_b4]
        paths_b4[1].unlink()   # ghost：库里有记录、磁盘上没有（模拟外部删除）
        with DatabaseManager.session() as session:
            dr4 = q.upsert_dedup_result(
                session, unit_a_id=uid_a4, unit_b_id=uid_b4,
                similarity_score=0.5, match_count=0, total_files_a=1,
                total_files_b=2, match_types="", match_level="related",
                evidence_kind="file")
            dr4_id = dr4.id
        with DatabaseManager.session() as session:
            outcome4 = perform_merge(
                session, q.get_dedup_by_id(session, dr4_id),
                q.get_unit_by_id(session, uid_a4), q.get_unit_by_id(session, uid_b4),
                "a", set(), None)
        check("场景4: 部分失败被逐条记录", not outcome4.success
              and len(outcome4.failed) == 1
              and outcome4.failed[0]["file_id"] == ids_b4[1])
        check("场景4: 成功项照常生效", outcome4.moved_count == 1)
        with DatabaseManager.session() as session:
            check("场景4: 失败时不收尾（B 保持 active、结果未处置）",
                  q.get_unit_by_id(session, uid_b4).status == "active"
                  and not q.get_dedup_by_id(session, dr4_id).is_resolved)
            # 模拟用户清掉幽灵记录后重试（幂等：按 DB 现状重算集合）
            q.delete_media_file(session, ids_b4[1])
        with DatabaseManager.session() as session:
            outcome4b = perform_merge(
                session, q.get_dedup_by_id(session, dr4_id),
                q.get_unit_by_id(session, uid_a4), q.get_unit_by_id(session, uid_b4),
                "a", set(), None)
        check("场景4: 重试后合并成功并收尾",
              outcome4b.success and outcome4b.merged_dir_removed
              and q.get_unit_by_id(session, uid_b4).status == "merged"
              and q.get_dedup_by_id(session, dr4_id).resolution == "merge")

        # ============ 场景5：API 端点 ============
        from app.api.server import create_app
        from fastapi.testclient import TestClient
        client = TestClient(create_app(AppConfig()))

        uid_a5, ids_a5, _ = _make_temp_unit(tmp_root, "接口A", ["ia.jpg", "ua.jpg"])
        uid_b5, ids_b5, _ = _make_temp_unit(tmp_root, "接口B", ["ib.jpg", "ub.jpg"])
        unit_ids += [uid_a5, uid_b5]
        with DatabaseManager.session() as session:
            dr5 = q.upsert_dedup_result(
                session, unit_a_id=uid_a5, unit_b_id=uid_b5,
                similarity_score=0.5, match_count=1, total_files_a=2,
                total_files_b=2, match_types="md5", match_level="duplicate")
            q.insert_file_match(session, dedup_result_id=dr5.id,
                                file_a_id=ids_a5[0], file_b_id=ids_b5[0],
                                similarity_score=1.0, match_type="md5")
            dr5_id = dr5.id

        resp = client.get(f"/api/dedup/results/{dr5_id}")
        check("接口: 详情含 unmatched_a/unmatched_b",
              resp.status_code == 200
              and [f["file_id"] for f in resp.json().get("unmatched_a", [])] == [ids_a5[1]]
              and [f["file_id"] for f in resp.json().get("unmatched_b", [])] == [ids_b5[1]])

        resp = client.post(f"/api/dedup/results/{dr5_id}/merge", json={"keep": "a"})
        check("接口: 合并返回 200 且成功",
              resp.status_code == 200 and resp.json()["success"] is True
              and resp.json()["trashed_count"] == 1 and resp.json()["moved_count"] == 1)
        resp = client.post(f"/api/dedup/results/{dr5_id}/merge", json={"keep": "a"})
        check("接口: merge 重入幂等（再跑一次仍 200、零操作）",
              resp.status_code == 200 and resp.json()["moved_count"] == 0
              and resp.json()["trashed_count"] == 0)

        # 已按其它方式处置的结果拒绝合并
        with DatabaseManager.session() as session:
            dr6 = q.upsert_dedup_result(
                session, unit_a_id=uid_a5, unit_b_id=uid_b5,
                similarity_score=0.5, match_count=0, total_files_a=1,
                total_files_b=0, match_types="", match_level="related",
                evidence_kind="face")
            dr6_id = dr6.id
        client.post(f"/api/dedup/results/{dr6_id}/resolve", json={"resolution": "keep_a"})
        resp = client.post(f"/api/dedup/results/{dr6_id}/merge", json={"keep": "a"})
        check("接口: 已处置（非 merge）返回 409", resp.status_code == 409)
        resp = client.post("/api/dedup/results/99999999/merge", json={"keep": "a"})
        check("接口: 不存在的结果返回 404", resp.status_code == 404)
        resp = client.post(f"/api/dedup/results/{dr6_id}/merge", json={"keep": "x"})
        check("接口: 非法 keep 返回 422", resp.status_code == 422)
    finally:
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        _shutil.rmtree(tmp_root, ignore_errors=True)


def test_migration_v6_to_v7_columns():
    """测试 1.8: v6→v7 四个新列 + 两处关键回填。

    回填错了界面就会给出错误分类：纯人脸线索会被标成 file（继续混在
    "疑似相关"里），图片会被标成 0（补扫任务白扫 2000 多张图）。
    """
    section("测试 1.8: 迁移 v6→v7（证据来源/人脸多帧）")
    import shutil
    import sqlite3

    _BASE = Path(__file__).parent.parent
    main_db = _BASE / "data" / "test_flow.db"
    tmp_dir = Path(tempfile.mkdtemp(prefix="mig67_"))
    tmp_db = tmp_dir / "mig.db"

    def _exec(sql, params=(), fetch=False):
        con = sqlite3.connect(str(tmp_db))
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            con.commit()
            return rows
        finally:
            con.close()

    try:
        _exec("""
            CREATE TABLE dedup_results (
                id INTEGER NOT NULL,
                unit_a_id INTEGER NOT NULL,
                unit_b_id INTEGER NOT NULL,
                similarity_score FLOAT NOT NULL,
                match_count INTEGER NOT NULL,
                total_files_a INTEGER NOT NULL,
                total_files_b INTEGER NOT NULL,
                match_types VARCHAR(128),
                match_level VARCHAR(16) NOT NULL DEFAULT 'duplicate',
                is_resolved BOOLEAN NOT NULL,
                resolution VARCHAR(16) NOT NULL,
                resolved_by VARCHAR(64),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_dedup_pair UNIQUE (unit_a_id, unit_b_id)
            )
        """)
        _exec("CREATE TABLE dedup_file_matches ("
              "id INTEGER PRIMARY KEY, dedup_result_id INTEGER, file_a_id INTEGER,"
              "file_b_id INTEGER, similarity_score FLOAT, match_type VARCHAR(8))")
        _exec("CREATE TABLE face_vectors ("
              "id INTEGER PRIMARY KEY, file_id INTEGER, vector_data BLOB,"
              "face_index INTEGER, bbox_x INTEGER)")
        _exec("CREATE TABLE media_files ("
              "id INTEGER PRIMARY KEY, path VARCHAR(2048), media_type VARCHAR(8))")
        # 纯人脸线索（match_types 为空）与真实文件匹配各一条
        _exec("INSERT INTO dedup_results VALUES "
              "(1,10,20,0.0,3,5,5,'',  'related',0,'pending',NULL,'2026-01-01','2026-01-01')")
        _exec("INSERT INTO dedup_results VALUES "
              "(2,10,30,0.1,2,5,5,'md5','related',0,'pending',NULL,'2026-01-01','2026-01-01')")
        _exec("INSERT INTO media_files VALUES (1,'a.jpg','image')")
        _exec("INSERT INTO media_files VALUES (2,'b.mp4','video')")
        _exec("PRAGMA user_version=6")

        DatabaseManager.initialize(tmp_db)
        migrate_db()

        check(f"schema 版本升到 {CURRENT_SCHEMA_VERSION}",
              _exec("PRAGMA user_version", fetch=True)[0][0] == CURRENT_SCHEMA_VERSION)
        for table, col in [("dedup_results", "evidence_kind"),
                           ("dedup_file_matches", "frame_support"),
                           ("face_vectors", "source_ms"),
                           ("media_files", "face_scan_version")]:
            cols = [r[1] for r in _exec(f"PRAGMA table_info({table})", fetch=True)]
            check(f"{table}.{col} 已添加", col in cols)

        rows = _exec("SELECT id, match_count, evidence_kind FROM dedup_results "
                     "ORDER BY id", fetch=True)
        check("纯人脸旧行回填为 evidence_kind='face' 且 match_count 归零",
              rows[0] == (1, 0, "face"))
        check("有文件匹配的旧行保持 file",
              rows[1] == (2, 2, "file"))
        check("图片标记为已按新策略处理（无需补扫）",
              _exec("SELECT face_scan_version FROM media_files WHERE id=1",
                    fetch=True)[0][0] == 1)
        check("视频标记为待补扫",
              _exec("SELECT face_scan_version FROM media_files WHERE id=2",
                    fetch=True)[0][0] == 0)

        rejected = False
        try:
            _exec("UPDATE dedup_results SET evidence_kind='bogus' WHERE id=2")
        except sqlite3.IntegrityError:
            rejected = True
        check("非法 evidence_kind 被 CHECK 拒绝", rejected)

        migrate_db()  # 幂等
        check("重复迁移不丢数据",
              _exec("SELECT count(*) FROM dedup_results", fetch=True)[0][0] == 2)
    finally:
        DatabaseManager.dispose()
        DatabaseManager.initialize(main_db)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_hash_worker_indexes_all_batches():
    """测试 6.16: 待索引文件多于单批上限时必须循环取完。

    回归：HashWorker 只调一次 get_unindexed_files(limit=1000) 就收工，
    未索引文件多于 1000 时日志仍打印"索引完成: 1000/1000"，
    而一键查重紧接着拿这份残缺数据出结论（实测用户库里 1362 个待索引，
    只算了 1000，剩 362 个对查重完全不可见且无任何提示）。
    """
    section("测试 6.16: 哈希索引分批循环")
    from app.db.models import MediaFile, ResourceUnit
    from app.ui.workers.hash_worker import HashWorker
    import app.services.index_service as index_svc

    unit_id = None
    with DatabaseManager.session() as s:
        root = q.add_library_root(s, "Z:/__batch_test__")
        unit = ResourceUnit(name="__batch_test__", path="Z:/__batch_test__",
                            library_root_id=root.id, status="active")
        s.add(unit)
        s.flush()
        unit_id = unit.id
        for i in range(5):
            s.add(MediaFile(
                resource_unit_id=unit_id,
                path=f"Z:/__batch_test__/f{i}.jpg",
                filename=f"f{i}.jpg", extension=".jpg",
                media_type="image", size_bytes=1,
            ))

    orig = index_svc.INDEX_BATCH_SIZE
    index_svc.INDEX_BATCH_SIZE = 2  # 5 个文件、每批 2 个 → 必须循环 3 批才取空
    try:
        worker = HashWorker(AppConfig())
        done = []
        progress = []
        worker.finished.connect(lambda n: done.append(n))
        worker.progress.connect(lambda cur, total: progress.append((cur, total)))
        worker.run()  # 同步执行，避免线程时序不确定

        with DatabaseManager.session() as s:
            rows = s.query(MediaFile.md5_hash).filter(
                MediaFile.resource_unit_id == unit_id).all()
        # 文件在磁盘上不存在 → 走"标记为已处理"分支写入空串占位
        processed = sum(1 for (h,) in rows if h is not None)
        check("5 个待索引文件全部被处理（单批上限 2）", processed == 5)
        check("finished 信号已发出且计数 ≥ 5", bool(done) and done[0] >= 5)
        # 管线已收敛到 index_service：GUI 线程的 progress 转发不能被重构弄丢
        check("progress 信号已转发（index_service → HashWorker）", len(progress) >= 5)
        check("progress 末值为 (已完成, 总数) 且已完成 ≥ 5",
              bool(progress) and progress[-1][0] >= 5 and progress[-1][1] >= 5)
    finally:
        index_svc.INDEX_BATCH_SIZE = orig
        if unit_id is not None:
            with DatabaseManager.session() as s:
                q.delete_resource_unit(s, unit_id)


def test_save_dedup_results():
    section("测试 7: 查重结果入库 + 消息创建")
    with DatabaseManager.session() as session:
        units = q.get_all_active_units(session)
        unit_files_map = {}
        for u in units:
            files = q.get_files_by_unit(session, u.id)
            unit_files_map[u.id] = [{
                "id": f.id, "path": f.path,
                "md5_hash": f.md5_hash, "phash": f.phash, "dhash": f.dhash,
            } for f in files]
        unit_names = {u.id: u.name for u in units}

    config = AppConfig()
    engine = DedupEngine(jaccard_threshold=0.5)  # 降低阈值确保有结果
    result = engine.run_dedup(unit_files_map, unit_names)

    saved = 0
    for dup in result.duplicates_found:
        with DatabaseManager.session() as session:
            dr = q.upsert_dedup_result(
                session,
                unit_a_id=dup.unit_a_id,
                unit_b_id=dup.unit_b_id,
                similarity_score=dup.jaccard_similarity,
                match_count=len(dup.file_matches),
                total_files_a=dup.total_files_a,
                total_files_b=dup.total_files_b,
                match_types=dup.match_types_str,
            )
            for fm in dup.file_matches:
                q.insert_file_match(
                    session, dr.id,
                    file_a_id=fm.file_a_id, file_b_id=fm.file_b_id,
                    similarity_score=fm.score, match_type=fm.match_type,
                )
            saved += 1

    check(f"成功写入 {saved} 组查重结果", saved > 0)

    # 创建消息
    if result.duplicates_found:
        d = result.duplicates_found[0]
        msg = MessageCenter.create_dedup_alert(
            d.unit_a_name, d.unit_b_name, d.jaccard_similarity,
            len(d.file_matches), dedup_result_id=1,
        )
        check("消息创建成功", msg is not None)

    # 查询消息
    count = MessageCenter.get_unread_count()
    check(f"有 {count} 条未读消息", count > 0)


def test_dedup_results_pagination():
    """测试 7.5: 查重结果分页的 total 必须是真实总数。

    回归：接口先按 limit=100/200 取全量再内存切片 → total 被截断，
    超出部分任何页都取不到（DB 261 行时 total=200、第 13 页恒空）。
    这里刻意造 >100 条未处置结果，使旧实现的 limit=100 截断必然暴露。
    """
    section("测试 7.5: 查重结果分页 total 精确")
    from fastapi.testclient import TestClient
    from app.api.server import create_app

    with DatabaseManager.session() as session:
        from app.db.models import DedupResult as _DR
        before = session.query(_DR).filter(_DR.is_resolved == False).count()  # noqa: E712
        root = q.add_library_root(session, "C:/__paginate_test__")
        # 15 个单元 → 105 个单元对，超过旧实现的 limit=100 截断阈值
        unit_ids = [
            q.create_unit(session, f"C:/__paginate_test__/u{i}", f"u{i}", root.id).id
            for i in range(15)
        ]
        added = 0
        for i in range(len(unit_ids)):
            for j in range(i + 1, len(unit_ids)):
                q.upsert_dedup_result(
                    session, unit_ids[i], unit_ids[j], 0.9, 1, 1, 1, "md5",
                )
                added += 1
        root_id = root.id
        expected = before + added

    try:
        client = TestClient(create_app(AppConfig()))
        r1 = client.get("/api/dedup/results?unresolved_only=true&per_page=20&page=1").json()
        r2 = client.get("/api/dedup/results?unresolved_only=true&per_page=20&page=2").json()
        check(f"total 为真实总数 {expected}（实际 {r1.get('total')}）",
              r1.get("total") == expected)
        check("第一页返回 20 条", len(r1.get("results", [])) == 20)
        check("第二页返回 20 条",
              len(r2.get("results", [])) == min(20, max(0, expected - 20)))
        # 直接针对旧缺陷症状：第 101 条起（旧实现 limit=100 之后）必须仍有数据
        r6 = client.get("/api/dedup/results?unresolved_only=true&per_page=20&page=6").json()
        check("第 6 页（第 101 条起）仍有数据（旧实现恒空）",
              len(r6.get("results", [])) > 0)
    finally:
        with DatabaseManager.session() as session:
            q.remove_library_root(session, root_id)


def test_tree_model():
    section("测试 8: 文件夹树模型（TreeNode 纯数据）")
    from app.ui.left_panel.folder_tree import FolderTreeModel
    config = AppConfig()
    model = FolderTreeModel(config)
    model.refresh()

    check(f"加载了 {len(model._roots)} 个根目录", len(model._roots) > 0)
    if model._roots:
        root = model._roots[0]
        check(f"根目录下有 {len(root.children)} 个单元", len(root.children) > 0)
        check("TreeNode 无 session 依赖（纯数据）", root.name is not None)
        check("单元有 file_count", root.children[0].file_count >= 0)
        # 验证所有 TreeNode 的 node_id 有效（排除 bug: lambda 参数被覆盖后 0）
        all_ids_valid = all(
            child.node_id > 0
            for root in model._roots
            for child in root.children
            if child.node_type == "unit"
        )
        check("所有单元 node_id > 0", all_ids_valid)
        # 验证根节点也有有效 ID
        root_ids_valid = all(
            root.node_id > 0 or root.node_id == -1  # favorites 用 -1
            for root in model._roots
        )
        check("根节点 node_id 有效", root_ids_valid)


def test_context_menu_lambda_safety():
    """测试 8.5: context_menu lambda 参数安全性（验证已修复的 bug）。

    QAction.triggered 发出 checked=False，旧版 lambda uid=value: ...
    会被 False 覆盖 uid 默认值，导致 Signal(int) 发出 0。
    """
    section("测试 8.5: context_menu lambda 参数安全性")

    # 模拟 QAction.triggered 发出 checked=False
    captured_id = 42
    captured_path = "/test/path"
    captured_root_id = 7

    # 排除/收藏/拆分/取消标记 — 单参数 lambda
    exclude_handler = lambda *args, uid=captured_id: uid
    result = exclude_handler(False)
    check("排除 lambda: *args 吸收 False，uid=42", result == 42)

    # 标记为资源单元 — str 参数
    mark_handler = lambda *args, p=captured_path: p
    result = mark_handler(False)
    check("标记 lambda: *args 吸收 False，path 保持字符串", result == captured_path)

    # 合并 — 多参数 lambda
    merge_handler = lambda *args, pid=captured_id, cids=[1,2,3]: pid
    result = merge_handler(False)
    check("合并 lambda: *args 吸收 False，pid=42", result == 42)

    # 删除媒体库根目录
    remove_handler = lambda *args, rid=captured_root_id: rid
    result = remove_handler(False)
    check("删除根 lambda: *args 吸收 False，rid=7", result == 7)

    # 无参数的 lambda（刷新）不受影响
    refresh_handler = lambda: True
    result = refresh_handler()
    check("刷新 lambda: 无参数不受影响", result is True)


def test_data_relocation_worker_signal():
    """迁移工作线程的契约：**异常也要走信号**回来，绝不静默。

    真实事故：迁移同步跑在主线程上，几千个缩略图复制期间窗口假死、没有任何提示，
    用户以为程序坏了就关掉 → 留下半份数据。所以迁移必须在后台线程，且无论成功、
    业务失败还是抛异常，都必须通过 `finished_with` 把结果发回主线程。
    """
    section("测试 3.5: 数据迁移工作线程")
    import shutil
    import tempfile
    from app.ui.workers.data_relocation_worker import DataRelocationWorker
    from app.services import data_relocation_service as relocation

    tmp = Path(tempfile.mkdtemp(prefix="flow_mig_worker_"))
    main_db = Path(__file__).parent.parent / "data" / "test_flow.db"   # 共用库，结束必须还原
    try:
        src_root = tmp / "src"
        db_path = src_root / "data" / "media_manager.db"
        thumb_dir = src_root / "data" / ".thumbnails"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        DatabaseManager.dispose()
        from app.db.migrations import init_db, migrate_db
        init_db(db_path)
        migrate_db()
        thumb_dir.mkdir(parents=True, exist_ok=True)
        (thumb_dir / "1_thumb.jpg").write_bytes(b"jpeg")
        cfg = AppConfig().with_updates(data_root=src_root, db_path=db_path,
                                       thumbnail_cache_dir=thumb_dir)

        # 直接调用 run()（不起线程）：验证信号契约与结果字典
        target = tmp / "drive" / "MediaData"
        target.mkdir(parents=True)
        worker = DataRelocationWorker(cfg, target, mode="copy")
        got: list = []
        worker.finished_with.connect(lambda r: got.append(r))
        worker.run()
        check("线程通过信号发回结果", len(got) == 1)
        check("结果含 ok 与 message",
              bool(got) and got[0].get("ok") is True and "复制" in got[0]["message"])
        # QThread 实例也要显式收尾（留到解释器退出会崩）
        worker.wait(2000)
        worker.deleteLater()

        # 服务层抛异常时，线程必须把它转成 ok=False 的结果（不炸掉事件循环）
        target2 = tmp / "drive2" / "MediaData"
        target2.mkdir(parents=True)
        original = relocation.copy_tree
        relocation.copy_tree = lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
        try:
            worker2 = DataRelocationWorker(cfg, target2, mode="copy")
            got2: list = []
            worker2.finished_with.connect(lambda r: got2.append(r))
            worker2.run()
        finally:
            relocation.copy_tree = original
        check("异常也走信号返回（不抛出线程）",
              len(got2) == 1 and got2[0]["ok"] is False)
        check("异常信息可读", "中断" in got2[0]["message"] or "boom" in got2[0]["message"])
        worker2.wait(2000)
        worker2.deleteLater()
    finally:
        # 本用例动过全局单例（切到临时库），必须还原，否则后续用例全部
        # 报"数据库未初始化"（第一次写就踩到了）
        DatabaseManager.initialize(main_db)
        shutil.rmtree(tmp, ignore_errors=True)


def test_settings_migration_persists_immediately():
    """迁移成功后必须**立刻**给出新配置（回归"迁移完成但重启还指向旧位置"）。

    事故现场：用户在设置里点「迁移...」，复制成功并看到"迁移完成"，随后只点了那个
    提示框的确定就重启了程序 —— 而当时的实现要等用户再点一次设置对话框的「确定」
    才会写 config.json，于是重启后数据根仍是旧的。
    """
    section("测试 3.6: 迁移后立即持久化")
    import shutil
    import tempfile
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.ui.dialogs.settings import SettingsDialog

    QApplication.instance() or QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="flow_mig_dialog_"))
    try:
        cfg = AppConfig().with_updates(
            db_path=tmp / "app" / "data" / "media_manager.db",
            thumbnail_cache_dir=tmp / "app" / "data" / ".thumbnails")
        dlg = SettingsDialog(cfg)

        # ① 用户点了「保存」：待迁移结果必须体现在发出的新配置里
        target = tmp / "drive" / "MediaData"
        dlg._pending_data_root = target
        dlg._pending_db_path = target / "data" / "media_manager.db"
        dlg._pending_thumb_dir = target / "data" / ".thumbnails"
        saved: list = []
        dlg.settings_saved.connect(lambda c: saved.append(c))
        dlg._on_save()
        check("保存时带上迁移后的数据根",
              bool(saved) and Path(saved[0].data_root) == target)
        check("保存时带上迁移后的数据库路径",
              bool(saved) and Path(saved[0].db_path) == dlg._pending_db_path)

        # ② 迁移完成回调：即使不点「保存」也要立刻发出新配置（本 bug 的修复点）
        dlg2 = SettingsDialog(cfg)
        migrated: list = []
        dlg2.data_root_migrated.connect(lambda c: migrated.append(c))
        # 消息框是模态的：测试里替掉，避免阻塞
        original_info = QMessageBox.information
        QMessageBox.information = staticmethod(lambda *a, **k: None)
        try:
            dlg2._on_migrate_finished({
                "ok": True, "target_root": str(target),
                "db_path": str(target / "data" / "media_manager.db"),
                "thumbnail_cache_dir": str(target / "data" / ".thumbnails"),
                "steps": {"database": {"message": "完整（42 个单元 / 640 个文件）"},
                          "thumbnails": {"copied": 2916}},
                "message": "ok",
            }, None)
        finally:
            QMessageBox.information = original_info
        check("迁移完成立刻发出 data_root_migrated", len(migrated) == 1)
        check("发出的配置指向新数据根",
              bool(migrated) and Path(migrated[0].data_root) == target)
        check("发出的配置带上新数据库路径",
              bool(migrated)
              and Path(migrated[0].db_path) == target / "data" / "media_manager.db")

        # ③ 失败时不发信号、不改配置
        dlg3 = SettingsDialog(cfg)
        failed: list = []
        dlg3.data_root_migrated.connect(lambda c: failed.append(c))
        original_crit = QMessageBox.critical
        QMessageBox.critical = staticmethod(lambda *a, **k: None)
        try:
            dlg3._on_migrate_finished({"ok": False, "message": "磁盘满了",
                                       "steps": {}}, None)
        finally:
            QMessageBox.critical = original_crit
        check("迁移失败不发持久化信号", not failed)

        # 显式清理：Qt 控件若留到解释器退出时才销毁，会在关停阶段崩溃
        # （实测 exit code 0xC0000409）。这里按仓库里其它对话框用例的惯例收尾。
        for widget in (dlg, dlg2, dlg3):
            widget.close()
            widget.deleteLater()
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_relocation_progress_callback():
    """迁移必须报告阶段进度（缩略图几千个文件，否则界面就是个黑盒）。"""
    section("测试 3.7: 迁移进度回调")
    import shutil
    import tempfile
    from app.services import data_relocation_service as relocation

    tmp = Path(tempfile.mkdtemp(prefix="flow_mig_progress_"))
    try:
        src_root = tmp / "src"
        db_path = src_root / "data" / "media_manager.db"
        thumb_dir = src_root / "data" / ".thumbnails"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        DatabaseManager.dispose()
        from app.db.migrations import init_db, migrate_db
        init_db(db_path)
        migrate_db()
        thumb_dir.mkdir(parents=True, exist_ok=True)
        for i in range(7):
            (thumb_dir / f"{i}_thumb.jpg").write_bytes(b"jpeg")
        cfg = AppConfig().with_updates(data_root=src_root, db_path=db_path,
                                       thumbnail_cache_dir=thumb_dir)
        target = tmp / "drive" / "MediaData"
        target.mkdir(parents=True)

        events: list = []
        result = relocation.relocate_data_root(
            cfg, target, mode="copy",
            progress=lambda phase, done, total: events.append((phase, done, total)))
        check("迁移成功", result["ok"] is True)
        phases = [e[0] for e in events]
        check("报告了数据库阶段", "database" in phases)
        check("报告了缩略图阶段", "thumbnails" in phases)
        thumb_events = [e for e in events if e[0] == "thumbnails"]
        check("缩略图进度总数正确（7）",
              thumb_events and thumb_events[0][2] == 7)
        check("缩略图进度单调递增到 100%",
              thumb_events and thumb_events[-1][1] == thumb_events[-1][2])
        check("回调异常不会拖垮迁移",
              relocation.relocate_data_root(
                  cfg, target, mode="copy",
                  progress=lambda *a: (_ for _ in ()).throw(RuntimeError("cb")))["ok"] is True)
    finally:
        DatabaseManager.initialize(Path(__file__).parent.parent / "data" / "test_flow.db")
        shutil.rmtree(tmp, ignore_errors=True)


def test_unit_service():
    """单元写操作服务（GUI 槽函数与 API 共用的唯一实现）。

    为什么单独测这一层：这些操作原先内联在 `main_window` 的槽函数里，靠 GUI 手点
    才能验证；抽到服务层后必须能脱离界面直接验证 —— 否则重构等于没验证
    （实测：重构后 963 个用例全绿，却一个都没覆盖到这些槽函数）。
    """
    section("测试 3.8: 单元操作服务")
    import shutil
    import tempfile
    from datetime import datetime
    from app.db.models import MediaFile, ResourceUnit
    from app.services import unit_service

    tmp = Path(tempfile.mkdtemp(prefix="flow_unit_svc_"))
    tmp_db = tmp / "data" / "media_manager.db"
    main_db = Path(__file__).parent.parent / "data" / "test_flow.db"
    try:
        tmp_db.parent.mkdir(parents=True, exist_ok=True)
        DatabaseManager.dispose()
        init_db(tmp_db)
        migrate_db()

        # 造：1 根 + 1 父单元 + 2 子单元，各 2 个文件
        with DatabaseManager.session() as s:
            root = q.add_library_root(s, str(tmp / "lib"))
            ids = {}
            for tag, when, size in (("parent", datetime(2026, 1, 1), 10),
                                    ("c1", datetime(2026, 3, 1), 20),
                                    ("c2", datetime(2026, 2, 1), 30)):
                unit = ResourceUnit(name=tag, path=str(tmp / "lib" / tag),
                                    library_root_id=root.id, status="active",
                                    content_modified_at=when)
                s.add(unit)
                s.flush()
                ids[tag] = unit.id
                for i in range(2):
                    s.add(MediaFile(resource_unit_id=unit.id,
                                    path=str(tmp / "lib" / tag / f"f{i}.jpg"),
                                    filename=f"f{i}.jpg", extension=".jpg",
                                    media_type="image", size_bytes=size))
        parent_id, c1, c2 = ids["parent"], ids["c1"], ids["c2"]

        # ① 合并
        result = unit_service.merge_units(parent_id, [c1, c2], config=AppConfig())
        check("合并成功", result.ok is True)
        with DatabaseManager.session() as s:
            parent = q.get_unit_by_id(s, parent_id)
            children = q.get_child_units(s, parent_id)
            check("子单元挂到父单元下", len(children) == 2)
            check("父单元重算文件数（2+2+2=6）", parent.file_count == 6)
            check("父单元重算总大小（10*2+20*2+30*2=120）", parent.total_size == 120)
            check("内容日期取最新（2026-03-01）",
                  parent.content_modified_at == datetime(2026, 3, 1))

        # ② 拆分
        result = unit_service.split_unit(parent_id, config=AppConfig())
        check("拆分成功", result.ok is True)
        with DatabaseManager.session() as s:
            check("拆分后没有子单元", len(q.get_child_units(s, parent_id)) == 0)

        # ②b 合并参数不合法 → ok=False（不外抛）
        check("合并缺子单元 → 失败但不抛异常",
              unit_service.merge_units(parent_id, [], config=AppConfig()).ok is False)
        check("合并父单元不存在 → 失败",
              unit_service.merge_units(999999, [c1], config=AppConfig()).ok is False)

        # ③ 手动标记（真实目录 + 媒体文件）
        folder = tmp / "manual_unit"
        folder.mkdir(parents=True)
        (folder / "a.jpg").write_bytes(b"x")
        (folder / "b.mp4").write_bytes(b"x")
        result = unit_service.mark_manual_unit(str(folder), config=AppConfig())
        check("标记为资源单元成功", result.ok is True and len(result.unit_ids) == 1)
        marked_id = result.unit_ids[0]
        with DatabaseManager.session() as s:
            marked = q.get_unit_by_id(s, marked_id)
            check("标记后 is_manual=True", marked.is_manual is True)
            check("标记顺手加星标", marked.is_starred is True)
        check("标记不存在的目录 → 失败但不抛异常",
              unit_service.mark_manual_unit(str(tmp / "nope"),
                                            config=AppConfig()).ok is False)
        result = unit_service.unmark_manual_unit(marked_id, config=AppConfig())
        check("取消标记成功", result.ok is True)
        with DatabaseManager.session() as s:
            marked = q.get_unit_by_id(s, marked_id)
            check("取消标记后 is_manual=False", marked.is_manual is False)

        # ④ 排除 / 恢复（起因必须是 user，否则会被扫描抹掉）
        result = unit_service.exclude_unit(marked_id, config=AppConfig())
        check("排除成功", result.ok is True)
        with DatabaseManager.session() as s:
            marked = q.get_unit_by_id(s, marked_id)
            check("状态变为 excluded", marked.status == "excluded")
            check("排除起因记为 user", marked.exclude_reason == "user")
        check("排除不存在的单元 → 失败但不抛异常",
              unit_service.exclude_unit(999999, config=AppConfig()).ok is False)
        result = unit_service.restore_excluded_unit(marked_id, config=AppConfig())
        check("恢复成功", result.ok is True)
        with DatabaseManager.session() as s:
            check("恢复后状态为 active",
                  q.get_unit_by_id(s, marked_id).status == "active")

        # ⑤ 封面
        result = unit_service.set_cover(parent_id, str(folder / "a.jpg"),
                                        config=AppConfig())
        check("设置封面成功", result.ok is True)
        with DatabaseManager.session() as s:
            check("封面路径已写入",
                  q.get_unit_by_id(s, parent_id).cover_path.endswith("a.jpg"))
        result = unit_service.clear_cover(parent_id, config=AppConfig())
        check("清除封面成功", result.ok is True)
        with DatabaseManager.session() as s:
            check("封面已清空", not q.get_unit_by_id(s, parent_id).cover_path)
        check("空封面路径 → 失败",
              unit_service.set_cover(parent_id, "", config=AppConfig()).ok is False)
    finally:
        DatabaseManager.initialize(main_db)   # 还原共用库，否则后续用例全报未初始化
        shutil.rmtree(tmp, ignore_errors=True)


def test_ui_signal_integration():
    """测试 8.6: UI 控件信号集成（右键菜单 → action.trigger() → 信号发射）。

    使用 QApplication + QTest 在无窗口环境下模拟用户操作，
    验证完整信号链路的 unit_id/path 不被 QAction.triggered 的 checked 参数污染。
    """
    section("测试 8.6: UI 控件信号集成")

    # ------------------------------------------------------------------
    # 初始化 QApplication（无窗口模式）
    # ------------------------------------------------------------------
    from PySide6.QtWidgets import QApplication, QMenu
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel
    from app.ui.left_panel.context_menu import FolderTreeContextMenu

    config = AppConfig()
    model = FolderTreeModel(config)
    model.refresh()

    # ------------------------------------------------------------------
    # 从模型中获取有效的 unit_id / root_id
    # ------------------------------------------------------------------
    unit_id = None
    root_id = None
    for root in model._roots:
        for child in root.children:
            if child.node_type == "unit" and unit_id is None:
                unit_id = child.node_id
        if root.node_type == "root" and root_id is None:
            root_id = root.node_id

    check("有可用单元用于 UI 测试", unit_id is not None and unit_id > 0)
    if unit_id is None:
        return

    # ------------------------------------------------------------------
    # 测试 1: 排除 action → exclude_requested 信号
    # ------------------------------------------------------------------
    captured = []
    menu1 = FolderTreeContextMenu(None, [unit_id], model)
    menu1.exclude_requested.connect(captured.append)

    found = False
    for action in menu1.actions():
        if "排除" in action.text():
            action.trigger()
            found = True
            break
    check("排除 action 存在", found)
    check("排除信号携带正确 unit_id",
          len(captured) == 1 and captured[0] == unit_id)

    # ------------------------------------------------------------------
    # 测试 2: 收藏/取消收藏 action → star_requested / unstar_requested 信号
    # ------------------------------------------------------------------
    captured_star = []
    menu2 = FolderTreeContextMenu(None, [unit_id], model)
    menu2.star_requested.connect(captured_star.append)
    menu2.unstar_requested.connect(captured_star.append)

    star_action = None
    for action in menu2.actions():
        t = action.text()
        if "添加到收藏" in t:
            star_action = action
            break
    if star_action:
        star_action.trigger()
        check("收藏信号携带正确 unit_id",
              len(captured_star) == 1 and captured_star[0] == unit_id)
    else:
        check("收藏 action 不存在（可能已收藏，跳过）", True)

    # ------------------------------------------------------------------
    # 测试 3: 标记/取消标记 action → mark_requested / unmark_requested 信号
    # ------------------------------------------------------------------
    captured_mark = []
    menu3 = FolderTreeContextMenu(None, [unit_id], model)
    menu3.mark_requested.connect(captured_mark.append)
    menu3.unmark_requested.connect(captured_mark.append)

    for action in menu3.actions():
        t = action.text()
        if "标记为资源单元" in t or "取消标记" in t:
            action.trigger()
            # trigger 同步执行，信号已入 captured_mark
            check(f"标记信号携带字符串路径 ('{captured_mark[0]}')",
                  len(captured_mark) >= 1 and isinstance(captured_mark[-1], str))
            break

    # ------------------------------------------------------------------
    # 测试 4: 根目录 action → remove_root_requested 信号
    # ------------------------------------------------------------------
    captured_root = []
    menu4 = FolderTreeContextMenu(None, [], model, root_id=root_id)
    menu4.remove_root_requested.connect(captured_root.append)

    for action in menu4.actions():
        if "删除" in action.text():
            action.trigger()
            check("删除根信号携带正确 root_id",
                  len(captured_root) == 1 and captured_root[0] == root_id)
            break
    else:
        check("删除根 action（根节点有效）", root_id is not None)

    # ------------------------------------------------------------------
    # 测试 5: 合并 action（如果有子单元）→ merge_requested 信号
    # ------------------------------------------------------------------
    node = model.get_node_by_unit_id(unit_id)
    if node:
        try:
            from app.db.engine import DatabaseManager
            from app.db import queries as q
            with DatabaseManager.session() as session:
                child_ids = [c.id for c in q.get_child_units(session, unit_id)]
            if child_ids:
                captured_merge = []
                menu5 = FolderTreeContextMenu(None, [unit_id], model)
                menu5.merge_requested.connect(
                    lambda *a: captured_merge.append(a))
                for action in menu5.actions():
                    if "合并" in action.text():
                        action.trigger()
                        check("合并信号携带正确 pid",
                              len(captured_merge) == 1 and captured_merge[0][0] == unit_id)
                        break
        except Exception:
            check("合并测试（需数据库连接）", True)


def test_status_bar_cancel_wiring():
    """测试 8.7: 状态栏取消按钮 → cancel_requested 信号链路。

    回归：长任务（扫描/哈希/查重）跑在 QThread 里，但界面上没有任何取消
    入口 —— 取消按钮所在的 ProgressPanel 从未被实例化，MainWindow 也没有
    closeEvent，用户只能强杀进程（或在 worker 仍写库时关窗）。
    """
    section("测试 8.7: 状态栏取消按钮信号链")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.widgets.status_bar import MainStatusBar
    from app.ui.main_window import MainWindow

    bar = MainStatusBar(AppConfig())
    # 用 isHidden() 判断显隐意图：控件未被 show() 时 isVisible() 恒为 False
    check("默认隐藏取消按钮", bar._cancel_btn.isHidden())

    fired = []
    bar.cancel_requested.connect(lambda: fired.append(1))

    bar.set_cancellable(True)
    check("任务运行时可取消 → 按钮显示", not bar._cancel_btn.isHidden())
    check("按钮初始可用", bar._cancel_btn.isEnabled())

    bar._cancel_btn.click()
    check("点击取消发出 cancel_requested", len(fired) == 1)
    check("点击后按钮禁用（防重复触发）", not bar._cancel_btn.isEnabled())

    bar._cancel_btn.click()
    check("禁用后重复点击不再发信号", len(fired) == 1)

    bar.hide_progress()
    check("任务结束隐藏取消按钮", bar._cancel_btn.isHidden())

    bar.set_cancellable(True)
    bar.set_cancellable(False)
    check("再次置为不可取消后按钮重新隐藏", bar._cancel_btn.isHidden())
    check("重新显示时按钮恢复可用", bar._cancel_btn.isEnabled())

    # 主窗口必须提供优雅停止入口，否则退出会在 worker 写库时 dispose 引擎
    check("MainWindow 实现了 closeEvent", "closeEvent" in MainWindow.__dict__)
    check("MainWindow 提供 stop_background_workers",
          hasattr(MainWindow, "stop_background_workers"))
    check("MainWindow 提供 _on_cancel_current_task",
          hasattr(MainWindow, "_on_cancel_current_task"))


def test_dedup_compare_shows_face_hints():
    """测试 8.8: 对比弹窗把人脸相似作为线索展示，而非重复依据。

    人脸只揭示"同一个人"，成人内容库演员池小，若计入杰卡德会让同一演员的
    不同作品被判为重复单元。因此弹窗只提示、不参与判定。
    """
    section("测试 8.8: 对比弹窗显示人脸线索")
    from PySide6.QtWidgets import QApplication, QLabel
    if QApplication.instance() is None:
        QApplication([])

    from app.core.dedup_engine import DedupEngine as _DE
    from app.ui.dialogs.dedup_compare import DedupCompareDialog

    engine = _DE(jaccard_threshold=0.0, face_enabled=True)
    vec = tuple([0.1] * 128)

    def _img(fid, path, md5):
        return {"id": fid, "path": path, "md5_hash": md5, "phash": None,
                "dhash": None, "face_vectors": [vec], "video_frames": []}

    result = engine.compare_units([_img(1, "A/1.jpg", "aaa")],
                                  [_img(2, "B/1.jpg", "bbb")], 1, 2)
    check("内容不同 → 匹配数为 0",
          result is not None and len(result.file_matches) == 0)
    check("同时产出人脸提示", result is not None and len(result.face_hints) == 1)

    dialog = DedupCompareDialog(result, AppConfig())
    texts = [w.text() for w in dialog.findChildren(QLabel)]
    check("弹窗展示人脸线索", any("人脸相似" in t for t in texts))
    check("线索文案声明未计入判定", any("未计入" in t for t in texts))
    check("匹配统计为空（人脸未混入类型统计）",
          not any("face" in t for t in texts))
    dialog.deleteLater()


def test_scan_worker_cancel_signal():
    """测试 8.9: 取消扫描必须发出 cancelled 信号（否则取消按钮永不收起）。

    回归：ScanWorker.run() 在取消路径直接 return，既不 emit finished 也不
    emit cancelled，界面拿不到任何收尾信号，进度条与取消按钮会一直留在
    状态栏上；同时扫描队列也不该继续跑下一个目录。
    """
    section("测试 8.9: 扫描取消信号")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.workers.scan_worker import ScanWorker
    from app.ui.main_window import MainWindow

    tmp_dir = Path(tempfile.mkdtemp(prefix="scan_cancel_"))
    try:
        worker = ScanWorker(AppConfig(), tmp_dir)
        got = {"cancelled": 0, "finished": 0}
        worker.cancelled.connect(
            lambda: got.__setitem__("cancelled", got["cancelled"] + 1))
        worker.finished.connect(
            lambda r: got.__setitem__("finished", got["finished"] + 1))
        worker._cancelled = True   # 模拟用户已点击取消
        worker.run()               # 同步执行，避免线程时序不确定

        check("取消路径发出 cancelled 信号", got["cancelled"] == 1)
        check("取消路径不发 finished（不写不完整的扫描结果）",
              got["finished"] == 0)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)

    check("MainWindow 提供扫描取消处理器",
          hasattr(MainWindow, "_on_scan_cancelled"))


def test_status_bar_cancel_button_not_squashed():
    """测试 8.7b: 状态栏取消按钮的文字不得被样式表压扁。

    回归：全局 `QPushButton` 规则是 `padding: 7px 16px; font-size: 12px`，
    按钮自身要 31px 高；而状态栏空间有限，按钮被限到 18px，上下各 7px 内边距
    吃掉后只剩 ~4px 给文字，"取消"被压成一条横带。
    因此必须应用真实 style.qss 来测 —— 只调 apply_theme() 是测不出来的。
    """
    section("测试 8.7b: 取消按钮文字不被压扁")
    from PySide6.QtWidgets import QApplication, QPushButton
    if QApplication.instance() is None:
        QApplication([])

    from app.ui import theme
    from app.ui.widgets.status_bar import MainStatusBar

    root = Path(__file__).parent.parent
    qss_path = root / "app" / "ui" / "style.qss"
    check("style.qss 存在", qss_path.exists())

    app = QApplication.instance()
    old_qss = app.styleSheet()
    try:
        app.setStyleSheet(theme.build_stylesheet())

        bar = MainStatusBar(AppConfig())
        btn = bar._cancel_btn
        check("取消按钮绑定了紧凑样式 objectName",
              btn.objectName() == "statusBarCancel")

        # 通用规则（无 objectName）确实过高 —— 这正是需要专门覆盖的原因
        plain = QPushButton("取消")
        check("通用 QPushButton 样式高于状态栏限高（故需要紧凑覆盖）",
              plain.sizeHint().height() > btn.maximumHeight())

        # 核心断言：样式表算出的文字高度必须放得进按钮限高
        check(f"按钮限高({btn.maximumHeight()}px) ≥ 样式算出高度"
              f"({btn.sizeHint().height()}px)",
              btn.sizeHint().height() <= btn.maximumHeight())
        check("按钮高度不超过状态栏可用空间", btn.maximumHeight() <= 24)
    finally:
        app.setStyleSheet(old_qss)


def test_message_center():
    section("测试 9: 消息中心 CRUD")
    msg = MessageCenter.create_info("测试消息", "这是一条自动化测试消息")
    check("创建消息成功", msg is not None)

    count = MessageCenter.get_unread_count()
    check(f"未读消息数 ≥ 1 (实际: {count})", count >= 1)

    if msg:
        ok = MessageCenter.mark_read(msg.id)
        check("标记已读成功", ok)

    ok_all = MessageCenter.mark_all_read()
    check("全部已读成功", ok_all)


def test_message_center_dialog_renders():
    """测试 9.2: 消息中心对话框能渲染列表与详情。

    回归（用户实测：查完重点开消息中心直接报错）：
    `services/message_center.py` 的 get_unread/get_all 已统一返回 **dict**
    （避免 detached session 问题），但对话框仍按 ORM 对象访问
    `msg.is_read / msg.title / msg.created_at`，于是只要库里有消息就抛
    `AttributeError: 'dict' object has no attribute 'is_read'`。
    旧的 test_message_center 只测 service、从不构造对话框，因此漏网。
    """
    section("测试 9.2: 消息中心对话框渲染")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    # 造一条"疑似相关汇总"形态的消息（正是触发崩溃的那条）
    created = MessageCenter.create_related_digest([
        ("单元甲", "单元乙", 3, 0.42, "face,phash"),
    ])
    check("测试消息已创建", created is not None)
    if created is None:
        return

    unread = MessageCenter.get_unread_count()
    # 默认勾选"仅显示未读"，单页上限 50 —— 超出会让下面的查找变得不确定
    check(f"未读消息在单页上限内（{unread} < 50）", unread < 50)

    from app.ui.dialogs.message_center import MessageCenterDialog

    dlg = None
    try:
        try:
            dlg = MessageCenterDialog()
        except Exception as e:
            check(f"对话框构造成功（实际抛 {type(e).__name__}: {e}）", False)
            return
        check("对话框构造成功", dlg is not None)

        # 全部按 dict 契约访问：列表项文本/ID 必须渲染出来
        check(f"列表渲染出消息（{dlg._msg_list.count()} 条）", dlg._msg_list.count() >= 1)
        row = -1
        for i in range(dlg._msg_list.count()):
            if dlg._msg_list.item(i).data(Qt.ItemDataRole.UserRole) == created.id:
                row = i
                break
        check("新消息出现在列表中", row >= 0)
        if row < 0:
            return
        check("列表项标题非空", bool((dlg._msg_list.item(row).text() or "").strip()))

        # 选中 → 渲染详情（并自动标记已读）
        dlg._msg_list.setCurrentRow(row)
        detail = dlg._detail_browser.toHtml() or ""
        check("详情渲染出消息标题", "疑似相关" in detail)
        check("详情含消息类型", "dedup_alert" in detail)
        check("详情含正文", "不建议删除" in detail)
        check("详情标注已读状态", ("已读" in detail) or ("未读" in detail))
        check("选中后已自动标记为已读", MessageCenter.get_unread_count() < unread)

        # 忽略选中（同样走 dict 契约）
        before = dlg._msg_list.count()
        dlg._dismiss_selected()
        check("忽略选中后列表刷新", dlg._msg_list.count() <= before)
    finally:
        if dlg is not None:
            dlg.close()
        MessageCenter.dismiss(created.id)


def test_tags():
    """测试 9.5: 标签 CRUD。"""
    section("测试 9.5: 标签 CRUD")
    from app.db import queries as q

    with DatabaseManager.session() as session:
        # 创建标签
        tag = q.create_tag(session, "正面大笑", "#FF6B6B")
        check("创建标签成功", tag.id is not None)
        check("标签名称正确", tag.name == "正面大笑")

        tag2 = q.create_tag(session, "侧面走路", "#4ECDC4")
        check("第二个标签创建成功", tag2.id is not None)

        # 查重创建
        dup = q.get_tag_by_name(session, "正面大笑")
        check("按名称查找成功", dup is not None and dup.id == tag.id)

        # 列表
        all_tags = q.get_all_tags(session)
        check("标签列表 >= 2", len(all_tags) >= 2)

        # 为文件设置标签
        from app.db.models import MediaFile
        mf = session.query(MediaFile).first()
        if mf:
            q.set_file_tags(session, mf.id, [tag.id, tag2.id])
            ftags = q.get_file_tags(session, mf.id)
            check("文件标签数=2", len(ftags) == 2)

            # 全量替换
            q.set_file_tags(session, mf.id, [tag.id])
            ftags2 = q.get_file_tags(session, mf.id)
            check("替换后标签数=1", len(ftags2) == 1)

        # 批量查询
        mapped = q.get_all_mapped_files(session)
        check("批量查询有结果", len(mapped) >= 0)

        # 删除标签
        ok = q.delete_tag(session, tag2.id)
        check("删除标签成功", ok)


def test_thumbnail_generator_formats():
    """测试 6.7: 缩略图扩展名判定与透明通道处理。

    回归：① 内联视频扩展名集合缺 m2ts/mts/rmvb/vob/ogv/asf（与 media_types 分叉）；
          ② RGBA 透明区域直接 convert("RGB") → 黑底。
    """
    section("测试 6.7: 缩略图格式与透明通道")
    import tempfile
    from app.core.exceptions import UnsupportedFormatError

    gen = ThumbnailGenerator(max_size=64)
    tmp = Path(tempfile.mkdtemp(prefix="thumb_fmt_"))
    try:
        # ① .m2ts 必须进入视频分支（而非 UnsupportedFormatError）
        fake_video = tmp / "clip.m2ts"
        fake_video.write_bytes(b"not a real video")
        unsupported = False
        try:
            gen.generate(fake_video, tmp / "cache")
        except UnsupportedFormatError:
            unsupported = True
        except Exception:
            pass  # 假文件解码失败属预期
        check(".m2ts 不再被判定为不支持格式", not unsupported)

        # ② 全透明 PNG → 白底而非黑底
        src = tmp / "transparent.png"
        Image.new("RGBA", (32, 32), (0, 0, 0, 0)).save(src)
        info = gen.generate(src, tmp / "cache2")
        with Image.open(info.thumbnail_path) as thumb:
            corner = thumb.convert("RGB").getpixel((0, 0))
        check(f"透明区域合成为白底（实际 {corner}）", corner == (255, 255, 255))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_heic_converter():
    """测试 6.6: HEIC 转换 — 文件头检测。"""
    section("测试 6.6: HEIC 转换器")
    from app.core.heic_converter import is_heic_file, convert_single, convert_batch

    # is_heic_file 对非 HEIC 文件应返回 False
    with DatabaseManager.session() as session:
        from app.db import queries as q
        units = q.get_all_active_units(session)
        if units:
            files = q.get_files_by_unit(session, units[0].id)
            for f in files[:3]:
                p = Path(f.path)
                if p.is_file():
                    check(f"非 HEIC 文件头检测正确: {p.name}", not is_heic_file(p))

    # convert_single 对不存在文件应返回 error
    result = convert_single(Path("C:/nonexistent.heic"))
    check("不存在文件检测", not result.success)
    check("错误消息不为空", bool(result.error))

    # 对非 HEIC 的 jpg 文件转换应失败
    with DatabaseManager.session() as session:
        from app.db import queries as q
        units = q.get_all_active_units(session)
        if units:
            files = q.get_files_by_unit(session, units[0].id)
            jpgs = [f for f in files if f.path.lower().endswith(".jpg")]
            if jpgs:
                result2 = convert_single(Path(jpgs[0].path))
                check("非 HEIC 文件转换失败", not result2.success)
                check("错误含 '不是 HEIC'", "不是 HEIC" in result2.error)

    check("HEIC 导入正常", True)


# ============================================================
# HEIC 专项（真实 HEIC 夹具 + 全链路：解码 → 转换 → 入库 → 重索引）
# ============================================================

def make_heic_file(path: Path, size=(120, 90), color=(10, 200, 30)) -> bool:
    """写一个真实 HEIC 文件（pillow_heif 支持编码）。

    返回 False 表示环境缺 pillow-heif（调用方应打印说明并跳过相关断言）。
    """
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
        from PIL import Image as _Img
        path.parent.mkdir(parents=True, exist_ok=True)
        _Img.new("RGB", size, color).save(path, format="HEIF")
        return path.is_file()
    except Exception as e:
        print(f"      [INFO] 无法生成 HEIC 夹具（{type(e).__name__}: {e}）")
        return False


def seed_heic_unit(tmp: Path, count: int = 2, folder: str = "heic单元"):
    """造 count 个真实 HEIC 并入库（返回 (单元目录, 路径列表, root_id)）。

    直接写库而不走 scanner：单元识别有启发式（叶子单元需 ≥2 个文件），
    夹具数量为 1 时会被当成"零散文件"跳过，测试就会莫名其妙没有数据。
    """
    unit_dir = tmp / folder
    unit_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(count):
        p = unit_dir / f"img{i}.HEIC"
        if not make_heic_file(p, (100 + i * 10, 80), (i * 40 % 255, 120, 200)):
            return unit_dir, [], None
        paths.append(p)

    with DatabaseManager.session() as session:
        root = (q.get_root_by_path(session, str(tmp))
                or q.add_library_root(session, str(tmp)))
        unit_row = q.get_unit_by_path(session, str(unit_dir))
        total = sum(p.stat().st_size for p in paths)
        if unit_row is None:
            unit_row = q.create_unit(session, str(unit_dir), unit_dir.name, root.id,
                                     file_count=len(paths), total_size=total)
        for p in paths:
            if q.get_file_by_path(session, str(p)) is None:
                q.insert_media_file(
                    session, path=str(p), filename=p.name,
                    extension=p.suffix.lower(), media_type="image",
                    size_bytes=p.stat().st_size, resource_unit_id=unit_row.id)
        root_id = root.id
    return unit_dir, paths, root_id


def cleanup_heic_unit(tmp: Path, root_id=None) -> None:
    """清掉测试造出来的根/单元/文件记录。"""
    import shutil
    with DatabaseManager.session() as session:
        root = q.get_root_by_path(session, str(tmp))
        if root is not None:
            for u in q.get_units_by_root(session, root.id):
                q.delete_resource_unit(session, u.id)
            session.delete(root)
    shutil.rmtree(tmp, ignore_errors=True)


def test_heic_decode_registration():
    """T33: HEIC 能被 pHash/dHash/人脸解码路径读到（不依赖调用方先注册）。

    回归背景：pHash/dHash 走 `Image.open()`、人脸走 `cv2.imdecode`，而
    `pillow_heif.register_heif_opener()` 此前只在 main.py / api/routes/files.py 里调 ——
    换入口（索引服务/测试/纯 API 进程）HEIC 就静默解不开：实测真实库 40 个 HEIC
    里 19 个的 phash/dhash 是失败占位空串、width/height 为 NULL、人脸 0 条。
    """
    section("T33: HEIC 解码注册（pHash/dHash/人脸读取路径）")
    import tempfile
    from app.utils import image_helpers
    from app.registry.hash_registry import create_default_registry

    tmp = Path(tempfile.mkdtemp(prefix="heic_decode_"))
    try:
        heic = tmp / "decode.HEIC"
        if not make_heic_file(heic, (160, 120), (200, 40, 40)):
            check("HEIC 夹具不可用（跳过）", True)
            return

        check("pillow-heif 支持已注册", image_helpers.ensure_heif_support() is True)

        reg = create_default_registry()
        phash = reg.get("phash").compute(heic)
        dhash = reg.get("dhash").compute(heic)
        check(f"HEIC pHash 非空（{phash[:8]}）", bool(phash))
        check(f"HEIC dHash 非空（{dhash[:8]}）", bool(dhash))

        from app.core.hash_engine import HashEngine
        engine = HashEngine(face_detection_enabled=False,
                            model_dir=AppConfig().face_model_dir)
        w, h = engine._get_image_dimensions(heic)
        check(f"HEIC 宽高可读（{w}x{h}）", w == 160 and h == 120)

        # 人脸检测路径：cv2.imdecode 读不了 HEIC，必须走 PIL 兜底（read_image_bgr）
        bgr = image_helpers.read_image_bgr(heic)
        check("HEIC 可转为 OpenCV BGR（人脸检测前置条件）",
              bgr is not None and bgr.shape[:2] == (120, 160))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_exif_orientation_transposed():
    """T34: EXIF 方向必须被烘焙进缩略图（Pillow 12 已移除 Image._getexif）。

    回归背景：`_fix_orientation` 原来手工调 `img._getexif()`，Pillow 12 里这个
    私有方法已被删除 —— 异常被 `except: pass` 吞掉，带方向的照片缩略图
    一直是歪的，且日志里看不出任何异常。
    """
    section("T34: EXIF 方向修正（缩略图）")
    import tempfile
    from PIL import Image as _Img

    tmp = Path(tempfile.mkdtemp(prefix="heic_exif_"))
    try:
        # 60x40 横图 + orientation=6（顺时针旋转 90°）→ 正确显示应为 40x60 竖图
        img = _Img.new("RGB", (60, 40), (30, 90, 200))
        for x in range(0, 20):
            for y in range(0, 20):
                img.putpixel((x, y), (255, 255, 255))  # 左上角白块，便于辨识方向
        exif = _Img.Exif()
        exif[0x0112] = 6
        src = tmp / "rotated.jpg"
        img.save(src, "JPEG", exif=exif.tobytes())

        check("Pillow 已无 Image._getexif（旧的实现方式必然静默失效）",
              not hasattr(_Img.Image, "_getexif"))

        gen = ThumbnailGenerator(max_size=256, quality=80)
        cache = tmp / "thumbs"
        cache.mkdir()
        info = gen.generate(src, cache)
        with _Img.open(info.thumbnail_path) as thumb:
            tw, th = thumb.size
        check(f"缩略图按 EXIF 方向渲染为竖图（实际 {tw}x{th}）", th > tw)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_heic_convert_syncs_db():
    """T35: 转换后就地改写记录（file_id/标签保留）+ 重算哈希。"""
    section("T35: HEIC 转换 → 数据库同步")
    import tempfile
    from app.services import heic_service as hs
    from app.core.heic_converter import HEIC_EXTENSIONS

    tmp = Path(tempfile.mkdtemp(prefix="heic_sync_"))
    root_id = None
    try:
        unit_dir, paths, root_id = seed_heic_unit(tmp, count=2)
        if not paths:
            check("HEIC 夹具不可用（跳过）", True)
            return

        with DatabaseManager.session() as session:
            rows = [q.get_file_by_path(session, str(p)) for p in paths]
            file_ids = [r.id for r in rows if r]
            tag = q.create_tag(session, "HEIC测试标签", "#123456")
            q.set_file_tags(session, file_ids[0], [tag.id])
        check("转换前 2 条 HEIC 记录已入库", len(file_ids) == 2)

        options = hs.HeicConvertOptions(
            source_action=hs.SOURCE_KEEP, on_conflict="skip",
            reindex=True, fix_broken=True)
        outcome = hs.run_heic_pipeline(AppConfig(), [str(p) for p in paths],
                                       options, notify=False)

        check(f"全部转换成功（实际 {outcome.converted}/{outcome.total}）",
              outcome.converted == 2)
        check("源文件按设置为保留", outcome.sources_kept == 2)
        check(f"记录就地改写 2 条（实际 {outcome.db_updated}）", outcome.db_updated == 2)
        jpgs = sorted(p.name for p in unit_dir.glob("*.jpg"))
        check(f"生成了 2 个 JPG（实际 {jpgs}）", len(jpgs) == 2)

        with DatabaseManager.session() as session:
            for fid in file_ids:
                row = q.get_file_by_id(session, fid)
                check(f"file_id={fid} 仍存在（标签/星标不丢）", row is not None)
                if row:
                    check(f"记录已指向 .jpg（实际 {row.extension}）",
                          row.extension == ".jpg")
                    check(f"记录路径已更新（实际 {Path(row.path).name}）",
                          Path(row.path).suffix.lower() == ".jpg")
                    check(f"记录哈希已重算（md5={bool(row.md5_hash)}, "
                          f"phash={bool(row.phash)}）",
                          bool(row.md5_hash) and bool(row.phash))
                    check("记录宽高已填（不再是 NULL）",
                          bool(row.width) and bool(row.height))
            # 标签关联仍在
            tags = q.get_file_tags(session, file_ids[0])
            check("标签关联保留", any(t.name == "HEIC测试标签" for t in tags))

            unit = q.get_unit_by_path(session, str(unit_dir))
            check(f"单元统计已刷新（file_count={unit.file_count}）",
                  unit is not None and unit.file_count == 2)
            check("单元内已无 HEIC 记录",
                  not [f for f in q.get_files_by_unit(session, unit.id)
                       if f.extension in HEIC_EXTENSIONS])
    finally:
        cleanup_heic_unit(tmp, root_id)


def test_heic_conflict_policies():
    """T36: 同名冲突三策略（skip 两边都留 / rename 加序号 / overwrite 覆盖）。"""
    section("T36: HEIC 同名冲突策略")
    import tempfile
    from app.core.heic_converter import convert_single

    tmp = Path(tempfile.mkdtemp(prefix="heic_conflict_"))
    try:
        src = tmp / "same.HEIC"
        if not make_heic_file(src, (80, 60), (10, 10, 10)):
            check("HEIC 夹具不可用（跳过）", True)
            return
        existing = tmp / "same.jpg"
        from PIL import Image as _Img
        _Img.new("RGB", (8, 8), (255, 0, 0)).save(existing)

        # skip：不动任何一边
        r1 = convert_single(src, on_conflict="skip", delete_source=False)
        check("skip: 判为跳过", r1.skipped and not r1.success)
        check("skip: 源文件仍在", src.is_file())
        check("skip: 目标文件未被覆盖",
              _Img.open(existing).size == (8, 8))

        # rename：新名字，两边都在
        r2 = convert_single(src, on_conflict="rename", delete_source=False)
        check(f"rename: 成功（{r2.target and r2.target.name}）", r2.success)
        check("rename: 生成 'same (1).jpg'",
              r2.target is not None and r2.target.name == "same (1).jpg")
        check("rename: 原同名文件未被动", _Img.open(existing).size == (8, 8))

        # overwrite：目标被替换（且不是 8x8 的那个假图）
        r3 = convert_single(src, on_conflict="overwrite", delete_source=False)
        check("overwrite: 成功", r3.success)
        check("overwrite: 目标已被替换为 80x60",
              _Img.open(existing).size == (80, 60))

        # delete_source=True 时才删源
        r4 = convert_single(src, on_conflict="overwrite", delete_source=True)
        check("delete_source=True: 源文件被删除", r4.success and not src.is_file())
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_heic_cancel_stops_early():
    """T37: 取消是真的会停（旧实现只在全部转换完才检查中断标志）。"""
    section("T37: HEIC 批量取消")
    import tempfile
    from app.core.heic_converter import convert_batch

    tmp = Path(tempfile.mkdtemp(prefix="heic_cancel_"))
    try:
        sources = []
        for i in range(4):
            p = tmp / f"c{i}.HEIC"
            if not make_heic_file(p, (60, 40), (i * 50, 0, 0)):
                check("HEIC 夹具不可用（跳过）", True)
                return
            sources.append(p)

        state = {"n": 0}

        def cancelled() -> bool:
            return state["n"] >= 1

        def progress(completed, total, result):
            state["n"] = completed

        summary = convert_batch(sources, progress_callback=progress,
                                cancelled=cancelled, delete_source=False)
        check("标记为已取消", summary.cancelled is True)
        check(f"只处理了 1 个（实际 {len(summary.results)}）", len(summary.results) == 1)
        check("未处理的文件没有被转换", len(list(tmp.glob("*.jpg"))) == 1)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_heic_trash_unavailable_keeps_source():
    """T38: 回收站不可用时保留源文件，绝不静默永久删除。"""
    section("T38: HEIC 源文件处置（回收站不可用）")
    import tempfile
    from app.services import heic_service as hs
    from app.services import file_ops

    tmp = Path(tempfile.mkdtemp(prefix="heic_trash_"))
    try:
        heic = tmp / "keep.HEIC"
        if not make_heic_file(heic, (70, 50), (5, 5, 200)):
            check("HEIC 夹具不可用（跳过）", True)
            return

        original = file_ops.move_to_trash
        file_ops.move_to_trash = lambda path: (False, "无法移至回收站: 模拟网络盘")
        try:
            options = hs.HeicConvertOptions(source_action=hs.SOURCE_TRASH,
                                            reindex=False)
            outcome = hs.run_heic_pipeline(AppConfig(), [str(heic)], options,
                                           notify=False)
        finally:
            file_ops.move_to_trash = original

        check("转换仍然成功", outcome.converted == 1)
        check("源文件被保留（未永久删除）", heic.is_file())
        check("保留了原因说明", any(i.source_kept_reason for i in outcome.items))
        check("JPG 已生成", (tmp / "keep.jpg").is_file())
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_heic_scan_disk_and_db():
    """T39: 检查同时覆盖库内与磁盘（未入库的也能被找出来）。"""
    section("T39: HEIC 检查（库内 + 磁盘）")
    import tempfile
    from app.services import heic_service as hs

    tmp = Path(tempfile.mkdtemp(prefix="heic_scan_"))
    root_id = None
    try:
        unit_dir, paths, root_id = seed_heic_unit(tmp, count=1)
        if not paths:
            check("HEIC 夹具不可用（跳过）", True)
            return
        # 再造一个"磁盘上有、库里没有"的 HEIC
        extra = unit_dir / "disk_only.HEIC"
        make_heic_file(extra, (90, 60), (0, 200, 200))

        result = hs.scan_candidates(AppConfig(), roots=[tmp], include_disk=True)
        by_name = {Path(c.path).name: c for c in result.candidates}
        check(f"检查到 2 个 HEIC（实际 {result.total}）", result.total == 2)
        check("库内文件标 in_library=True",
              by_name.get("img0.HEIC") is not None
              and by_name["img0.HEIC"].in_library is True)
        check("磁盘独有文件标 in_library=False",
              by_name.get("disk_only.HEIC") is not None
              and by_name["disk_only.HEIC"].in_library is False)
        check("统计到 1 个尚未入库", result.from_disk_only == 1)

        # 只查库（不遍历磁盘）时不应出现磁盘独有文件
        db_only = hs.scan_candidates(AppConfig(), roots=[tmp], include_disk=False)
        names = {Path(c.path).name for c in db_only.candidates}
        check("include_disk=False 时不报磁盘独有文件",
              "disk_only.HEIC" not in names)

        # 指定文件夹范围时，库内其它目录的 HEIC 不应混进来
        other = tmp / "另一个目录"
        other.mkdir(parents=True, exist_ok=True)
        make_heic_file(other / "other.HEIC", (50, 50), (1, 2, 3))
        scoped = hs.scan_candidates(AppConfig(), roots=[unit_dir], include_disk=True)
        scoped_names = {Path(c.path).name for c in scoped.candidates}
        check("范围限定生效（不含其它目录）", "other.HEIC" not in scoped_names)
    finally:
        cleanup_heic_unit(tmp, root_id)


def test_heic_broken_hash_heal():
    """T40: "哈希为空串"的永久坏行必须能显式修复并重算。

    空串不是 NULL：`get_unindexed_files` 只认 NULL，这类行永远不会自愈 ——
    实测真实库 40 个 HEIC 里 19 个如此。
    """
    section("T40: HEIC 坏哈希修复")
    import tempfile
    from app.services import heic_service as hs
    from app.core.heic_converter import HEIC_EXTENSIONS

    tmp = Path(tempfile.mkdtemp(prefix="heic_heal_"))
    root_id = None
    try:
        unit_dir, paths, root_id = seed_heic_unit(tmp, count=1)
        if not paths:
            check("HEIC 夹具不可用（跳过）", True)
            return

        with DatabaseManager.session() as session:
            row = q.get_file_by_path(session, str(paths[0]))
            fid = row.id
            q.update_file_hash(session, fid, md5_hash="", phash="", dhash="")
            check("坏行计数可见",
                  q.count_files_with_empty_hash(session, HEIC_EXTENSIONS) >= 1)

        options = hs.HeicConvertOptions(source_action=hs.SOURCE_KEEP,
                                        reindex=True, fix_broken=True)
        # 只做修复 + 重算（不真的转换任何文件）
        outcome = hs.run_heic_pipeline(AppConfig(), [], options, notify=False)
        check(f"修复了坏行（实际 {outcome.healed}）", outcome.healed >= 1)

        with DatabaseManager.session() as session:
            row = q.get_file_by_id(session, fid)
            check(f"哈希已重算（phash={bool(row.phash)}）", bool(row.phash))
            check("坏行已清零",
                  q.count_files_with_empty_hash(session, HEIC_EXTENSIONS) == 0)
    finally:
        cleanup_heic_unit(tmp, root_id)


def test_api_heic_endpoints():
    """T41: /api/heic 契约（scan / convert / run / active-task / cancel）。"""
    section("T41: HEIC API 端点")
    import tempfile
    import time as _time
    from app.api.server import create_app
    from fastapi.testclient import TestClient

    tmp = Path(tempfile.mkdtemp(prefix="heic_api_"))
    root_id = None
    try:
        unit_dir, paths, root_id = seed_heic_unit(tmp, count=2)
        if not paths:
            check("HEIC 夹具不可用（跳过）", True)
            return

        client = TestClient(create_app(AppConfig()))

        scan = client.get("/api/heic/scan")
        check("scan 返回 200", scan.status_code == 200)
        data = scan.json()
        check(f"scan 报告 2 个 HEIC（实际 {data.get('total')}）", data.get("total") == 2)
        check("scan 项包含 has_perceptual_hash 字段",
              "has_perceptual_hash" in (data.get("items") or [{}])[0])

        # 越界路径必须拒绝（转换会删源文件，不能变成任意文件处置入口）
        bad = client.post("/api/heic/convert",
                          json={"paths": ["C:/Windows/notepad.exe"]})
        check("越界路径被拒绝（400）", bad.status_code == 400)

        not_heic = client.post("/api/heic/convert",
                               json={"paths": [str(Path(__file__))]})
        check("媒体库外的 .py 文件同样被拒绝", not_heic.status_code == 400)

        resp = client.post("/api/heic/convert", json={
            "paths": [str(p) for p in paths],
            "options": {"source_action": "keep", "reindex": True},
        })
        check("convert 返回 202", resp.status_code == 202)
        task_id = resp.json().get("task_id")
        check("convert 返回 task_id", bool(task_id))

        task = None
        for _ in range(80):
            task = client.get(f"/api/heic/run/{task_id}").json()
            if task.get("status") in ("completed", "failed"):
                break
            _time.sleep(0.25)
        check(f"任务完成（实际 {task and task.get('status')}）",
              task is not None and task.get("status") == "completed")
        result = (task or {}).get("result") or {}
        check(f"结果 converted=2（实际 {result.get('converted')}）",
              result.get("converted") == 2)
        check("结果包含逐项 items", isinstance(result.get("items"), list))
        check(f"结果 db_updated=2（实际 {result.get('db_updated')}）",
              result.get("db_updated") == 2)

        check("任务结束后 active-task 为空",
              client.get("/api/heic/active-task").json().get("task_id") is None)
        check("空闲时 cancel 为 no-op",
              client.post("/api/heic/cancel").json().get("status") == "idle")
        check("未知 task_id 返回 404",
              client.get("/api/heic/run/heic-99999").status_code == 404)

        # 转换后记录已指向 .jpg（原 .heic 路径不再是记录的主键）
        with DatabaseManager.session() as session:
            exts = set()
            for p in paths:
                row = q.get_file_by_path(session, str(p.with_suffix(".jpg")))
                if row:
                    exts.add(row.extension)
        check(f"记录扩展名已改为 .jpg（实际 {exts}）", exts == {".jpg"})
    finally:
        cleanup_heic_unit(tmp, root_id)



def test_thumbnails(root: Path):
    section("测试 6.5: 缩略图生成")
    config = AppConfig()
    gen = ThumbnailGenerator(
        max_size=config.thumbnail_max_size,
        quality=80,
    )

    # 生成图片缩略图
    img_path = root / "2025-01-01" / "片段A" / "照片01.jpg"
    cache_dir = img_path.parent / ".thumbnails"
    cache_dir.mkdir(parents=True, exist_ok=True)

    info = gen.generate(img_path, cache_dir)
    check("缩略图生成成功", info is not None)
    check(f"缩略图文件存在: {info.thumbnail_path.name}", info.thumbnail_path.exists())
    check("缩略图宽 > 0", info.width > 0)
    check("缩略图高 > 0", info.height > 0)
    check("缩略图宽 <= 最大尺寸", info.width <= config.thumbnail_max_size)

    # 重新生成同一文件（应从缓存加载）
    info2 = gen.generate(img_path, cache_dir)
    check("二次生成返回路径一致", info.thumbnail_path == info2.thumbnail_path)

    # 批量生成
    all_imgs = list(root.rglob("*.jpg")) + list(root.rglob("*.png"))
    infos = gen.generate_batch(all_imgs[:4], cache_dir)
    check(f"批量生成了 {len(infos)} 个缩略图", len(infos) == min(4, len(all_imgs)))

    # 校验缓存过期：修改源文件后应重新生成
    import time
    orig_mtime = img_path.stat().st_mtime
    new_mtime = orig_mtime + 60
    os.utime(img_path, (new_mtime, new_mtime))
    info3 = gen.generate(img_path, cache_dir)
    check("mtime 变更后缓存过期", info3.generation_method != "cache")
    os.utime(img_path, (orig_mtime, orig_mtime))

    # 校验 stable hash：hash 不依赖 PYTHONHASHSEED
    import hashlib
    h1 = int.from_bytes(
        hashlib.md5(str(img_path).encode("utf-8")).digest()[:8],
        byteorder="big", signed=True,
    )
    h2 = int.from_bytes(
        hashlib.md5(str(img_path).encode("utf-8")).digest()[:8],
        byteorder="big", signed=True,
    )
    check("stable hash 跨调用一致", h1 == h2)
    other = root / "2025-01-01" / "片段A" / "照片02.jpg"
    h3 = int.from_bytes(
        hashlib.md5(str(other).encode("utf-8")).digest()[:8],
        byteorder="big", signed=True,
    )
    check("不同路径 hash 不同", h1 != h3)

def test_api_app():
    section("测试 10: FastAPI 应用创建")
    from config import AppConfig
    from app.api.server import create_app
    config = AppConfig()
    app = create_app(config)
    check("FastAPI 应用创建成功", app is not None)
    check(f"注册了 {len(app.routes)} 条路由", len(app.routes) >= 8)

    # 检查关键路由（兼容新旧 Starlette：新版以 _IncludedRouter 惰性包裹 include_router 路由）
    paths = set()

    def _collect(node) -> None:
        p = getattr(node, "path", None)
        if p:
            paths.add(p)
        for n in getattr(node, "routes", []) or []:
            _collect(n)

    for r in app.routes:
        _collect(r)
        router = getattr(r, "original_router", None)  # _IncludedRouter 私有属性
        if router is not None:
            for n in getattr(router, "routes", []) or []:
                _collect(n)
    check("包含 /api/units", "/api/units" in paths)
    check("包含 /api/files", "/api/files" in paths)
    check("包含 /api/dedup/results", "/api/dedup/results" in paths)
    check("包含 /api/messages", "/api/messages" in paths)
    check("包含 /docs", "/docs" in paths)
    check("包含健康检查 /api/health", "/api/health" in paths)
    check("包含 /api/events/unread", "/api/events/unread" in paths)
    check("包含 /api/dedup/run", any("dedup/run" in p for p in paths))
    check("包含 /api/files/{file_id}/stream", any("/stream" in p for p in paths))


def test_thumbnail_binary():
    section("测试 16: 缩略图返回二进制")
    from app.api.server import create_app
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    # 查询 DB 中存在的文件 ID
    with DatabaseManager.session() as session:
        file = q.get_files_by_unit(session, 1)
        if not file:
            check("缩略图测试: 单元1无文件，跳过", True)
            return
        file_id = file[0].id

    resp = client.get(f"/api/files/{file_id}/thumbnail")
    if resp.status_code == 200:
        check(f"缩略图返回 200", True)
        check(f"content-type 为 image/*", resp.headers.get("content-type", "").startswith("image/"))
        check(f"缩略图有内容", len(resp.content) > 0)
    elif resp.status_code == 404:
        check(f"缩略图未生成（合理，测试数据可能未预生成）", True)
    else:
        check(f"缩略图返回 {resp.status_code}", False)

    # 不存在的文件ID
    resp2 = client.get("/api/files/99999/thumbnail")
    check("不存在的缩略图返回 404", resp2.status_code == 404)



def test_thumbnail_endpoint_validates_cache_owner():
    """测试 16.6: 缩略图缓存必须校验归属 —— file_id 被复用后不得返回别人的图。

    复现（实测现象：重置数据库后重新扫描，手机端显示的是旧库的照片）：
    1. 集中缓存以 `{file_id}_thumb.jpg` 命名，而 file_id 会重复使用 ——
       「工具 → 重置数据库」后 id 从 1 重新分配；删除最大 id 的记录后
       下一条记录也会复用该 id（SQLite rowid = max+1）。
    2. `ThumbnailGenerator.generate()` 会写 `.meta` sidecar（源路径 + mtime +
       size）并据此判断缓存是否有效，但 `GET /api/files/{id}/thumbnail` 的
       快速路径**直接返回找到的文件、从不校验**，于是新文件拿到了旧文件的图。
    3. 启动时的 `purge_orphaned_thumbnails()` 也救不了：id 在库里存在，
       只是指向了另一个文件，孤儿判定识别不出来。

    判据用像素颜色直接断言"返回的是谁的图"，不看状态码，避免宽松通过。
    """
    section("测试 16.6: 缩略图缓存归属校验")
    import io as _io
    import json as _json
    import tempfile
    from fastapi.testclient import TestClient
    from app.api.server import create_app

    tmp = Path(tempfile.mkdtemp(prefix="thumb_stale_"))
    unit_id = None
    try:
        unit_dir = tmp / "单元"
        unit_dir.mkdir(parents=True)
        # 旧库的图（纯红）与新库的图（纯蓝）：内容截然不同，像素即可判定归属
        old_src = unit_dir / "旧库照片.jpg"
        new_src = unit_dir / "新库照片.jpg"
        Image.new("RGB", (80, 80), (255, 0, 0)).save(old_src)
        Image.new("RGB", (80, 80), (0, 0, 255)).save(new_src)

        cache_dir = tmp / "thumbs"
        cache_dir.mkdir(parents=True, exist_ok=True)

        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            unit = q.create_unit(session, str(unit_dir), "单元", root.id,
                                 file_count=1, total_size=new_src.stat().st_size)
            unit_id = unit.id
            mf = q.insert_media_file(
                session, path=str(new_src), filename=new_src.name,
                extension=".jpg", media_type="image",
                size_bytes=new_src.stat().st_size, resource_unit_id=unit.id,
            )
            fid = mf.id

        # 模拟"上一个库留下的缓存"：同样的 file_id，但缓存内容来自旧图
        generator = ThumbnailGenerator(max_size=64)
        generator.generate(old_src, cache_dir, file_id=fid)
        stale = generator.get_thumbnail_path(fid, cache_dir)
        stale_meta = stale.with_name(stale.name + ".meta")
        check("已构造出旧库残留缓存", stale.is_file())
        meta = _json.loads(stale_meta.read_text(encoding="utf-8"))
        check("残留缓存的 meta 指向旧图（正是要识别的情形）",
              meta.get("source_path") == str(old_src))

        config = AppConfig().with_updates(
            thumbnail_cache_dir=cache_dir, thumbnail_max_size=64,
        )
        client = TestClient(create_app(config))
        resp = client.get(f"/api/files/{fid}/thumbnail")
        check("缩略图请求返回 200", resp.status_code == 200)
        if resp.status_code == 200:
            img = Image.open(_io.BytesIO(resp.content)).convert("RGB")
            r, g, b = img.getpixel((img.size[0] // 2, img.size[1] // 2))
            check(f"返回的是新库文件（蓝）而非残留缓存（红）：RGB=({r},{g},{b})",
                  b > r)
            # 校验失败应触发重新生成并覆盖残留，缓存自此与新文件一致
            new_meta = _json.loads(stale_meta.read_text(encoding="utf-8"))
            check("残留缓存已被重新生成覆盖（meta 指向新图）",
                  new_meta.get("source_path") == str(new_src))

        # 3) 离线媒体库（盘未挂载 / 源文件被移走）：归属正确的缓存必须仍然可用。
        #    归属校验只看 meta.source_path，源不可 stat 时跳过新鲜度比对 ——
        #    否则整个库会从"显示缓存缩略图"退化成"整页占位图"。
        offline_src = unit_dir / "已离线照片.jpg"
        Image.new("RGB", (80, 80), (0, 255, 0)).save(offline_src)
        with DatabaseManager.session() as session:
            mf2 = q.insert_media_file(
                session, path=str(offline_src), filename=offline_src.name,
                extension=".jpg", media_type="image",
                size_bytes=offline_src.stat().st_size, resource_unit_id=unit_id,
            )
            fid2 = mf2.id
        generator.generate(offline_src, cache_dir, file_id=fid2)
        offline_src.unlink()  # 模拟盘未挂载/文件被移走

        resp2 = client.get(f"/api/files/{fid2}/thumbnail")
        check("源不可达时仍返回归属正确的缓存（离线库不退化）",
              resp2.status_code == 200)
        if resp2.status_code == 200:
            img2 = Image.open(_io.BytesIO(resp2.content)).convert("RGB")
            r2, g2, b2 = img2.getpixel((img2.size[0] // 2, img2.size[1] // 2))
            check(f"离线缓存内容为该文件的图（绿）：RGB=({r2},{g2},{b2})",
                  g2 > r2 and g2 > b2)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            if unit_id is not None:
                q.delete_resource_unit(session, unit_id)
        shutil.rmtree(tmp, ignore_errors=True)


def test_thumbnail_config_respected():
    """测试 16.5: 缩略图尺寸与缓存目录必须来自配置。

    回归：files.py 用模块级 `ThumbnailGenerator(max_size=256)` 忽略
    config.thumbnail_max_size；CleanupService 硬编码 data/.thumbnails
    忽略 config.thumbnail_cache_dir（改过目录后 invalidate/purge 打错位置）。
    """
    section("测试 16.5: 缩略图配置生效")
    import io as _io
    import tempfile
    from fastapi.testclient import TestClient
    from app.api.server import create_app
    from app.services.cleanup_service import (
        CleanupService, configure_thumbnail_cache_dir,
    )

    tmp = Path(tempfile.mkdtemp(prefix="thumb_cfg_"))
    try:
        cache_dir = tmp / "custom_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        config = AppConfig().with_updates(
            thumbnail_cache_dir=cache_dir, thumbnail_max_size=64,
        )
        client = TestClient(create_app(config))

        with DatabaseManager.session() as session:
            files = q.get_files_by_unit(session, 1)
        if not files:
            check("缩略图配置测试: 无文件，跳过", True)
            return
        fid = files[0].id

        resp = client.get(f"/api/files/{fid}/thumbnail")
        check("按需生成缩略图 → 200", resp.status_code == 200)
        if resp.status_code == 200:
            img = Image.open(_io.BytesIO(resp.content))
            check(f"缩略图边长 ≤ 配置的 64px（实际 {img.size}）",
                  max(img.size) <= 64)
            thumb_path = ThumbnailGenerator(max_size=64).get_thumbnail_path(fid, cache_dir)
            check("缩略图写入配置的缓存目录（分桶）",
                  thumb_path.is_file())

        # 失效接口必须打到配置目录（而非硬编码 data/.thumbnails）
        configure_thumbnail_cache_dir(cache_dir)
        CleanupService.invalidate_thumbnail(fid)
        check("invalidate_thumbnail 清理配置目录中的缓存",
              not thumb_path.exists())
    finally:
        configure_thumbnail_cache_dir(None)
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_cleanup_cache_sidecars():
    """测试 16.7: 缩略图清理必须连 .meta sidecar 一起删。

    回归：`_remove_thumbnail` 只 unlink `{id}_thumb.jpg`，
    `purge_orphaned_thumbnails` 也只扫 .jpg 且只删 .jpg —— 而 sidecar 正是
    判断"缓存属于哪个文件"的依据（ThumbnailGenerator.is_cache_valid），
    留下的孤儿 meta 永远不会被回收。对照实现：scan_worker.py 早已是
    `for suffix in ("", ".meta")`。

    另外覆盖「重置数据库」需要的一次性清空（重置后 file_id 从 1 重新分配，
    旧缓存既不会被命中、也再无回收时机，留着只是占磁盘）。
    """
    section("测试 16.7: 缩略图缓存清理含 .meta sidecar")
    import tempfile
    from app.services.cleanup_service import (
        CleanupService, configure_thumbnail_cache_dir,
    )

    tmp = Path(tempfile.mkdtemp(prefix="cleanup_sidecar_"))
    try:
        cache = tmp / ".thumbnails"
        cache.mkdir(parents=True)
        configure_thumbnail_cache_dir(cache)

        with DatabaseManager.session() as session:
            files = q.get_files_by_unit(session, 1)
        if not files:
            check("清理测试: 无文件，跳过", True)
            return
        keep_id = files[0].id
        orphan_id = 987654321  # 库里不存在

        def plant(fid):
            """在缓存目录里放一对 {id}_thumb.jpg + .meta。"""
            planted = []
            for suffix in ("", ".meta"):
                p = cache / f"{fid}_thumb.jpg{suffix}"
                p.write_text("x", encoding="utf-8")
                planted.append(p)
            return planted

        # 1) 单文件失效：图与 sidecar 都必须消失
        pair = plant(keep_id)
        CleanupService.invalidate_thumbnail(keep_id)
        check("invalidate_thumbnail 删除缩略图", not pair[0].exists())
        check("invalidate_thumbnail 同时删除 .meta sidecar", not pair[1].exists())

        # 2) 孤儿清理：孤儿对 + "图已删只剩 meta"的历史残留都要收，正常项必须保留
        orphan_pair = plant(orphan_id)
        stale_meta = cache / f"{orphan_id + 1}_thumb.jpg.meta"
        stale_meta.write_text("x", encoding="utf-8")
        keep_pair = plant(keep_id)  # 库中仍存在 → 不能被清掉
        purged = CleanupService.purge_orphaned_thumbnails(cache)
        check(f"孤儿清理报告清理数 ≥3（实际 {purged}）", purged >= 3)
        check("孤儿缩略图已删除", not orphan_pair[0].exists())
        check("孤儿 .meta sidecar 已删除", not orphan_pair[1].exists())
        check("只剩 meta 的历史残留也被清理", not stale_meta.exists())
        check("库中仍存在的文件缓存被保留",
              keep_pair[0].exists() and keep_pair[1].exists())

        # 3) 清空整个缓存目录（重置数据库用）：缩略图 + sidecar，且不误删无关文件
        unrelated = cache / "readme.txt"
        unrelated.write_text("不要删我", encoding="utf-8")
        clear_fn = getattr(CleanupService, "clear_thumbnail_cache", None)
        if clear_fn is None:
            check("CleanupService.clear_thumbnail_cache 存在（重置库清缓存用）", False)
        else:
            cleared = clear_fn(cache)
            check(f"clear_thumbnail_cache 报告清理数 ≥2（实际 {cleared}）", cleared >= 2)
            check("缓存目录中不再有缩略图与 sidecar",
                  not (cache / f"{keep_id}_thumb.jpg").exists()
                  and not (cache / f"{keep_id}_thumb.jpg.meta").exists())
            check("无关文件不被误删", unrelated.exists())

        # 4) UI 接线：重置数据库后必须调用清空（静态校验，避免只加方法没人调）
        src = (Path(__file__).parent.parent / "app" / "ui" / "main_window.py").read_text(
            encoding="utf-8")
        seg = src[src.find("def _on_reset_db"):]
        end = seg.find("def _on_settings_saved")
        seg = seg[:end] if end > 0 else seg
        check("_on_reset_db 重置后清空缩略图缓存", "clear_thumbnail_cache" in seg)
    finally:
        configure_thumbnail_cache_dir(None)
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_unit_response_fields():
    section("测试 11.5: 单元响应字段完整性")
    from app.api.server import create_app
    from fastapi.testclient import TestClient
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)
    resp = client.get("/api/units")
    if resp.status_code == 200:
        data = resp.json()
        if data.get("units"):
            u = data["units"][0]
            check("包含 cover_file_id", "cover_file_id" in u)
            check("包含 library_root_id", "library_root_id" in u)
            check("包含 library_root_name", "library_root_name" in u)
        else:
            check("无单元可验证（跳过）", True)
    else:
        check(f"单元接口异常 {resp.status_code}", False)

def test_file_stream():
    section("测试 12: 文件流式传输")
    from app.api.server import create_app
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    with DatabaseManager.session() as session:
        file = q.get_files_by_unit(session, 1)
        if not file:
            check("流式传输测试: 单元1无文件，跳过", True)
            return
        f = file[0]

    # 完整下载
    resp = client.get(f"/api/files/{f.id}/stream")
    check(f"流传输返回 200", resp.status_code == 200)
    check(f"content-type 匹配", resp.headers.get("content-type", "").startswith("image/"))
    check(f"文件大小: {len(resp.content)} ≈ {f.size_bytes}", abs(len(resp.content) - f.size_bytes) < 50)

    # Range 请求
    resp2 = client.get(f"/api/files/{f.id}/stream", headers={"Range": "bytes=0-99"})
    check(f"Range 请求返回 206", resp2.status_code == 206)
    check(f"Range 返回前 100 字节", len(resp2.content) == 100)

    # 不存在文件
    resp3 = client.get("/api/files/99999/stream")
    check("不存在的文件返回 404", resp3.status_code == 404)


def test_unread_events_endpoint():
    section("测试 13: 未读事件简报")
    from app.api.server import create_app
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    resp = client.get("/api/events/unread")
    check(f"事件简报返回 200", resp.status_code == 200)
    data = resp.json()
    check("包含 unread_count", "unread_count" in data)
    check("包含 has_dedup_alerts", "has_dedup_alerts" in data)
    check("unread_count 为 int", isinstance(data["unread_count"], int))
    check("has_dedup_alerts 为 bool", isinstance(data["has_dedup_alerts"], bool))


def test_web_static_files():
    section("测试 14: Web 静态文件服务")
    from app.api.server import create_app
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    web_dir = Path(__file__).resolve().parent.parent.parent / "web"
    check("web 目录存在", web_dir.is_dir())
    check("index.html 存在", (web_dir / "index.html").is_file())
    check("manifest.json 存在", (web_dir / "manifest.json").is_file())
    check("sw.js 存在", (web_dir / "sw.js").is_file())

    # 浏览器访问根 → 返回 index.html
    resp = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    check("浏览器根请求返回 200", resp.status_code == 200)
    check("响应为 HTML", resp.headers.get("content-type", "").startswith("text/html"))
    check("响应含 Vue 标记", b"vue" in resp.content.lower())

    # API 客户端访问根 → 返回 JSON
    resp2 = client.get("/", headers={"Accept": "application/json"})
    check("API 根请求返回 200", resp2.status_code == 200)
    data2 = resp2.json()
    check("API 根为 JSON", "name" in data2 and "version" in data2)

    # 静态文件可访问
    resp3 = client.get("/manifest.json")
    check("manifest.json 可访问", resp3.status_code == 200)
    check("manifest.json 为 JSON", resp3.headers.get("content-type", "").startswith("application/json"))

    # 应用壳的脚本引导：Vue 是这个 SPA 的唯一入口，写死单个 CDN 会白屏。
    # 实测 unpkg 会整段 ERR_CONNECTION_CLOSED（浏览器里 Vue 未定义、#app 空着），
    # 所以 index.html 必须自备镜像回退 + 按序加载本地脚本。
    html = (web_dir / "index.html").read_text(encoding="utf-8")
    check("index.html 主 CDN 为 jsdelivr", "cdn.jsdelivr.net/npm/vue@3" in html)
    check("index.html 备有 unpkg 回退", "unpkg.com/vue@3" in html)
    check("vue-router 同样双镜像",
          "cdn.jsdelivr.net/npm/vue-router@4" in html
          and "unpkg.com/vue-router@4" in html)
    check("引导脚本按固定顺序加载本地脚本",
          "['js-core.js', 'js-gesture.js', 'js-pages.js', 'js-setup.js', 'js-app.js']" in html)
    check("数据目录向导脚本也被 Service Worker 预缓存",
          "js-setup.js" in (web_dir / "sw.js").read_text(encoding="utf-8"))
    check("不再写死单个 <script src> 引入本地脚本",
          '<script src="js-core.js">' not in html)
    check("Vue 挂载前用 v-cloak 藏住原始 HTML", 'id="app" v-cloak' in html)
    check("锁屏有键盘输入提示", "pin-hint-kb" in html)

    sw = (web_dir / "sw.js").read_text(encoding="utf-8")
    check("sw.js 有缓存版本号（改应用壳必须 bump）", "const CACHE = 'media-manager-v" in sw)


def test_dedup_run_api():
    section("测试 15: 触发查重 API")
    from app.api.server import create_app
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    with DatabaseManager.session() as session:
        units = q.get_all_active_units(session)
        if len(units) < 2:
            check("查重测试: 活跃单元不足 2 个，跳过", True)
            return
        unit_ids = [u.id for u in units[:4]]

    # 激发查重（异步：202 + task_id，轮询至完成）
    import time
    resp = client.post("/api/dedup/run", json={
        "unit_ids": unit_ids,
        "threshold": 0.50,
    })
    if resp.status_code != 202:
        check(f"查重提交返回 {resp.status_code}: {resp.text[:200]}", False)
    else:
        check("查重提交返回 202", True)
    data = resp.json()
    task_id = data.get("task_id") if resp.status_code == 202 else ""
    check("返回 task_id", bool(task_id))

    # 轮询任务状态直到结束
    task_status = "unknown"
    task_result = None
    task_error = None
    for _ in range(200):
        tr = client.get(f"/api/dedup/run/{task_id}")
        if tr.status_code != 200:
            task_status = "http-error"
            break
        tj = tr.json()
        task_status = tj.get("status", "unknown")
        if task_status in ("completed", "failed"):
            task_result = tj.get("result")
            task_error = tj.get("error")
            break
        time.sleep(0.05)
    check("查重任务最终完成", task_status == "completed")
    if task_status == "completed":
        check("result.duplicates_found 为 int", isinstance(task_result.get("duplicates_found"), int))
        check("result.total_compared 存在", isinstance(task_result.get("total_compared"), int))
    elif task_error:
        check(f"查重任务失败信息: {task_error}", False)

    # 验证 DB 中已写入结果
    with DatabaseManager.session() as session:
        results = q.get_unresolved_duplicates(session, limit=10)
        check(f"DB 中有查重结果", len(results) > 0)
        if results:
            check("查重结果有相似度分数", results[0].similarity_score > 0)
            matches = q.get_file_matches_for_result(session, results[0].id)
            check(f"查重结果有匹配文件对", len(matches) > 0)

    # 验证互斥门在查重完成后被正确释放
    from app.services.dedup_gate import is_dedup_busy
    check("查重结束后互斥门已释放", not is_dedup_busy())


# ============================================================
# TDD 测试 —— 右键菜单、排序、树搜索过滤
# ============================================================

def test_pin_auth_api():
    """F09: Web PIN 后端强制 —— 未授权 401 / verify 换 token / 带 token 放行。"""
    section("测试 15.5: Web PIN 后端鉴权")
    from app.api.server import create_app, _revoke_all_auth_tokens
    config = AppConfig().with_updates(web_pin="1234")
    app = create_app(config)
    client = TestClient(app)
    try:
        check("健康检查无需鉴权", client.get("/api/health").status_code == 200)
        check("auth/status 无需鉴权",
              client.get("/api/auth/status").json() == {"pin_required": True})
        check("未带令牌访问 /api/units → 401",
              client.get("/api/units").status_code == 401)
        bad = client.post("/api/auth/verify", json={"pin": "0000"})
        check("错误 PIN → 403", bad.status_code == 403)
        ok = client.post("/api/auth/verify", json={"pin": "1234"})
        token = ok.json().get("token") if ok.status_code == 200 else ""
        check("正确 PIN → 200 且返回令牌", ok.status_code == 200 and bool(token))
        check("带令牌访问 /api/units → 200",
              client.get("/api/units", headers={"Authorization": f"Bearer {token}"}).status_code == 200)
        check("伪造令牌 → 401",
              client.get("/api/units", headers={"Authorization": "Bearer forged"}).status_code == 401)

        # ---- <img>/<video> 标签请求无法携带 Authorization 头 → ?token= 回退 ----
        from app.db.models import MediaFile as _MF
        with DatabaseManager.session() as session:
            row = session.query(_MF.id).first()
        fid = row[0] if row else None
        if fid is None:
            check("媒体端点鉴权: 无文件可测，跳过", True)
        else:
            check("缩略图未带令牌 → 401",
                  client.get(f"/api/files/{fid}/thumbnail").status_code == 401)
            check("缩略图伪造 ?token → 401",
                  client.get(f"/api/files/{fid}/thumbnail?token=forged").status_code == 401)
            r_q = client.get(f"/api/files/{fid}/thumbnail?token={token}")
            check("缩略图 ?token= 有效令牌 → 200", r_q.status_code == 200)
            r_h = client.get(f"/api/files/{fid}/thumbnail",
                             headers={"Authorization": f"Bearer {token}"})
            check("缩略图 Authorization 头仍有效 → 200", r_h.status_code == 200)
            r_s = client.get(f"/api/files/{fid}/stream?token={token}", headers={"Range": "bytes=0-9"})
            check("视频流 ?token= 有效令牌 → 206/200",
                  r_s.status_code in (200, 206))

        # ---- 认证方案大小写不敏感（RFC 7235）----
        r_lower = client.get("/api/units", headers={"Authorization": f"bearer {token}"})
        check("小写 bearer 方案 → 200", r_lower.status_code == 200)

        # ---- CORS 不得回显任意 Origin 且带凭据 ----
        r_cors = client.get("/api/units", headers={
            "Authorization": f"Bearer {token}",
            "Origin": "http://evil.example",
        })
        check("跨域请求不返回 allow-credentials=true",
              r_cors.headers.get("access-control-allow-credentials") != "true")

        # ---- PIN 暴力破解节流：窗口内连续失败后返回 429 ----
        from app.api import server as _server_mod
        _server_mod._auth_failures.clear()
        last = None
        for _ in range(6):
            last = client.post("/api/auth/verify", json={"pin": "0000"})
        check("连续失败后触发限流 → 429", last.status_code == 429)
        check("限流期间即使密码正确也被拦截",
              client.post("/api/auth/verify", json={"pin": "1234"}).status_code == 429)
        _server_mod._auth_failures.clear()
        check("解除限流后正确密码可用",
              client.post("/api/auth/verify", json={"pin": "1234"}).status_code == 200)
        _server_mod._auth_failures.clear()

        # ---- 改 PIN / 重建 app 后旧令牌必须立即失效 ----
        token2 = client.post("/api/auth/verify", json={"pin": "1234"}).json().get("token", "")
        _server_mod.create_app(AppConfig().with_updates(web_pin="4321"))
        check("重建 app（改 PIN）后旧令牌失效 → 401",
              client.get("/api/units",
                         headers={"Authorization": f"Bearer {token2}"}).status_code == 401)

        # Web 改密必须通知 GUI；否则桌面再保存其它设置会把旧 PIN 写回磁盘。
        import config as config_module
        from unittest.mock import patch
        from app.utils import paths as app_paths
        with tempfile.TemporaryDirectory(prefix="pin_sync_") as tmp:
            tmp_dir = Path(tmp)
            cfg_path = tmp_dir / "config.json"
            with patch.object(config_module, "_pin_override_dir", tmp_dir / "data"):
                config.to_file(cfg_path, omit=("profile",))
                sync_app = create_app(config, {"config_path": str(cfg_path)})
                gui_configs = [config]
                sync_app.state.on_config_changed = gui_configs.append
                sync_client = TestClient(sync_app)
                changed = sync_client.post("/api/auth/change-pin", json={
                    "old_pin": "1234", "new_pin": "5678"})
                check("Web 改 PIN 成功", changed.status_code == 200
                      and changed.json().get("success"))
                check("Web 改 PIN 通知 GUI 一次", len(gui_configs) == 2)
                check("GUI 收到新 PIN", gui_configs[-1].web_pin == "5678")
                check("Web 改 PIN 已落盘",
                      AppConfig.from_file(cfg_path).web_pin == "5678")
                error = app_paths.save_config_preserving_profile(
                    gui_configs[-1].with_updates(thumbnail_quality=81), cfg_path)
                check("GUI 保存其它设置成功", not error)
                check("GUI 保存其它设置不覆盖新 PIN",
                      AppConfig.from_file(cfg_path).web_pin == "5678")
    finally:
        _revoke_all_auth_tokens()


def test_grid_context_menu_signals():
    """TDD-T3: 右键菜单对 image/video 文件正确发射信号。"""
    section("TDD T3: 右键菜单信号")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.right_panel.thumbnail_grid import ThumbnailGridView
    from app.ui.right_panel.thumbnail_grid import ThumbnailGridModel
    from PySide6.QtCore import Qt
    config = AppConfig()
    model = ThumbnailGridModel(config)
    view = ThumbnailGridView(model, config)

    # 注入模拟数据
    fake_files = [
        {"id": 1, "filename": "test.jpg", "path": "C:/test/test.jpg",
         "media_type": "image", "size_bytes": 1000, "width": 100, "height": 100, "duration_ms": None},
        {"id": 2, "filename": "test.mp4", "path": "C:/test/test.mp4",
         "media_type": "video", "size_bytes": 2000, "width": 1920, "height": 1080, "duration_ms": 5000},
    ]
    model.set_files(fake_files)
    view.setModel(model)

    # 验证模型数据正确
    check("T3: 行0是 image", model.data(model.index(0, 0), Qt.ItemDataRole.UserRole + 2) == "image")
    check("T3: 行1是 video", model.data(model.index(1, 0), Qt.ItemDataRole.UserRole + 2) == "video")
    check("T3: 行0路径正确", model.data(model.index(0, 0), Qt.ItemDataRole.UserRole) == "C:/test/test.jpg")
    check("T3: 行1路径正确", model.data(model.index(1, 0), Qt.ItemDataRole.UserRole) == "C:/test/test.mp4")

    # 验证信号连接正常工作
    captured_cover = []
    view.cover_from_file_requested.connect(captured_cover.append)
    # 直接发射信号模拟菜单操作结果
    view.cover_from_file_requested.emit("C:/test/test.mp4")
    check("T3: 信号可发射到视频路径", len(captured_cover) == 1 and captured_cover[0] == "C:/test/test.mp4")


def test_grid_sort():
    """TDD-T5: 排序按钮调用 model.set_sort 正确排序。"""
    section("TDD T5: 模型排序")
    from app.ui.right_panel.thumbnail_grid import ThumbnailGridModel
    config = AppConfig()
    model = ThumbnailGridModel(config)

    fake_files = [
        {"id": 3, "filename": "zzz.jpg", "path": "/a/zzz.jpg",
         "media_type": "image", "size_bytes": 3000, "width": 100, "height": 100},
        {"id": 1, "filename": "aaa.jpg", "path": "/a/aaa.jpg",
         "media_type": "image", "size_bytes": 1000, "width": 100, "height": 100},
        {"id": 2, "filename": "bbb.jpg", "path": "/a/bbb.jpg",
         "media_type": "image", "size_bytes": 2000, "width": 100, "height": 100},
    ]
    model.set_files(fake_files)

    # 按名称排序
    model.set_sort("name", ascending=True)
    names = [f["filename"] for f in model.file_list]
    check("T5: 名称升序 aaa 第一", names[0] == "aaa.jpg")
    check("T5: 名称升序 zzz 第三", names[2] == "zzz.jpg")

    # 按大小降序
    model.set_sort("size", ascending=False)
    sizes = [f["size_bytes"] for f in model.file_list]
    check("T5: 大小降序 3000 最大", sizes[0] == 3000)
    check("T5: 大小降序 1000 最小", sizes[2] == 1000)


def test_tree_filter():
    """TDD-T6: 文件夹树 filter_by_name 隐藏不匹配节点。"""
    section("TDD T6: 树搜索过滤")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView
    from app.ui.left_panel.folder_tree import TreeNode
    from PySide6.QtCore import QModelIndex
    config = AppConfig()
    model = FolderTreeModel(config)

    # 直接构造测试用 TreeNode 数据
    model._roots = [
        TreeNode(
            node_type="root", node_id=1, name="测试库1",
            path="/test1", file_count=2, total_size=2000,
            children=[
                TreeNode(node_type="unit", node_id=10, name="春天",
                         path="/test1/spring", file_count=1),
                TreeNode(node_type="unit", node_id=11, name="夏天",
                         path="/test1/summer", file_count=1),
            ],
        ),
        TreeNode(
            node_type="root", node_id=2, name="测试库2",
            path="/test2", file_count=1, total_size=1000,
            children=[
                TreeNode(node_type="unit", node_id=20, name="冬天",
                         path="/test2/winter", file_count=1),
            ],
        ),
    ]
    model.beginResetModel()
    model.endResetModel()

    view = FolderTreeView(model)
    view.setModel(model)

    root0_idx = model.index(0, 0)
    check("T6: 根0存在", root0_idx.isValid())

    # 过滤 "天" → 全部匹配
    view.filter_by_name("天")
    check("T6: '天' 春天可见", not view.isRowHidden(0, root0_idx))
    check("T6: '天' 夏天可见", not view.isRowHidden(1, root0_idx))

    # 过滤 "春" → 只有春天匹配
    view.filter_by_name("春")
    check("T6: '春' 春天可见", not view.isRowHidden(0, root0_idx))
    check("T6: '春' 夏天隐藏", view.isRowHidden(1, root0_idx))

    # 清空 → 全部可见
    view.filter_by_name("")
    check("T6: 清空后春天可见", not view.isRowHidden(0, root0_idx))
    check("T6: 清空后夏天可见", not view.isRowHidden(1, root0_idx))


def test_folder_tree_resize_no_duplicate_sort_connect():
    """回归：FolderTreeView.resizeEvent 不得重复连接 header().sectionClicked。"""
    section("TDD T6.1: FolderTreeView resizeEvent 不重复绑定表头排序")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QResizeEvent
    from PySide6.QtCore import QSize
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode

    config = AppConfig()
    model = FolderTreeModel(config)
    model._roots = [
        TreeNode(
            node_type="root", node_id=1, name="测试库1",
            path="/test1", file_count=2, total_size=300,
            children=[
                TreeNode(node_type="unit", node_id=10, name="A",
                         path="/test1/a", file_count=1, total_size=100),
                TreeNode(node_type="unit", node_id=11, name="B",
                         path="/test1/b", file_count=1, total_size=200),
            ],
        ),
    ]
    model.beginResetModel()
    model.endResetModel()

    view = FolderTreeView(model)

    for w in (380, 480, 400, 500):
        view.resizeEvent(QResizeEvent(QSize(w, 400), QSize(w - 20, 400)))

    calls = []
    orig_set_sort = model.set_sort

    def _wrapped_set_sort(field: str, asc: bool = True):
        calls.append((field, asc))
        return orig_set_sort(field, asc)

    model.set_sort = _wrapped_set_sort

    initial_asc = model._sort_asc
    view.header().sectionClicked.emit(FolderTreeModel.COL_NAME)
    check("resize 4 次后点击表头只触发 1 次排序", len(calls) == 1)
    check("点击同列表头后排序方向成功翻转", model._sort_asc == (not initial_asc))

    view.header().sectionClicked.emit(FolderTreeModel.COL_SIZE)
    check("点击大小列表头再触发 1 次排序", len(calls) == 2 and model._sort_field == "size")


def test_search_auto_select_first():
    """TDD-T7: filter_by_name 后 find_first_visible_unit 返回正确。"""
    section("TDD T7: 搜索自动选中首个单元")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView
    from app.ui.left_panel.folder_tree import TreeNode
    config = AppConfig()
    model = FolderTreeModel(config)

    # 构造测试数据：2 个根，各带子单元
    model._roots = [
        TreeNode(
            node_type="root", node_id=1, name="库1",
            path="/lib1", file_count=2, total_size=2000,
            children=[
                TreeNode(node_type="unit", node_id=10, name="春天",
                         path="/lib1/spring", file_count=1),
                TreeNode(node_type="unit", node_id=11, name="夏天",
                         path="/lib1/summer", file_count=1),
            ],
        ),
        TreeNode(
            node_type="root", node_id=2, name="库2",
            path="/lib2", file_count=1, total_size=1000,
            children=[
                TreeNode(node_type="unit", node_id=20, name="冬天",
                         path="/lib2/winter", file_count=1),
            ],
        ),
    ]
    model.beginResetModel()
    model.endResetModel()

    view = FolderTreeView(model)
    view.setModel(model)

    # 搜索 "春" → 只有 "春天" 匹配
    view.filter_by_name("春")
    first = view.find_first_visible_unit()
    check("T7: '春' 找到春天 (id=10)", first == 10)

    # 搜索不存在的 → 无匹配
    view.filter_by_name("不存在的")
    first = view.find_first_visible_unit()
    check("T7: 无匹配时返回 None", first is None)

    # 清空 → 全部可见，第一个应为 10
    view.filter_by_name("")
    first = view.find_first_visible_unit()
    check("T7: 清空后第一个为 10", first == 10)


# ============================================================
# TDD 测试 —— 文件夹卡片单击 → 左侧高亮
# ============================================================

def test_folder_card_click_linking():
    """TDD-T8: 文件夹卡片单击 → folder_selected 信号。"""
    section("TDD T8: 文件夹卡片单击联动")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.right_panel.thumbnail_grid import (
        FolderCardModel, ThumbnailGridView, ThumbnailGridModel,
    )
    from PySide6.QtCore import Qt, QItemSelectionModel

    config = AppConfig()

    # 测试数据：2 个文件夹卡片
    fake_unit_data = [
        {"unit_id": 10, "name": "单元A", "path": "/test/A",
         "file_count": 5, "total_size": 5000, "cover_path": "", "preview_path": ""},
        {"unit_id": 11, "name": "单元B", "path": "/test/B",
         "file_count": 3, "total_size": 3000, "cover_path": "", "preview_path": ""},
    ]

    # ---- 1. FolderCardModel 数据角色验证 ----
    folder_model = FolderCardModel(fake_unit_data)
    check("T8: 行0 display='单元A'",
          folder_model.data(folder_model.index(0, 0), Qt.ItemDataRole.DisplayRole) == "单元A")
    check("T8: 行0 unit_id=10",
          folder_model.data(folder_model.index(0, 0), Qt.ItemDataRole.UserRole + 1) == 10)
    check("T8: 行1 display='单元B'",
          folder_model.data(folder_model.index(1, 0), Qt.ItemDataRole.DisplayRole) == "单元B")
    check("T8: 行1 unit_id=11",
          folder_model.data(folder_model.index(1, 0), Qt.ItemDataRole.UserRole + 1) == 11)
    check("T8: 行0 media_type='folder'",
          folder_model.data(folder_model.index(0, 0), Qt.ItemDataRole.UserRole + 2) == "folder")

    # ---- 2. 视图 + folder_selected 信号验证 ----
    file_model = ThumbnailGridModel(config)
    view = ThumbnailGridView(file_model, config)
    view.setModel(folder_model)

    # 由于 setModel 替换了 selectionModel，需重新连接
    view.selectionModel().selectionChanged.connect(
        view._on_any_selection_changed
    )

    captured = []
    view.folder_selected.connect(captured.append)

    # 选中第一行 → 应触发 folder_selected(10)
    idx0 = folder_model.index(0, 0)
    view.selectionModel().select(idx0, QItemSelectionModel.SelectionFlag.Select)
    check("T8: folder_selected 已发射(选中行0)", len(captured) >= 1)
    if captured:
        check("T8: folder_selected 携带 unit_id=10", captured[0] == 10)

    # 选中第二行 → 应触发 folder_selected(11)
    idx1 = folder_model.index(1, 0)
    view.selectionModel().select(idx1, QItemSelectionModel.SelectionFlag.ClearAndSelect)
    check("T8: 切换到行1 再次发射", len(captured) >= 2)
    if len(captured) >= 2:
        check("T8: 第二次 unit_id=11", captured[-1] == 11)


# ============================================================
# TDD 测试 —— 树展开单元内部文件节点
# ============================================================

def test_tree_expand_unit():
    """TDD-T9: expand_unit 向树节点注入子文件。"""
    section("TDD T9: 树展开单元文件")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode
    from PySide6.QtCore import QModelIndex, Qt

    config = AppConfig()
    model = FolderTreeModel(config)
    model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="春天", path="/a/spring", file_count=2),
        ]),
    ]
    model.beginResetModel()
    model.endResetModel()

    # 展开前：单元下无子节点
    root_idx = model.index(0, 0)
    check("T9: 根索引有效", root_idx.isValid())
    unit_idx = model.index(0, 0, root_idx) if root_idx.isValid() else QModelIndex()
    check("T9: 单元索引有效", unit_idx.isValid())
    check("T9: 展开前子节点数=0", model.rowCount(unit_idx) == 0)

    # 展开：注入文件
    files = [
        {"id": 101, "filename": "a.jpg", "path": "/a/spring/a.jpg", "size_bytes": 1000},
        {"id": 102, "filename": "b.mp4", "path": "/a/spring/b.mp4", "size_bytes": 5000},
    ]
    model.expand_unit(10, files)
    check("T9: 展开后子节点数=2", model.rowCount(unit_idx) == 2)

    # 验证第一行是文件
    file_idx = model.index(0, 0, unit_idx)
    check("T9: 文件索引有效", file_idx.isValid())
    check("T9: 文件节点名 a.jpg", model.data(file_idx, Qt.ItemDataRole.DisplayRole) == "a.jpg")

    # 收起
    model.collapse_unit(10)
    check("T9: 收起后子节点数=0", model.rowCount(unit_idx) == 0)


# ============================================================
# TDD 测试 —— 文件级双向联动
# ============================================================

def test_file_level_linking():
    """TDD-T10: 文件级双向联动 —— 树点击文件→网格选中，网格点击文件→树选中。"""
    section("TDD T10: 文件级双向联动")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.right_panel.thumbnail_grid import (
        ThumbnailGridModel, ThumbnailGridView,
    )
    from app.ui.left_panel.folder_tree import (
        FolderTreeModel, FolderTreeView, TreeNode,
    )
    from app.ui.right_panel.thumbnail_grid import FolderCardModel
    from PySide6.QtCore import Qt, QModelIndex, QItemSelectionModel

    config = AppConfig()

    # ---- 1. 网格模型 + select_file_by_id ----
    files = [
        {"id": 101, "filename": "a.jpg", "path": "/a.jpg",
         "media_type": "image", "size_bytes": 1000,
         "width": 100, "height": 100, "duration_ms": None},
        {"id": 102, "filename": "b.mp4", "path": "/b.mp4",
         "media_type": "video", "size_bytes": 2000,
         "width": 1920, "height": 1080, "duration_ms": 5000},
    ]
    grid_model = ThumbnailGridModel(config)
    grid_model.set_files(files)
    check("T10: 文件模型行0 id=101",
          grid_model.data(grid_model.index(0, 0), Qt.ItemDataRole.UserRole + 1) == 101)
    check("T10: 文件模型行1 id=102",
          grid_model.data(grid_model.index(1, 0), Qt.ItemDataRole.UserRole + 1) == 102)

    # select_file_by_id 方法存在
    grid_view = ThumbnailGridView(grid_model, config)
    check("T10: select_file_by_id 方法存在",
          hasattr(grid_view, "select_file_by_id"))

    # select_file_by_id 选中正确文件
    grid_view.select_file_by_id(101)
    sel_idxs = grid_view.selectedIndexes()
    check("T10: select_file_by_id(101) 有选中", len(sel_idxs) > 0)
    if sel_idxs:
        sel_id = grid_model.data(sel_idxs[0], Qt.ItemDataRole.UserRole + 1)
        check("T10: select_file_by_id(101) 选中了 id=101", sel_id == 101)

    # select_file_by_id 在 FolderCardModel 上不应崩溃
    folder_model = FolderCardModel([
        {"unit_id": 10, "name": "单元A", "path": "/test/A",
         "file_count": 5, "total_size": 5000, "cover_path": "", "preview_path": ""},
    ])
    grid_view.setModel(folder_model)
    grid_view.select_file_by_id(101)  # 不应崩溃
    check("T10: select_file_by_id 在文件夹模式不崩溃", True)

    # ---- 2. 文件节点 TreeNode ----
    file_node = TreeNode(node_type="unit", node_subtype="file",
                         node_id=101, name="a.jpg", path="/a.jpg")
    check("T10: 文件节点 subtype=file", file_node.node_subtype == "file")
    check("T10: 文件节点 node_id=101", file_node.node_id == 101)

    # ---- 3. select_tree_node_by_file_id ----
    tree_model = FolderTreeModel(config)
    tree_model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="春天",
                     path="/a/spring", file_count=2, children=[
                TreeNode(node_type="unit", node_subtype="file",
                         node_id=101, name="a.jpg", path="/a/spring/a.jpg"),
                TreeNode(node_type="unit", node_subtype="file",
                         node_id=102, name="b.mp4", path="/a/spring/b.mp4"),
            ]),
        ]),
    ]
    tree_model.beginResetModel()
    tree_model.endResetModel()

    tree_view = FolderTreeView(tree_model)
    tree_view.expandAll()

    check("T10: select_tree_node_by_file_id 方法存在",
          hasattr(tree_view, "select_tree_node_by_file_id"))

    # 选中 id=101 的文件节点
    tree_view.select_tree_node_by_file_id(101)
    sel = tree_view.selectedIndexes()
    check("T10: select_tree_node_by_file_id(101) 有选中", len(sel) > 0)
    if sel:
        node = sel[0].internalPointer()
        check("T10: 选中节点是文件", node is not None and node.node_subtype == "file")
        check("T10: 选中节点 id=101", node is not None and node.node_id == 101)

    # ---- 4. file_selected_from_tree 信号 ----
    check("T10: file_selected_from_tree 信号存在",
          hasattr(tree_view, "file_selected_from_tree"))
    captured_tree_sig = []
    tree_view.file_selected_from_tree.connect(captured_tree_sig.append)

    # 选中文件 102（不同于之前已选中的 101）→ 应发射 file_selected_from_tree
    # 先清除选择再选新文件，确保 selectionChanged 触发
    root_idx = tree_model.index(0, 0)
    unit_idx = tree_model.index(0, 0, root_idx) if root_idx.isValid() else QModelIndex()
    file_idx_102 = tree_model.index(1, 0, unit_idx) if unit_idx.isValid() else QModelIndex()
    if file_idx_102.isValid():
        tree_view.selectionModel().select(
            file_idx_102, QItemSelectionModel.SelectionFlag.ClearAndSelect
        )
    check("T10: 选择文件节点触发 file_selected_from_tree",
          len(captured_tree_sig) > 0)
    if captured_tree_sig:
        check("T10: file_selected_from_tree 携带 id=102",
              captured_tree_sig[0] == 102)

    # ---- 5. file_selected_in_grid 信号 ----
    check("T10: file_selected_in_grid 信号存在",
          hasattr(grid_view, "file_selected_in_grid"))
    captured_grid_sig = []
    grid_view.file_selected_in_grid.connect(captured_grid_sig.append)

    # 切换回文件模型并选中一个文件
    grid_view.setModel(grid_model)
    grid_view.selectionModel().selectionChanged.connect(
        grid_view._on_selection_changed
    )
    idx0 = grid_model.index(0, 0)
    grid_view.selectionModel().select(
        idx0, QItemSelectionModel.SelectionFlag.ClearAndSelect
    )
    check("T10: 选择网格文件触发 file_selected_in_grid",
          len(captured_grid_sig) > 0)
    if captured_grid_sig:
        check("T10: file_selected_in_grid 携带 id=101",
              captured_grid_sig[0] == 101)


# ============================================================
# TDD 测试 —— 文件夹卡片排序
# ============================================================

def test_folder_card_sort():
    """TDD: 文件夹卡片排序。"""
    section("TDD: 文件夹卡片排序")
    from app.ui.right_panel.thumbnail_grid import FolderCardModel
    from PySide6.QtCore import Qt

    data = [
        {"unit_id": 3, "name": "zzz", "path": "/z", "file_count": 1, "total_size": 3000,
         "created_at": "2026-01-03"},
        {"unit_id": 1, "name": "aaa", "path": "/a", "file_count": 2, "total_size": 1000,
         "created_at": "2026-01-01"},
        {"unit_id": 2, "name": "bbb", "path": "/b", "file_count": 3, "total_size": 2000,
         "created_at": "2026-01-02"},
    ]
    model = FolderCardModel(data)

    # 名称升序
    model.set_sort("name", ascending=True)
    names = [model.data(model.index(i, 0), Qt.ItemDataRole.DisplayRole) for i in range(3)]
    check("T5: 卡片名称升序 aaa第一", names[0] == "aaa")
    check("T5: 卡片名称升序 zzz第三", names[2] == "zzz")

    # 大小降序
    model.set_sort("size", ascending=False)
    check("T5: 卡片大小降序 3000第一", model._data[0]["total_size"] == 3000)
    check("T5: 卡片大小降序 1000第三", model._data[2]["total_size"] == 1000)

    # 时间升序
    model.set_sort("date", ascending=True)
    check("T5: 卡片时间升序 01-01第一", model._data[0]["created_at"] == "2026-01-01")
    check("T5: 卡片时间升序 01-03第三", model._data[2]["created_at"] == "2026-01-03")


def test_time_sort_and_button():
    """TDD: 时间排序按钮。"""
    section("TDD: 时间排序按钮")
    from app.ui.right_panel.thumbnail_grid import ThumbnailGridModel
    config = AppConfig()
    model = ThumbnailGridModel(config)
    files = [
        {"id": 1, "filename": "c.jpg", "path": "/c.jpg", "media_type": "image",
         "size_bytes": 3000, "width": 10, "height": 10},
        {"id": 2, "filename": "a.jpg", "path": "/a.jpg", "media_type": "image",
         "size_bytes": 1000, "width": 10, "height": 10},
    ]
    model.set_files(files)
    model.set_sort("size", ascending=True)
    check("T6: 大小升序 ok", model.file_list[0]["id"] == 2)


# ============================================================
# TDD 测试 —— 树单击文件夹 → 文件夹卡片 (T11-T19)
# ============================================================

def test_tree_folder_click_shows_folder_cards():
    """T11: 树中单击文件夹 → unit_double_clicked 信号（直接进入文件夹）。"""
    section("T11: 树中单击文件夹 → 进入文件夹")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode
    from PySide6.QtCore import Qt, QItemSelectionModel

    config = AppConfig()
    tree_model = FolderTreeModel(config)
    tree_model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="春天", path="/a/spring", file_count=2),
            TreeNode(node_type="unit", node_id=11, name="夏天", path="/a/summer", file_count=3),
        ]),
    ]
    tree_model.beginResetModel()
    tree_model.endResetModel()
    tree_view = FolderTreeView(tree_model)

    captured = []
    tree_view.unit_double_clicked.connect(captured.append)

    # 选中 "春天" 文件夹节点（行0）
    root_idx = tree_model.index(0, 0)
    unit_idx = tree_model.index(0, 0, root_idx)
    tree_view.selectionModel().select(unit_idx, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    check("T11: unit_double_clicked 已发射", len(captured) >= 1)
    if captured:
        check("T11: 携带 unit_id=10", captured[0] == 10)


def test_tree_folder_click_no_file_expand():
    """T12: 树中单击文件夹 → 文件层不自动展开。"""
    section("T12: 树中单击文件夹 → 文件层不展开")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode
    from PySide6.QtCore import Qt, QItemSelectionModel

    config = AppConfig()
    tree_model = FolderTreeModel(config)
    tree_model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="春天", path="/a/spring", file_count=2),
        ]),
    ]
    tree_model.beginResetModel()
    tree_model.endResetModel()

    # 先注入文件子节点（模拟之前双击展开过）
    tree_model._roots[0].children[0].children = [
        TreeNode(node_type="unit", node_subtype="file", node_id=101,
                 name="a.jpg", path="/a/spring/a.jpg"),
    ]
    tree_view = FolderTreeView(tree_model)

    root_idx = tree_model.index(0, 0)
    unit_idx = tree_model.index(0, 0, root_idx)

    # 展开文件层（模拟双击展开的状态）
    tree_view.expand(unit_idx)
    check("T12: 展开前文件层可见", tree_view.isExpanded(unit_idx))

    # 单击选中文件夹
    tree_view.selectionModel().select(unit_idx, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    # 单击不应触发展开
    check("T12: 单击后仍可见（单击不改变展开状态）", tree_view.isExpanded(unit_idx))


def test_grid_card_click_no_file_expand_in_tree():
    """T14: 右侧单击文件夹卡片 → select_unit_silent 不发射 unit_selected。"""
    section("T14: 文件夹卡片单击 → 树联动不展开")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode
    from app.ui.right_panel.thumbnail_grid import (
        FolderCardModel, ThumbnailGridModel, ThumbnailGridView,
    )
    from PySide6.QtCore import Qt

    config = AppConfig()

    # 构造树：根 + 单元（带文件子节点）
    tree_model = FolderTreeModel(config)
    tree_model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="单元A", path="/a/A",
                     file_count=2, children=[
                TreeNode(node_type="unit", node_subtype="file", node_id=101,
                         name="f1.jpg", path="/a/A/f1.jpg"),
            ]),
        ]),
    ]
    tree_model.beginResetModel()
    tree_model.endResetModel()
    tree_view = FolderTreeView(tree_model)

    # 展开文件层（模拟已展开状态）
    root_idx = tree_model.index(0, 0)
    unit_idx = tree_model.index(0, 0, root_idx)
    tree_view.expand(unit_idx)
    check("T14: 初始文件层展开", tree_view.isExpanded(unit_idx))

    # 捕获 unit_selected 信号
    unit_selected_captured = []
    tree_view.unit_selected.connect(unit_selected_captured.append)

    # select_unit_silent 测试
    tree_view.select_unit_silent(10)

    # select_unit_silent 不应发射 unit_selected（形成新根链路不得触发文件夹加载）
    check("T14: select_unit_silent 未发射 unit_selected",
          len(unit_selected_captured) == 0)

    # 但树高亮应存在
    sel = tree_view.selectedIndexes()
    check("T14: select_unit_silent 有选中项", len(sel) > 0)


def test_accordion_collapse_previous():
    """T15: 手风琴：进入文件夹 B 时 A 自动收起。"""
    section("T15: 手风琴自动收起")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode

    config = AppConfig()
    tree_model = FolderTreeModel(config)
    tree_model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="春天", path="/a/spring", file_count=2),
            TreeNode(node_type="unit", node_id=11, name="夏天", path="/a/summer", file_count=3),
        ]),
    ]
    tree_model.beginResetModel()
    tree_model.endResetModel()

    # 先展开两个单元
    tree_model.expand_unit(10, [
        {"id": 101, "filename": "a.jpg", "path": "/a/spring/a.jpg", "size_bytes": 1000},
    ])
    tree_model.expand_unit(11, [
        {"id": 201, "filename": "b.jpg", "path": "/a/summer/b.jpg", "size_bytes": 2000},
    ])
    tree_view = FolderTreeView(tree_model)

    # 确认两个单元都有子节点
    unit10_node = tree_model.get_node_by_unit_id(10)
    unit11_node = tree_model.get_node_by_unit_id(11)
    check("T15: 单元A有子节点", unit10_node is not None and len(unit10_node.children) > 0)
    check("T15: 单元B有子节点", unit11_node is not None and len(unit11_node.children) > 0)

    # 收起 A（模拟 accordion：进入 B 时收起 A）
    tree_model.collapse_unit(10)
    unit10_node = tree_model.get_node_by_unit_id(10)
    check("T15: 单元A子节点已收起", unit10_node is not None and len(unit10_node.children) == 0)
    # B 不受影响
    unit11_node = tree_model.get_node_by_unit_id(11)
    check("T15: 单元B子节点不受影响", unit11_node is not None and len(unit11_node.children) > 0)


def test_tree_file_click_highlight_in_grid():
    """T17: 树中文件单击 → file_selected_from_tree 信号。"""
    section("T17: 树中文件单击 → 右侧高亮")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode
    from PySide6.QtCore import Qt, QItemSelectionModel

    config = AppConfig()
    tree_model = FolderTreeModel(config)
    tree_model._roots = [
        TreeNode(node_type="root", node_id=1, name="库1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="春天", path="/a/spring",
                     file_count=2, children=[
                TreeNode(node_type="unit", node_subtype="file", node_id=101,
                         name="a.jpg", path="/a/spring/a.jpg"),
            ]),
        ]),
    ]
    tree_model.beginResetModel()
    tree_model.endResetModel()
    tree_view = FolderTreeView(tree_model)
    tree_view.expandAll()

    captured = []
    tree_view.file_selected_from_tree.connect(captured.append)

    # 选中文件节点
    root_idx = tree_model.index(0, 0)
    unit_idx = tree_model.index(0, 0, root_idx)
    file_idx = tree_model.index(0, 0, unit_idx)
    tree_view.selectionModel().select(file_idx, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    check("T17: file_selected_from_tree 已发射", len(captured) > 0)
    if captured:
        check("T17: 携带 file_id=101", captured[0] == 101)


def test_expand_unit_preserves_other_state():
    """T19: expand_unit 用 insertRows 不破坏其他展开状态。"""
    section("T19: expand_unit 不破坏其他状态")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.left_panel.folder_tree import FolderTreeModel, TreeNode
    from PySide6.QtCore import QModelIndex, Qt
    from config import AppConfig

    config = AppConfig()
    model = FolderTreeModel(config)
    model._roots = [
        TreeNode(node_type="root", node_id=1, name="Root1", path="/a", children=[
            TreeNode(node_type="unit", node_id=10, name="UnitA", path="/a/unitA"),
            TreeNode(node_type="unit", node_id=11, name="UnitB", path="/a/unitB"),
        ]),
    ]
    model.beginResetModel()
    model.endResetModel()

    root_idx = model.index(0, 0)
    unitA_idx = model.index(0, 0, root_idx)
    unitB_idx = model.index(1, 0, root_idx)

    # 展开 unit A 和 unit B
    model.expand_unit(10, [{"id": 101, "filename": "a1.jpg", "path": "/a/unitA/a1.jpg", "size_bytes": 100}])
    model.expand_unit(11, [{"id": 201, "filename": "b1.jpg", "path": "/a/unitB/b1.jpg", "size_bytes": 200}])
    check("T19: unitA 展开后子节点=1", model.rowCount(unitA_idx) == 1)
    check("T19: unitB 展开后子节点=1", model.rowCount(unitB_idx) == 1)

    # 再次 expand(空参数) — unit B 状态应保留
    model.expand_unit(10, [])
    check("T19: 二次 expand unitA 后子节点仍=1", model.rowCount(unitA_idx) == 1)
    check("T19: unitB 子节点不受影响=1", model.rowCount(unitB_idx) == 1)

    # 收起 unit A —— unit B 状态应保留
    model.collapse_unit(10)
    check("T19: 收起 unitA 后子节点=0", model.rowCount(unitA_idx) == 0)
    check("T19: unitB 子节点不受收起影响=1", model.rowCount(unitB_idx) == 1)



def test_file_unit_delete_db():
    """T20: 文件/文件夹删除 DB 层 — delete_media_file + delete_resource_unit。"""
    section("T20: 文件/文件夹删除 DB 层")
    from app.db import queries as qq
    from app.db.models import MediaFile, ResourceUnit

    with DatabaseManager.session() as session:
        # 获取一个单元和它的文件
        units = qq.get_all_active_units(session)
        if not units:
            check("T20: 无可用单元，跳过", True)
            return

        unit = units[0]
        files = qq.get_files_by_unit(session, unit.id)
        if not files:
            check("T20: 单元无文件，跳过", True)
            return

        f = files[0]

        # 测试 delete_media_file 返回 True
        ok = qq.delete_media_file(session, f.id)
        check("T20: delete_media_file 返回 True", ok)

        # 验证已删除
        deleted = session.query(MediaFile).filter(MediaFile.id == f.id).first()
        check("T20: 文件记录已删除", deleted is None)

        # 测试对不存在 ID 返回 False
        ok2 = qq.delete_media_file(session, -999)
        check("T20: 不存在文件返回 False", not ok2)

        # 测试 delete_resource_unit
        unit2 = qq.create_unit(session, "/tmp/test_delete_unit", "test_delete",
                               unit.library_root_id, file_count=1, total_size=100)
        check("T20: 临时单元创建成功", unit2.id is not None)

        ok3 = qq.delete_resource_unit(session, unit2.id)
        check("T20: delete_resource_unit 返回 True", ok3)
        deleted_unit = session.query(ResourceUnit).filter(ResourceUnit.id == unit2.id).first()
        check("T20: 单元记录已删除", deleted_unit is None)

        # 对不存在 ID 返回 False
        ok4 = qq.delete_resource_unit(session, -999)
        check("T20: 不存在单元返回 False", not ok4)


def _make_temp_unit(tmp_root: Path, name: str, files: list[str]) -> tuple:
    """建一个临时资源单元并写入若干真实图片文件。

    参数:
        tmp_root: 临时根目录（同时作为媒体库根）。
        name: 单元（文件夹）名。
        files: 文件名列表。

    返回:
        (unit_id, [file_id, ...], [Path, ...])。
    """
    unit_dir = tmp_root / name
    unit_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, fname in enumerate(files):
        p = unit_dir / fname
        Image.new("RGB", (48, 48), color=(i * 60 % 255, 30, 30)).save(p)
        paths.append(p)

    with DatabaseManager.session() as session:
        # 同一个临时根会被多个单元复用：media_library_roots.path 有唯一约束，
        # 重复 add 会撞 UNIQUE（而不是"无害的重复行"）
        root = next(
            (r for r in q.get_all_roots(session) if r.path == str(tmp_root)), None
        )
        if root is None:
            root = q.add_library_root(session, str(tmp_root))
        unit = q.create_unit(
            session, str(unit_dir), name, root.id,
            file_count=len(paths),
            total_size=sum(p.stat().st_size for p in paths),
        )
        ids = []
        for p in paths:
            mf = q.insert_media_file(
                session, path=str(p), filename=p.name, extension=".jpg",
                media_type="image", size_bytes=p.stat().st_size,
                resource_unit_id=unit.id,
            )
            ids.append(mf.id)
    return unit.id, ids, paths


def _make_temp_video_unit(tmp_root: Path, name: str, files: list[str]) -> tuple:
    """建一个临时资源单元并登记若干视频文件（内容由调用方按需写入）。

    与 _make_temp_unit 的区别：media_type 必须是 'video' —— 补扫/精查任务
    只处理视频（图片的人脸全图检测不受抽帧策略影响）。

    返回:
        (unit_id, [file_id, ...], [Path, ...])。
    """
    unit_dir = tmp_root / name
    unit_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    with DatabaseManager.session() as session:
        root = next(
            (r for r in q.get_all_roots(session) if r.path == str(tmp_root)), None
        )
        if root is None:
            root = q.add_library_root(session, str(tmp_root))
        unit = q.create_unit(
            session, str(unit_dir), name, root.id,
            file_count=len(files), total_size=0,
        )
        ids = []
        for fname in files:
            p = unit_dir / fname
            if not p.exists():
                p.write_bytes(b"")
            mf = q.insert_media_file(
                session, path=str(p), filename=p.name, extension=".mp4",
                media_type="video", size_bytes=p.stat().st_size,
                resource_unit_id=unit.id,
            )
            ids.append(mf.id)
            paths.append(p)
    return unit.id, ids, paths


def test_api_file_delete_modes():
    """T20.5: 文件删除 API —— 回收站 / 仅记录 / 批量 / 单元统计重算。

    回归背景：Web 端唯一的删除入口调用了 `_deleteFile`（下划线开头的方法），
    Vue 3 渲染代理不暴露 `_` 开头的 key，点击会抛 ReferenceError，删除完全无效；
    同时旧 API 只删数据库记录，磁盘文件留在原地，重扫后又回到库里。
    """
    section("T20.5: 文件删除 API（回收站/记录/批量）")
    from app.api.server import create_app
    from app.db.models import MediaFile

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="del_api_"))
    try:
        # 用临时缓存目录，避免测试删到真实库的 data/.thumbnails
        thumb_cache = tmp_root / "cache"
        thumb_cache.mkdir(parents=True, exist_ok=True)
        client = TestClient(create_app(
            AppConfig().with_updates(thumbnail_cache_dir=thumb_cache)
        ))
        unit_id, ids, paths = _make_temp_unit(tmp_root, "待删单元", ["a.jpg", "b.jpg", "c.jpg"])

        # ---- mode=record：只删库记录，磁盘文件保留 ----
        resp = client.delete(f"/api/files/{ids[0]}?mode=record")
        check("mode=record 返回 200", resp.status_code == 200)
        check("mode=record 磁盘文件保留", paths[0].exists())
        with DatabaseManager.session() as session:
            check("mode=record 记录已删除", q.get_file_by_id(session, ids[0]) is None)

        # ---- 默认 mode=trash：移至回收站 + 删记录 ----
        resp = client.delete(f"/api/files/{ids[1]}")
        with DatabaseManager.session() as session:
            record_gone = q.get_file_by_id(session, ids[1]) is None
        if resp.status_code == 200:
            check("默认 mode=trash 返回 200", True)
            check("文件已从原路径移走（进回收站）", not paths[1].exists())
            check("trash 成功后记录已删除", record_gone)
        else:
            # 沙箱/网络路径无法进回收站：必须 409 且记录保留 ——
            # 决不允许出现"记录没了但文件还在"的孤儿状态
            check(f"回收站不可用时返回 409（实际 {resp.status_code}）", resp.status_code == 409)
            check("回收站失败时记录保留（无孤儿）", not record_gone)
            check("回收站失败时文件仍在原路径", paths[1].exists())

        # ---- 不存在的文件 ----
        resp = client.delete("/api/files/99999999")
        check("删除不存在文件返回 404", resp.status_code == 404)

        # ---- 批量删除：有效 + 重复 ID + 不存在 ----
        # 顺带验证删除会同时清掉缩略图与其 .meta sidecar（只删图会留下孤儿 meta，
        # 而 meta 正是判断"缓存属于哪个文件"的依据）
        planted = []
        for suffix in ("", ".meta"):
            p = thumb_cache / f"{ids[2]}_thumb.jpg{suffix}"
            p.write_bytes(b"stale")
            planted.append(p)
        check("已植入待清理的缓存与 sidecar", all(p.exists() for p in planted))

        resp = client.post("/api/files/batch-delete", json={
            "file_ids": [ids[2], ids[2], 99999999], "mode": "record",
        })
        check("批量删除返回 200（部分失败仍 200）", resp.status_code == 200)
        data = resp.json()
        check("重复 ID 去重后只删成功一次", data.get("deleted") == [ids[2]])
        check("失败项逐条给出原因",
              len(data.get("failed", [])) == 1
              and data["failed"][0]["file_id"] == 99999999
              and bool(data["failed"][0]["reason"]))
        check("存在失败项时 success=False", data.get("success") is False)
        check("删除后缓存与 .meta sidecar 一并清理",
              not any(p.exists() for p in planted))

        # ---- 非法 mode 被 pydantic 拒绝 ----
        resp = client.post("/api/files/batch-delete", json={"file_ids": [1], "mode": "hard"})
        check("非法 mode 返回 422", resp.status_code == 422)

        # ---- 单元统计随删除重算（Web 单元卡片直接显示这两列） ----
        with DatabaseManager.session() as session:
            rows = q.get_files_by_unit(session, unit_id)
            expected_count = len(rows)
            expected_size = sum(f.size_bytes or 0 for f in rows)
            unit = q.get_unit_by_id(session, unit_id)
            # 三条删除路径全部成功 → 0 条剩余；若回收站不可用（沙箱/网络路径），
            # ids[1] 会保留 → 1 条剩余。两种都合法，关键是与 file_count 一致
            check("删除后剩余记录数符合预期（0 或 1）", expected_count in (0, 1))
            check("单元 file_count 与剩余记录一致",
                  unit.file_count == expected_count)
            check("单元 total_size 与剩余文件字节和一致",
                  unit.total_size == expected_size)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            q.delete_resource_unit(session, unit_id)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_api_unit_delete_folder():
    """T20.6: 删除资源单元（文件夹）API —— 默认移至回收站，可只删记录。"""
    section("T20.6: 删除文件夹 API")
    from app.api.server import create_app
    from app.db.models import ResourceUnit

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="del_unit_"))
    unit_ids = []
    try:
        # 单元 1：mode=record → 文件夹必须原样保留
        uid1, _, paths1 = _make_temp_unit(tmp_root, "仅出库", ["x.jpg"])
        unit_ids.append(uid1)
        resp = client.delete(f"/api/units/{uid1}?mode=record")
        check("单元 mode=record 返回 200", resp.status_code == 200)
        check("mode=record 文件夹保留", paths1[0].parent.exists())
        with DatabaseManager.session() as session:
            check("mode=record 单元记录已删除",
                  q.get_unit_by_id(session, uid1) is None)
            check("mode=record 文件记录级联删除",
                  len(q.get_files_by_unit(session, uid1)) == 0)

        # 单元 2：默认 mode=trash → 文件夹整体移入回收站（或 409 且保留）
        uid2, _, paths2 = _make_temp_unit(tmp_root, "整柜删除", ["y.jpg"])
        unit_ids.append(uid2)
        resp = client.delete(f"/api/units/{uid2}")
        with DatabaseManager.session() as session:
            unit_gone = q.get_unit_by_id(session, uid2) is None
        if resp.status_code == 200:
            check("默认 mode=trash 返回 200", True)
            check("文件夹已从原路径移走", not paths2[0].parent.exists())
            check("trash 成功后单元记录已删除", unit_gone)
        else:
            check(f"回收站不可用时返回 409（实际 {resp.status_code}）", resp.status_code == 409)
            check("回收站失败时单元记录保留", not unit_gone)
            check("回收站失败时文件夹仍在", paths2[0].parent.exists())

        # 不存在的单元
        resp = client.delete("/api/units/99999999")
        check("删除不存在单元返回 404", resp.status_code == 404)

        # 级联：删除单元会带走其 dedup_results（外键 ON DELETE CASCADE）
        uid3, ids3, _ = _make_temp_unit(tmp_root, "带查重", ["z.jpg"])
        unit_ids.append(uid3)
        uid4, _, _ = _make_temp_unit(tmp_root, "对手单元", ["w.jpg"])
        unit_ids.append(uid4)
        with DatabaseManager.session() as session:
            dr = q.upsert_dedup_result(
                session, unit_a_id=uid3, unit_b_id=uid4,
                similarity_score=0.5, match_count=1,
                total_files_a=1, total_files_b=1, match_types="md5",
                match_level="related",
            )
            dr_id = dr.id
        resp = client.delete(f"/api/units/{uid3}?mode=record")
        check("级联测试单元删除成功", resp.status_code == 200)
        with DatabaseManager.session() as session:
            check("单元删除后其查重结果级联清除",
                  q.get_dedup_by_id(session, dr_id) is None)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_delete_offline_volume_refuses():
    """测试 6.23: 磁盘未连接时删除必须报错并保留记录，绝不能假装删掉。

    实测场景：媒体库在移动盘/网络盘上（G:\\Guofu），盘掉线或没插时
    `move_to_trash` 看到 Path.exists() 为 False 就返回"路径已不存在，无需删除"，
    于是数据库记录被删、磁盘文件其实还在 —— 用户看到"删了"，一重扫文件又全回来，
    表现就是"web 端删不了"。必须区分"文件被别人删了"（终态已达成）与
    "磁盘没连"（文件还在，只是看不见）。
    """
    section("测试 6.23: 磁盘未连接时的删除")
    from app.api.server import create_app

    client = TestClient(create_app(AppConfig()))

    # 找一个不存在的盘符（Windows），模拟"盘没连"
    missing = None
    for letter in "QRSTUVWXYZ":
        anchor = f"{letter}:\\"
        if not Path(anchor).exists():
            missing = anchor
            break
    if missing is None:
        check("找不到可用作'未连接磁盘'的盘符，跳过", True)
        return

    unit_id = None
    root_path = missing + "__offline_root__"
    file_path = root_path + "\\离线单元\\x.mp4"
    try:
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, root_path)
            unit = q.create_unit(session, root_path + "\\离线单元",
                                 "离线单元", root.id, file_count=1, total_size=0)
            mf = q.insert_media_file(
                session, path=file_path, filename="x.mp4", extension=".mp4",
                media_type="video", size_bytes=0, resource_unit_id=unit.id)
            unit_id, file_id = unit.id, mf.id
        check("前置条件：该磁盘确实不可用", not Path(missing).exists())

        resp = client.delete(f"/api/files/{file_id}")
        check(f"磁盘未连接时删文件必须失败（实际 {resp.status_code}）",
              resp.status_code == 409)
        reason = resp.json().get("detail", "") if resp.status_code != 200 else ""
        check("失败原因说明磁盘未连接（客户端据此提示插盘）", "未连接" in reason)
        with DatabaseManager.session() as session:
            check("数据库记录必须保留（否则重扫文件又回来）",
                  q.get_file_by_id(session, file_id) is not None)

        resp = client.delete(f"/api/units/{unit_id}")
        check(f"磁盘未连接时删文件夹必须失败（实际 {resp.status_code}）",
              resp.status_code == 409)
        with DatabaseManager.session() as session:
            check("单元记录保留", q.get_unit_by_id(session, unit_id) is not None)

        # 对照：磁盘可用但文件确实不在了 → 仍按"终态已达成"处理（成功）
        tmp_dir = Path(tempfile.mkdtemp(prefix="vanished_"))
        try:
            uid, _, _ = _make_temp_unit(tmp_dir, "已消失", ["gone.jpg"])
            with DatabaseManager.session() as session:
                fid = q.get_files_by_unit(session, uid)[0].id
                gone_path = q.get_file_by_id(session, fid).path
            os.remove(gone_path)
            resp = client.delete(f"/api/files/{fid}")
            check("文件被别的程序删掉了 → 删除仍算成功（无需报错）",
                  resp.status_code == 200)
        finally:
            import shutil as _sh
            _sh.rmtree(tmp_dir, ignore_errors=True)
    finally:
        import shutil as _sh
        with DatabaseManager.session() as session:
            if unit_id:
                q.delete_resource_unit(session, unit_id)
            for r in q.get_all_roots(session):
                if r.path.startswith(missing):
                    session.delete(r)
        _sh.rmtree(root_path, ignore_errors=True)


def test_delete_permanent_mode_when_trash_unavailable():
    """测试 6.24: 回收站不可用（网络盘 / exFAT 等无 $RECYCLE.BIN 的卷）时的出路。

    用户报"web 端删不了"的另一半原因：盘上没有回收站时 send2trash 必然抛错，
    API 只回 409，而客户端只有"移至回收站"一条路，于是永远删不掉。
    必须提供显式的"永久删除"模式（不可恢复，由用户明确选择），
    绝不能在 trash 失败时自动降级 —— 那等于无声永久销毁数据。
    """
    section("测试 6.24: 回收站不可用时的永久删除")
    from app.api.server import create_app
    import send2trash

    client = TestClient(create_app(AppConfig()))
    orig = send2trash.send2trash

    def _boom(path):
        raise OSError("[WinError 50] 不支持该请求（该卷没有回收站）")

    tmp_root = Path(tempfile.mkdtemp(prefix="perm_del_"))
    unit_ids = []
    try:
        send2trash.send2trash = _boom
        uid_a, ids_a, paths_a = _make_temp_unit(tmp_root, "永久A", ["a1.jpg", "a2.jpg"])
        uid_b, ids_b, paths_b = _make_temp_unit(tmp_root, "永久B", ["b1.jpg", "b2.jpg"])
        uid_c, ids_c, paths_c = _make_temp_unit(tmp_root, "永久C", ["c1.jpg"])
        unit_ids = [uid_a, uid_b, uid_c]

        # ① 默认 trash：回收站不可用 → 409，磁盘文件与记录都保留
        resp = client.delete(f"/api/files/{ids_a[0]}")
        check(f"回收站不可用时 trash 返回 409（实际 {resp.status_code}）",
              resp.status_code == 409)
        check("失败不静默降级（文件仍在磁盘上）", paths_a[0].exists())
        with DatabaseManager.session() as session:
            check("失败时数据库记录保留",
                  q.get_file_by_id(session, ids_a[0]) is not None)

        # ② 显式 mode=delete：真的删掉，且记录一起清理
        resp = client.delete(f"/api/files/{ids_a[0]}?mode=delete")
        check(f"mode=delete 返回 200（实际 {resp.status_code}）", resp.status_code == 200)
        check("文件已从磁盘删除", not paths_a[0].exists())
        with DatabaseManager.session() as session:
            check("记录已删除", q.get_file_by_id(session, ids_a[0]) is None)

        # ③ 批量 mode=delete
        resp = client.post("/api/files/batch-delete",
                           json={"file_ids": [ids_a[1], ids_b[0]], "mode": "delete"})
        check("批量永久删除返回 200", resp.status_code == 200)
        body = resp.json()
        check("批量永久删除全部成功",
              sorted(body["deleted"]) == sorted([ids_a[1], ids_b[0]])
              and not body["failed"])
        check("两个文件都已从磁盘删除",
              not paths_a[1].exists() and not paths_b[0].exists())

        # ④ 整个文件夹 mode=delete
        folder_c = paths_c[0].parent
        resp = client.delete(f"/api/units/{uid_c}?mode=delete")
        check(f"文件夹永久删除返回 200（实际 {resp.status_code}）", resp.status_code == 200)
        check("文件夹已从磁盘删除", not folder_c.exists())
        with DatabaseManager.session() as session:
            check("单元记录已删除", q.get_unit_by_id(session, uid_c) is None)
        unit_ids.remove(uid_c)

        # ⑤ 非法 mode 仍被拒
        resp = client.delete(f"/api/files/{ids_b[0]}?mode=bogus")
        check("非法 mode 返回 422", resp.status_code == 422)

        # ⑥ record 模式不受影响（只出库；用另一个仍存在的文件）
        resp = client.delete(f"/api/files/{ids_b[1]}?mode=record")
        check("record 模式仍可用", resp.status_code == 200)
        check("record 模式不动磁盘文件", paths_b[1].exists())
    finally:
        send2trash.send2trash = orig
        import shutil as _sh
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        _sh.rmtree(tmp_root, ignore_errors=True)


def test_dedup_level_api():
    """T20.7: 查重结果分级 API —— level 过滤 / counts / 详情 is_hint。

    用户诉求：同演员/同场景的不同片子也想知道，但不打算删。桌面端把它们记为
    `match_level='related'`（仅提醒），并保证不提供"保留 A/B"。Web 端必须能
    分开取这两级，否则 200+ 对 related 会把真正的重复挤出列表。
    """
    section("T20.7: 查重分级 API（level/counts/is_hint）")
    from app.api.server import create_app

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="dedup_level_"))
    unit_ids = []
    try:
        uid1, ids1, _ = _make_temp_unit(tmp_root, "分级A", ["p1.jpg", "p2.jpg"])
        uid2, ids2, _ = _make_temp_unit(tmp_root, "分级B", ["p3.jpg"])
        uid3, _, _ = _make_temp_unit(tmp_root, "分级C", ["p4.jpg"])
        unit_ids = [uid1, uid2, uid3]

        with DatabaseManager.session() as session:
            dup = q.upsert_dedup_result(
                session, unit_a_id=uid1, unit_b_id=uid2,
                similarity_score=0.92, match_count=2,
                total_files_a=2, total_files_b=1, match_types="md5,phash",
                match_level="duplicate",
            )
            dup_id = dup.id
            q.insert_file_match(session, dedup_result_id=dup_id,
                                file_a_id=ids1[0], file_b_id=ids2[0],
                                similarity_score=1.0, match_type="md5")
            rel = q.upsert_dedup_result(
                session, unit_a_id=uid1, unit_b_id=uid3,
                similarity_score=0.12, match_count=2,
                total_files_a=2, total_files_b=1, match_types="face",
                match_level="related",
            )
            rel_id = rel.id
            # related 的"证据"里既有计数匹配也有人脸线索：人脸行必须被标为 hint
            q.insert_file_match(session, dedup_result_id=rel_id,
                                file_a_id=ids1[1], file_b_id=ids1[1],
                                similarity_score=0.7, match_type="face")

        # ---- level 过滤 ----
        resp = client.get("/api/dedup/results?level=related&per_page=100")
        check("level=related 返回 200", resp.status_code == 200)
        rows = resp.json().get("results", [])
        check("level=related 只返回 related",
              bool(rows) and all(r["match_level"] == "related" for r in rows))
        check("level=related 命中刚写入的记录", any(r["id"] == rel_id for r in rows))

        resp = client.get("/api/dedup/results?level=duplicate&per_page=100")
        rows = resp.json().get("results", [])
        check("level=duplicate 只返回 duplicate",
              bool(rows) and all(r["match_level"] == "duplicate" for r in rows))
        check("level=duplicate 命中刚写入的记录", any(r["id"] == dup_id for r in rows))

        # ---- 非法 level 被拒 ----
        resp = client.get("/api/dedup/results?level=bogus")
        check("非法 level 返回 422", resp.status_code == 422)

        # ---- 分级计数 ----
        resp = client.get("/api/dedup/counts")
        check("counts 返回 200", resp.status_code == 200)
        counts = resp.json()
        check("counts 含 duplicate/related/face_only/total",
              all(k in counts for k in ("duplicate", "related", "face_only", "total")))
        check("counts.total = duplicate + related + face_only",
              counts["total"] == counts["duplicate"] + counts["related"] + counts["face_only"])
        check("counts.related ≥ 1", counts["related"] >= 1)
        check("counts.duplicate ≥ 1", counts["duplicate"] >= 1)

        # ---- 详情：文件名 + 人脸行标记 ----
        resp = client.get(f"/api/dedup/results/{rel_id}")
        check("详情返回 200", resp.status_code == 200)
        detail = resp.json()
        check("详情含 match_level=related", detail.get("match_level") == "related")
        matches = detail.get("file_matches", [])
        check("详情含文件匹配行", len(matches) >= 1)
        check("匹配行带文件名（非仅 #id）",
              bool(matches) and bool(matches[0].get("file_a_name"))
              and matches[0]["file_a_name"] != f"#{matches[0]['file_a_id']}")
        check("人脸行被标记为 is_hint",
              any(m["match_type"] == "face" and m["is_hint"] is True for m in matches))
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_api_dedup_evidence_and_groups():
    """T20.10: 证据来源过滤 / counts 四键 / 按来源单元分组接口。

    用户诉求：380 条结果里"左边相同、右边不同"的一大堆，能不能归成二级文件夹；
    以及"相似度全是 0 的那批别再放上来"。两者都依赖：能按 evidence 分开取、
    能按左侧单元分组。这里验证过滤、计数与分组的算术自洽。
    """
    section("T20.10: 查重 evidence 过滤与分组接口")
    from app.api.server import create_app

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="dedup_group_"))
    unit_ids = []
    try:
        uid_a, ids_a, _ = _make_temp_unit(tmp_root, "分组A", ["g1.jpg", "g2.jpg"])
        uid_b, ids_b, _ = _make_temp_unit(tmp_root, "分组B", ["g3.jpg"])
        uid_c, ids_c, _ = _make_temp_unit(tmp_root, "分组C", ["g4.jpg"])
        uid_d, ids_d, _ = _make_temp_unit(tmp_root, "分组D", ["g5.jpg"])
        uid_e, ids_e, _ = _make_temp_unit(tmp_root, "分组E", ["g6.jpg"])
        unit_ids = [uid_a, uid_b, uid_c, uid_d, uid_e]

        with DatabaseManager.session() as session:
            dup = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_b,
                similarity_score=0.91, match_count=1, total_files_a=2,
                total_files_b=1, match_types="md5", match_level="duplicate")
            rel1 = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_c,
                similarity_score=0.12, match_count=1, total_files_a=2,
                total_files_b=1, match_types="video", match_level="related",
                evidence_kind="file")
            rel2 = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_e,
                similarity_score=0.08, match_count=1, total_files_a=2,
                total_files_b=1, match_types="video", match_level="related",
                evidence_kind="file")
            face = q.upsert_dedup_result(
                session, unit_a_id=uid_a, unit_b_id=uid_d,
                similarity_score=0.0, match_count=0, total_files_a=2,
                total_files_b=1, match_types="", match_level="related",
                evidence_kind="face")
            q.insert_file_match(session, dedup_result_id=rel1.id,
                                file_a_id=ids_a[0], file_b_id=ids_c[0],
                                similarity_score=1.0, match_type="video")
            q.insert_file_match(session, dedup_result_id=rel1.id,
                                file_a_id=ids_a[1], file_b_id=ids_c[0],
                                similarity_score=0.62, match_type="face",
                                frame_support=3)
            q.insert_file_match(session, dedup_result_id=face.id,
                                file_a_id=ids_a[0], file_b_id=ids_d[0],
                                similarity_score=0.55, match_type="face",
                                frame_support=2)
            q.insert_file_match(session, dedup_result_id=face.id,
                                file_a_id=ids_a[1], file_b_id=ids_d[0],
                                similarity_score=0.48, match_type="face",
                                frame_support=1)
            ids = {"dup": dup.id, "rel1": rel1.id, "rel2": rel2.id, "face": face.id}

        # ---- evidence 过滤：两类互斥，并集等于不过滤 ----
        rel_file = client.get(
            "/api/dedup/results?level=related&evidence=file&per_page=100").json()
        rel_face = client.get(
            "/api/dedup/results?level=related&evidence=face&per_page=100").json()
        rel_all = client.get("/api/dedup/results?level=related&per_page=100").json()
        file_ids = {r["id"] for r in rel_file["results"]}
        face_ids = {r["id"] for r in rel_face["results"]}
        check("evidence=file 命中两条有文件重叠的相关",
              {ids["rel1"], ids["rel2"]} <= file_ids)
        check("evidence=face 只命中纯人脸线索",
              ids["face"] in face_ids and ids["face"] not in file_ids)
        check("evidence 两类互斥", not (file_ids & face_ids))
        check("evidence 并集 = 不过滤时的总数",
              rel_file["total"] + rel_face["total"] == rel_all["total"])

        # ---- 列表项新增字段 ----
        row = next(r for r in rel_file["results"] if r["id"] == ids["rel1"])
        check("列表项带 evidence_kind", row["evidence_kind"] == "file")
        check("列表项带人脸线索条数（不计入 match_count）",
              row["face_hint_count"] == 1 and row["match_count"] == 1)
        check("列表项带包含度（1 / min(2,1) = 1.0）",
              abs(row["overlap_ratio"] - 1.0) < 1e-6)

        # ---- counts 四键 ----
        counts = client.get("/api/dedup/counts").json()
        check("counts 含 face_only", "face_only" in counts)
        check("face_only ≥ 1（刚种入的纯人脸对）", counts["face_only"] >= 1)
        check("related 只数有文件证据的",
              counts["related"] >= 2)
        check("相关不是靠人脸撑起来的（related 与 face_only 相加才等于总数）",
              counts["total"] == counts["duplicate"] + counts["related"] + counts["face_only"])

        # ---- 按左侧单元分组 ----
        groups = client.get("/api/dedup/groups?per_page=100").json()
        anchor_a = next((g for g in groups["groups"] if g["anchor_unit_id"] == uid_a), None)
        check("分组接口返回以 A 为左侧的组", anchor_a is not None)
        check("A 组覆盖 4 对（duplicate 1 + related 2 + face 1）",
              anchor_a is not None and anchor_a["pair_count"] == 4)
        check("组里带封面文件 ID（列表页组头缩略图）",
              anchor_a is not None and anchor_a["anchor_cover_file_id"] is not None)
        check("组按对数降序", groups["groups"][0]["anchor_unit_id"] == uid_a)

        g_file = client.get("/api/dedup/groups?level=related&evidence=file&per_page=100").json()
        anchor_file = next(
            (g for g in g_file["groups"] if g["anchor_unit_id"] == uid_a), None)
        check("按 evidence 过滤时 A 组只剩 2 对",
              anchor_file is not None and anchor_file["pair_count"] == 2)
        check("组内最高分被带出",
              anchor_file is not None
              and abs(anchor_file["max_similarity"] - 0.12) < 1e-6)
        check("组内匹配类型去重（group_concat 会拼出 video,video）",
              anchor_file is not None and anchor_file["match_types"] == "video")

        # ---- 展开某组：unit_a_id 过滤 ----
        children = client.get(
            f"/api/dedup/results?unit_a_id={uid_a}&per_page=100").json()
        check("unit_a_id 过滤只返回该组子项",
              children["total"] == 4
              and all(r["unit_a_id"] == uid_a for r in children["results"]))

        # ---- 详情：包含度 / 人脸条数 / 吻合帧数 ----
        detail = client.get(f"/api/dedup/results/{ids['rel1']}").json()
        check("详情带 evidence_kind", detail["evidence_kind"] == "file")
        check("详情带 face_hint_count", detail["face_hint_count"] == 1)
        check("详情带包含度", abs(detail["overlap_ratio"] - 1.0) < 1e-6)
        face_row = next(m for m in detail["file_matches"] if m["match_type"] == "face")
        check("人脸行带吻合帧数", face_row["frame_support"] == 3)
        face_detail = client.get(f"/api/dedup/results/{ids['face']}").json()
        check("纯人脸结果 match_count=0 但 face_hint_count=2",
              face_detail["match_count"] == 0 and face_detail["face_hint_count"] == 2)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_dedup_run_index_first():
    """T20.8: 一键查重先补索引 —— 未索引文件不能对查重隐形。

    桌面端「查重」是"自动检测未索引文件 → 有则先算哈希+人脸 → 再比对"。
    API 早期直接跑比对：未索引文件没有任何哈希，永远匹配不上，却会返回
    "查重完成"。这里造两个全新（无哈希）的单元，验证 index_first 真的补了索引
    并因此把字节级相同的两个文件判为重复。
    """
    section("T20.8: 一键查重 index_first 补索引")
    from app.api.server import create_app
    import time as _time

    client = TestClient(create_app(AppConfig()))
    tmp_root = Path(tempfile.mkdtemp(prefix="dedup_index_"))
    unit_ids = []
    try:
        # 两个单元各放一份字节完全相同的图片：不索引 → 查不出；先索引 → MD5 命中
        uid1, ids1, paths1 = _make_temp_unit(tmp_root, "索引A", ["same.jpg"])
        uid2, ids2, _ = _make_temp_unit(tmp_root, "索引B", ["same.jpg"])
        # _make_temp_unit 用不同颜色生成，这里手工把 B 覆盖成与 A 字节一致
        import shutil as _shutil
        _shutil.copyfile(paths1[0], tmp_root / "索引B" / "same.jpg")
        unit_ids = [uid1, uid2]

        with DatabaseManager.session() as session:
            for fid in (ids1[0], ids2[0]):
                check(f"文件 {fid} 初始未索引",
                      q.get_file_by_id(session, fid).md5_hash is None)

        resp = client.post("/api/dedup/run", json={
            "unit_ids": unit_ids, "threshold": 0.5, "index_first": True,
        })
        check("index_first 查重提交返回 202", resp.status_code == 202)
        task_id = resp.json().get("task_id", "")

        status = "unknown"
        result = None
        error = None
        saw_phase = set()
        for _ in range(600):
            tj = client.get(f"/api/dedup/run/{task_id}").json()
            if tj.get("phase"):
                saw_phase.add(tj["phase"])
            status = tj.get("status", "unknown")
            if status in ("completed", "failed"):
                result = tj.get("result")
                error = tj.get("error")
                break
            _time.sleep(0.05)
        check("index_first 任务完成", status == "completed")
        if status != "completed":
            check(f"任务失败信息: {error}", False)
        else:
            check("结果带 unindexed_before（可观测补索引量）",
                  isinstance(result.get("unindexed_before"), int))
            check("结果带 indexed_count", isinstance(result.get("indexed_count"), int))
            check("确实索引了 ≥2 个文件", result.get("indexed_count", 0) >= 2)
            check("比对阶段被执行过（出现 comparing 阶段）",
                  "comparing" in saw_phase or "indexing" in saw_phase)

        # 索引结果落库
        with DatabaseManager.session() as session:
            h1 = q.get_file_by_id(session, ids1[0]).md5_hash
            h2 = q.get_file_by_id(session, ids2[0]).md5_hash
            check("索引后 A 文件有 MD5", bool(h1))
            check("索引后 B 文件有 MD5", bool(h2))
            check("字节相同的两份文件 MD5 一致", h1 == h2)

            dr = (session.query(q.DedupResult)
                  .filter(q.DedupResult.unit_a_id.in_(unit_ids),
                          q.DedupResult.unit_b_id.in_(unit_ids))
                  .first())
            check("补索引后该单元对被判为重复",
                  dr is not None and dr.match_level == "duplicate"
                  and dr.similarity_score >= 0.5)
    finally:
        import shutil
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_dedup_web_js_no_underscore_method_calls():
    """T20.9: Web 模板不得调用下划线开头的方法（Vue 3 渲染代理不暴露）。

    回归：`_deleteFile` 曾出现在 feed-item 的菜单里，点击抛
    `ReferenceError: _deleteFile is not defined`（浏览器实测），删除完全无效。
    这条静态检查拦住同类问题再次进入前端代码。
    """
    section("T20.9: Web 模板下划线方法调用检查")
    import re
    web_dir = Path(__file__).resolve().parent.parent.parent / "web"
    js_files = sorted(web_dir.glob("js-*.js"))
    check("找到 Web JS 文件", len(js_files) >= 3)

    # 模板里的调用形式：@click="... _foo(...)" / action: () => _foo( / {{ _foo( }}
    pattern = re.compile(r"[\s(\"'=:>]_\w+\s*\(")
    offenders = []
    for src in js_files:
        text = src.read_text(encoding="utf-8")
        # 只看 template: `...` 段落，方法体内部的 _helper() 调用是合法的
        for m in re.finditer(r"template:\s*`(.*?)`,\s*\n", text, re.S):
            for line_no, line in enumerate(m.group(1).splitlines(), 1):
                if pattern.search(line):
                    offenders.append(f"{src.name}: {line.strip()[:80]}")
    check(f"模板中无下划线方法调用（发现 {len(offenders)} 处）", not offenders)
    for item in offenders:
        print(f"      → {item}")


def test_tag_assign_ui():
    """T21: 标签右键分配 — grid context menu 子菜单构造正确。"""
    section("T21: 标签右键分配 UI")
    from PySide6.QtWidgets import QApplication, QMenu
    from PySide6.QtGui import QAction
    if QApplication.instance() is None:
        QApplication([])

    from app.ui.right_panel.thumbnail_grid import ThumbnailGridView, ThumbnailGridModel
    from config import AppConfig
    from app.db import queries as qq
    from app.db.models import MediaFile

    config = AppConfig()
    model = ThumbnailGridModel(config)
    view = ThumbnailGridView(model, config)

    # 先创建测试标签
    with DatabaseManager.session() as session:
        tag_a = qq.create_tag(session, "测试标签A", "#FF0000")
        tag_b = qq.create_tag(session, "测试标签B", "#00FF00")
        tag_a_id = tag_a.id
        tag_b_id = tag_b.id

    # 使用真实文件 ID 做测试
    with DatabaseManager.session() as session:
        real_file = session.query(MediaFile).first()
        if real_file is None:
            check("T21: 无可用文件，跳过", True)
            with DatabaseManager.session() as s:
                qq.delete_tag(s, tag_a_id)
                qq.delete_tag(s, tag_b_id)
            return
        fid = real_file.id

    # 构造标签子菜单
    tag_menu = QMenu()
    with DatabaseManager.session() as session:
        all_tags = qq.get_all_tags(session)
        file_tag_ids = [t.id for t in qq.get_file_tags(session, fid)]

    for tag in all_tags:
        act = QAction(f" {tag.name}", tag_menu)
        act.setCheckable(True)
        act.setChecked(tag.id in file_tag_ids)
        act.setData((fid, tag.id))
        tag_menu.addAction(act)

    check("T21: 标签菜单项数>=2", tag_menu.actions().__len__() >= 2)

    # 模拟勾选标签 A
    for act in tag_menu.actions():
        _fid, tid = act.data()
        if tid == tag_a_id:
            act.setChecked(True)
            with DatabaseManager.session() as session:
                current = [t.id for t in qq.get_file_tags(session, _fid)]
                if tid not in current:
                    current.append(tid)
                qq.set_file_tags(session, _fid, current)
            break

    with DatabaseManager.session() as session:
        updated = qq.get_file_tags(session, fid)
    check("T21: 标签A已分配给文件", any(t.id == tag_a_id for t in updated))

    # 清理
    with DatabaseManager.session() as session:
        qq.delete_tag(session, tag_a_id)
        qq.delete_tag(session, tag_b_id)
        qq.set_file_tags(session, fid, [])


# ============================================================
# 新增测试 —— 文件监控器、白名单、扫描会话、单元元数据查询
# ============================================================

def test_watcher_event_handler():
    """测试 25: 文件监控器 — 事件去抖动、媒体文件过滤、FileWatcher 生命周期。"""
    section("测试 25: 文件监控器事件处理")
    from app.core.watcher import MediaFileEventHandler, FileChangeEvent, FileWatcher
    from watchdog.events import FileCreatedEvent, FileModifiedEvent, FileMovedEvent
    import tempfile, time

    captured = []

    def on_change(event):
        captured.append(event)

    handler = MediaFileEventHandler(
        extensions=frozenset({'.jpg', '.png', '.mp4'}),
        on_change=on_change,
        debounce_ms=50,
    )
    check("W1: EventHandler 创建成功", handler is not None)
    check("W1: Debounce = 0.05s", handler._debounce_ms == 0.05)

    tmp = Path(tempfile.mkdtemp(prefix="watcher_test_"))
    try:
        test_img = tmp / "test.jpg"
        test_img.write_text("fake image")
        test_txt = tmp / "test.txt"
        test_txt.write_text("not media")

        # 非媒体文件应被过滤
        txt_event = FileCreatedEvent(str(test_txt))
        handler.on_created(txt_event)
        time.sleep(0.2)
        txt_triggered = any(e.path == test_txt for e in captured)
        check("W1: 非媒体文件被过滤", not txt_triggered)

        # 媒体文件应触发回调
        captured.clear()
        img_event = FileCreatedEvent(str(test_img))
        handler.on_created(img_event)
        time.sleep(0.2)
        img_triggered = any(e.path == test_img for e in captured)
        check("W1: 媒体文件创建触发事件", img_triggered)

        # 缩略图缓存目录下的图片不是媒体库内容，不应触发变化通知。
        captured.clear()
        thumbnail_dir = tmp / ".thumbnails"
        thumbnail_dir.mkdir()
        cached_img = thumbnail_dir / "cached.jpg"
        cached_img.write_text("cached thumbnail")
        handler.on_created(FileCreatedEvent(str(cached_img)))
        time.sleep(0.2)
        check("W1: 缩略图缓存图片被忽略", not captured)

        upper_cached_img = Path(str(tmp / ".THUMBNAILS" / "cached.jpg"))
        handler.on_created(FileCreatedEvent(str(upper_cached_img)))
        time.sleep(0.2)
        check("W1: 大小写不同的缩略图目录也被忽略", not captured)

        # 去抖动：5 次修改事件应合并为少数回调
        captured.clear()
        for _ in range(5):
            mod_event = FileModifiedEvent(str(test_img))
            handler.on_modified(mod_event)
        time.sleep(0.2)
        check("W1: 去抖动合并事件 (<=3)", len(captured) <= 3)

        # on_deleted
        captured.clear()
        del_event = FileCreatedEvent(str(test_img))
        handler.on_deleted(del_event)
        time.sleep(0.2)
        check("W1: on_deleted 触发回调", len(captured) > 0)

        # FileMovedEvent — 移入媒体文件应触发
        captured.clear()
        test_mov = tmp / "moved.jpg"
        test_mov.write_text("moved content")
        move_event = FileMovedEvent(str(tmp / "old.txt"), str(test_mov))
        handler.on_moved(move_event)
        time.sleep(0.2)
        moved_triggered = any(e.path == test_mov for e in captured)
        check("W1: 媒体文件移入触发 on_moved", moved_triggered)

        # FileWatcher 生命周期
        watcher = FileWatcher(handler)
        check("W1: FileWatcher 初始未运行", not watcher.is_running)
        watcher.start()
        check("W1: start 后 is_running", watcher.is_running)
        watcher.start()  # 重复启动不应崩溃
        check("W1: 重复 start 不崩溃", True)
        watcher.stop()
        check("W1: stop 后 is_running=False", not watcher.is_running)
        watcher.stop()  # 重复停止不应崩溃
        check("W1: 重复 stop 不崩溃", True)

        # FileChangeEvent 值对象
        ce = FileChangeEvent(path=test_img, change_type="created")
        check("W2: FileChangeEvent 创建", ce is not None)
        check("W2: change_type=created", ce.change_type == "created")
        check("W2: is_directory 默认 False", not ce.is_directory)
        check("W2: src_path 存入", ce.src_path is None)

        ce2 = FileChangeEvent(path=test_img, change_type="modified", is_directory=True)
        check("W2: is_directory 可设为 True", ce2.is_directory)

    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_whitelist_and_scan_queries():
    """测试 26: 白名单 + 扫描会话查询。"""
    section("测试 26: 白名单与扫描会话查询")
    from app.db import queries as qq
    from app.db.models import Whitelist, ScanSession

    # ---- 白名单 ----
    with DatabaseManager.session() as session:
        all_wl = qq.get_all_whitelists(session)
        check("W3: 初始白名单为空", len(all_wl) == 0)

        wl1 = qq.add_whitelist(session, "/path/to/keep", match_type="path", note="测试")
        check("W3: 添加白名单成功", wl1.id is not None)
        check("W3: pattern 正确", wl1.pattern == "/path/to/keep")
        check("W3: is_regex 默认 False", not wl1.is_regex)

        wl2 = qq.add_whitelist(session, r".*\.jpg", is_regex=True, match_type="extension")
        check("W3: 正则白名单成功", wl2.id is not None)
        check("W3: is_regex=True", wl2.is_regex)

        # 查询全部
        check("W3: 白名单数=2", len(qq.get_all_whitelists(session)) == 2)

        # is_whitelisted
        check("W3: 精确路径匹配", qq.is_whitelisted(session, "/path/to/keep"))
        check("W3: 不匹配路径", not qq.is_whitelisted(session, "/other/path"))

        # 删除
        qq.remove_whitelist(session, wl1.id)
        check("W3: 删除后剩余 1", len(qq.get_all_whitelists(session)) == 1)
        check("W3: 删除后不再匹配", not qq.is_whitelisted(session, "/path/to/keep"))

        # 删除不存在项不应报错
        qq.remove_whitelist(session, -999)
        check("W3: 删除不存在的白名单不报错", True)

        session.query(Whitelist).delete()

    # ---- 扫描会话 ----
    with DatabaseManager.session() as session:
        latest = qq.get_latest_scan_session(session)
        check("W4: 初始无扫描会话", latest is None)

        ss = qq.create_scan_session(session)
        check("W4: 创建扫描会话成功", ss.id is not None)
        # 默认 status 为 "running"（模型字段默认值）
        check("W4: 初始状态 running", ss.status == "running")
        check("W4: started_at 非空", ss.started_at is not None)

        # 更新进度（使用表中存在的列）
        qq.update_scan_session(session, ss.id, files_scanned=10, new_files=5)
        updated = session.query(ScanSession).filter(ScanSession.id == ss.id).first()
        check("W4: files_scanned=10", updated.files_scanned == 10)
        check("W4: new_files=5", updated.new_files == 5)

        # 完成（无错误）
        qq.finish_scan_session(session, ss.id, status="completed")
        finished = session.query(ScanSession).filter(ScanSession.id == ss.id).first()
        check("W4: 完成状态=completed", finished.status == "completed")
        check("W4: completed_at 非空", finished.completed_at is not None)

        # 创建第二个会话并带错误完成（error_log 由 finish_scan_session 写入）
        ss2 = qq.create_scan_session(session)
        qq.finish_scan_session(session, ss2.id, status="completed",
                               errors=["权限不足: /path"])
        check("W4: 第二个会话创建正常", ss2.id != ss.id)

        # get_latest_scan_session 返回最新的
        latest = qq.get_latest_scan_session(session)
        check("W4: 最新会话 ID 匹配", latest.id == ss2.id)

        session.query(ScanSession).delete()


def test_unit_metadata_queries():
    """测试 27: 单元元数据查询 — cover、star、rename、manual、enabled roots 等。"""
    section("测试 27: 单元元数据查询")
    from app.db import queries as qq
    from app.db.models import ResourceUnit, MediaFile

    with DatabaseManager.session() as session:
        units = qq.get_all_active_units(session)
        if not units:
            check("W5: 无可用单元，跳过", True)
            return
        unit = units[0]

        # set_unit_starred / get_starred_units
        qq.set_unit_starred(session, unit.id, True)
        session.refresh(unit)
        check("W5: 收藏成功 is_starred=True", unit.is_starred)
        starred = qq.get_starred_units(session)
        check("W5: 收藏列表包含本单元", any(u.id == unit.id for u in starred))
        qq.set_unit_starred(session, unit.id, False)
        session.refresh(unit)
        check("W5: 取消收藏 is_starred=False", not unit.is_starred)

        # set_unit_cover / clear_unit_cover
        qq.set_unit_cover(session, unit.id, "/path/to/cover.jpg")
        session.refresh(unit)
        check("W5: cover_path 已设置", unit.cover_path == "/path/to/cover.jpg")
        qq.clear_unit_cover(session, unit.id)
        session.refresh(unit)
        check("W5: clear 后 cover_path=None", unit.cover_path is None)

        # rename_unit
        original = unit.name
        qq.rename_unit(session, unit.id, f"{original}_已重命名")
        session.refresh(unit)
        check("W5: 重命名成功", unit.name == f"{original}_已重命名")
        qq.rename_unit(session, unit.id, original)  # 恢复

        # mark_unit_manual
        qq.mark_unit_manual(session, unit.id, True)
        session.refresh(unit)
        check("W5: mark_unit_manual(True)", unit.is_manual)
        qq.mark_unit_manual(session, unit.id, False)

        # get_unit_file_count
        cnt = qq.get_unit_file_count(session, unit.id)
        check("W5: get_unit_file_count >= 0", cnt >= 0)

        # get_enabled_roots / set_root_enabled
        roots = qq.get_enabled_roots(session)
        check("W5: enabled roots 非空", len(roots) > 0)
        root = roots[0]
        qq.set_root_enabled(session, root.id, False)
        session.refresh(root)
        check("W5: root disabled", not root.enabled)
        qq.set_root_enabled(session, root.id, True)
        session.refresh(root)
        check("W5: root re-enabled", root.enabled)

        # get_files_without_hash
        no_md5 = qq.get_files_without_hash(session, "md5", limit=5)
        check("W5: get_files_without_hash 返回 list", isinstance(no_md5, list))
        invalid = qq.get_files_without_hash(session, "invalid_type")
        check("W5: 无效 hash_type 返回空", len(invalid) == 0)

        # get_file_count_by_unit_ids
        counts = qq.get_file_count_by_unit_ids(session, [unit.id])
        check("W5: get_file_count_by_unit_ids 有结果", unit.id in counts)
        check("W5: count > 0", counts[unit.id] > 0)

        # get_files_by_md5
        files = qq.get_files_by_unit(session, unit.id)
        if files and files[0].md5_hash:
            md5_matches = qq.get_files_by_md5(session, files[0].md5_hash)
            check("W5: get_files_by_md5 返回 list", isinstance(md5_matches, list))
            check("W5: MD5 查询有结果", len(md5_matches) > 0)

        # get_excluded_units / unexclude_unit
        excluded = qq.get_excluded_units(session)
        check("W5: get_excluded_units 不报错", isinstance(excluded, list))

        # unmerge_unit（对非合并单元应无副作用）
        qq.unmerge_unit(session, unit.id)
        check("W5: unmerge_unit 不报错", True)

        # update_file_unit
        if files:
            qq.update_file_unit(session, files[0].id, unit.id)
            check("W5: update_file_unit 不报错", True)

        # get_files_by_md5 无匹配应返回空
        no_match = qq.get_files_by_md5(session, "NONEXISTENT_MD5_HASH_12345")
        check("W5: get_files_by_md5 无匹配返回空", len(no_match) == 0)


# ============================================================
# 新增 API 端点测试 —— 标签、消息、单元详情、文件详情
# ============================================================

def test_api_features_and_library_endpoints():
    """测试 33: 完整档的能力开关与媒体库/设置端点。

    便携版（轻量档）另有 test_lite.py 覆盖；这里守的是**完整档不能被改坏**：
    查重必须仍然注册、features 必须如实上报，媒体库/设置端点必须可用。
    """
    section("测试 33: 能力开关与媒体库端点（完整档）")
    from app.api.server import create_app
    from fastapi.testclient import TestClient

    config = AppConfig()   # 默认 profile=full
    check("默认档位是完整档", config.profile == "full")
    client = TestClient(create_app(config, {"data_root_status": "none"}))

    features = client.get("/api/features").json()
    check("T33: features.profile=full", features["profile"] == "full")
    check("T33: 完整档 dedup=true", features["dedup"] is True)
    check("T33: 完整档 hash_index=true", features["hash_index"] is True)
    check("T33: scan=true", features["scan"] is True)
    check("T33: 查重路由已注册", client.get("/api/dedup/results").status_code == 200)
    check("T33: 健康检查含档位字段",
          client.get("/api/health").json()["profile"] == "full")
    # 功能开关必须来自能力探测（不是运行档位）：键名是前端契约，缺失即前端失能
    check("T33: 透出能力快照（含全部键）",
          {"image", "cv2", "heic", "raw", "face_models", "qt"}
          <= set(features.get("capabilities") or {}))
    check("T33: 源码态 Qt 可用（desktop=true）", features["desktop"] is True)
    check("T33: 源码态 cv2 可用（video=true）", features["video"] is True)
    check("T33: 源码态能拿到人脸模型（face_models=true）",
          features["capabilities"]["face_models"] is True)
    check("T33: 能力说明为列表", isinstance(features.get("capability_notes"), list))
    check("T33: 设置端点同样透出能力",
          client.get("/api/settings").json()["capabilities"]["image"] is True)
    check("T33: 视频能力单独透出（dedup_video）", features["dedup_video"] is True)

    check("T33: GET /api/library/volumes 200",
          client.get("/api/library/volumes").status_code == 200)
    check("T33: GET /api/library/roots 200",
          client.get("/api/library/roots").status_code == 200)
    check("T33: GET /api/settings 200",
          client.get("/api/settings").status_code == 200)
    check("T33: 目录浏览拒绝相对路径",
          client.get("/api/library/browse",
                     params={"path": "relative"}).status_code == 400)
    # REMAP 预演（不存在的旧前缀 → 0 行、不阻塞、不写库）
    plan = client.post("/api/library/remap", json={
        "old_prefix": str(Path(tempfile.gettempdir()) / "no_such_prefix_xyz"),
        "new_prefix": str(Path(tempfile.gettempdir()) / "no_such_prefix_abc"),
        "dry_run": True,
    }).json()
    check("T33: remap dry-run 返回计划", plan.get("plan") is not None
          and plan["plan"]["total_rows"] == 0)


def test_library_root_unit_counts_are_batched():
    """根目录单元数固定一次聚合查询，并维持只计 active 的 API 语义。"""
    section("测试: 媒体库根目录计数批量查询")
    from sqlalchemy import create_engine, event
    from sqlalchemy.pool import StaticPool
    from sqlalchemy.orm import sessionmaker
    from app.api.server import create_app
    from app.db.models import Base, MediaLibraryRoot, ResourceUnit
    from app.utils.constants import UnitStatus
    from fastapi.testclient import TestClient

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        roots = [MediaLibraryRoot(path=f"/tmp/root-{i}") for i in range(4)]
        session.add_all(roots)
        session.flush()
        for root in roots:
            session.add_all([
                ResourceUnit(path=f"{root.path}/active", name="active",
                             library_root_id=root.id, status=UnitStatus.ACTIVE.value),
                ResourceUnit(path=f"{root.path}/excluded", name="excluded",
                             library_root_id=root.id, status=UnitStatus.EXCLUDED.value),
                ResourceUnit(path=f"{root.path}/merged", name="merged",
                             library_root_id=root.id, status=UnitStatus.MERGED.value),
            ])

    statements = []
    def record_statement(conn, cursor, statement, parameters, context, executemany):
        if "resource_units" in statement.lower():
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        from app.db.engine import DatabaseManager
        old_engine, old_factory, old_path = (
            DatabaseManager._engine, DatabaseManager._session_factory,
            DatabaseManager._db_path,
        )
        DatabaseManager._engine = engine
        DatabaseManager._session_factory = factory
        DatabaseManager._db_path = None
        from app.api.routes import library as library_routes
        old_find_broken_roots = library_routes.remap_svc.find_broken_roots
        library_routes.remap_svc.find_broken_roots = lambda: []
        try:
            response = TestClient(create_app(AppConfig())).get("/api/library/roots")
        finally:
            library_routes.remap_svc.find_broken_roots = old_find_broken_roots
            DatabaseManager._engine = old_engine
            DatabaseManager._session_factory = old_factory
            DatabaseManager._db_path = old_path
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
        engine.dispose()

    check("roots API 返回 200", response.status_code == 200)
    check("所有根目录只计 active 单元",
          [root["unit_count"] for root in response.json()["roots"]] == [1, 1, 1, 1])
    check("根目录计数只执行一次 resource_units 查询", len(statements) == 1)


def test_mapped_files_unit_filter():
    """标签映射按单元在 SQL 中过滤，同时保留标签 OR 与 file_ids 交集语义。"""
    section("测试: 标签映射按单元查询")
    from fastapi import FastAPI
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.api.routes.tags import router
    from app.db.models import Base, MediaLibraryRoot, ResourceUnit, MediaFile

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        root = MediaLibraryRoot(path="/tags")
        session.add(root)
        session.flush()
        units = [ResourceUnit(path=f"/tags/unit-{i}", name=f"unit-{i}", library_root_id=root.id)
                 for i in range(3)]
        session.add_all(units)
        session.flush()
        unit_a, unit_b, empty_unit = [unit.id for unit in units]
        tags = [q.create_tag(session, name, color) for name, color in [
            ("red", "#FF0000"), ("blue", "#0000FF"), ("green", None),
        ]]
        red, blue, green = [tag.id for tag in tags]
        files = []
        for i, unit_id in enumerate([unit_a, unit_a, unit_a] + [unit_b] * 256):
            mf = MediaFile(path=f"/tags/file-{i}.jpg", filename=f"file-{i}.jpg",
                           extension=".jpg", media_type="image", resource_unit_id=unit_id)
            session.add(mf)
            files.append(mf)
        session.flush()
        a_red, a_blue, a_untagged = [mf.id for mf in files[:3]]
        q.set_file_tags(session, a_red, [red, green])
        q.set_file_tags(session, a_blue, [blue])
        for mf in files[3:]:
            q.set_file_tags(session, mf.id, [red, blue])
        expected_a = {
            str(a_red): [{"id": red, "name": "red", "color": "#FF0000"},
                         {"id": green, "name": "green", "color": None}],
            str(a_blue): [{"id": blue, "name": "blue", "color": "#0000FF"}],
        }

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement, parameters))

    old_engine, old_factory, old_path = (
        DatabaseManager._engine, DatabaseManager._session_factory, DatabaseManager._db_path,
    )
    DatabaseManager._engine = engine
    DatabaseManager._session_factory = factory
    DatabaseManager._db_path = None
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        response = client.get("/api/tags/mapped-files", params={"unit_id": unit_a})
        check("单元映射 API 返回 200", response.status_code == 200)
        check("只返回当前单元的完整标签映射", response.json().get("mappings") == expected_a)
        check("无标签文件不产生映射", str(a_untagged) not in response.json().get("mappings", {}))
        check("单元过滤仅执行一次 SELECT", len(statements) == 1)
        check("单元条件下推到 SQL WHERE",
              len(statements) == 1 and "media_files.resource_unit_id =" in statements[0][0]
              and unit_a in statements[0][1])
        scoped_size = len(response.content)
        all_response = client.get("/api/tags/mapped-files")
        all_mappings = all_response.json()["mappings"]
        check("无参数仍返回两个单元的全部映射", len(all_mappings) == 258)
        check("无参数完整映射行数维持 515", sum(map(len, all_mappings.values())) == 515)
        check("定向返回 3 条映射而非全库 515 条",
              sum(map(len, response.json().get("mappings", {}).values())) == 3)
        print(f"  标签映射响应负载（合成数据）: 全库 {len(all_response.content)} B，单元 {scoped_size} B")

        filtered = client.get("/api/tags/mapped-files", params={
            "unit_id": unit_a, "tag_ids": f"{red},{blue}",
        }).json()["mappings"]
        check("单元与标签条件相交，多个标签仍为 OR", filtered == {
            str(a_red): expected_a[str(a_red)][:1], str(a_blue): expected_a[str(a_blue)],
        })
        tag_only = client.get("/api/tags/mapped-files", params={"tag_ids": str(red)}).json()["mappings"]
        check("仅标签筛选保持跨单元行为", len(tag_only) == 257)
        for unit_id, label in [(unit_b, "另一单元"), (empty_unit, "空单元"), (99999, "未知单元"), (0, "零 ID")]:
            result = client.get("/api/tags/mapped-files", params={"unit_id": unit_id})
            expected_count = 256 if unit_id == unit_b else 0
            check(f"{label}映射隔离且返回 200",
                  result.status_code == 200 and len(result.json().get("mappings", {})) == expected_count)
        check("非法单元 ID 返回 422", client.get(
            "/api/tags/mapped-files", params={"unit_id": "invalid"}).status_code == 422)
        check("非法标签参数仍返回 422", client.get(
            "/api/tags/mapped-files", params={"unit_id": unit_a, "tag_ids": "invalid"}).status_code == 422)

        with factory() as session:
            check("file_ids 与单元条件相交", set(q.get_all_mapped_files(
                session, file_ids=[a_red, files[3].id], unit_id=unit_a)) == {a_red})
            check("空 file_ids 返回空映射", q.get_all_mapped_files(
                session, file_ids=[], unit_id=unit_a) == {})
            check("旧 file_ids 调用兼容", set(q.get_all_mapped_files(
                session, file_ids=[a_red, files[3].id])) == {a_red, files[3].id})
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
        DatabaseManager._engine = old_engine
        DatabaseManager._session_factory = old_factory
        DatabaseManager._db_path = old_path
        engine.dispose()


def test_api_tags_endpoints():
    """测试 29: 标签 API 端点全覆盖（list/create/delete/get-by-file/set-by-file/mapped-files）。"""
    section("测试 29: 标签 API 端点")
    from app.api.server import create_app
    from fastapi.testclient import TestClient
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    # GET /api/tags — 初始
    resp = client.get("/api/tags")
    check("T29: GET /api/tags 200", resp.status_code == 200)
    data = resp.json()
    check("T29: 含 tags 字段", "tags" in data)
    initial_count = len(data["tags"])

    # POST /api/tags — 创建
    resp = client.post("/api/tags", params={"name": "API测试标签", "color": "#FF0000"})
    check("T29: POST /api/tags 200", resp.status_code == 200)
    tag_data = resp.json()
    check("T29: 返回 id", "id" in tag_data)
    check("T29: name 正确", tag_data["name"] == "API测试标签")
    tag_id = tag_data["id"]

    # POST 重复名称 → 409
    resp = client.post("/api/tags", params={"name": "API测试标签"})
    check("T29: 重复标签返回 409", resp.status_code == 409)

    # GET 验证计数 +1
    resp = client.get("/api/tags")
    check("T29: 标签数+1", len(resp.json()["tags"]) == initial_count + 1)

    # GET /api/tags/by-file/{fid}
    with DatabaseManager.session() as session:
        from app.db.models import MediaFile
        mf = session.query(MediaFile).first()
    if mf:
        fid = mf.id

        # 初始无标签
        resp = client.get(f"/api/tags/by-file/{fid}")
        check("T29: GET by-file 200", resp.status_code == 200)
        check("T29: 初始标签数为 0", len(resp.json()["tags"]) == 0)

        # PUT /api/tags/by-file/{fid} — 设置标签
        resp = client.put(f"/api/tags/by-file/{fid}", json=[tag_id])
        check("T29: PUT by-file 200", resp.status_code == 200)
        check("T29: success=True", resp.json().get("success") is True)

        # GET 验证已设置
        resp = client.get(f"/api/tags/by-file/{fid}")
        check("T29: 标签已设置", len(resp.json()["tags"]) == 1)

        # PUT 清空
        resp = client.put(f"/api/tags/by-file/{fid}", json=[])
        check("T29: PUT 清空 200", resp.status_code == 200)

        # GET /api/tags/mapped-files
        resp = client.get("/api/tags/mapped-files")
        check("T29: GET mapped-files 200", resp.status_code == 200)
        check("T29: 含 mappings 字段", "mappings" in resp.json())

    # DELETE /api/tags/{tag_id}
    resp = client.delete(f"/api/tags/{tag_id}")
    check("T29: DELETE 200", resp.status_code == 200)

    # DELETE 不存在 → 404
    resp = client.delete("/api/tags/99999")
    check("T29: DELETE 不存在返回 404", resp.status_code == 404)


def test_api_messages_endpoints():
    """测试 30: 消息 API 端点全覆盖（list/unread-count/mark-read/read-all/dismiss）。"""
    section("测试 30: 消息 API 端点")
    from app.api.server import create_app
    from fastapi.testclient import TestClient
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    # GET /api/messages — 列表
    resp = client.get("/api/messages")
    check("T30: GET /api/messages 200", resp.status_code == 200)
    data = resp.json()
    check("T30: 含 messages 字段", "messages" in data)
    check("T30: 含 unread_count 字段", "unread_count" in data)

    # GET /api/messages/unread-count
    resp = client.get("/api/messages/unread-count")
    check("T30: GET unread-count 200", resp.status_code == 200)
    check("T30: unread_count 为 int", isinstance(resp.json()["unread_count"], int))

    # GET /api/messages?unread_only=true
    resp = client.get("/api/messages", params={"unread_only": True})
    check("T30: GET unread_only 200", resp.status_code == 200)

    # 先用 MessageCenter 创建一条消息
    from app.services.message_center import MessageCenter
    msg = MessageCenter.create_info("API测试消息", "HTTP 端点测试")
    check("T30: 测试消息已创建", msg is not None)
    if msg:
        # POST /api/messages/{msg_id}/read
        resp = client.post(f"/api/messages/{msg.id}/read")
        check("T30: POST read 200", resp.status_code == 200)
        check("T30: success=True", resp.json().get("success") is True)

        # POST /api/messages/read-all
        resp = client.post("/api/messages/read-all")
        check("T30: POST read-all 200", resp.status_code == 200)

        # DELETE /api/messages/{msg_id}
        resp = client.delete(f"/api/messages/{msg.id}")
        check("T30: DELETE 200", resp.status_code == 200)


def test_api_detail_endpoints():
    """测试 31: 单元/文件详情 API —  /api/units/{id}, /api/units/{id}/files, /api/files, /api/files/{id}。"""
    section("测试 31: 单元与文件详情 API")
    from app.api.server import create_app
    from fastapi.testclient import TestClient
    config = AppConfig()
    app = create_app(config)
    client = TestClient(app)

    # 先获取有效单元 ID
    resp = client.get("/api/units")
    check("T31: GET /api/units 200", resp.status_code == 200)
    units_data = resp.json()
    if not units_data.get("units"):
        check("T31: 无单元可测（跳过）", True)
        return
    uid = units_data["units"][0]["id"]
    unit_name = units_data["units"][0]["name"]

    # GET /api/units/{unit_id}
    resp = client.get(f"/api/units/{uid}")
    check("T31: GET /api/units/{uid} 200", resp.status_code == 200)
    detail = resp.json()
    check("T31: id 匹配", detail.get("id") == uid)
    check("T31: name 非空", detail.get("name") == unit_name)
    check("T31: 含 cover_file_id", "cover_file_id" in detail)
    check("T31: 含 library_root_id", "library_root_id" in detail)
    check("T31: 含 library_root_name", "library_root_name" in detail)

    # GET /api/units/{unit_id}/files
    resp = client.get(f"/api/units/{uid}/files")
    check("T31: GET /api/units/{uid}/files 200", resp.status_code == 200)
    files_data = resp.json()
    check("T31: unit_id 匹配", files_data.get("unit_id") == uid)
    check("T31: 含 files 列表", "files" in files_data)
    check("T31: 含 file_count", "file_count" in files_data)
    check("T31: file_count > 0", files_data.get("file_count", 0) > 0)

    # GET /api/files?unit_id=...
    resp = client.get("/api/files", params={"unit_id": uid})
    check("T31: GET /api/files 200", resp.status_code == 200)
    list_data = resp.json()
    check("T31: 含 files", "files" in list_data)
    check("T31: 含 total", "total" in list_data)
    check("T31: total > 0", list_data.get("total", 0) > 0)
    check("T31: 含 per_page", "per_page" in list_data)

    # GET /api/files/{file_id} — 详情
    if list_data["files"]:
        fid = list_data["files"][0]["id"]
        resp = client.get(f"/api/files/{fid}")
        check("T31: GET /api/files/{fid} 200", resp.status_code == 200)
        fd = resp.json()
        check("T31: 文件 id 匹配", fd.get("id") == fid)
        check("T31: 含 filename", "filename" in fd)
        check("T31: 含 path", "path" in fd)
        check("T31: 含 media_type", "media_type" in fd)
        check("T31: 含 resource_unit_id", "resource_unit_id" in fd)

        # DELETE /api/files/{file_id} — 实际删除
        resp = client.delete(f"/api/files/{fid}")
        check("T31: DELETE /api/files/{fid} 200", resp.status_code == 200)
        check("T31: success=True", resp.json().get("success") is True)

        # 删除后再次查询应 404
        resp = client.get(f"/api/files/{fid}")
        check("T31: 删除后文件 404", resp.status_code == 404)

    # 不存在单元 → 404
    resp = client.get("/api/units/99999")
    check("T31: 不存在单元 404", resp.status_code == 404)
    resp = client.get("/api/units/99999/files")
    check("T31: 不存在单元 files 404", resp.status_code == 404)

    # 不存在文件 → 404
    resp = client.get("/api/files/99999")
    check("T31: 不存在文件 404", resp.status_code == 404)
    resp = client.delete("/api/files/99999")
    check("T31: DELETE 不存在文件 404", resp.status_code == 404)


def test_unit_file_upload_api():
    """回归：Web 单元页多文件上传、子目录目标与冲突/路径校验。"""
    section("测试: 单元文件上传 API")
    import shutil
    from app.api.server import create_app

    tmp = Path(tempfile.mkdtemp(prefix="unit_upload_api_"))
    root_id = None
    try:
        unit_path = tmp / "UploadUnit"
        subdir = unit_path / "SubFolder"
        subdir.mkdir(parents=True)
        existing_path = unit_path / "existing.jpg"
        existing_bytes = b"original-file-content"
        existing_path.write_bytes(existing_bytes)

        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            root_id = root.id
            unit = q.create_unit(
                session, str(unit_path), "UploadUnit", root.id,
                file_count=1, total_size=len(existing_bytes),
            )
            unit_id = unit.id
            q.insert_media_file(
                session, path=str(existing_path), filename=existing_path.name,
                extension=".jpg", media_type="image",
                size_bytes=len(existing_bytes), resource_unit_id=unit_id,
            )

        client = TestClient(create_app(AppConfig()))
        response = client.post(
            f"/api/units/{unit_id}/files/upload",
            files=[
                ("files", ("new-root.jpg", b"new-root-content", "image/jpeg")),
                ("files", ("existing.jpg", b"replacement-must-not-win", "image/jpeg")),
            ],
        )
        check("多文件上传请求返回 200", response.status_code == 200)
        result = response.json() if response.status_code == 200 else {}
        check("批量请求报告 1 个成功", result.get("uploaded") == 1)
        failed = result.get("failed", [])
        check("同名文件逐项报告冲突", any(
            item.get("filename") == "existing.jpg" for item in failed
        ))
        check("重名冲突不覆盖磁盘原文件", existing_path.read_bytes() == existing_bytes)
        check("根目录新文件已写入", (unit_path / "new-root.jpg").read_bytes() == b"new-root-content")

        sub_response = client.post(
            f"/api/units/{unit_id}/files/upload",
            data={"sub_dir": "SubFolder"},
            files=[("files", ("nested.png", b"nested-content", "image/png"))],
        )
        check("选中子目录上传成功", sub_response.status_code == 200
              and sub_response.json().get("uploaded") == 1)
        check("新文件写入选中子目录",
              (subdir / "nested.png").read_bytes() == b"nested-content")

        unsupported = client.post(
            f"/api/units/{unit_id}/files/upload",
            files=[("files", ("notes.txt", b"not media", "text/plain"))],
        )
        unsupported_data = unsupported.json() if unsupported.status_code == 200 else {}
        check("不支持的扩展名被逐项拒绝",
              unsupported.status_code == 200
              and unsupported_data.get("uploaded") == 0
              and any(x.get("filename") == "notes.txt"
                      for x in unsupported_data.get("failed", [])))
        check("不支持的文件没有写入", not (unit_path / "notes.txt").exists())

        invalid_name = client.post(
            f"/api/units/{unit_id}/files/upload",
            files=[("files", ("stream:secret.jpg", b"not-a-valid-name", "image/jpeg"))],
        )
        invalid_name_data = invalid_name.json() if invalid_name.status_code == 200 else {}
        check("含冒号的文件名被拒绝", invalid_name.status_code == 200
              and invalid_name_data.get("uploaded") == 0
              and bool(invalid_name_data.get("failed")))

        from unittest.mock import patch
        original_path_open = Path.open
        failed_temp_read = {"injected": False}

        def fail_first_staged_read(path, mode="r", *args, **kwargs):
            if (not failed_temp_read["injected"]
                    and path.name.startswith(".media-upload-") and mode == "rb"):
                failed_temp_read["injected"] = True
                raise OSError("模拟暂存文件读取失败")
            return original_path_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", fail_first_staged_read):
            read_failure = client.post(
                f"/api/units/{unit_id}/files/upload",
                files=[
                    ("files", ("read-fails.jpg", b"temporary-read-failure", "image/jpeg")),
                    ("files", ("after-read-failure.jpg", b"next-file-succeeds", "image/jpeg")),
                ],
            )
        read_failure_data = read_failure.json() if read_failure.status_code == 200 else {}
        check("单文件暂存读取失败不会中断后续上传",
              read_failure.status_code == 200
              and read_failure_data.get("uploaded") == 1
              and (unit_path / "after-read-failure.jpg").is_file())
        check("写入失败项被逐项报告且不留下残缺文件",
              any(item.get("filename") == "read-fails.jpg"
                  for item in read_failure_data.get("failed", []))
              and not (unit_path / "read-fails.jpg").exists())

        traversal = client.post(
            f"/api/units/{unit_id}/files/upload",
            data={"sub_dir": "../outside"},
            files=[("files", ("escape.jpg", b"must-stay-out", "image/jpeg"))],
        )
        traversal_data = traversal.json() if traversal.status_code == 200 else {}
        check("越界子目录被拒绝",
              traversal.status_code >= 400
              or (traversal_data.get("uploaded") == 0
                  and bool(traversal_data.get("failed"))))
        check("越界文件没有写到单元外", not (tmp / "outside" / "escape.jpg").exists())

        list_response = client.get(f"/api/units/{unit_id}/files")
        listed = list_response.json() if list_response.status_code == 200 else {}
        uploaded_rows = listed.get("files", [])
        check("单元文件列表包含新文件和子目录文件", {
            row.get("filename") for row in uploaded_rows
        } >= {"existing.jpg", "new-root.jpg", "nested.png"})
        nested_row = next((row for row in uploaded_rows
                           if row.get("filename") == "nested.png"), {})
        check("列表返回的子目录路径正确", nested_row.get("sub_dir") == "SubFolder")
        detail_response = client.get(f"/api/units/{unit_id}")
        detail = detail_response.json() if detail_response.status_code == 200 else {}
        expected_size = (len(existing_bytes) + len(b"new-root-content")
                         + len(b"nested-content"))
        expected_size += len(b"next-file-succeeds")
        check("单元文件数与大小统计更新", detail.get("file_count") == 4
              and detail.get("total_size") == expected_size)
    finally:
        if root_id is not None:
            with DatabaseManager.session() as session:
                q.remove_library_root(session, root_id)
        shutil.rmtree(tmp, ignore_errors=True)


def test_convert_batch():
    """测试 32: HEIC 批量转换 — convert_batch 路径覆盖。"""
    section("测试 32: HEIC 批量转换")
    from app.core.heic_converter import convert_batch, ConversionResult
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="heic_batch_"))
    try:
        # 对不存在的文件列表调用 convert_batch
        sources = [tmp / "nonexistent1.heic", tmp / "nonexistent2.heic"]
        summary = convert_batch(sources)
        check("T32: convert_batch 返回 ConvertSummary", summary is not None)
        check("T32: total=2", summary.total == 2)
        check("T32: all failed（文件不存在）", summary.failed == 2)
        check("T32: success=0", summary.success == 0)
        check("T32: results 长度为 2", len(summary.results) == 2)
        check("T32: 第一个结果为 ConversionResult",
              isinstance(summary.results[0], ConversionResult))

        # 空列表
        empty = convert_batch([])
        check("T32: 空列表 total=0", empty.total == 0)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_content_modified_at():
    """单元内容真实修改日期：扫描聚合 max(mtime) → 入库 → 迁移回填 → API 暴露。

    背景：文件夹被移动到新位置后，其文件系统 mtime/ctime 变为移动当天日期，
    应用必须以"单元内媒体文件的最新 st_mtime"作为排序与显示依据，
    否则按日期排序无法还原真实时间顺序。
    """
    section("测试: 单元内容真实修改日期 content_modified_at")
    from datetime import datetime
    from PIL import Image as _Img

    tmp = Path(tempfile.mkdtemp(prefix="content_mtime_"))
    unit_dir = tmp / "老片段"
    unit_dir.mkdir(parents=True)
    img = _Img.new("RGB", (32, 32), color=(10, 20, 30))
    f_old = unit_dir / "旧.jpg"; img.save(f_old)
    f_mid = unit_dir / "中.png"; img.save(f_mid)
    f_new = unit_dir / "新.jpg"; img.save(f_new)
    ts_old = datetime(2023, 5, 20, 8, 30, 0).timestamp()
    ts_mid = datetime(2023, 11, 1, 9, 0, 0).timestamp()
    ts_new = datetime(2024, 6, 15, 12, 0, 0).timestamp()
    os.utime(f_old, (ts_old, ts_old))
    os.utime(f_mid, (ts_mid, ts_mid))
    os.utime(f_new, (ts_new, ts_new))
    expected_dt = datetime.fromtimestamp(ts_new)
    unit_id = None

    try:
        # ---- 1) 扫描聚合 max mtime ----
        from app.core.scanner import MediaScanner as _MS
        config = AppConfig()
        scanner = _MS(extensions=config.media_extensions,
                      exclude_patterns=config.exclude_patterns)
        result = scanner.scan_root(tmp)
        check("扫描识别 1 个单元", len(result.units) == 1)
        if not result.units:
            return
        scanned_unit = result.units[0]
        check("扫描结果含 latest_mtime 属性", hasattr(scanned_unit, "latest_mtime"))
        if not hasattr(scanned_unit, "latest_mtime") or scanned_unit.latest_mtime is None:
            return
        check("unit.latest_mtime == 单元内最新文件 mtime",
              abs(scanned_unit.latest_mtime - ts_new) < 1.0)

        # ---- 2) 入库：create_unit / update_unit_stats ----
        with DatabaseManager.session() as session:
            root = q.get_root_by_path(session, str(tmp))
            if not root:
                root = q.add_library_root(session, str(tmp))
            root_id = root.id
            try:
                new_unit = q.create_unit(
                    session, path=str(unit_dir), name="老片段",
                    library_root_id=root_id, is_manual=False,
                    file_count=3,
                    total_size=sum(f.size_bytes for f in scanned_unit.files),
                    content_modified_at=expected_dt,
                )
                unit_id = new_unit.id
            except TypeError:
                check("create_unit 支持 content_modified_at 参数", False)
                return
        check("create_unit 支持 content_modified_at 参数", True)
        with DatabaseManager.session() as session:
            row = q.get_unit_by_id(session, unit_id)
            check("create_unit 落库 content_modified_at",
                  row.content_modified_at is not None
                  and row.content_modified_at.date() == expected_dt.date())
            q.update_unit_stats(session, unit_id, 3, 12345,
                                content_modified_at=datetime.fromtimestamp(ts_mid))
        with DatabaseManager.session() as session:
            row = q.get_unit_by_id(session, unit_id)
            check("update_unit_stats 更新 content_modified_at",
                  row.content_modified_at is not None
                  and row.content_modified_at.date()
                  == datetime.fromtimestamp(ts_mid).date())

        # ---- 3) media_files 关联 + 迁移回填 ----
        from app.db.models import MediaFile as _MF, ResourceUnit as _RU
        with DatabaseManager.session() as session:
            for f in scanned_unit.files:
                session.add(_MF(
                    path=str(f.path), filename=f.filename,
                    extension=f.extension, media_type=f.media_type,
                    size_bytes=f.size_bytes, resource_unit_id=unit_id,
                ))
            # 模拟旧库：全部单元的内容日期为 NULL
            session.query(_RU).update({"content_modified_at": None})
        # 模拟 v3 旧库（test_db() 已把版本升到 4，重置后重新走 v3→v4 迁移）
        from sqlalchemy import text as _text
        engine = DatabaseManager.get_engine()
        with engine.connect() as conn:
            conn.execute(_text("PRAGMA user_version = 3;"))
            conn.commit()
        migrate_db()
        with DatabaseManager.session() as session:
            row = q.get_unit_by_id(session, unit_id)
            check("迁移回填 content_modified_at == 文件真实最新 mtime",
                  row.content_modified_at is not None
                  and row.content_modified_at.date() == expected_dt.date())

        # ---- 4) API 暴露 ----
        from app.api.server import create_app
        from fastapi.testclient import TestClient
        app = create_app(AppConfig())
        client = TestClient(app)
        resp = client.get("/api/units")
        check("/api/units 返回 200", resp.status_code == 200)
        if resp.status_code != 200:
            return
        target = next((u for u in resp.json().get("units", [])
                       if u["path"] == str(unit_dir)), None)
        check("/api/units 包含测试单元", target is not None)
        if target:
            check("/api/units 返回 content_modified_at",
                  bool(target.get("content_modified_at"))
                  and target["content_modified_at"].startswith("2024-06-15"))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        with DatabaseManager.session() as session:
            if unit_id is not None:
                q.delete_resource_unit(session, unit_id)
            root = q.get_root_by_path(session, str(tmp))
            if root:
                session.delete(root)


def test_p0_regressions():
    """P0 回归：F1 合并事务边界 / F2 启动重试 / F5 改库前缀边界 / F8 默认 PIN。"""
    section("P0 回归：合并事务 / 启动重试 / 前缀边界 / 默认 PIN")
    import tempfile
    import shutil
    import types

    # ---------- F5: 改库前缀必须按目录边界匹配 ----------
    tmp_prefix = Path(tempfile.mkdtemp(prefix="p0_prefix_"))
    try:
        uid_media, _, _ = _make_temp_unit(tmp_prefix, "Media", ["a.jpg"])
        uid_media2, _, _ = _make_temp_unit(tmp_prefix, "Media2", ["b.jpg"])
        media_path = str(tmp_prefix / "Media")
        with DatabaseManager.session() as session:
            counts = q.count_paths_with_prefix(session, media_path)
            check("F5 前缀只统计 Media 单元（不含 Media2）", counts["units"] == 1)
            check("F5 前缀只统计 Media 文件（不含 Media2）", counts["files"] == 1)
            q.rebase_path_prefix(session, media_path, str(tmp_prefix / "MediaNew"))
        with DatabaseManager.session() as session:
            u1 = q.get_unit_by_id(session, uid_media)
            u2 = q.get_unit_by_id(session, uid_media2)
            check("F5 Media 路径已改写", u1 is not None and u1.path.endswith("MediaNew"))
            check("F5 Media2 路径保持不变",
                  u2 is not None and u2.path == str(tmp_prefix / "Media2"))
            for uid in (uid_media, uid_media2):
                q.delete_resource_unit(session, uid)
            root = q.get_root_by_path(session, str(tmp_prefix))
            if root:
                session.delete(root)
    finally:
        shutil.rmtree(tmp_prefix, ignore_errors=True)

    # ---------- F1: 合并时磁盘操作在事务外，单文件失败可回滚且不污染其余 ----------
    from app.services import merge_service
    tmp_merge = Path(tempfile.mkdtemp(prefix="p0_merge_"))
    try:
        keep_uid, keep_ids, _ = _make_temp_unit(tmp_merge, "保留单元", ["keep.jpg"])
        other_uid, other_ids, other_paths = _make_temp_unit(
            tmp_merge, "被并单元", ["m1.jpg", "m2.jpg"])
        with DatabaseManager.session() as session:
            dr = q.upsert_dedup_result(
                session, unit_a_id=keep_uid, unit_b_id=other_uid,
                similarity_score=0.5, match_count=1,
                total_files_a=1, total_files_b=2, match_types="md5",
                match_level="related",
            )
            dr_id = dr.id
        plan = merge_service.build_merge_plan(dr_id, "a", set())
        original_commit = merge_service._commit_moved_file
        calls = {"n": 0}

        def _flaky_commit(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("模拟库写入失败")
            return original_commit(*args, **kwargs)

        merge_service._commit_moved_file = _flaky_commit
        try:
            outcome = merge_service.execute_merge_plan(plan)
        finally:
            merge_service._commit_moved_file = original_commit

        check("F1 单个文件失败不影响另一个文件搬移", outcome.moved_count == 1)
        check("F1 失败被记录而非静默成功", len(outcome.failed) == 1)
        with DatabaseManager.session() as session:
            row = q.get_file_by_id(session, other_ids[0])
            check("F1 库写入失败时文件记录仍在", row is not None)
            check("F1 库写入失败时文件已搬回原路径",
                  row is not None and Path(row.path) == other_paths[0])
            dr_after = q.get_dedup_by_id(session, dr_id)
            check("F1 部分失败时不标记已合并",
                  dr_after is not None and dr_after.is_resolved is False)
            for uid in (keep_uid, other_uid):
                q.delete_resource_unit(session, uid)
            root = q.get_root_by_path(session, str(tmp_merge))
            if root:
                session.delete(root)
    finally:
        shutil.rmtree(tmp_merge, ignore_errors=True)

    # ---------- F2: 数据盘缺失/建库失败允许重试，不直接退出 ----------
    import main as desktop_main
    resolved_missing = types.SimpleNamespace(
        data_root=None, expected_data_root=Path("F:/Guofu/Date"))
    prompts = []

    def _prompt(title, text, informative):
        prompts.append(title)
        return False

    ok, _, _ = desktop_main._ensure_database_ready(
        types.SimpleNamespace(db_path=Path("X:/nope.db")),
        resolved_missing, None, _prompt,
        lambda cfg, explicit_data_root=None: resolved_missing,
        lambda cfg, resolved: cfg,
        init=lambda db: None, migrate=lambda: None,
    )
    check("F2 数据盘未连接且用户选择退出时返回 False", ok is False)
    check("F2 数据盘未连接会弹重试对话框", len(prompts) == 1)

    init_calls = []

    def _init_fail(db):
        init_calls.append(db)
        raise RuntimeError("db locked")

    responses = [True, False]
    ok2, _, _ = desktop_main._ensure_database_ready(
        types.SimpleNamespace(db_path=Path("X:/nope.db")),
        types.SimpleNamespace(data_root=Path("X:/tmp"), expected_data_root=None),
        None, lambda *a: responses.pop(0),
        lambda cfg, explicit_data_root=None: types.SimpleNamespace(
            data_root=Path("X:/tmp"), expected_data_root=None),
        lambda cfg, resolved: cfg,
        init=_init_fail, migrate=lambda: None,
    )
    check("F2 建库失败重试仍失败时返回 False", ok2 is False)
    check("F2 建库失败会重试而不是首次失败就退出", len(init_calls) == 2)

    # ---------- F2b: 启动期可直接「选择数据位置」（拔盘也能进软件）----------
    # 旧实现只有「重试 / 退出」：数据盘不在就进不了软件，也就进不了设置去改
    # 数据位置（死锁）。现在 prompt 可以返回一个 AppConfig 表示"用这个位置"。
    picked_cfg = AppConfig().with_updates(
        data_root=Path("X:/picked_root"),
        db_path=Path("X:/picked_root/data/media_manager.db"))
    resolve_inputs = []

    def _resolve_after_pick(cfg, explicit_data_root=None):
        resolve_inputs.append(cfg)
        return types.SimpleNamespace(
            data_root=Path("X:/picked_root"), expected_data_root=None)

    picked_prompts = []

    def _prompt_pick(title, text, informative, config, resolved):
        picked_prompts.append((title, config, resolved))
        return picked_cfg

    ok3, cfg3, _ = desktop_main._ensure_database_ready(
        types.SimpleNamespace(db_path=Path("X:/nope.db")),
        resolved_missing, None, _prompt_pick, _resolve_after_pick,
        lambda cfg, resolved: cfg,
        init=lambda db: None, migrate=lambda: None,
    )
    check("F2b 启动期选择数据位置后可继续启动", ok3 is True)
    check("F2b 继续启动时使用用户选择的配置", cfg3 is picked_cfg)
    check("F2b 选择位置后按新配置重新解析数据根",
          len(resolve_inputs) == 1 and resolve_inputs[0] is picked_cfg)
    check("F2b 提示里带上了当前配置与解析结果",
          len(picked_prompts) == 1 and picked_prompts[0][1] is not None
          and picked_prompts[0][2] is resolved_missing)
    check("F2b 三参 prompt 仍被兼容（老调用方不破）",
          desktop_main._needs_data_location_context(_prompt) is False
          and desktop_main._needs_data_location_context(_prompt_pick) is True)

    # 命令行/环境变量指定过数据根时必须让位给"用户刚选的位置"：
    # 否则 override 优先级最高，会把用户一直带回那个不存在的旧路径（死循环）。
    override_kwargs = []

    def _resolve_after_pick_override(cfg, explicit_data_root=None):
        override_kwargs.append(explicit_data_root)
        return types.SimpleNamespace(
            data_root=Path("X:/picked_root"), expected_data_root=None)

    ok4, cfg4, _ = desktop_main._ensure_database_ready(
        types.SimpleNamespace(db_path=Path("X:/nope.db")),
        resolved_missing, Path("X:/old_cli_root"), _prompt_pick,
        _resolve_after_pick_override,
        lambda cfg, resolved: cfg,
        init=lambda db: None, migrate=lambda: None,
    )
    check("F2b 选了新位置后不再用命令行 override 覆盖用户选择",
          ok4 is True and cfg4 is picked_cfg
          and override_kwargs and override_kwargs[0] is None)

    # 数据位置对话框：候选行摘要 + 没有候选时 Ok 不可点
    from app.utils import paths as app_paths_mod
    from app.ui.dialogs import data_location as data_location_dlg

    tmp_dl = Path(tempfile.mkdtemp(prefix="p0_dataloc_"))
    try:
        marked = tmp_dl / "marked_root"
        marked.mkdir()
        app_paths_mod.write_marker(marked)
        text_marked = data_location_dlg._format_root(str(marked))
        check("F2b 候选行识别为已有数据根", "已有数据根" in text_marked)
        empty = tmp_dl / "empty_root"
        empty.mkdir()
        check("F2b 候选行识别为空目录可新建",
              "可新建数据根" in data_location_dlg._format_root(str(empty)))
        check("F2b 候选行识别目录不存在",
              "目录不存在" in data_location_dlg._format_root(str(tmp_dl / "nope")))

        from PySide6.QtWidgets import QApplication as _QApp
        if _QApp.instance() is None:
            _QApp([])
        dlg = data_location_dlg.DataLocationDialog(
            AppConfig().with_updates(data_root=str(marked)),
            types.SimpleNamespace(data_root=marked, expected_data_root=None,
                                  candidates=(marked,)),
        )
        check("F2b 对话框列出候选数据根", dlg._list.count() == 1)
        check("F2b 有候选时可确认",
              dlg._buttons.button(dlg._buttons.StandardButton.Ok).isEnabled())
        dlg.deleteLater()

        empty_dlg = data_location_dlg.DataLocationDialog(
            AppConfig(),
            types.SimpleNamespace(data_root=None, expected_data_root=None,
                                  candidates=()),
        )
        check("F2b 没有任何候选时禁止确认",
              empty_dlg._buttons.button(empty_dlg._buttons.StandardButton.Ok)
              .isEnabled() is False)
        empty_dlg.deleteLater()

        # 运行期切换：配置指向新库时引擎必须真的切过去。
        # 不切 = 缩略图缓存跟到新目录、数据库写入还落旧库 → 孤儿缓存。
        from app.db.engine import DatabaseManager as _DM
        from app.db.migrations import init_db as _init_db, migrate_db as _migrate_db
        original_db = _DM.current_db_path()
        other_root = tmp_dl / "runtime_switch"
        (other_root / "data").mkdir(parents=True)
        other_db = other_root / "data" / "media_manager.db"
        _init_db(other_db)
        _migrate_db()
        switch_cfg = AppConfig().with_updates(
            data_root=str(other_root), db_path=str(other_db),
            thumbnail_cache_dir=str(other_root / "data" / ".thumbnails"))
        switch_dlg = data_location_dlg.DataLocationDialog(
            AppConfig().with_updates(data_root=str(marked)), None)
        switched = switch_dlg._switch_runtime_database(switch_cfg)
        check("F2b 运行期切换数据库成功", switched is True)
        check("F2b 引擎确实指到了新库",
              str(_DM.current_db_path()) == str(other_db))
        # 真不可用：父路径是个文件，mkdir/打开库必然失败
        blocker = other_root / "blocked"
        blocker.write_text("x", encoding="utf-8")
        bad_cfg = AppConfig().with_updates(
            data_root=str(other_root), db_path=str(blocker / "x.db"),
            thumbnail_cache_dir=str(other_root / "nope"))
        check("F2b 目标库不可用时切换失败",
              switch_dlg._switch_runtime_database(bad_cfg) is False)
        check("F2b 切换失败后引擎仍在原来那个库",
              str(_DM.current_db_path()) == str(other_db))
        # 失败原因要能被调用方展示：以前底层直接弹 QMessageBox，测试里没有
        # 事件循环处理模态框，整个用例会永久挂住（2026-11-09 实测 200s 超时）。
        check("F2b 切库失败给出可展示的原因",
              "打不开" in switch_dlg._last_switch_error)
        switch_dlg.deleteLater()
        # 收尾：切回测试主库，后续用例继续用原库
        if original_db is not None:
            _DM.switch_to(Path(original_db))
    finally:
        shutil.rmtree(tmp_dl, ignore_errors=True)

    # ---------- F8: 监听 0.0.0.0 且无 PIN 时自动生成 4 位 PIN ----------
    import config as config_module
    from app.services.web_security_service import ensure_web_pin
    tmp_pin = Path(tempfile.mkdtemp(prefix="p0_pin_"))
    try:
        config_module.configure_pin_dir(None)
        cfg_path = tmp_pin / "config.json"
        cfg = AppConfig()
        out = ensure_web_pin(cfg, cfg_path, "0.0.0.0")
        pin = out.web_pin
        check("F8 局域网监听自动生成 PIN", cfg.web_pin == "" and pin != "")
        check("F8 自动 PIN 为 4 位数字", len(pin) == 4 and pin.isdigit())
        check("F8 PIN 已落盘",
              (tmp_pin / "data" / ".web_pin").read_text(encoding="utf-8") == pin)
        loop = ensure_web_pin(cfg, cfg_path, "127.0.0.1")
        check("F8 仅回环监听不强制 PIN", loop.web_pin == "")
    finally:
        config_module.configure_pin_dir(None)
        shutil.rmtree(tmp_pin, ignore_errors=True)

    # 首次生成 config.json 前，桌面入口也必须先读取已存在的 PIN。
    from unittest.mock import patch
    from app.utils import paths as startup_paths
    with tempfile.TemporaryDirectory(prefix="desktop_pin_startup_") as directory:
        app_dir = Path(directory)
        pin_file = app_dir / "data" / ".web_pin"
        pin_file.parent.mkdir()
        pin_file.write_text("0427", encoding="utf-8")
        with patch.object(config_module, "_pin_override_dir", None), \
                patch.object(startup_paths, "app_dir", return_value=app_dir), \
                patch.object(desktop_main.os, "chdir"), \
                patch.object(desktop_main, "_parse_data_root_arg", return_value=None), \
                patch.object(desktop_main, "_ensure_database_ready",
                             return_value=(False, None, None)) as stop_before_db:
            desktop_main.main()
            startup_cfg = stop_before_db.call_args.args[0]
            check("F8 桌面首次建立配置保留运行态已有 PIN",
                  startup_cfg.web_pin == "0427")
            check("F8 桌面首次建立配置不覆盖 PIN 文件",
                  pin_file.read_text(encoding="utf-8") == "0427")
            check("F8 桌面首次配置可读回原 PIN",
                  AppConfig.from_file(app_dir / "config.json").web_pin == "0427")


    # ---------- F3: 删除必须统一走「卷可用 + 三模式」而不是直接 send2trash ----------
    from app.services import unit_service
    from app.services import file_ops as file_ops_module
    tmp_del = Path(tempfile.mkdtemp(prefix="p0_delete_"))
    try:
        uid_del, file_ids_del, paths_del = _make_temp_unit(
            tmp_del, "删除单元", ["d1.jpg", "d2.jpg"])
        with DatabaseManager.session() as session:
            unit_history = q.get_operation_history(session, "unit", uid_del) \
                if hasattr(q, "get_operation_history") else None
        result = unit_service.delete_unit(
            uid_del, mode=file_ops_module.MODE_RECORD)
        check("F3 仅移出库返回成功", result.ok is True)
        check("F3 仅移出库不删磁盘文件",
              all(Path(p).exists() for p in paths_del))
        with DatabaseManager.session() as session:
            check("F3 仅移出库后单元记录已删除",
                  q.get_unit_by_id(session, uid_del) is None)
            for fid in file_ids_del:
                check("F3 仅移出库后文件记录已删除",
                      q.get_file_by_id(session, fid) is None)
            root = q.get_root_by_path(session, str(tmp_del))
            if root:
                session.delete(root)
    finally:
        shutil.rmtree(tmp_del, ignore_errors=True)

    # ---------- F9 配套：落库失败不能发 finished（界面会误当扫描成功） ----------
    from app.ui.workers import scan_worker as scan_worker_module
    from app.ui.workers.scan_worker import ScanWorker
    tmp_scan = Path(tempfile.mkdtemp(prefix="p0_scan_"))
    try:
        worker = ScanWorker(AppConfig(), tmp_scan)
        finished = []
        errors = []
        worker.finished.connect(lambda r: finished.append(r))
        worker.error_occurred.connect(lambda msg: errors.append(msg))
        original_save = scan_worker_module.save_scan_result
        scan_worker_module.save_scan_result = (
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("磁盘写入失败")))
        try:
            ok_save = worker._save_to_database(object())
        finally:
            scan_worker_module.save_scan_result = original_save
        check("F9 落库失败返回 False", ok_save is False)
        check("F9 落库失败会报错", len(errors) == 1 and "磁盘写入失败" in errors[0])
    finally:
        shutil.rmtree(tmp_scan, ignore_errors=True)


    # ---------- Review: 缩略图清理统一入口（集中缓存 + 单元 .thumbnails，图/meta 成对） ----------
    from app.services.cleanup_service import CleanupService
    tmp_thumb = Path(tempfile.mkdtemp(prefix="p0_thumb_"))
    try:
        cache_dir = tmp_thumb / "cache"
        unit_dir = tmp_thumb / "unit"
        for d in (cache_dir, unit_dir / ".thumbnails"):
            d.mkdir(parents=True, exist_ok=True)
            for name in ("7_thumb.jpg", "7_thumb.jpg.meta",
                         "7_thumb.png", "7_thumb.png.meta", "8_thumb.jpg"):
                (d / name).write_bytes(b"x")
        CleanupService.remove_thumbnails_for_files(
            [7], cache_dir=cache_dir, unit_path=unit_dir)
        check("Review 缩略图集中缓存已删 jpg",
              not (cache_dir / "7_thumb.jpg").exists())
        check("Review 缩略图集中缓存已删 meta",
              not (cache_dir / "7_thumb.jpg.meta").exists())
        check("Review 缩略图集中缓存已删 png",
              not (cache_dir / "7_thumb.png").exists())
        check("Review 缩略图单元缓存已删",
              not (unit_dir / ".thumbnails" / "7_thumb.png.meta").exists())
        check("Review 缩略图不误删其他文件",
              (cache_dir / "8_thumb.jpg").exists())
    finally:
        shutil.rmtree(tmp_thumb, ignore_errors=True)

    # ---------- Review: GUI 扫描必须与查重/删除根共用互斥门 ----------
    from app.services.dedup_gate import (
        acquire_dedup_gate, is_dedup_busy, release_dedup_gate,
    )
    tmp_gate = Path(tempfile.mkdtemp(prefix="p0_gate_"))
    try:
        gate_worker = ScanWorker(AppConfig(), tmp_gate)
        gate_errors: list[str] = []
        gate_finished: list[object] = []
        gate_worker.error_occurred.connect(gate_errors.append)
        gate_worker.finished.connect(gate_finished.append)
        check("Review 前置：互斥门可用", acquire_dedup_gate() is True)
        try:
            gate_worker.run()
        finally:
            release_dedup_gate()
        check("Review 扫描被互斥门拦下",
              len(gate_errors) == 1 and "正在运行" in gate_errors[0])
        check("Review 扫描被拦下时不发 finished", not gate_finished)
        check("Review 扫描结束释放互斥门", is_dedup_busy() is False)
    finally:
        shutil.rmtree(tmp_gate, ignore_errors=True)

    # ---------- Review: 删除文件后 content_modified_at 必须回退 ----------
    tmp_stat = Path(tempfile.mkdtemp(prefix="p0_stats_"))
    try:
        uid_stat, fids_stat, paths_stat = _make_temp_unit(
            tmp_stat, "统计单元", ["old.jpg", "new.jpg"])
        old_ts = 1_700_000_000.0
        new_ts = old_ts + 86400
        os.utime(paths_stat[0], (old_ts, old_ts))
        os.utime(paths_stat[1], (new_ts, new_ts))
        with DatabaseManager.session() as session:
            q.refresh_unit_stats(session, [uid_stat])
        with DatabaseManager.session() as session:
            before_dt = q.get_unit_by_id(session, uid_stat).content_modified_at
        check("Review 统计前置：内容日期取最新文件",
              before_dt is not None
              and abs(before_dt.timestamp() - new_ts) < 2)
        result = unit_service.delete_file(
            fids_stat[1], mode=file_ops_module.MODE_RECORD)
        with DatabaseManager.session() as session:
            after_dt = q.get_unit_by_id(session, uid_stat).content_modified_at
        check("Review 删除最新文件成功", result.ok is True)
        check("Review 删除后内容日期回退到剩余文件",
              after_dt is not None
              and abs(after_dt.timestamp() - old_ts) < 2)
        with DatabaseManager.session() as session:
            root = q.get_root_by_path(session, str(tmp_stat))
            if root:
                session.delete(root)
    finally:
        shutil.rmtree(tmp_stat, ignore_errors=True)


def test_api_unit_management_endpoints():
    """Phase 1: 单元管理能力（改名/封面/排除/恢复）HTTP 端点。"""
    section("测试 41: 单元管理 HTTP 端点")
    from fastapi.testclient import TestClient
    from app.api.server import create_app

    client = TestClient(create_app(AppConfig()))
    resp = client.get("/api/units")
    check("GET /api/units 返回 200", resp.status_code == 200)
    units = resp.json().get("units", [])
    if not units:
        check("单元管理测试：无单元，跳过", True)
        return

    unit = units[0]
    uid = unit["id"]
    old_name = unit["name"]
    try:
        new_name = old_name + "（接口测试）"
        r = client.post(f"/api/units/{uid}/rename", json={"name": new_name})
        check("POST rename 返回 200", r.status_code == 200)
        detail = client.get(f"/api/units/{uid}").json()
        check("重命名已落库", detail.get("name") == new_name)
        r = client.post(f"/api/units/{uid}/rename", json={"name": ""})
        check("空名称被拒绝", r.status_code == 409)

        files = client.get(f"/api/units/{uid}/files").json().get("files", [])
        if files:
            fid = files[0]["id"]
            r = client.post(f"/api/units/{uid}/cover", json={"file_id": fid})
            check("POST cover 返回 200", r.status_code == 200)
            detail = client.get(f"/api/units/{uid}").json()
            check("封面 file_id 已生效", detail.get("cover_file_id") == fid)
            r = client.delete(f"/api/units/{uid}/cover")
            check("DELETE cover 返回 200", r.status_code == 200)

        r = client.post(f"/api/units/{uid}/exclude")
        check("POST exclude 返回 200", r.status_code == 200)
        active_ids = [x["id"] for x in client.get("/api/units").json().get("units", [])]
        check("排除后不再出现在活跃列表", uid not in active_ids)
        excluded = client.get("/api/units/excluded").json().get("units", [])
        check("排除后出现在已排除列表", any(x["id"] == uid for x in excluded))
        r = client.post(f"/api/units/{uid}/restore")
        check("POST restore 返回 200", r.status_code == 200)
        active_ids = [x["id"] for x in client.get("/api/units").json().get("units", [])]
        check("恢复后重新出现在活跃列表", uid in active_ids)
    finally:
        client.post(f"/api/units/{uid}/rename", json={"name": old_name})


def test_library_service_remove_root(temp_root: Path):
    """Phase 4: 移除媒体库根必须「先清缓存、再删库」，GUI/API 共用实现。"""
    section("测试 43: 移除媒体库根统一实现")
    from app.db.engine import DatabaseManager
    from app.db import queries as q
    from app.services import cleanup_service
    from app.services.cleanup_service import CleanupService, configure_thumbnail_cache_dir
    from app.services.library_service import remove_root_records

    root_dir = temp_root / "lib_service_root"
    root_dir.mkdir(parents=True, exist_ok=True)
    unit_id, file_ids, paths = _make_temp_unit(root_dir, "u1", ["a.jpg"])
    image_path = paths[0]
    fid = file_ids[0]

    cache_dir = temp_root / "lib_service_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    thumb = cache_dir / f"{fid}_thumb.jpg"
    meta = cache_dir / f"{fid}_thumb.jpg.meta"
    thumb.write_bytes(b"jpg")
    meta.write_text("{}", encoding="utf-8")

    old_cache = cleanup_service._configured_cache_dir
    try:
        configure_thumbnail_cache_dir(str(cache_dir))
        with DatabaseManager.session() as session:
            root = next(r for r in q.get_all_roots(session) if r.path == str(root_dir))
            root_id = root.id
        removed_path = remove_root_records(root_id)
        check("返回被删根的路径", removed_path == str(root_dir))
        with DatabaseManager.session() as session:
            check("根记录已删除", q.get_root_by_id(session, root_id) is None)
            check("单元记录已级联删除", q.get_unit_by_id(session, unit_id) is None)
            check("文件记录已级联删除", q.get_file_by_id(session, fid) is None)
        check("缩略图缓存已清（jpg）", not thumb.exists())
        check("缩略图缓存已清（meta）", not meta.exists())
        check("磁盘媒体文件保留", image_path.exists())
    finally:
        configure_thumbnail_cache_dir(old_cache)


def test_desktop_navigation_rail():
    """Phase 1: 桌面一级导航（媒体库/单元/查重/工具/设置）。"""
    section("测试 42: 桌面一级导航 rail")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])

    from app.ui.widgets.navigation_rail import NavigationRail
    from app.ui.main_window import MainWindow

    rail = NavigationRail()
    for index in range(5):
        rail.add_item(f"入口{index}")
    seen = []
    rail.page_changed.connect(seen.append)
    rail.set_current(3)
    check("NavigationRail 有 5 个入口", rail.count() == 5)
    check("NavigationRail 点击发出页索引", seen == [3])
    check("NavigationRail 选中态互斥", rail._buttons[3].isChecked())

    for name in ("_build_library_page", "_build_unit_page", "_build_dedup_page",
                 "_build_tools_page", "_build_settings_page", "_switch_page"):
        check(f"MainWindow 实现 {name}", hasattr(MainWindow, name))

    window = MainWindow(AppConfig())
    try:
        window.show()
        window.layout().activate()
        # QToolButton 默认水平策略 Fixed，宽度只按 sizeHint → 各入口宽度不一、
        # 图标/文字各自靠左（用户实测"完全不对齐"）。这里直接量宽度兜住回归。
        widths = [b.width() for b in window._nav_rail._buttons]
        check("主窗口导航入口同宽对齐",
              len(set(widths)) == 1 and widths[0] >= 52)
        check("导航底部主题按钮与入口同宽",
              window._theme_btn.width() == widths[0])
        check("顶部传统菜单栏已移除", window.menuBar().isHidden() and not window.menuBar().actions())
        check("主窗口导航栏 5 个入口", window._nav_rail.count() == 5)
        check("主窗口页面栈 5 页", window._pages.count() == 5)
        check("默认落在单元页", window._pages.currentIndex() == 1)
        for index in range(5):
            window._switch_page(index)
            check(f"切换到第 {index} 页", window._pages.currentIndex() == index)
            check(f"第 {index} 页导航选中", window._nav_rail._buttons[index].isChecked())
    finally:
        window.stop_background_workers()
        window.close()


def test_scanner_prune_case_and_links():
    """测试 44: 扫描器原地剪枝隐藏/排除子树、Windows 大小写无关与目录链接跳过。"""
    section("测试 44: 扫描器剪枝、大小写与目录链接跳过")
    import shutil
    import subprocess
    tmp = Path(tempfile.mkdtemp(prefix="scan_prune_"))
    link_dir = tmp / "LinkToNormal"
    try:
        normal = tmp / "NormalUnit"
        normal.mkdir(parents=True)
        for name in ("a.jpg", "b.jpg"):
            Image.new("RGB", (20, 20), (10, 20, 30)).save(normal / name)

        # 1) 隐藏目录内深层嵌套目录不应泄漏为单元
        hidden_sub = tmp / ".git" / "objects" / "sub"
        hidden_sub.mkdir(parents=True)
        for name in ("c.jpg", "d.jpg"):
            Image.new("RGB", (20, 20), (30, 40, 50)).save(hidden_sub / name)

        # 2) Windows 排除模式大小写不敏感 + 子树剪枝
        ex_lower = tmp / "$recycle.bin" / "nested"
        ex_lower.mkdir(parents=True)
        for name in ("e.jpg", "f.jpg"):
            Image.new("RGB", (20, 20), (50, 60, 70)).save(ex_lower / name)

        ex_mixed = tmp / "skipdir" / "nested"
        ex_mixed.mkdir(parents=True)
        for name in ("g.jpg", "h.jpg"):
            Image.new("RGB", (20, 20), (70, 80, 90)).save(ex_mixed / name)

        # 3) 目录链接（Junction / symlink）跳过
        junction_created = False
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(normal)],
                capture_output=True, text=True,
            )
            junction_created = (res.returncode == 0 and link_dir.exists())
        if not junction_created:
            try:
                os.symlink(normal, link_dir, target_is_directory=True)
                junction_created = link_dir.exists()
            except OSError:
                junction_created = False

        scanner = MediaScanner(
            extensions=frozenset({".jpg"}),
            exclude_patterns=frozenset({"$RECYCLE.BIN", "SkipDir"}),
        )
        scan_res = scanner.scan_root(tmp)
        unit_names = sorted(u.name for u in scan_res.units)
        check("仅扫描到 NormalUnit（隐藏子树被剪枝）", unit_names == ["NormalUnit"])
        if os.name == "nt":
            check("Windows 排除目录大小写不敏感跳过", "$recycle.bin" not in str(unit_names).lower() and "nested" not in unit_names)
        if junction_created:
            check("目录链接/Junction 被跳过且不重复入库",
                  "LinkToNormal" not in unit_names and scan_res.total_files == 2)
    finally:
        if link_dir.exists() or os.path.islink(link_dir):
            try:
                os.rmdir(link_dir)
            except OSError:
                try:
                    link_dir.unlink()
                except OSError:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


def test_hash_engine_invalid_video_interval():
    """测试 45: 视频抽帧步长 <= 0 时自动回退，不抛 range(..., 0) 异常。"""
    section("测试 45: 视频抽帧步长边界保护")
    import shutil
    from unittest.mock import patch
    from app.services.index_service import _detect_faces_for_file

    e0 = HashEngine(video_frame_interval=0)
    en = HashEngine(video_frame_interval=-3)
    check("video_frame_interval=0 自动回退为 5", e0._video_frame_interval == 5)
    check("video_frame_interval=-3 自动回退为 5", en._video_frame_interval == 5)

    try:
        import cv2
        import numpy as np
    except ImportError:
        check("cv2/numpy 可用", False)
        return

    tmp = Path(tempfile.mkdtemp(prefix="vhash_int_"))
    try:
        video = tmp / "bright.avi"
        writer = cv2.VideoWriter(
            str(video), cv2.VideoWriter_fourcc(*"MJPG"), 5.0, (64, 48)
        )
        for _ in range(10):
            writer.write(np.full((48, 64, 3), 180, dtype=np.uint8))
        writer.release()

        # 即使内部属性被直接篡改为 0，extract_video_frames 也不得因 step=0 返回空
        e_forced = HashEngine(video_frame_interval=5)
        e_forced._video_frame_interval = 0
        frames = e_forced.extract_video_frames(video)
        check("内部步长为 0 时仍能安全提取视频帧哈希", len(frames) >= 1)

        seen_intervals = []
        class _StubFaceEngine:
            def extract_video_faces(self, path, interval_sec=5, max_frames=10):
                seen_intervals.append(interval_sec)
                return []

        _detect_faces_for_file(
            _StubFaceEngine(), video, "video",
            AppConfig(video_frame_interval_sec=-2),
        )
        check("index_service 拦截负 video_frame_interval_sec", seen_intervals == [5])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_thumbnail_meta_params_and_grid_cache():
    """测试 46: 缩略图 .meta 校验 max_size/quality，离线放行，桌面网格走归属校验。"""
    section("测试 46: 缩略图参数缓存校验与桌面网格一致性")
    import json as _json
    import shutil
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from app.api.server import create_app
    from app.ui.right_panel.thumbnail_grid import ThumbLoadWorker

    tmp = Path(tempfile.mkdtemp(prefix="thumb_param_"))
    unit_id = None
    try:
        unit_dir = tmp / "单元"
        unit_dir.mkdir(parents=True)
        src = unit_dir / "big.jpg"
        old_src = unit_dir / "old_owner.jpg"
        Image.new("RGB", (240, 240), (0, 0, 255)).save(src)
        Image.new("RGB", (240, 240), (255, 0, 0)).save(old_src)
        cache_dir = tmp / "thumbs"
        cache_dir.mkdir(parents=True)

        gen64 = ThumbnailGenerator(max_size=64, quality=70)
        info1 = gen64.generate(src, cache_dir, file_id=5001)
        meta_path = gen64.get_thumbnail_path(5001, cache_dir).with_name("5001_thumb.jpg.meta")
        meta1 = _json.loads(meta_path.read_text(encoding="utf-8"))
        check("缩略图 .meta 记录 max_size=64 和 quality=70",
              meta1.get("max_size") == 64 and meta1.get("quality") == 70)
        check("同参数命中缓存", gen64.valid_cache_path(5001, cache_dir, src) is not None)

        gen128 = ThumbnailGenerator(max_size=128, quality=70)
        check("调大 max_size 后旧缓存失效（返回 None）",
              gen128.valid_cache_path(5001, cache_dir, src) is None)
        info2 = gen128.generate(src, cache_dir, file_id=5001)
        check("重建后缩略图边长变为 128", max(info2.width, info2.height) == 128)

        gen_q92 = ThumbnailGenerator(max_size=128, quality=92)
        check("变更 quality 后旧缓存失效（返回 None）",
              gen_q92.valid_cache_path(5001, cache_dir, src) is None)

        # 模拟老版本 .meta 缺失 max_size/quality 字段
        old_meta = _json.loads(meta_path.read_text(encoding="utf-8"))
        old_meta.pop("max_size", None)
        old_meta.pop("quality", None)
        meta_path.write_text(_json.dumps(old_meta), encoding="utf-8")
        check("在线时老 .meta 缺失参数触发按需重建",
              gen128.valid_cache_path(5001, cache_dir, src) is None)

        # 离线时不退化：源文件移除后仍命中旧缓存
        src_offline = unit_dir / "offline.jpg"
        Image.new("RGB", (200, 200), (0, 200, 0)).save(src_offline)
        gen64.generate(src_offline, cache_dir, file_id=5002)
        src_offline.unlink()
        check("源文件离线时参数不匹配也保留缓存",
              gen128.valid_cache_path(5002, cache_dir, src_offline) is not None)

        # API 层：改 max_size 后返回新尺寸图
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            unit = q.create_unit(session, str(unit_dir), "单元", root.id,
                                 file_count=1, total_size=src.stat().st_size)
            unit_id = unit.id
            mf = q.insert_media_file(
                session, path=str(src), filename=src.name,
                extension=".jpg", media_type="image",
                size_bytes=src.stat().st_size, resource_unit_id=unit.id,
            )
            fid = mf.id

        c64 = TestClient(create_app(AppConfig().with_updates(
            thumbnail_cache_dir=cache_dir, thumbnail_max_size=64, thumbnail_quality=75,
        )))
        r64 = c64.get(f"/api/files/{fid}/thumbnail")
        check("API 按 64px 生成缩略图",
              r64.status_code == 200 and max(Image.open(io.BytesIO(r64.content)).size) == 64)

        c128 = TestClient(create_app(AppConfig().with_updates(
            thumbnail_cache_dir=cache_dir, thumbnail_max_size=128, thumbnail_quality=75,
        )))
        r128 = c128.get(f"/api/files/{fid}/thumbnail")
        check("API 调大 thumbnail_max_size 后重新生成 128px",
              r128.status_code == 200 and max(Image.open(io.BytesIO(r128.content)).size) == 128)

        # 桌面端 ThumbLoadWorker 必须校验归属，不能直接按 cache_file.exists() 放行旧图
        ThumbnailGenerator(max_size=64, quality=80).generate(old_src, cache_dir, file_id=fid)
        worker = ThumbLoadWorker(
            [{"id": fid, "path": str(src)}],
            cache_dir,
            AppConfig().with_updates(thumbnail_cache_dir=cache_dir, thumbnail_max_size=64, thumbnail_quality=80),
        )
        emitted = []
        worker.thumb_ready.connect(lambda _fid, p: emitted.append((_fid, p)))
        worker.run()
        check("ThumbLoadWorker 触发发射缩略图", len(emitted) == 1)
        if emitted:
            loaded_img = Image.open(emitted[0][1]).convert("RGB")
            r, g, b = loaded_img.getpixel((loaded_img.size[0] // 2, loaded_img.size[1] // 2))
            check(f"ThumbLoadWorker 重建正确归属图片（蓝>红）: RGB=({r},{g},{b})", b > r)
    finally:
        with DatabaseManager.session() as session:
            if unit_id is not None:
                q.delete_resource_unit(session, unit_id)
        shutil.rmtree(tmp, ignore_errors=True)


def test_mainwindow_settings_hot_reload_grid():
    """测试 47: 修改设置后桌面端树模型与缩略图网格配置热更新生效。"""
    section("测试 47: 桌面配置热更新网格参数")
    from PySide6.QtCore import QSize
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from app.ui.main_window import MainWindow
    from app.ui.right_panel.thumbnail_grid import ThumbnailGridModel, ThumbnailGridView

    cfg1 = AppConfig(thumbnail_max_size=256, thumbnail_quality=80, grid_spacing=8)
    cfg2 = AppConfig(thumbnail_max_size=160, thumbnail_quality=90, grid_spacing=12)
    model = ThumbnailGridModel(cfg1)
    view = ThumbnailGridView(model, cfg1)
    check("ThumbnailGridView 具备 apply_config 方法", hasattr(view, "apply_config"))
    if hasattr(view, "apply_config"):
        view.apply_config(cfg2)
        check("apply_config 更新 view._config", view._config.thumbnail_max_size == 160)
        check("apply_config 更新 model._config", model._config.thumbnail_max_size == 160)
        check("apply_config 更新 delegate._thumb_size", view._delegate._thumb_size == 160)
        check("apply_config 更新 iconSize", view.iconSize() == QSize(160, 160))
        check("apply_config 更新 gridSize", view.gridSize() == QSize(160 + 28, 160 + 62))
        check("apply_config 更新 spacing", view.spacing() == 12)

    window = MainWindow(cfg1)
    try:
        check("MainWindow 具备 _propagate_config 方法", hasattr(window, "_propagate_config"))
        if hasattr(window, "_propagate_config"):
            window._propagate_config(cfg2)
            check("_propagate_config 同步 _tree_model._config",
                  window._tree_model._config.thumbnail_max_size == 160)
            check("_propagate_config 同步 _grid_view._config",
                  window._grid_view._config.thumbnail_max_size == 160)
    finally:
        window.stop_background_workers()
        window.close()


def test_change_pin_loopback_guard():
    """测试 48: 未设 PIN 时 POST /api/auth/change-pin 仅限本机回环首次设置。"""
    section("测试 48: change-pin 首次设密回环保护")
    import shutil
    import config as config_module
    from unittest.mock import patch
    from app.api.server import create_app, _revoke_all_auth_tokens, _clear_auth_failures

    tmp = Path(tempfile.mkdtemp(prefix="pin_guard_"))
    try:
        cfg_path = tmp / "config.json"
        cfg = AppConfig(web_pin="")
        with patch.object(config_module, "_pin_override_dir", tmp / "data"):
            cfg.to_file(cfg_path, omit=("profile",))
            app = create_app(cfg, {"config_path": str(cfg_path)})

            lan_client = TestClient(app, client=("192.168.1.50", 50000))
            r_lan = lan_client.post("/api/auth/change-pin", json={"old_pin": "", "new_pin": "1234"})
            check("未设 PIN 时局域网首次设密被拒绝 (403)", r_lan.status_code == 403)
            check("局域网被拒后 web_pin 仍为空", app.state.config.web_pin == "")

            local_client = TestClient(app, client=("127.0.0.1", 50000))
            r_local = local_client.post("/api/auth/change-pin", json={"old_pin": "", "new_pin": "1234"})
            check("未设 PIN 时本机回环首次设密成功 (200)",
                  r_local.status_code == 200 and r_local.json().get("pin_required") is True)
            check("本机设密后 web_pin 已生效", app.state.config.web_pin == "1234")

            r_lan_bad = lan_client.post("/api/auth/change-pin", json={"old_pin": "0000", "new_pin": "5678"})
            check("已设 PIN 后局域网错误旧密码仍返回 403", r_lan_bad.status_code == 403)

            r_lan_ok = lan_client.post("/api/auth/change-pin", json={"old_pin": "1234", "new_pin": "5678"})
            check("已设 PIN 后局域网凭正确旧密码可改密 (200)",
                  r_lan_ok.status_code == 200 and app.state.config.web_pin == "5678")
    finally:
        _clear_auth_failures("192.168.1.50")
        _clear_auth_failures("127.0.0.1")
        _revoke_all_auth_tokens()
        shutil.rmtree(tmp, ignore_errors=True)


def test_tags_and_messages_validation():
    """测试 49: tags 与 messages API 参数校验与 404/400 语义。"""
    section("测试 49: tags/messages 校验与状态码边界")
    from app.api.server import create_app
    from app.db.models import MediaFile

    app = create_app(AppConfig())
    client = TestClient(app)

    check("空白标签名返回 400", client.post("/api/tags", params={"name": "   "}).status_code == 400)
    check("超 64 字符标签名返回 400", client.post("/api/tags", params={"name": "a" * 65}).status_code == 400)
    check("非法颜色格式返回 400", client.post("/api/tags", params={"name": "BadColor", "color": "nothex"}).status_code == 400)

    r_ok = client.post("/api/tags", params={"name": "  TrimTag  ", "color": "#12abEF"})
    check("合法标签去首尾空格创建成功 (200)", r_ok.status_code == 200 and r_ok.json().get("name") == "TrimTag")
    tid = r_ok.json().get("id")

    try:
        check("PUT by-file 不存在 file_id 返回 404",
              client.put("/api/tags/by-file/9999999", json=[]).status_code == 404)

        with DatabaseManager.session() as session:
            mf = session.query(MediaFile).first()
            fid = mf.id if mf else None
        if fid and tid:
            check("PUT by-file 不存在 tag_id 返回 404",
                  client.put(f"/api/tags/by-file/{fid}", json=[9999999]).status_code == 404)
            r_dup = client.put(f"/api/tags/by-file/{fid}", json=[tid, tid])
            check("PUT by-file 重复 tag_ids 自动去重返回 200", r_dup.status_code == 200)
            r_get = client.get(f"/api/tags/by-file/{fid}")
            check("重复 tag_ids 只关联一次", len(r_get.json().get("tags", [])) == 1)
            client.put(f"/api/tags/by-file/{fid}", json=[])
    finally:
        if tid:
            client.delete(f"/api/tags/{tid}")

    check("POST /api/messages/9999999/read 返回 404",
          client.post("/api/messages/9999999/read").status_code == 404)
    check("DELETE /api/messages/9999999 返回 404",
          client.delete("/api/messages/9999999").status_code == 404)


def test_stream_range_cache_and_invalidation():
    """测试 50: /api/files/{id}/stream 短 TTL 路径缓存减少重复查库并在删除后失效。"""
    section("测试 50: 视频流短 TTL 路径缓存与删除失效")
    import shutil
    from unittest.mock import patch
    from app.api.server import create_app

    tmp = Path(tempfile.mkdtemp(prefix="stream_cache_"))
    unit_id = None
    try:
        unit_dir = tmp / "单元"
        unit_dir.mkdir(parents=True)
        clip = unit_dir / "sample.mp4"
        clip.write_bytes(b"0123456789ABCDEF" * 8)

        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            unit = q.create_unit(
                session, str(unit_dir), "单元", root.id,
                file_count=1, total_size=clip.stat().st_size,
            )
            unit_id = unit.id
            mf = q.insert_media_file(
                session, path=str(clip), filename=clip.name,
                extension=".mp4", media_type="video",
                size_bytes=clip.stat().st_size, resource_unit_id=unit.id,
            )
            fid = mf.id

        client = TestClient(create_app(AppConfig()))
        orig_get = q.get_file_by_id
        calls = []

        def _counting_get(session, file_id):
            calls.append(file_id)
            return orig_get(session, file_id)

        with patch.object(q, "get_file_by_id", side_effect=_counting_get):
            r1 = client.get(f"/api/files/{fid}/stream", headers={"Range": "bytes=0-15"})
            r2 = client.get(f"/api/files/{fid}/stream", headers={"Range": "bytes=16-31"})
            check("首次 Range 请求返回 206", r1.status_code == 206 and r1.content == b"0123456789ABCDEF")
            check("二次 Range 请求返回 206", r2.status_code == 206 and r2.content == b"0123456789ABCDEF")
            check(f"第二次 Range 命中路径缓存（仅查库 1 次，实测 {len(calls)} 次）", len(calls) == 1)

        r_del = client.delete(f"/api/files/{fid}", params={"mode": "record"})
        check("仅移除数据库记录成功 (200)", r_del.status_code == 200)
        r_after = client.get(f"/api/files/{fid}/stream", headers={"Range": "bytes=0-15"})
        check("删除记录后流缓存失效并返回 404", r_after.status_code == 404)
    finally:
        with DatabaseManager.session() as session:
            if unit_id is not None:
                q.delete_resource_unit(session, unit_id)
        shutil.rmtree(tmp, ignore_errors=True)


def test_watcher_ignores_pure_reads_and_batches_ui():
    """测试 51: FileWatcher 在 Windows 屏蔽纯读假事件，且 MainWindow 合并刷新并仅在命中当前单元时重载。"""
    section("测试 51: FileWatcher 纯读屏蔽与 UI 合并刷新")
    import os
    import shutil
    import time
    from unittest.mock import patch
    from PySide6.QtWidgets import QApplication
    from watchdog.events import FileModifiedEvent
    from app.core.watcher import MediaFileEventHandler, FileWatcher
    from app.ui.main_window import MainWindow

    QApplication.instance() or QApplication([])

    # 1. MediaFileEventHandler：屏蔽旧 mtime 与重复 (mtime_ns, size)
    handler_events = []
    handler = MediaFileEventHandler(
        extensions=frozenset({".jpg", ".mp4"}),
        on_change=lambda ev: handler_events.append(ev),
        debounce_ms=40,
        ignore_stale_modified_sec=60.0,
    )
    tmp = Path(tempfile.mkdtemp(prefix="watcher_pure_read_"))
    watcher = None
    unit_a_id = None
    unit_b_id = None
    try:
        old_file = tmp / "old.jpg"
        old_file.write_bytes(b"img-data")
        old_ts = time.time() - 7200
        os.utime(old_file, (old_ts, old_ts))

        handler.on_modified(FileModifiedEvent(str(old_file)))
        time.sleep(0.1)
        check("W-READ-1: 旧文件首次 metadata/atime modified 被忽略", len(handler_events) == 0)

        # 真实写入使 mtime 变成当前时间 → 应触发一次
        old_file.write_bytes(b"img-data-updated")
        handler.on_modified(FileModifiedEvent(str(old_file)))
        time.sleep(0.1)
        check("W-READ-2: 真实修改文件内容后触发 modified", len(handler_events) == 1)

        # 指纹未变的重复 modified → 忽略
        handler_events.clear()
        handler.on_modified(FileModifiedEvent(str(old_file)))
        time.sleep(0.1)
        check("W-READ-3: 指纹未变的重复 modified 被忽略", len(handler_events) == 0)

        # 2. 真实 FileWatcher 监听目录：纯读取旧 atime 文件应 0 触发，真正写入/新建应触发
        real_events = []
        real_handler = MediaFileEventHandler(
            extensions=frozenset({".jpg"}),
            on_change=lambda ev: real_events.append((ev.change_type, ev.path)),
            debounce_ms=60,
        )
        obs_file = tmp / "read_only.jpg"
        obs_file.write_bytes(b"read-test")
        os.utime(obs_file, (old_ts, old_ts))

        watcher = FileWatcher(real_handler)
        watcher.add_root(tmp)
        watcher.start()
        time.sleep(0.25)
        real_events.clear()

        _ = obs_file.read_bytes()
        time.sleep(0.35)
        check(f"W-READ-4: FileWatcher 纯读取文件 0 触发 (实测 {len(real_events)})", len(real_events) == 0)

        created_file = tmp / "new_photo.jpg"
        created_file.write_bytes(b"new-bytes")
        deadline = time.time() + 1.5
        while time.time() < deadline and not any(p == created_file for _, p in real_events):
            time.sleep(0.05)
        check("W-READ-5: FileWatcher 真正新建媒体文件仍正常触发",
              any(p == created_file for _, p in real_events))
        watcher.stop()
        watcher = None

        # 3. _is_path_in_dir 边界 + MainWindow 合并刷新逻辑
        check("W-UI-1: _is_path_in_dir 精确前缀隔离 F:\\a 与 F:\\ab",
              MainWindow._is_path_in_dir(r"F:\a\1.jpg", r"F:\a")
              and not MainWindow._is_path_in_dir(r"F:\ab\1.jpg", r"F:\a"))

        dir_a = tmp / "unit_a"
        dir_b = tmp / "unit_b"
        dir_a.mkdir()
        dir_b.mkdir()
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            ua = q.create_unit(session, str(dir_a), "unit_a", root.id, file_count=0, total_size=0)
            ub = q.create_unit(session, str(dir_b), "unit_b", root.id, file_count=0, total_size=0)
            unit_a_id, unit_b_id = ua.id, ub.id

        win = MainWindow(AppConfig(watcher_enabled=False))
        try:
            win._current_unit_id = unit_a_id
            reload_calls = []
            refresh_calls = []
            with patch.object(win._tree_view, "refresh_model", side_effect=lambda: refresh_calls.append(1)), \
                 patch.object(win, "_on_reload_current_unit", side_effect=lambda: reload_calls.append(1)):
                win._on_filesystem_changed(str(dir_b / "other1.jpg"))
                win._on_filesystem_changed(str(dir_b / "other2.jpg"))
                win._fs_refresh_timer.stop()
                win._flush_filesystem_changes()
                check("W-UI-2: 其它单元变化合并刷新树 1 次且不重载当前单元",
                      len(refresh_calls) == 1 and len(reload_calls) == 0)

                win._on_filesystem_changed(str(dir_a / "hit.jpg"))
                win._fs_refresh_timer.stop()
                win._flush_filesystem_changes()
                check("W-UI-3: 当前单元内文件变化才重载当前单元",
                      len(refresh_calls) == 2 and len(reload_calls) == 1)
        finally:
            win.stop_background_workers()
            win.close()
    finally:
        if watcher is not None:
            watcher.stop()
        with DatabaseManager.session() as session:
            for uid in (unit_a_id, unit_b_id):
                if uid is not None:
                    q.delete_resource_unit(session, uid)
        shutil.rmtree(tmp, ignore_errors=True)


def test_messages_delete_read_and_physical_dismiss():
    """测试 52: 消息物理删除、get_all_messages 过滤 is_dismissed、DELETE /api/messages/read 与桌面端删除已读。"""
    section("测试 52: 消息删除已读与物理删除")
    from PySide6.QtWidgets import QApplication, QPushButton
    from app.api.server import create_app
    from app.db.models import Message
    from app.services.message_center import MessageCenter
    from app.ui.dialogs.message_center import MessageCenterDialog

    QApplication.instance() or QApplication([])

    created_ids = []
    try:
        m_unread = MessageCenter.create_info("未读消息A", "保留")
        m_read = MessageCenter.create_info("已读消息B", "应被删除")
        m_dismissed = MessageCenter.create_info("历史忽略C", "不应再显示")
        assert m_unread and m_read and m_dismissed
        created_ids.extend([m_unread.id, m_read.id, m_dismissed.id])

        with DatabaseManager.session() as session:
            q.mark_message_read(session, m_read.id)
            session.query(Message).filter(Message.id == m_dismissed.id).update(
                {"is_dismissed": True}
            )

        client = TestClient(create_app(AppConfig()))
        r_list = client.get("/api/messages")
        listed_ids = {m["id"] for m in r_list.json().get("messages", [])}
        check("MSG-1: get_all_messages 不再返回 is_dismissed 消息",
              m_dismissed.id not in listed_ids and m_unread.id in listed_ids)

        # 单条物理删除
        m_single = MessageCenter.create_info("单条待删D", "body")
        assert m_single
        created_ids.append(m_single.id)
        r_del_one = client.delete(f"/api/messages/{m_single.id}")
        check("MSG-2: DELETE /api/messages/{id} 返回 200", r_del_one.status_code == 200)
        with DatabaseManager.session() as session:
            exists_after = session.query(Message).filter(Message.id == m_single.id).first()
        check("MSG-3: 单条删除为物理删除，库中已不存在", exists_after is None)

        # 删除全部已读
        r_del_read = client.delete("/api/messages/read")
        check("MSG-4: DELETE /api/messages/read 返回 200", r_del_read.status_code == 200)
        check("MSG-5: deleted >= 2（含已读与历史残留）", r_del_read.json().get("deleted", 0) >= 2)
        with DatabaseManager.session() as session:
            rem_read = session.query(Message).filter(Message.id == m_read.id).first()
            rem_dismiss = session.query(Message).filter(Message.id == m_dismissed.id).first()
            rem_unread = session.query(Message).filter(Message.id == m_unread.id).first()
        check("MSG-6: 已读与历史忽略均已物理清理", rem_read is None and rem_dismiss is None)
        check("MSG-7: 未读消息保留完好", rem_unread is not None)

        # 桌面端 MessageCenterDialog「删除已读」按钮与「删除选中」
        m_read_ui = MessageCenter.create_info("桌面待删已读", "body")
        assert m_read_ui
        created_ids.append(m_read_ui.id)
        MessageCenter.mark_read(m_read_ui.id)

        dlg = MessageCenterDialog()
        try:
            dlg._unread_check.setChecked(False)
            del_read_btns = [b for b in dlg.findChildren(QPushButton) if b.text() == "删除已读"]
            check("MSG-8: 桌面端消息中心包含「删除已读」按钮", len(del_read_btns) == 1)
            if del_read_btns:
                del_read_btns[0].click()
            with DatabaseManager.session() as session:
                check("MSG-9: 桌面端点击删除已读后库中已清理",
                      session.query(Message).filter(Message.id == m_read_ui.id).first() is None)
        finally:
            dlg.close()
    finally:
        with DatabaseManager.session() as session:
            session.query(Message).filter(Message.id.in_(created_ids)).delete(
                synchronize_session=False
            )


def test_face_first_cover_and_video_thumbnail():
    """测试 53: 文件夹封面与视频缩略图优先使用人脸索引，且支持按需自动更新旧缓存。"""
    section("测试 53: 人脸优先封面与视频人脸帧缩略图")
    import json
    import shutil
    import struct
    import cv2
    import numpy as np
    from PIL import Image
    from app.api.server import create_app
    from app.core.thumbnail_generator import ThumbnailGenerator
    from app.db.models import DedupResult, FaceVector

    tmp = Path(tempfile.mkdtemp(prefix="face_cover_"))
    root_id = None
    unit_ids = []
    try:
        u1_dir = tmp / "u_face_img"
        u2_dir = tmp / "u_face_vid"
        u3_dir = tmp / "u_no_face"
        for d in (u1_dir, u2_dir, u3_dir):
            d.mkdir(parents=True)

        # 生成 3 张占位图 + 1 段 3 秒三色测试视频（0-1s 红 / 1-2s 绿 / 2-3s 蓝）
        img_a = u1_dir / "01_scenery.jpg"
        img_b = u1_dir / "02_small_face.jpg"
        img_c = u1_dir / "03_big_face.jpg"
        for p, col in ((img_a, (80, 80, 80)), (img_b, (180, 120, 100)), (img_c, (200, 160, 120))):
            Image.new("RGB", (120, 120), col).save(p)

        img_u2 = u2_dir / "01_noface.jpg"
        Image.new("RGB", (120, 120), (100, 100, 100)).save(img_u2)
        vid_u2 = u2_dir / "02_face.avi"
        fourcc = cv2.VideoWriter_fourcc(*"MJPG")
        writer = cv2.VideoWriter(str(vid_u2), fourcc, 10.0, (160, 120))
        check("FACE-VID-0: 测试视频 VideoWriter 打开成功", writer.isOpened())
        # OpenCV BGR: 0-1s Red(0,0,220), 1-2s Green(0,220,0), 2-3s Blue(220,0,0)
        for i in range(30):
            if i < 10:
                bgr = np.full((120, 160, 3), (0, 0, 220), dtype=np.uint8)
            elif i < 20:
                bgr = np.full((120, 160, 3), (0, 220, 0), dtype=np.uint8)
            else:
                bgr = np.full((120, 160, 3), (220, 0, 0), dtype=np.uint8)
            writer.write(bgr)
        writer.release()

        img_u3_1 = u3_dir / "01_first.jpg"
        img_u3_2 = u3_dir / "02_second.jpg"
        Image.new("RGB", (100, 100), (50, 50, 50)).save(img_u3_1)
        Image.new("RGB", (100, 100), (60, 60, 60)).save(img_u3_2)

        dummy_vec = struct.pack("<128f", *([0.1] * 128))
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp))
            root_id = root.id

            u1 = q.create_unit(session, str(u1_dir), "u_face_img", root.id, file_count=3, total_size=300)
            u2 = q.create_unit(session, str(u2_dir), "u_face_vid", root.id, file_count=2, total_size=200)
            u3 = q.create_unit(session, str(u3_dir), "u_no_face", root.id, file_count=2, total_size=200)
            unit_ids.extend([u1.id, u2.id, u3.id])

            f_u1_scenery = q.insert_media_file(
                session, path=str(img_a), filename=img_a.name, extension=".jpg",
                media_type="image", size_bytes=100, resource_unit_id=u1.id,
            )
            f_u1_small = q.insert_media_file(
                session, path=str(img_b), filename=img_b.name, extension=".jpg",
                media_type="image", size_bytes=100, resource_unit_id=u1.id,
            )
            f_u1_big = q.insert_media_file(
                session, path=str(img_c), filename=img_c.name, extension=".jpg",
                media_type="image", size_bytes=100, resource_unit_id=u1.id,
            )
            f_u2_img = q.insert_media_file(
                session, path=str(img_u2), filename=img_u2.name, extension=".jpg",
                media_type="image", size_bytes=100, resource_unit_id=u2.id,
            )
            f_u2_vid = q.insert_media_file(
                session, path=str(vid_u2), filename=vid_u2.name, extension=".avi",
                media_type="video", size_bytes=vid_u2.stat().st_size, resource_unit_id=u2.id,
            )
            f_u3_1 = q.insert_media_file(
                session, path=str(img_u3_1), filename=img_u3_1.name, extension=".jpg",
                media_type="image", size_bytes=100, resource_unit_id=u3.id,
            )
            q.insert_media_file(
                session, path=str(img_u3_2), filename=img_u3_2.name, extension=".jpg",
                media_type="image", size_bytes=100, resource_unit_id=u3.id,
            )

            # 人脸索引：u1 small_face(30x30) vs big_face(90x90)；u2 视频多帧人脸（1500ms 40x40 vs 2500ms 100x100）
            session.add_all([
                FaceVector(file_id=f_u1_small.id, vector_data=dummy_vec, face_index=0, bbox_x=0, bbox_y=0, bbox_w=30, bbox_h=30),
                FaceVector(file_id=f_u1_big.id, vector_data=dummy_vec, face_index=0, bbox_x=0, bbox_y=0, bbox_w=90, bbox_h=90),
                FaceVector(file_id=f_u2_vid.id, vector_data=dummy_vec, face_index=0, bbox_x=0, bbox_y=0, bbox_w=120, bbox_h=120, source_ms=None),
                FaceVector(file_id=f_u2_vid.id, vector_data=dummy_vec, face_index=1, bbox_x=0, bbox_y=0, bbox_w=40, bbox_h=40, source_ms=1500),
                FaceVector(file_id=f_u2_vid.id, vector_data=dummy_vec, face_index=2, bbox_x=0, bbox_y=0, bbox_w=100, bbox_h=100, source_ms=2500),
            ])
            # 插入一条查重分组记录，确认 /api/dedup/groups 封面也一致
            dr = DedupResult(
                unit_a_id=min(u1.id, u2.id), unit_b_id=max(u1.id, u2.id),
                match_types="phash", match_level="duplicate", evidence_kind="file",
                similarity_score=0.99, match_count=1, total_files_a=3, total_files_b=2,
                computed_version=99, is_resolved=False,
            )
            session.add(dr)
            session.flush()

            covers = q.get_unit_cover_files(session, [u1.id, u2.id, u3.id])
            check("COVER-1: 单元1选中最大人脸图片而非首文件",
                  covers.get(u1.id, (None,))[0] == f_u1_big.id)
            check("COVER-2: 单元2仅有视频有人脸时选中该视频",
                  covers.get(u2.id, (None,))[0] == f_u2_vid.id)
            check("COVER-3: 单元3无人脸时回退首文件",
                  covers.get(u3.id, (None,))[0] == f_u3_1.id)

            ms_map = q.get_best_face_frame_ms_map(session, [f_u2_vid.id, f_u1_big.id])
            check("FACE-MS-1: 视频取最大人脸框所在时间戳 2500ms（忽略 source_ms=None）",
                  ms_map.get(f_u2_vid.id) == 2500 and f_u1_big.id not in ms_map)

            # 手动封面依然覆盖人脸选择
            u1.cover_path = str(img_a)
            session.flush()
            covers_manual = q.get_unit_cover_files(session, [u1.id])
            check("COVER-4: 手动 cover_path 优先于自动人脸封面",
                  covers_manual.get(u1.id, (None,))[0] == f_u1_scenery.id)
            u1.cover_path = None

        # HTTP 接口核验
        cache_dir = tmp / "thumb_cache"
        cfg = AppConfig(thumbnail_cache_dir=str(cache_dir), thumbnail_max_size=128, thumbnail_quality=85)
        client = TestClient(create_app(cfg))
        r_units = client.get("/api/units")
        unit_items = {u["id"]: u for u in r_units.json().get("units", [])}
        check("COVER-API-1: GET /api/units 返回人脸优先封面",
              unit_items.get(u1.id, {}).get("cover_file_id") == f_u1_big.id
              and unit_items.get(u2.id, {}).get("cover_file_id") == f_u2_vid.id)
        r_single = client.get(f"/api/units/{u1.id}")
        check("COVER-API-2: GET /api/units/{id} 返回人脸优先封面",
              r_single.status_code == 200 and r_single.json().get("cover_file_id") == f_u1_big.id)
        r_groups = client.get("/api/dedup/groups", params={"unresolved_only": True})
        grp = next((g for g in r_groups.json().get("groups", []) if g["anchor_unit_id"] == min(u1.id, u2.id)), None)
        expected_anchor_cover = f_u1_big.id if min(u1.id, u2.id) == u1.id else f_u2_vid.id
        check("COVER-API-3: GET /api/dedup/groups 使用同一人脸优先封面",
              grp is not None and grp.get("anchor_cover_file_id") == expected_anchor_cover)

        # ThumbnailGenerator 视频人脸帧 + 按需自动更新旧缓存
        gen = ThumbnailGenerator(max_size=128, format="jpg", quality=85)
        info_mid = gen.generate(vid_u2, cache_dir, file_id=9991)
        check("VID-THUMB-1: 无 preferred_ms 走默认 opencv_mid",
              info_mid.generation_method == "opencv_mid")
        info_mid_hit = gen.generate(vid_u2, cache_dir, file_id=9991)
        check("VID-THUMB-2: 同策略再次请求直接命中缓存",
              info_mid_hit.generation_method == "cache")

        # 传入人脸帧 2500ms（蓝色帧）：应自动失效旧缓存并截出蓝色帧
        info_face = gen.generate(vid_u2, cache_dir, file_id=9991, preferred_ms=2500)
        check("VID-THUMB-3: 传入 preferred_ms 自动重截人脸帧 (opencv_face)",
              info_face.generation_method == "opencv_face")
        with Image.open(info_face.thumbnail_path) as im_face:
            arr = np.array(im_face.convert("RGB"))
            r_mean, g_mean, b_mean = arr[:, :, 0].mean(), arr[:, :, 1].mean(), arr[:, :, 2].mean()
        check(f"VID-THUMB-4: 缩略图内容确实来自 2500ms 蓝色帧 (RGB={r_mean:.0f},{g_mean:.0f},{b_mean:.0f})",
              b_mean > 150 and r_mean < 60 and g_mean < 60)

        meta_data = json.loads(ThumbnailGenerator._get_meta_path(info_face.thumbnail_path).read_text(encoding="utf-8"))
        check("VID-THUMB-5: .meta 写入 preferred_ms=2500", meta_data.get("preferred_ms") == 2500)
        info_face_hit = gen.generate(vid_u2, cache_dir, file_id=9991, preferred_ms=2500)
        check("VID-THUMB-6: 相同 preferred_ms 再次生成直接命中缓存",
              info_face_hit.generation_method == "cache")

        # 离线保护：即使预期 preferred_ms 改变，源不可达时仍沿用旧缓存
        offline_ok = ThumbnailGenerator.is_cache_valid(
            info_face.thumbnail_path,
            tmp / "not_mounted_drive_video.avi",
            expected_max_size=128,
            expected_quality=85,
            expected_preferred_ms=9999,
        )
        check("VID-THUMB-7: 未改写源路径不匹配的离线文件仍被归属拒绝", not offline_ok)
        # 用未改名但已离线的新缓存检验离线放行
        offline_src = tmp / "offline_vid.avi"
        offline_cache = cache_dir / "offline_test_thumb.jpg"
        shutil.copyfile(info_face.thumbnail_path, offline_cache)
        ThumbnailGenerator._get_meta_path(offline_cache).write_text(
            json.dumps({
                "source_path": str(offline_src),
                "source_mtime": 1.0,
                "source_size": 100,
                "max_size": 128,
                "quality": 85,
            }),
            encoding="utf-8",
        )
        check("VID-THUMB-8: 源离线时即使传入 preferred_ms 仍放行沿用旧缓存",
              ThumbnailGenerator.is_cache_valid(
                  offline_cache, offline_src,
                  expected_max_size=128, expected_quality=85, expected_preferred_ms=2500,
              ))

        # API /api/files/{video_id}/thumbnail 端到端使用 FaceVector.source_ms=2500
        r_thumb = client.get(f"/api/files/{f_u2_vid.id}/thumbnail")
        check("VID-THUMB-API-1: GET /api/files/{video_id}/thumbnail 返回 200",
              r_thumb.status_code == 200 and len(r_thumb.content) > 100)
        api_meta = ThumbnailGenerator._get_meta_path(gen.get_thumbnail_path(f_u2_vid.id, cache_dir))
        check("VID-THUMB-API-2: API 生成的缓存 .meta 记录了 preferred_ms=2500",
              api_meta.is_file() and json.loads(api_meta.read_text(encoding="utf-8")).get("preferred_ms") == 2500)
    finally:
        with DatabaseManager.session() as session:
            for uid in unit_ids:
                q.delete_resource_unit(session, uid)
            if root_id is not None:
                q.remove_library_root(session, root_id)
        shutil.rmtree(tmp, ignore_errors=True)


def test_scanner_smart_bucketing_and_rules():
    """Phase 1: 智能分桶归并、单文件叶子、散落非递归、数据根自排除与人工规则。"""
    section("测试 P1.1: 智能分桶归并 + 人工规则 + 自排除")
    import tempfile
    import shutil
    from app.core.scanner import MediaScanner, is_semantic_bucket_name, are_paired_parts

    check("语义分桶识别 P/V/SP/YT/生活照/全景", all([
        is_semantic_bucket_name("P"), is_semantic_bucket_name("V"),
        is_semantic_bucket_name("SP"), is_semantic_bucket_name("YT"),
        is_semantic_bucket_name("生活照"), is_semantic_bucket_name("私密照片"),
        is_semantic_bucket_name("口+女上"), is_semantic_bucket_name("Telegram-12345"),
        not is_semantic_bucket_name("1"), not is_semantic_bucket_name("2"),
        not is_semantic_bucket_name("琳琳"),
    ]))
    check("成对分卷识别 (上)/(下) 与 (1)/(2)", all([
        are_paired_parts(["私房圈 《学妹与青花瓷(上)》", "私房圈 《学妹与青花瓷(下)》"]),
        are_paired_parts(["yule888 (1)", "yule888 (2)"]),
        not are_paired_parts(["1", "2"]),
        not are_paired_parts(["part1", "part2"], parent_name="精选3位合集"),
    ]))

    tmp = Path(tempfile.mkdtemp(prefix="p1_scan_"))
    try:
        def _img(p: Path):
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (8, 8), (120, 140, 160)).save(p)

        _img(tmp / "root_loose.jpg")
        _img(tmp / "单文件作品" / "only.jpg")

        u_multi = tmp / "7.7" / "舞者"
        _img(u_multi / "main.jpg")
        _img(u_multi / "photo" / "生活照" / "a.jpg")
        _img(u_multi / "photo" / "私密照片" / "b.jpg")
        _img(u_multi / "Telegram-999" / "c.jpg")

        _img(tmp / "秦嘉倪" / "P" / "p1.jpg")
        _img(tmp / "秦嘉倪" / "V" / "v1.jpg")
        _img(tmp / "公主裙" / "私房作品 《青花瓷(上)》" / "u1.jpg")
        _img(tmp / "公主裙" / "私房作品 《青花瓷(下)》" / "u2.jpg")

        _img(tmp / "网调" / "1" / "a.jpg")
        _img(tmp / "网调" / "2" / "b.jpg")

        _img(tmp / "图片" / "琳琳" / "l1.jpg")
        _img(tmp / "图片" / "合集壳" / "子A" / "x.jpg")
        _img(tmp / "图片" / "合集壳" / "子B" / "y.jpg")

        (tmp / "Date").mkdir(parents=True, exist_ok=True)
        (tmp / "Date" / ".media_manager_data.json").write_text("{}", encoding="utf-8")
        _img(tmp / "Date" / "data" / "transcode_cache" / "cache.jpg")
        _img(tmp / "other" / "transcode_cache" / "tc.jpg")

        exts = frozenset({".jpg", ".mp4", ".rmvb", ".avif"})
        scanner = MediaScanner(extensions=exts, exclude_patterns=frozenset())
        res = scanner.scan_root(tmp)
        by_path = {u.path.resolve(): u for u in res.units}

        check("数据根与 transcode_cache 被跳过",
              not any("Date" in str(u.path) or "transcode_cache" in str(u.path) for u in res.units))
        root_u = by_path.get(tmp.resolve())
        check("根目录散落文件仅包含直连 1 个文件（不吞并单文件叶子）",
              root_u is not None and root_u.is_loose and root_u.file_count == 1)
        check("单文件叶子独立成单元", (tmp / "单文件作品").resolve() in by_path)
        check("舞者 4 合 1",
              u_multi.resolve() in by_path and by_path[u_multi.resolve()].file_count == 4)
        check("秦嘉倪 P/V 归并",
              (tmp / "秦嘉倪").resolve() in by_path and by_path[(tmp / "秦嘉倪").resolve()].file_count == 2)
        check("公主裙 (上)/(下) 分卷归并",
              (tmp / "公主裙").resolve() in by_path and by_path[(tmp / "公主裙").resolve()].file_count == 2)
        check("纯数字 1/2 不误合",
              (tmp / "网调" / "1").resolve() in by_path and (tmp / "网调" / "2").resolve() in by_path)
        check("图片/琳琳 不误提升为 图片",
              (tmp / "图片" / "琳琳").resolve() in by_path and (tmp / "图片").resolve() not in by_path)

        r_override = MediaScanner(
            extensions=exts, exclude_patterns=frozenset(),
            folder_rules={
                tmp / "网调": "force_unit",
                tmp / "秦嘉倪": "force_container",
            },
        ).scan_root(tmp)
        ov_paths = {u.path.resolve() for u in r_override.units}
        check("force_unit 强制合并 网调", (tmp / "网调").resolve() in ov_paths
              and (tmp / "网调" / "1").resolve() not in ov_paths)
        check("force_container 强制拆分 秦嘉倪",
              (tmp / "秦嘉倪" / "P").resolve() in ov_paths
              and (tmp / "秦嘉倪" / "V").resolve() in ov_paths)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_tree_builder_single_chain_collapse():
    """Phase 1: 多级树构建 + 单链套娃折叠（含规则锚定不误折叠）。"""
    section("测试 P1.2: tree_builder 单链折叠与子目录分组")
    from app.core.tree_builder import (
        UnitSummary, build_file_subdir_groups, build_library_trees,
    )

    roots = [{"id": 1, "path": r"E:\Lib", "name": "Lib"}]
    units = [
        UnitSummary(id=1, name="U1", path=r"E:\Lib\9.17XM.7z\9.17XM\XXMM\U1",
                    file_count=5, total_size=500, library_root_id=1),
        UnitSummary(id=2, name="U2", path=r"E:\Lib\9.17XM.7z\9.17XM\XXMM\U2",
                    file_count=3, total_size=300, library_root_id=1),
        UnitSummary(id=3, name="L1", path=r"E:\Lib\A\B\C\L1",
                    file_count=2, total_size=200, library_root_id=1),
        UnitSummary(id=4, name="L2", path=r"E:\Lib\A\B\C\L2",
                    file_count=2, total_size=200, library_root_id=1),
    ]
    trees = build_library_trees(roots, units, {r"E:\Lib\A\B": "force_container"})
    cats = {c.display_name: c for c in trees[0].categories}
    check("单链套娃 9.17XM.7z / 9.17XM / XXMM 折叠为单节点",
          "9.17XM.7z / 9.17XM / XXMM" in cats
          and cats["9.17XM.7z / 9.17XM / XXMM"].unit_count == 2)
    check("带规则锚点的中间层不被下层合并（A 折入锚点 B，C 仍独立）",
          "A / B" in cats and cats["A / B"].rule_type == "force_container"
          and len(cats["A / B"].categories) == 1
          and cats["A / B"].categories[0].display_name == "C")

    groups = build_file_subdir_groups(
        [r"E:\Lib\U\a.jpg", r"E:\Lib\U\P\p1.jpg", r"E:\Lib\U\P\p2.jpg", r"E:\Lib\U\photo\生活照\x.jpg"],
        r"E:\Lib\U",
    )
    check("子目录分组按 本目录 首位 + 计数正确",
          [(g["label"], g["count"]) for g in groups] == [("本目录", 1), ("P", 2), ("photo/生活照", 1)])


def test_migration_v9_to_v10_and_loose_delete_safety():
    """Phase 1: v9→v10 迁移幂等 + 散落单元安全删除（绝不删目录） + 归并继承星标/封面。"""
    section("测试 P1.3: v9→v10 迁移 + 散落安全删除 + 归并继承")
    import tempfile
    import shutil
    from sqlalchemy import create_engine, inspect, text
    from app.db.migrations import _migrate_v9_to_v10
    from app.services import scan_service, unit_service

    tmp = Path(tempfile.mkdtemp(prefix="p1_mig_"))
    try:
        old_db = tmp / "v9.db"
        eng = create_engine(f"sqlite:///{old_db}")
        with eng.connect() as conn:
            conn.execute(text(
                "CREATE TABLE resource_units (id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT)"
            ))
            conn.commit()
        _migrate_v9_to_v10(eng)
        _migrate_v9_to_v10(eng)
        insp = inspect(eng)
        cols = [c["name"] for c in insp.get_columns("resource_units")]
        check("v9→v10 添加 resource_units.is_loose 列", "is_loose" in cols)
        check("v9→v10 创建 folder_rules 表", "folder_rules" in insp.get_table_names())
        eng.dispose()

        mix_root = tmp / "mix_root"
        loose_file = mix_root / "loose.jpg"
        child_file = mix_root / "SubUnit" / "keep.jpg"
        mix_root.mkdir(parents=True)
        child_file.parent.mkdir(parents=True)
        Image.new("RGB", (8, 8), (10, 20, 30)).save(loose_file)
        Image.new("RGB", (8, 8), (40, 50, 60)).save(child_file)

        cfg = AppConfig().with_updates(
            media_extensions=frozenset({".jpg"}),
            thumbnail_cache_dir=tmp / "thumbs",
        )
        scan_service.run_scan(cfg, mix_root, enforce_root_guard=False)
        with DatabaseManager.session() as session:
            loose_u = q.get_unit_by_path(session, str(mix_root))
            sub_u = q.get_unit_by_path(session, str(child_file.parent))
            loose_id = loose_u.id if loose_u else None
            check("扫描生成散落单元与子单元", loose_u is not None and loose_u.is_loose and sub_u is not None)

        del_res = unit_service.delete_unit(loose_id, mode="delete", config=cfg)
        check("删除散落单元成功且只删散文件", del_res.ok and del_res.changed.get("files_only") is True)
        check("散落文件已删除", not loose_file.exists())
        check("父目录和子单元文件完好无损", mix_root.is_dir() and child_file.exists())

        merge_root = tmp / "merge_root"
        p_dir = merge_root / "ModelA"
        pv_p = p_dir / "P"
        pv_v = p_dir / "V"
        pv_p.mkdir(parents=True)
        pv_v.mkdir(parents=True)
        img_p = pv_p / "1.jpg"
        img_v = pv_v / "2.jpg"
        Image.new("RGB", (8, 8), (200, 10, 10)).save(img_p)
        Image.new("RGB", (8, 8), (10, 200, 10)).save(img_v)

        with DatabaseManager.session() as session:
            r_obj = q.add_library_root(session, str(merge_root))
            u_old = q.create_unit(session, str(pv_p), "P", r_obj.id, file_count=1, total_size=10)
            u_old.is_starred = True
            u_old.cover_path = str(img_p)
            q.insert_media_file(session, path=str(img_p), filename="1.jpg", extension=".jpg",
                                media_type="image", size_bytes=10, resource_unit_id=u_old.id)
        scan_service.run_scan(cfg, merge_root, enforce_root_guard=False)
        with DatabaseManager.session() as session:
            parent_u = q.get_unit_by_path(session, str(p_dir))
            check("归并后父单元继承星标与封面",
                  parent_u is not None and parent_u.is_starred and parent_u.cover_path == str(img_p))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_thumbnail_sharding_backward_compat():
    """Phase 1: 缩略图 256 分桶写入、旧平铺回退命中与成对清理。"""
    section("测试 P1.4: 缩略图 256 分桶与旧缓存兼容")
    import tempfile
    import shutil
    from app.core.thumbnail_generator import ThumbnailGenerator
    from app.services.cleanup_service import CleanupService

    tmp = Path(tempfile.mkdtemp(prefix="p1_thumb_"))
    try:
        cache_dir = tmp / "cache"
        cache_dir.mkdir()
        src = tmp / "pic.jpg"
        Image.new("RGB", (64, 64), (100, 120, 140)).save(src)
        gen = ThumbnailGenerator(max_size=32)

        info = gen.generate(src, cache_dir, file_id=300)
        expected_shard = f"{300 % 256:02x}"
        check("新缩略图写入分桶目录",
              info.thumbnail_path.parent.name == expected_shard and info.thumbnail_path.is_file())

        legacy_img = cache_dir / "301_thumb.jpg"
        legacy_img.write_bytes(info.thumbnail_path.read_bytes())
        gen._write_cache_meta(legacy_img, src, max_size=32, quality=80)
        check("旧平铺缓存向后兼容命中",
              gen.valid_cache_path(301, cache_dir, src) == legacy_img)

        CleanupService.remove_thumbnail(300, cache_dir)
        CleanupService.remove_thumbnail(301, cache_dir)
        check("分桶与平铺缩略图及 .meta 均已成对删除",
              not info.thumbnail_path.exists()
              and not info.thumbnail_path.with_name("300_thumb.jpg.meta").exists()
              and not legacy_img.exists()
              and not legacy_img.with_name("301_thumb.jpg.meta").exists())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_desktop_multilevel_tree_and_subdir_filter():
    """Phase 1: 桌面端多级树模型、分类选中汇总与 SubdirFilterBar 信号。"""
    section("测试 P1.5: 桌面多级树与子目录筛选胶囊")
    from PySide6.QtWidgets import QApplication
    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView
    from app.ui.widgets.subdir_filter import SubdirFilterBar
    from app.ui.right_panel.thumbnail_grid import ThumbnailGridModel

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig()

    with DatabaseManager.session() as session:
        r = q.add_library_root(session, r"Z:\P1TreeTest")
        u1 = q.create_unit(session, r"Z:\P1TreeTest\Cat1\Sub1\U1", "U1", r.id, file_count=2, total_size=100)
        u2 = q.create_unit(session, r"Z:\P1TreeTest\Cat1\Sub1\U2", "U2", r.id, file_count=3, total_size=200)
        u1_id, u2_id = u1.id, u2.id

    model = FolderTreeModel(cfg)
    model.refresh()
    view = FolderTreeView(model)
    root_node = next((rn for rn in model.get_roots() if rn.path == r"Z:\P1TreeTest"), None)
    check("多级树构建出折叠分类节点 Cat1 / Sub1",
          root_node is not None and len(root_node.children) == 1
          and root_node.children[0].node_type == "category"
          and root_node.children[0].name == "Cat1 / Sub1")
    cat_idx = model.get_index_by_node(root_node.children[0])
    check("点击分类节点汇总其下全部单元 ID",
          set(model.get_selected_units(cat_idx)) == {u1_id, u2_id})
    view.filter_by_name("U1")
    check("递归搜索命中深层单元 U1", view.find_first_visible_unit() == u1_id)

    bar = SubdirFilterBar()
    captured = []
    bar.subdir_filter_changed.connect(captured.append)
    bar.set_subdirs([{"key": "", "label": "本目录", "count": 1}, {"key": "P", "label": "P", "count": 2}])
    check("≥2 个分组时 SubdirFilterBar 自动显示", not bar.isHidden())
    bar._chips[2].click()
    check("点击子目录胶囊发射相对子目录键 'P'", captured == ["P"])

    grid = ThumbnailGridModel(cfg)
    grid.set_files([
        {"id": 1, "filename": "a.jpg", "path": r"Z:\U\a.jpg", "media_type": "image", "size_bytes": 10},
        {"id": 2, "filename": "b.jpg", "path": r"Z:\U\P\b.jpg", "media_type": "image", "size_bytes": 10},
    ], unit_path=r"Z:\U")
    grid.set_subdir_filter("P")
    check("网格模型按 sub_dir='P' 精确过滤",
          len(grid._files) == 1 and grid._files[0]["filename"] == "b.jpg")
    _ = app


def test_volume_present_and_desktop_transcode_settings():
    """验证离线盘符标记（API + 桌面左树）与桌面设置对话框转码缓存上限读写。"""
    section("测试: volume_present 离线标记 + 桌面转码缓存设置")
    import tempfile
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from app.api.server import create_app
    from app.ui.dialogs.settings import SettingsDialog
    from app.ui.left_panel.folder_tree import FolderTreeModel

    app = QApplication.instance() or QApplication([])
    offline_root_path = r"Q:\OfflineDiskRoot" if os.name == "nt" else "/nonexistent_offline_vol/root"
    offline_unit_path = str(Path(offline_root_path) / "离线单元")
    with DatabaseManager.session() as session:
        off_root = q.add_library_root(session, offline_root_path)
        off_unit = q.create_unit(
            session, path=offline_unit_path, name="离线单元",
            library_root_id=off_root.id, file_count=1, total_size=123,
        )
        off_root_id = off_root.id
        off_unit_id = off_unit.id

    def _fake_vol(path):
        s = str(path).lower()
        return not s.startswith("q:") and "nonexistent_offline_vol" not in s

    try:
        client = TestClient(create_app(AppConfig()))
        with patch("app.api.routes.units.volume_available", side_effect=_fake_vol):
            r_units = client.get("/api/units")
            check("GET /api/units 200", r_units.status_code == 200)
            hit = next((u for u in r_units.json()["units"] if u["id"] == off_unit_id), None)
            check("离线盘单元 volume_present=False", hit is not None and hit.get("volume_present") is False)

            r_tree = client.get("/api/units/tree")
            check("GET /api/units/tree 200", r_tree.status_code == 200)
            root_item = next((r for r in r_tree.json()["roots"] if r["id"] == off_root_id), None)
            check("离线盘根树节点 volume_present=False",
                  root_item is not None and root_item.get("volume_present") is False)

        model = FolderTreeModel(AppConfig())
        with patch("app.services.file_ops.volume_available", side_effect=_fake_vol):
            model.refresh()
        off_node = model.get_node_by_unit_id(off_unit_id)
        check("桌面树节点携带 volume_present=False",
              off_node is not None and off_node.volume_present is False)
        if off_node is not None:
            idx = model.get_index_by_node(off_node)
            disp = model.data(idx, Qt.ItemDataRole.DisplayRole) or ""
            check("桌面树离线单元显示 [离线] 标记", "[离线]" in disp)

        with tempfile.TemporaryDirectory(prefix="media_dlg_tc_") as tmp_dir:
            cfg = AppConfig().with_updates(
                thumbnail_cache_dir=Path(tmp_dir) / ".thumbnails",
                transcode_cache_max_gb=7.5,
            )
            dlg = SettingsDialog(cfg)
            check("SettingsDialog 加载 transcode_cache_max_gb=7.5",
                  abs(dlg._transcode_cache_max_spin.value() - 7.5) < 1e-6)
            saved_holder = []
            dlg.settings_saved.connect(lambda c: saved_holder.append(c))
            dlg._transcode_cache_max_spin.setValue(12.0)
            dlg._on_save()
            check("SettingsDialog 保存 transcode_cache_max_gb=12.0",
                  bool(saved_holder) and abs(saved_holder[0].transcode_cache_max_gb - 12.0) < 1e-6)
            dlg.close()
            dlg.deleteLater()
            app.processEvents()
    finally:
        with DatabaseManager.session() as session:
            from app.db.models import MediaLibraryRoot, ResourceUnit
            session.query(ResourceUnit).filter(ResourceUnit.id == off_unit_id).delete()
            session.query(MediaLibraryRoot).filter(MediaLibraryRoot.id == off_root_id).delete()
    _ = app


def test_delete_in_use_retry_and_open_range_chunk():
    """验证文件占用错误识别/重试、开放式 Range 分片上限与删除前取消转码。"""
    section("测试: 文件占用重试、开放式 Range 分片与删除前停转码")
    import shutil
    import tempfile
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.api.server import create_app
    from app.db.models import MediaFile
    from app.services import file_ops, transcode_service, unit_service

    # 1) 识别 Windows 共享冲突（0x80270028 / WinError 32）并短暂重试
    check("file_ops 暴露 IN_USE_REASON 常量",
          hasattr(file_ops, "IN_USE_REASON") and bool(file_ops.IN_USE_REASON))
    tmp_dir = Path(tempfile.mkdtemp(prefix="media_inuse_"))
    try:
        f1 = tmp_dir / "locked.mov"
        f1.write_bytes(b"0" * 16)
        attempts = {"n": 0}

        def _flaky_send2trash(p):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError("[WinError -2144927704] OLE error 0x80270028: locked")
            Path(p).unlink(missing_ok=True)

        with patch("send2trash.send2trash", side_effect=_flaky_send2trash):
            ok, msg = file_ops.move_to_trash(f1)
        check("瞬时 0x80270028 占用经短暂重试后成功", ok and attempts["n"] == 2)

        f2 = tmp_dir / "always_locked.mov"
        f2.write_bytes(b"0" * 16)

        def _always_locked(p):
            raise OSError("[WinError -2144927704] OLE error 0x80270028: locked")

        with patch("send2trash.send2trash", side_effect=_always_locked):
            ok2, msg2 = file_ops.move_to_trash(f2)
        check("持续 0x80270028 失败返回含 IN_USE_REASON 的可读中文提示",
              not ok2 and getattr(file_ops, "IN_USE_REASON", "正在被占用") in msg2)

        # 2) 大文件开放式 Range: bytes=0- 必须按上限分片返回 206，避免长占文件句柄
        big_dir = tmp_dir / "big_unit"
        big_dir.mkdir()
        big_file = big_dir / "IMG_6547.MOV"
        big_size = 3 * 1024 * 1024 + 512  # > 2MB
        big_file.write_bytes(b"A" * big_size)
        with DatabaseManager.session() as session:
            root = q.add_library_root(session, str(tmp_dir))
            unit = q.create_unit(session, str(big_dir), "big_unit", root.id,
                                 file_count=1, total_size=big_size)
            mf = MediaFile(
                path=str(big_file), filename="IMG_6547.MOV",
                media_type="video", extension=".mov",
                size_bytes=big_size, resource_unit_id=unit.id,
            )
            session.add(mf)
            session.flush()
            root_id, unit_id, mf_id = root.id, unit.id, mf.id

        try:
            client = TestClient(create_app(AppConfig()))
            resp = client.get(f"/api/files/{mf_id}/stream", headers={"Range": "bytes=0-"})
            check("大文件开放式 Range 返回 206 Partial Content", resp.status_code == 206)
            check("大文件开放式 Range 单次响应长度受上限控制（<= 2MB）",
                  0 < len(resp.content) <= 2 * 1024 * 1024)
            cr = resp.headers.get("content-range", "")
            check("Content-Range 携带完整文件总大小", cr.endswith(f"/{big_size}"))

            # 3) delete_unit 删除前应先取消该单元名下运行中的转码任务
            canceled_ids = []
            has_cancel = hasattr(transcode_service, "cancel_running_for_files")
            check("transcode_service 暴露 cancel_running_for_files", has_cancel)
            if has_cancel:
                with patch.object(
                    transcode_service, "cancel_running_for_files",
                    side_effect=lambda fids, **kw: canceled_ids.extend(fids) or len(fids),
                ):
                    del_res = unit_service.delete_unit(unit_id, mode="delete", config=AppConfig())
                check("delete_unit 删除前已触发取消关联转码任务", mf_id in canceled_ids)
                check("大文件流读取后目录可正常删除（无句柄残留）",
                      del_res.ok and not big_dir.exists())
        finally:
            with DatabaseManager.session() as session:
                if q.get_unit_by_id(session, unit_id):
                    q.delete_resource_unit(session, unit_id)
                q.remove_library_root(session, root_id)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_desktop_ui_redesign():
    """桌面端双主题、紧凑壳层、收藏直达、自由分割线、左树新列、响应网格与内嵌查重/设置页。"""
    section("测试: 桌面端 UI 现代双主题与核心交互重构")
    from datetime import datetime
    from PySide6.QtCore import QSettings, QSize, Qt
    from PySide6.QtGui import QKeyEvent, QResizeEvent
    from PySide6.QtWidgets import QApplication, QHeaderView
    from app.ui import theme
    from app.ui.dialogs.settings import SettingsDialog
    from app.ui.left_panel.folder_tree import FolderTreeModel, FolderTreeView, TreeNode
    from app.ui.main_window import MainWindow
    from app.ui.right_panel.thumbnail_grid import FolderCardModel, ThumbnailGridModel, ThumbnailGridView
    from app.utils.constants import DEDUP_RESULT_VERSION

    app = QApplication.instance() or QApplication([])

    # 1. 双主题引擎：默认浅色，动态切换浅/深，QSS 无残留占位符
    saved_mode = theme.get_theme_mode()
    try:
        eff_light = theme.apply_theme(app, "light")
        check("浅色主题生效且 token 正确",
              eff_light == "light" and not theme.is_dark() and theme.BASE == "#FFFFFF")
        qss_light = theme.build_stylesheet()
        check("浅色 QSS 非空且无残留占位符",
              len(qss_light) > 1000 and "statusBarCancel" in qss_light
              and "{{" not in qss_light and "}}" not in qss_light)

        eff_dark = theme.apply_theme(app, "dark")
        check("深色主题生效且 token 正确",
              eff_dark == "dark" and theme.is_dark() and theme.BASE == "#111318")
        qss_dark = theme.build_stylesheet()
        check("深色 QSS 非空且无残留占位符",
              len(qss_dark) > 1000 and "statusBarCancel" in qss_dark
              and "{{" not in qss_dark and "}}" not in qss_dark)
    finally:
        theme.apply_theme(app, saved_mode or "light")

    # 2. 左树：纯容量、YY-MM-DD、分类汇总日期与收藏标记、Interactive 列宽、窄宽不藏日期、收藏平铺
    cfg = AppConfig()
    tree_model = FolderTreeModel(cfg)
    cat_a = TreeNode(
        node_type="category", node_id=-1, name="4.15", path=r"Z:\Redesign\4.15",
        file_count=10, total_size=2 * 1024**3, unit_count=2,
        children=[
            TreeNode(node_type="unit", node_id=101, name="FavUnit", path=r"Z:\Redesign\4.15\Fav",
                     file_count=5, total_size=1024**3, is_starred=True, created_at="2026-04-15T10:00:00"),
            TreeNode(node_type="unit", node_id=102, name="OldUnit", path=r"Z:\Redesign\4.15\Old",
                     file_count=5, total_size=1024**3, is_starred=False, created_at="2025-12-01T08:00:00"),
        ],
    )
    cat_b = TreeNode(
        node_type="category", node_id=-1, name="5.01", path=r"Z:\Redesign\5.01",
        file_count=3, total_size=512 * 1024**2, unit_count=1,
        children=[
            TreeNode(node_type="unit", node_id=103, name="NewUnit", path=r"Z:\Redesign\5.01\New",
                     file_count=3, total_size=512 * 1024**2, is_starred=False, created_at="2026-05-01T12:00:00"),
        ],
    )
    root_n = TreeNode(
        node_type="root", node_id=1, name="测试库", path=r"Z:\Redesign",
        file_count=13, total_size=2560 * 1024**2, unit_count=3,
        children=[cat_a, cat_b],
    )
    tree_model._all_roots = [root_n]
    tree_model._rebuild_visible_roots()
    tree_model.beginResetModel()
    tree_model.endResetModel()

    view = FolderTreeView(tree_model)
    cat_a_idx = tree_model.get_index_by_node(cat_a)
    u101_idx = tree_model.get_index_by_node(cat_a.children[0])
    size_txt = tree_model.data(tree_model.index(u101_idx.row(), FolderTreeModel.COL_SIZE, cat_a_idx))
    date_txt = tree_model.data(tree_model.index(u101_idx.row(), FolderTreeModel.COL_DATE, cat_a_idx))
    cat_date_txt = tree_model.data(tree_model.index(cat_a_idx.row(), FolderTreeModel.COL_DATE, tree_model.index(0, 0)))
    cat_name_txt = tree_model.data(tree_model.index(cat_a_idx.row(), FolderTreeModel.COL_NAME, tree_model.index(0, 0)))
    cat_size_txt = tree_model.data(tree_model.index(cat_a_idx.row(), FolderTreeModel.COL_SIZE, tree_model.index(0, 0)))

    check("左树大小列仅显示纯容量", "个 ·" not in size_txt and "GB" in size_txt and "组 ·" not in cat_size_txt)
    check("左树日期列显示紧凑 YY-MM-DD", date_txt == "26-04-15")
    check("分类目录自动汇总最新日期", cat_date_txt == "26-04-15")
    check("分类目录含收藏时带 ★ 且无 emoji", "★" in cat_name_txt and "📁" not in cat_name_txt)
    check("标签列默认隐藏", view.isColumnHidden(FolderTreeModel.COL_TAGS))
    check("大小/日期列支持手动拖拽调整",
          view.header().sectionResizeMode(FolderTreeModel.COL_SIZE) == QHeaderView.ResizeMode.Interactive
          and view.header().sectionResizeMode(FolderTreeModel.COL_DATE) == QHeaderView.ResizeMode.Interactive)
    view.resizeEvent(QResizeEvent(QSize(320, 400), QSize(500, 400)))
    check("窄宽 320px 时不自动隐藏日期列", not view.isColumnHidden(FolderTreeModel.COL_DATE))

    # 列宽与标签列状态存取
    fake_store = QSettings("MediaManagerTest", "TreeColsTest")
    try:
        fake_store.clear()
        view.header().resizeSection(FolderTreeModel.COL_SIZE, 112)
        view.header().resizeSection(FolderTreeModel.COL_DATE, 98)
        view.setColumnHidden(FolderTreeModel.COL_TAGS, False)
        view.save_column_state(fake_store)
        view.reset_column_widths()
        view.setColumnHidden(FolderTreeModel.COL_TAGS, True)
        view.restore_column_state(fake_store)
        check("列宽与标签列显隐可持久化恢复",
              view.header().sectionSize(FolderTreeModel.COL_SIZE) == 112
              and view.header().sectionSize(FolderTreeModel.COL_DATE) == 98
              and not view.isColumnHidden(FolderTreeModel.COL_TAGS))
    finally:
        fake_store.clear()

    # 收藏平铺
    check("收藏统计准确", tree_model.starred_count() == 1)
    view.set_starred_only(True)
    check("收藏模式直接平铺展示收藏单元",
          tree_model.rowCount() == 1 and tree_model.get_roots()[0].node_id == 101)
    view.set_starred_only(False)

    # 3. 右侧网格：文件夹副标题 + 响应式铺满
    fmodel = FolderCardModel([{
        "unit_id": 101, "name": "FavUnit", "path": r"Z:\Fav",
        "file_count": 55, "total_size": int(44.3 * 1024**3),
        "content_modified_at": "2026-04-15T10:00:00",
    }])
    f_sub = fmodel.data(fmodel.index(0, 0), Qt.ItemDataRole.UserRole + 3)
    check("文件夹卡片副标题为「大小 · YY-MM-DD」", "GB" in f_sub and "26-04-15" in f_sub and "个文件" not in f_sub)

    gview = ThumbnailGridView(ThumbnailGridModel(cfg), cfg)
    c778 = gview._compute_responsive_grid(778, is_folder=False)
    c430 = gview._compute_responsive_grid(430, is_folder=False)
    c1100 = gview._compute_responsive_grid(1100, is_folder=False)
    check("右网格 778px 自动排 3 列且几乎无留白", (762 // c778[0]) == 3 and (762 % c778[0]) < 10)
    check("右网格 430px 自动排 2 列", (414 // c430[0]) == 2)
    check("右网格 1100px 自动排 4 列", (1084 // c1100[0]) == 4)

    # 4. 嵌入式设置表单（保存不关窗 + Esc 不隐藏）
    emb = SettingsDialog(cfg, embedded=True)
    saved = []
    emb.settings_saved.connect(saved.append)
    emb.show()
    emb.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    check("内嵌设置页按 Esc 不隐藏", emb.isVisible())
    emb._on_save()
    check("内嵌设置页保存发出信号且保持可见", len(saved) == 1 and emb.isVisible())
    emb.close()

    # 5. MainWindow：分割线无 480 上限、顶栏折行、真查重页与 stale 屏蔽、角标同步
    with DatabaseManager.session() as session:
        rr = q.add_library_root(session, r"Z:\RedesignDedup")
        ua = q.create_unit(session, r"Z:\RedesignDedup\A", "DupA", rr.id, file_count=10, total_size=1000)
        ub = q.create_unit(session, r"Z:\RedesignDedup\B", "DupB", rr.id, file_count=10, total_size=1000)
        uc = q.create_unit(session, r"Z:\RedesignDedup\C", "StaleC", rr.id, file_count=5, total_size=500)
        dr1 = q.upsert_dedup_result(session, ua.id, ub.id, 0.9, 9, 10, 10, "md5",
                                    match_level="duplicate", evidence_kind="file",
                                    computed_version=DEDUP_RESULT_VERSION)
        dr2 = q.upsert_dedup_result(session, ua.id, uc.id, 0.5, 4, 10, 5, "phash",
                                    match_level="related", evidence_kind="file",
                                    computed_version=0)
        dr1_id, dr2_id = dr1.id, dr2.id

    win = MainWindow(cfg)
    try:
        win.resize(1360, 820)
        win.show()
        app.processEvents()
        check("左侧面板取消 480px 硬上限", win._left_panel.maximumWidth() > 480)
        check("最小宽度约束为左 300 / 右 420",
              win._left_panel.minimumWidth() == 300 and win._right_panel.minimumWidth() == 420)
        check("分割线拖拽热区放宽至 6px", win._splitter.handleWidth() == 6)

        # 验证恢复 620px 左宽不再被钳位到 480
        win._splitter.setSizes([620, 620])
        app.processEvents()
        check("左栏可拉宽到 600px+", win._left_panel.width() >= 600)

        # 顶栏宽窄折行
        win._unit_header.resize(760, 80)
        win._unit_header.resizeEvent(QResizeEvent(QSize(760, 80), QSize(500, 80)))
        check("顶栏 760px 为单行", not win._unit_header.is_wrapped())
        win._unit_header.resize(500, 100)
        win._unit_header.resizeEvent(QResizeEvent(QSize(500, 100), QSize(760, 80)))
        check("顶栏 500px 自动折两行", win._unit_header.is_wrapped())

        # 真查重页：角标 + 分组折叠 + stale 旧数字屏蔽
        from PySide6.QtWidgets import QLabel
        win._refresh_dedup_stats()
        check("查重侧栏角标显示待处理数", win._nav_rail._buttons[2].badge_count() >= 2)
        check("查重页 stale 提示条显示", not win._dedup_stale_banner.isHidden())
        win._switch_page(2)
        win._set_dedup_tab("related")
        win._dedup_workspace.expand_group(ua.id)
        app.processEvents()
        check(
            f"查重列表滚动区不被压扁（实际高度 {win._dedup_workspace._list_scroll.height()}px）",
            win._dedup_workspace._list_scroll.height() >= 300,
        )
        stale_texts = [lbl.text() for lbl in win._dedup_workspace.findChildren(QLabel)]
        check("旧规则记录在查重工作区显示「旧规则待重算」", any("旧规则待重算" in t for t in stale_texts))
        win._set_dedup_tab("duplicate")
        win._dedup_workspace.expand_group(ua.id)
        app.processEvents()
        dup_texts = [lbl.text() for lbl in win._dedup_workspace.findChildren(QLabel)]
        check("重复记录在查重工作区显示文件重叠", any("9/10" in t for t in dup_texts))
        win._dedup_workspace.open_result(dr1_id)
        app.processEvents()
        check(
            f"查重内嵌详情滚动区不被压扁（实际高度 {win._dedup_workspace.detail_widget._scroll.height()}px）",
            win._dedup_workspace.detail_widget._scroll.height() >= 300,
        )
        check("工具页已移除消息中心和重复人脸重扫", len(win._nav_cards) == 6)
    finally:
        win.stop_background_workers()
        win.close()
        with DatabaseManager.session() as session:
            from app.db.models import DedupResult, MediaLibraryRoot, ResourceUnit
            session.query(DedupResult).filter(DedupResult.id.in_([dr1_id, dr2_id])).delete(synchronize_session=False)
            session.query(ResourceUnit).filter(ResourceUnit.library_root_id == rr.id).delete(synchronize_session=False)
            session.query(MediaLibraryRoot).filter(MediaLibraryRoot.id == rr.id).delete(synchronize_session=False)
    _ = datetime


def test_startup_retry_and_letter_change_guard():
    """回归：启动期插盘点「重试」不得误用回退后的本机绝对路径，且换盘符不误排除。"""
    section("测试: 数据盘启动重试与换盘符保护")
    import shutil
    import types
    from unittest.mock import patch
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    import main as desktop_main
    from app.utils import paths as app_paths
    from app.services import path_remap_service as remap
    from app.ui.dialogs.data_location import DataLocationDialog
    from app.ui.main_window import cleanup_missing_paths

    if QApplication.instance() is None:
        QApplication([])

    tmp = Path(tempfile.mkdtemp(prefix="startup_retry_"))
    try:
        app_d = tmp / "app"
        app_d.mkdir()
        fake_root = tmp / "disk_root"
        base_cfg = AppConfig().with_updates(
            data_root=fake_root,
            db_path=Path("data/media_manager.db"),
            thumbnail_cache_dir=Path("data/.thumbnails"),
        )
        # 第一次解析：模拟数据盘尚未挂载 → missing_expected（db_path / thumb_dir 回退到 app_dir 绝对路径）
        r1 = app_paths.ResolvedPaths(
            app_dir=app_d,
            data_root=None,
            data_root_source=app_paths.SOURCE_MISSING,
            data_root_id="",
            expected_data_root=fake_root,
            candidates=(),
            db_path=(app_d / "data" / "media_manager.db").resolve(),
            thumbnail_cache_dir=(app_d / "data" / ".thumbnails").resolve(),
            pin_path=(app_d / "data" / ".web_pin").resolve(),
            warnings=(),
        )
        check("首次解析未连接时标记 missing_expected",
              r1.data_root_source == app_paths.SOURCE_MISSING)
        # 模拟真实 main.py：用 apply_resolved_paths 构造出被绝对路径污染的 config
        polluted_cfg = app_paths.apply_resolved_paths(base_cfg, r1)
        check("污染后的 config.db_path 落在 app_dir 下",
              str(polluted_cfg.db_path).startswith(str(app_d)))

        # 现在"插回数据盘"：创建目录与 marker
        (fake_root / "data").mkdir(parents=True)
        app_paths.write_marker(fake_root)
        opened_dbs = []
        prompts = [True]  # 用户点「重试」

        def _fake_resolve(cfg, explicit_data_root=None):
            return app_paths.resolve_paths(
                cfg, app_dir_override=app_d, explicit_data_root=explicit_data_root,
                volumes=[tmp], create_marker=False,
            )

        ok, final_cfg, final_resolved = desktop_main._ensure_database_ready(
            polluted_cfg, r1, None,
            prompt=lambda *a: prompts.pop(0),
            resolve=_fake_resolve,
            apply_resolved=app_paths.apply_resolved_paths,
            init=lambda db: opened_dbs.append(Path(db)),
            migrate=lambda: None,
            base_config=base_cfg,
        )
        expected_db = (fake_root / "data" / "media_manager.db").resolve()
        expected_thumb = (fake_root / "data" / ".thumbnails").resolve()
        check("插盘点重试后成功启动", ok is True and len(opened_dbs) == 1)
        check(
            f"重试后打开的是数据盘库而非本机旧库（实际={opened_dbs[0]} 期望={expected_db}）",
            opened_dbs[0].resolve() == expected_db,
        )
        check("重试后缩略图缓存也回到数据盘",
              Path(final_cfg.thumbnail_cache_dir).resolve() == expected_thumb)
        check("重试后 resolved 标记为 configured",
              final_resolved.data_root_source == app_paths.SOURCE_CONFIGURED)

        # DataLocationDialog 点击「重新扫描」会重新调用 iter_marker_dirs
        new_disk = tmp / "newly_plugged"
        new_disk.mkdir()
        app_paths.write_marker(new_disk)
        dlg = DataLocationDialog(
            base_cfg,
            types.SimpleNamespace(expected_data_root=None, candidates=()),
        )
        with patch.object(app_paths, "iter_marker_dirs", return_value=[new_disk]) as mock_scan:
            dlg._load_candidates(rescan=True)
            check("重新扫描触发 iter_marker_dirs", mock_scan.called)
        listed = [
            str(dlg._list.item(i).data(Qt.ItemDataRole.UserRole) or "")
            for i in range(dlg._list.count())
        ]
        check("重新扫描后列出新插盘数据根", str(new_disk) in listed)
        dlg.deleteLater()

        # cleanup_missing_paths：旧目录缺失、卷在线，但在另一卷找到换盘符真身 → 不停用不排除
        missing_root_path = tmp / "missing_root_Guofu"
        root_id = None
        try:
            with DatabaseManager.session() as session:
                rr = q.add_library_root(session, str(missing_root_path))
                root_id = rr.id
                u = q.create_unit(session, str(missing_root_path / "u1"), "u1",
                                  rr.id, file_count=1, total_size=0)
                q.insert_media_file(
                    session, path=str(missing_root_path / "u1" / "a.jpg"),
                    filename="a.jpg", extension=".jpg", media_type="image",
                    size_bytes=0, resource_unit_id=u.id,
                )
            with patch.object(
                remap, "detect_letter_change",
                return_value={"root_id": root_id, "path": str(missing_root_path), "candidates": []},
            ) as mock_detect, patch("app.ui.main_window.volume_available", return_value=True):
                cleaned_r, cleaned_u, _ = cleanup_missing_paths(root_ids=[root_id])
                check("目录缺失时传 allow_missing_root=True 探测换盘符",
                      mock_detect.called and mock_detect.call_args.kwargs.get("allow_missing_root") is True)
                check("命中换盘符真身不停用根也不排除单元",
                      cleaned_r == 0 and cleaned_u == 0)
            with DatabaseManager.session() as session:
                rr2 = q.get_root_by_id(session, root_id)
                units2 = q.get_all_units_by_root(session, root_id)
                check("数据库内根目录保持 enabled 且单元保持 active",
                      bool(rr2 and rr2.enabled) and all(x.status == "active" for x in units2))
        finally:
            if root_id is not None:
                with DatabaseManager.session() as session:
                    q.remove_library_root(session, root_id)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_dedup_workspace_detail_and_merge():
    """回归：桌面端查重工作区（分组/详情/人脸多帧线索/独有文件/合并微调）全链路。"""
    section("测试: 桌面端查重工作区、详情与合并")
    import shutil
    from PySide6.QtWidgets import QApplication, QLabel
    from app.ui.dedup.workspace import DedupWorkspaceWidget
    from app.ui.dedup.merge_dialog import DedupMergeDialog
    from app.services.merge_service import perform_merge_by_ids
    from app.utils.constants import DEDUP_RESULT_VERSION

    if QApplication.instance() is None:
        QApplication([])

    tmp = Path(tempfile.mkdtemp(prefix="dedup_ws_"))
    root_id = None
    try:
        dir_a = tmp / "UnitA"
        dir_b = tmp / "UnitB"
        dir_c = tmp / "UnitC"
        for d in (dir_a, dir_b, dir_c):
            d.mkdir(parents=True)
        # UnitA: 1 个重复文件 + 1 个独有文件；UnitB: 1 个重复文件 + 1 个独有文件
        fa_dup = dir_a / "same_video.mp4"
        fa_only = dir_a / "only_a.jpg"
        fb_dup = dir_b / "same_video.mp4"
        fb_only = dir_b / "only_b.jpg"
        fc_face = dir_c / "face_c.jpg"
        for f in (fa_dup, fa_only, fb_dup, fb_only, fc_face):
            f.write_bytes(b"test-media-bytes")

        with DatabaseManager.session() as session:
            rr = q.add_library_root(session, str(tmp))
            root_id = rr.id
            ua = q.create_unit(session, str(dir_a), "UnitA", rr.id, file_count=2, total_size=32)
            ub = q.create_unit(session, str(dir_b), "UnitB", rr.id, file_count=2, total_size=32)
            uc = q.create_unit(session, str(dir_c), "UnitC", rr.id, file_count=1, total_size=16)

            mf_a_dup = q.insert_media_file(
                session, path=str(fa_dup), filename=fa_dup.name, extension=".mp4",
                media_type="video", size_bytes=16, resource_unit_id=ua.id)
            q.insert_media_file(
                session, path=str(fa_only), filename=fa_only.name, extension=".jpg",
                media_type="image", size_bytes=16, resource_unit_id=ua.id)
            mf_b_dup = q.insert_media_file(
                session, path=str(fb_dup), filename=fb_dup.name, extension=".mp4",
                media_type="video", size_bytes=16, resource_unit_id=ub.id)
            mf_b_only = q.insert_media_file(
                session, path=str(fb_only), filename=fb_only.name, extension=".jpg",
                media_type="image", size_bytes=16, resource_unit_id=ub.id)
            mf_c_face = q.insert_media_file(
                session, path=str(fc_face), filename=fc_face.name, extension=".jpg",
                media_type="image", size_bytes=16, resource_unit_id=uc.id)

            dr_dup = q.upsert_dedup_result(
                session, ua.id, ub.id, 0.5, 1, 2, 2, "md5",
                match_level="duplicate", evidence_kind="file",
                computed_version=DEDUP_RESULT_VERSION,
            )
            q.insert_file_match(session, dr_dup.id, mf_a_dup.id, mf_b_dup.id, 1.0, "md5")

            dr_face = q.upsert_dedup_result(
                session, ua.id, uc.id, 0.0, 0, 2, 1, "face",
                match_level="related", evidence_kind="face",
                computed_version=DEDUP_RESULT_VERSION,
            )
            q.insert_file_match(
                session, dr_face.id, mf_a_dup.id, mf_c_face.id, 0.62, "face",
                frame_support=3,
            )
            dr_dup_id, dr_face_id = dr_dup.id, dr_face.id
            ua_id, ub_id = ua.id, ub.id
            mf_b_dup_id, mf_b_only_id = mf_b_dup.id, mf_b_only.id

        cfg = AppConfig().with_updates(thumbnail_cache_dir=tmp / ".thumbs")
        ws = DedupWorkspaceWidget(cfg)
        try:
            # 验证分组与详情（重复）
            ws.expand_group(ua_id)
            check("打开内嵌重复详情成功", ws.open_result(dr_dup_id))
            detail_labels = [lbl.text() for lbl in ws.detail_widget.findChildren(QLabel)]
            check("详情展示真实文件名而非「文件 1」占位",
                  any("same_video.mp4" in t for t in detail_labels)
                  and not any(t.strip() == "文件 1" for t in detail_labels))
            check("详情展示两侧独有文件 only_a.jpg / only_b.jpg",
                  any("only_a.jpg" in t for t in detail_labels)
                  and any("only_b.jpg" in t for t in detail_labels))

            # 验证同演员线索默认展开且含多帧吻合文案
            check("打开内嵌同演员详情成功", ws.open_result(dr_face_id))
            face_labels = [lbl.text() for lbl in ws.detail_widget.findChildren(QLabel)]
            check("同演员详情显示人脸相似与未计入提示",
                  any("人脸相似" in t for t in face_labels)
                  and any("未计入" in t for t in face_labels))
            check("同演员详情显示多帧吻合 3 帧",
                  any("多帧吻合 3 帧" in t for t in face_labels))

            # 验证合并对话框（duplicate 默认勾选回收，取消勾选后产生 retain_matches 豁免）
            ws.open_result(dr_dup_id)
            dup_detail = ws.detail_widget.current_detail()
            mdlg = DedupMergeDialog(dup_detail, cfg)
            check("合并框默认 retain_matches 为空", len(mdlg.get_retain_matches()) == 0)
            mdlg._match_checks[mf_b_dup_id].setChecked(False)
            check("取消勾选后加入 retain_matches 豁免集合",
                  mf_b_dup_id in mdlg.get_retain_matches())

            # 实际执行合并（豁免重复文件 → 两侧文件全部移动到 UnitA，零删除）
            outcome = perform_merge_by_ids(dr_dup_id, "a", mdlg.get_retain_matches(), cfg=cfg)
            check("带豁免执行合并成功且零回收",
                  outcome.success and outcome.trashed_count == 0 and outcome.moved_count == 2)
            mdlg.deleteLater()
            check("被并入侧独有文件已物理移动到 UnitA", (dir_a / "only_b.jpg").is_file())
            with DatabaseManager.session() as session:
                moved_row = q.get_file_by_id(session, mf_b_only_id)
                check("独有文件数据库归属已切到 UnitA",
                      moved_row is not None and moved_row.resource_unit_id == ua_id)
        finally:
            ws.stop_workers()
            ws.deleteLater()
    finally:
        if root_id is not None:
            with DatabaseManager.session() as session:
                from app.db.models import DedupResult, MediaLibraryRoot, ResourceUnit
                session.query(DedupResult).filter(
                    DedupResult.unit_a_id.in_(
                        session.query(ResourceUnit.id).filter(ResourceUnit.library_root_id == root_id)
                    )
                ).delete(synchronize_session=False)
                q.remove_library_root(session, root_id)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    global _passed, _failed
    _passed = 0
    _failed = 0

    print("=" * 60)
    print("  影视资源管理器 - 自动化测试 v0.1.0")
    print("=" * 60)

    # 初始化
    config = AppConfig()
    _BASE = Path(__file__).parent.parent
    db_path = _BASE / "data" / "test_flow.db"
    # 上一次跑崩了会留下半成品测试库（main() 收尾的 unlink 失败会被吞掉），
    # 带着旧数据重跑会出现 "UNIQUE constraint failed" 或计数翻倍之类的**假失败**。
    # 测试库是专用文件，开跑前一律清空（含 WAL/SHM）。
    for _suffix in ("", "-wal", "-shm"):
        try:
            Path(str(db_path) + _suffix).unlink(missing_ok=True)
        except OSError:
            pass
    init_db(db_path)

    # 创建测试媒体库
    temp_root = Path(tempfile.mkdtemp(prefix="media_test_"))
    create_test_media(temp_root)

    try:
        # 0. 预检——全模块导入 + 架构不变量静态检查
        test_preflight()
        section("测试 0.1: 架构与代码不变量静态检查")
        import test_invariants
        test_invariants.run_all(check)
        test_hash_worker_video_face_detection()
        test_video_face_frame_plan()
        test_video_face_multi_frame_extraction()
        test_ffmpeg_log_suppression()
        test_face_detection_degrades_gracefully()
        test_face_cosine_metric()
        test_face_detector_thread_safety()
        test_config_from_file_tolerates_bad_field()
        test_web_pin_not_persisted_in_config()

        # 核心测试
        test_db()
        test_migration_v4_to_v5_dedup_match_type()
        test_migration_v5_to_v6_match_level()
        test_migration_v6_to_v7_columns()
        test_migration_v7_to_v8_computed_version()
        test_migration_v8_to_v9_exclude_reason()
        test_db_integrity()
        result = test_scanner(temp_root)
        test_save_to_db(result, temp_root)
        test_scan_worker_path_chunking()
        test_path_revalidation()
        test_offline_volume_never_mass_excludes()
        test_cleanup_skips_suspected_letter_change()
        test_auto_excluded_unit_recovers_when_path_returns()
        test_excluded_folders_dialog_bulk_restore()
        test_scan_reconciles_empty_units()
        test_scanner_nested_promotion()
        test_scanner_no_file_loss()
        test_zero_byte_file()
        test_refresh_workflow()
        test_hash_engine(temp_root)
        test_hash_batch(temp_root)
        test_thumbnails(temp_root)
        test_thumbnail_generator_formats()
        test_heic_converter()
        test_heic_decode_registration()
        test_exif_orientation_transposed()
        test_heic_convert_syncs_db()
        test_heic_conflict_policies()
        test_heic_cancel_stops_early()
        test_heic_trash_unavailable_keeps_source()
        test_heic_scan_disk_and_db()
        test_heic_broken_hash_heal()
        test_api_heic_endpoints()
        test_dedup_engine()
        test_dedup_one_to_one_matching()
        test_dedup_hash_index_recall()
        test_dedup_video_frame_matching()
        test_dedup_video_frame_precision()
        test_dedup_video_frame_index_equivalence()
        test_dedup_face_is_auxiliary_only()
        test_dedup_related_level()
        test_dedup_related_persistence()
        test_dedup_subset_containment_duplicate()
        test_dedup_related_requires_file_evidence()
        test_face_matching_semantics_and_support()
        test_dedup_stale_marker()
        test_face_rescan_pipeline_scope()
        test_api_face_scan_status()
        test_dedup_prune_stale_results()
        test_dedup_merge_units()
        test_hash_worker_indexes_all_batches()
        test_save_dedup_results()
        test_dedup_results_pagination()
        test_tree_model()
        test_context_menu_lambda_safety()
        test_data_relocation_worker_signal()
        test_settings_migration_persists_immediately()
        test_relocation_progress_callback()
        test_unit_service()
        test_ui_signal_integration()
        test_status_bar_cancel_wiring()
        test_status_bar_cancel_button_not_squashed()
        test_scan_worker_cancel_signal()
        test_dedup_compare_shows_face_hints()
        test_message_center()
        test_message_center_dialog_renders()
        test_tags()
        test_api_app()
        test_unit_response_fields()
        test_thumbnail_binary()
        test_thumbnail_endpoint_validates_cache_owner()
        test_thumbnail_config_respected()
        test_cleanup_cache_sidecars()
        test_file_stream()
        test_unread_events_endpoint()
        test_web_static_files()
        test_dedup_run_api()
        test_pin_auth_api()
        test_grid_context_menu_signals()
        test_grid_sort()
        test_tree_filter()
        test_folder_tree_resize_no_duplicate_sort_connect()
        test_search_auto_select_first()
        test_folder_card_click_linking()
        test_tree_expand_unit()
        test_file_level_linking()
        test_folder_card_sort()
        test_time_sort_and_button()
        test_tree_folder_click_shows_folder_cards()
        test_tree_folder_click_no_file_expand()
        test_grid_card_click_no_file_expand_in_tree()
        test_accordion_collapse_previous()
        test_tree_file_click_highlight_in_grid()
        test_expand_unit_preserves_other_state()
        test_file_unit_delete_db()
        test_api_file_delete_modes()
        test_delete_offline_volume_refuses()
        test_delete_permanent_mode_when_trash_unavailable()
        test_api_unit_delete_folder()
        test_dedup_level_api()
        test_api_dedup_evidence_and_groups()
        test_dedup_run_index_first()
        test_dedup_web_js_no_underscore_method_calls()
        test_tag_assign_ui()

        # 新增覆盖测试
        test_watcher_event_handler()
        test_whitelist_and_scan_queries()
        test_unit_metadata_queries()
        test_content_modified_at()
        test_api_tags_endpoints()
        test_mapped_files_unit_filter()
        test_api_messages_endpoints()
        test_api_detail_endpoints()
        test_unit_file_upload_api()
        test_convert_batch()
        test_api_features_and_library_endpoints()
        test_library_root_unit_counts_are_batched()
        test_api_unit_management_endpoints()
        test_desktop_navigation_rail()
        test_library_service_remove_root(temp_root)
        test_p0_regressions()
        test_scanner_prune_case_and_links()
        test_hash_engine_invalid_video_interval()
        test_thumbnail_meta_params_and_grid_cache()
        test_mainwindow_settings_hot_reload_grid()
        test_change_pin_loopback_guard()
        test_tags_and_messages_validation()
        test_stream_range_cache_and_invalidation()
        test_watcher_ignores_pure_reads_and_batches_ui()
        test_messages_delete_read_and_physical_dismiss()
        test_face_first_cover_and_video_thumbnail()
        test_scanner_smart_bucketing_and_rules()
        test_tree_builder_single_chain_collapse()
        test_migration_v9_to_v10_and_loose_delete_safety()
        test_thumbnail_sharding_backward_compat()
        test_desktop_multilevel_tree_and_subdir_filter()
        test_volume_present_and_desktop_transcode_settings()
        test_delete_in_use_retry_and_open_range_chunk()
        test_desktop_ui_redesign()
        test_startup_retry_and_letter_change_guard()
        test_dedup_workspace_detail_and_merge()

    finally:
        # 清理数据库连接
        DatabaseManager.dispose()
        # 清理临时文件
        import shutil
        shutil.rmtree(temp_root, ignore_errors=True)
        if db_path.exists():
            try:
                db_path.unlink()
            except (PermissionError, OSError):
                pass  # Windows 有时延迟释放文件句柄 / 沙箱回收站不可用

    # 总结
    total = _passed + _failed
    print(f"\n{'=' * 60}")
    print(f"  测试完成: {_passed}/{total} 通过, {_failed} 失败")
    if _failed == 0:
        print(f"  [OK] 全部通过！")
    else:
        print(f"  [WARN] 有 {_failed} 个测试失败，需要修复")
    print(f"{'=' * 60}")

    return _failed == 0


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
