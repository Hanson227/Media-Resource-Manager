# -*- coding: utf-8 -*-
"""
缩略图生成器 —— 为图片和视频生成缩略图，支持本地缓存。

图片缩略图：Pillow 等比缩放
视频缩略图：OpenCV 提取首帧或中段帧
缓存：cache_dir 参数即缩略图最终存放目录（平铺，如 data/.thumbnails 或 <单元>/.thumbnails）
"""

import hashlib
import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageFile, ImageOps

# 允许 Pillow 加载截断/损坏的 JPEG 图片（与 Qt QPixmap 行为一致）
ImageFile.LOAD_TRUNCATED_IMAGES = True

from app.core.exceptions import ThumbnailGenerationError, UnsupportedFormatError
from app.utils.constants import THUMBNAIL_FILENAME_TEMPLATE
from app.utils.image_helpers import VideoCapture_unicode, convert_to_rgb
from app.utils.media_types import (
    is_image_extension, is_raw_extension, is_video_extension,
)

logger = logging.getLogger(__name__)

# 同一缩略图可能被 GUI 网格、Web 网格、预览页并发请求。旧实现直接写最终路径：
# 两个请求同时生成时，一个可能读到另一个刚写了一半的 jpg（Pillow 报 "image file
# is truncated"），或后写者覆盖前者。这里按 file_id 分片加锁，并把写盘改成
# 「写临时文件 → os.replace 原子替换」，任何时刻最终路径只会是完整文件。
_GEN_LOCKS = [threading.Lock() for _ in range(16)]


def _gen_lock(key: int) -> threading.Lock:
    return _GEN_LOCKS[abs(int(key)) % len(_GEN_LOCKS)]


@dataclass(frozen=True)
class ThumbnailInfo:
    """缩略图生成结果。"""

    source_path: Path
    """原始文件路径。"""

    thumbnail_path: Path
    """生成的缩略图文件路径。"""

    width: int
    """缩略图宽度（像素）。"""

    height: int
    """缩略图高度（像素）。"""

    generation_method: str
    """生成方式：'pillow' / 'opencv_first' / 'opencv_mid'。"""


class ThumbnailGenerator:
    """缩略图生成器，支持磁盘缓存。

    图片：使用 Pillow 等比缩放，保持长宽比
    视频：使用 OpenCV 提取首帧或中点帧

    缓存规则（约定：cache_dir 即缩略图最终存放目录，不再追加子目录）：
    - 集中缓存：cache_dir = config.thumbnail_cache_dir（如 data/.thumbnails）
    - 单元级缓存：cache_dir = <资源单元路径>/.thumbnails
    - 文件命名格式：{file_id}_thumb.{format}，元数据 sidecar 为同文件名 + ".meta"
    - 生成前检查缓存 + 源文件 mtime/size，命中则跳过
    """

    def __init__(
        self,
        max_size: int = 256,
        format: str = "jpg",
        quality: int = 80,
    ) -> None:
        """初始化缩略图生成器。

        参数:
            max_size: 缩略图最大边长（像素）。
            format: 输出格式（jpg/png）。
            quality: JPEG 质量（1-100）。
        """
        self._max_size = max_size
        self._format = format
        self._quality = quality
        self._cv2 = None  # 延迟加载

    @property
    def _cv(self):
        """延迟加载 OpenCV。"""
        if self._cv2 is None:
            try:
                import cv2
                self._cv2 = cv2
            except ImportError:
                logger.warning("OpenCV 未安装，视频缩略图功能不可用")
                self._cv2 = False
        return self._cv2

    @staticmethod
    def shard_subdir(file_id: int) -> str:
        """按 file_id 返回 256 分桶子目录名（'00'..'ff'），防止单目录文件数膨胀。"""
        return f"{abs(int(file_id)) % 256:02x}"

    def get_legacy_thumbnail_path(self, file_id: int, cache_dir: Path) -> Path:
        """返回旧版平铺缩略图路径（仅用于向后兼容读取与成对清理）。"""
        return cache_dir / THUMBNAIL_FILENAME_TEMPLATE.format(file_id=file_id, fmt=self._format)

    def get_thumbnail_path(self, file_id: int, cache_dir: Path) -> Path:
        """根据文件 ID 计算分桶后的缩略图缓存路径（cache_dir/{shard}/{file_id}_thumb.{fmt}）。"""
        return (
            cache_dir
            / self.shard_subdir(file_id)
            / THUMBNAIL_FILENAME_TEMPLATE.format(file_id=file_id, fmt=self._format)
        )

    def exists(self, file_id: int, cache_dir: Path) -> bool:
        """检查缩略图缓存是否已存在（优先分桶路径，回退旧平铺路径）。

        注意：只能回答"有没有"，不能回答"是不是这个文件的"。缓存以 file_id
        命名而 file_id 会被复用（重置数据库、删除最大 id 后重扫），要判断归属
        请用 `valid_cache_path()` / `is_cache_valid()`。
        """
        return (
            self.get_thumbnail_path(file_id, cache_dir).is_file()
            or self.get_legacy_thumbnail_path(file_id, cache_dir).is_file()
        )

    @staticmethod
    def _normalize_preferred_ms(preferred_ms: Optional[int]) -> Optional[int]:
        """规范化视频人脸首选帧毫秒数，无效或负数返回 None。"""
        if preferred_ms is None:
            return None
        try:
            val = int(preferred_ms)
        except (TypeError, ValueError):
            return None
        return val if val >= 0 else None

    def valid_cache_path(self, file_id: int, cache_dir: Path,
                         source_path: Optional[Path],
                         preferred_ms: Optional[int] = None) -> Optional[Path]:
        """返回可安全用于该源文件的缓存路径；缓存缺失/不属于该文件时返回 None。

        参数:
            file_id: 文件 ID（缓存文件名的一部分）。
            cache_dir: 缓存目录。
            source_path: 源文件路径；None 表示无法校验归属 → 一律视为未命中。
            preferred_ms: 视频期望截取的人脸帧毫秒（None 表示不校验该字段）。
        """
        if source_path is None:
            return None
        norm_pref = self._normalize_preferred_ms(preferred_ms)
        for path in (
            self.get_thumbnail_path(file_id, cache_dir),
            self.get_legacy_thumbnail_path(file_id, cache_dir),
        ):
            if path.is_file() and self.is_cache_valid(
                path, source_path,
                expected_max_size=self._max_size,
                expected_quality=self._quality,
                expected_preferred_ms=norm_pref,
            ):
                return path
        return None

    def generate(self, source_path: Path, cache_dir: Path,
                 file_id: Optional[int] = None,
                 preferred_ms: Optional[int] = None) -> ThumbnailInfo:
        """为单个文件生成缩略图。

        参数:
            source_path: 原始媒体文件路径。
            cache_dir: 缓存目录（通常为资源单元路径）。
            file_id: 文件 ID，用于缓存文件名（若不提供则从路径生成）。
            preferred_ms: 视频优先截取的人脸帧时间位置（毫秒，仅对视频生效）。

        返回:
            ThumbnailInfo: 缩略图信息。
        """
        if not source_path.is_file():
            raise ThumbnailGenerationError(str(source_path), "文件不存在")

        # 确定缓存路径
        if file_id is None:
            # 使用 MD5 摘要代替 hash()，避免 PYTHONHASHSEED 随机化导致跨进程不稳定
            file_id = int.from_bytes(
                hashlib.md5(str(source_path).encode("utf-8")).digest()[:8],
                byteorder="big", signed=True,
            )
        cache_path = self.get_thumbnail_path(file_id, cache_dir)

        # 确保缓存目录存在
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        ext = source_path.suffix.lower()
        is_video = is_video_extension(ext) and not is_raw_extension(ext) and not is_image_extension(ext)
        video_pref_ms = self._normalize_preferred_ms(preferred_ms) if is_video else None

        with _gen_lock(file_id):
            # 检查缓存（同时校验源文件匹配）—— 锁内再查一次，避免并发重复生成
            if cache_path.is_file() and self.is_cache_valid(
                cache_path, source_path,
                expected_max_size=self._max_size,
                expected_quality=self._quality,
                expected_preferred_ms=video_pref_ms,
            ):
                try:
                    with Image.open(cache_path) as im:
                        w, h = im.size
                    return ThumbnailInfo(
                        source_path=source_path,
                        thumbnail_path=cache_path,
                        width=w, height=h,
                        generation_method="cache",
                    )
                except Exception:
                    pass  # 缓存损坏，重新生成

            # 先写同目录临时文件，成功后再原子替换；中途失败不会留下半张图
            tmp_path = cache_path.with_name(cache_path.name + ".tmp")
            try:
                # 扩展名判定统一走 utils.media_types（单一事实源），
                # 否则 .m2ts/.rmvb/.vob/.ogv/.asf 等会被误判为不支持
                if is_raw_extension(ext):
                    w, h = self._generate_raw_thumb(source_path, tmp_path)
                    method = "rawpy"
                elif is_image_extension(ext):
                    w, h = self._generate_image_thumb(source_path, tmp_path)
                    method = "pillow"
                elif is_video_extension(ext):
                    w, h, method = self._generate_video_thumb(
                        source_path, tmp_path, preferred_ms=video_pref_ms,
                    )
                else:
                    raise UnsupportedFormatError(str(source_path), "无法生成缩略图")
                os.replace(tmp_path, cache_path)
            finally:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass

            # 缓存元数据写入（生成后才写，确保sidecar与缩略图一致）
            try:
                self._write_cache_meta(
                    cache_path, source_path,
                    max_size=self._max_size,
                    quality=self._quality,
                    preferred_ms=video_pref_ms,
                )
            except Exception as e:
                logger.warning(f"写入缩略图元数据失败: {cache_path} - {e}")

            return ThumbnailInfo(
                source_path=source_path,
                thumbnail_path=cache_path,
                width=w, height=h,
                generation_method=method,
            )

    def generate_batch(
        self,
        source_paths: list[Path],
        cache_dir: Path,
        file_ids: Optional[list[int]] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> list[ThumbnailInfo]:
        """批量生成缩略图。

        参数:
            source_paths: 原始文件路径列表。
            cache_dir: 缓存目录。
            file_ids: 文件 ID 列表（与 source_paths 一一对应）。
            progress_callback: 进度回调 (已完成, 总数)。

        返回:
            ThumbnailInfo 列表。
        """
        results: list[ThumbnailInfo] = []
        total = len(source_paths)

        for i, src in enumerate(source_paths):
            fid = file_ids[i] if file_ids else None
            try:
                info = self.generate(src, cache_dir, file_id=fid)
                results.append(info)
            except Exception as e:
                logger.error(f"缩略图生成失败: {src} - {e}")
                # 返回一个占位记录
                dummy_path = self.get_thumbnail_path(fid or 0, cache_dir)
                results.append(ThumbnailInfo(
                    source_path=src,
                    thumbnail_path=dummy_path,
                    width=0, height=0,
                    generation_method="failed",
                ))

            if progress_callback:
                progress_callback(i + 1, total)

        return results

    # ============================================================
    # 内部方法
    # ============================================================

    @staticmethod
    def _get_meta_path(thumbnail_path: Path) -> Path:
        """返回缓存元数据文件路径（同目录，扩展名附加 .meta）。"""
        return thumbnail_path.with_name(thumbnail_path.name + ".meta")

    @staticmethod
    def is_cache_valid(
        thumbnail_path: Path,
        source_path: Path,
        expected_max_size: Optional[int] = None,
        expected_quality: Optional[int] = None,
        expected_preferred_ms: Optional[int] = None,
    ) -> bool:
        """校验缓存是否**属于**该源文件且未过期（读 sidecar meta）。

        判定分三步：

        1. **归属（必须）**：meta.source_path 必须等于源路径。缓存文件名只带
           file_id，而 file_id 会被复用 —— 「工具 → 重置数据库」后 id 从 1 重新
           分配，删除最大 id 的记录后下一条也会拿到同一个 id。只凭文件名无法
           区分"这是不是这个文件的图"，归属不符一律视为无效。
        2. **离线放行**：源不可达（盘未挂载、文件已删）时**跳过**新鲜度与生成
           参数校验 —— 否则离线媒体库会从"继续显示缓存缩略图"退化成"整页占位图"。
        3. **在线新鲜度 + 生成参数**：源文件可 stat 时比对 mtime/size、
           max_size/quality，以及有人脸时间戳视频的 preferred_ms（仅当已索引出
           人脸时间戳时按需替换旧缓存）。
        """
        meta_path = ThumbnailGenerator._get_meta_path(thumbnail_path)
        if not meta_path.is_file():
            return False
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("source_path") != str(source_path):
                return False
            try:
                st = source_path.stat()
            except OSError:
                return True  # 源不可达：归属正确就先沿用缓存
            if (
                meta.get("source_mtime") != st.st_mtime
                or meta.get("source_size") != st.st_size
            ):
                return False
            if expected_max_size is not None and meta.get("max_size") != expected_max_size:
                return False
            if expected_quality is not None and meta.get("quality") != expected_quality:
                return False
            norm_pref = ThumbnailGenerator._normalize_preferred_ms(expected_preferred_ms)
            if norm_pref is not None and meta.get("preferred_ms") != norm_pref:
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _write_cache_meta(
        thumbnail_path: Path,
        source_path: Path,
        max_size: Optional[int] = None,
        quality: Optional[int] = None,
        preferred_ms: Optional[int] = None,
    ) -> None:
        """写入缓存元数据 sidecar，记录源文件路径、mtime、size 与生成参数。"""
        st = source_path.stat()
        meta = {
            "source_path": str(source_path),
            "source_mtime": st.st_mtime,
            "source_size": st.st_size,
            "max_size": max_size,
            "quality": quality,
        }
        norm_pref = ThumbnailGenerator._normalize_preferred_ms(preferred_ms)
        if norm_pref is not None:
            meta["preferred_ms"] = norm_pref
        meta_path = ThumbnailGenerator._get_meta_path(thumbnail_path)
        # sidecar 也原子写：Web/GUI 读到半截 JSON 会判定缓存无效并触发重复生成
        tmp = meta_path.with_name(meta_path.name + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, meta_path)

    def _generate_image_thumb(self, source: Path, dest: Path) -> tuple[int, int]:
        """生成图片缩略图（Pillow）。"""
        try:
            with Image.open(source) as img:
                # 移除 EXIF 方向信息以避免旋转问题
                img = self._fix_orientation(img)
                # 转 RGB（透明区域用白底合成，避免 PNG/GIF 透明区变黑）
                img = convert_to_rgb(img)
                # 等比缩放
                img.thumbnail((self._max_size, self._max_size), Image.LANCZOS)
                # 保存结果
                save_kwargs = {}
                if self._format.lower() == "jpg":
                    save_kwargs["quality"] = self._quality
                    save_kwargs["optimize"] = True
                # 确定 PIL 保存格式（jpg → JPEG）
                pil_format = "JPEG" if self._format.lower() == "jpg" else self._format.upper()
                img.save(dest, format=pil_format, **save_kwargs)
                return img.size
        except Exception as e:
            raise ThumbnailGenerationError(str(source), str(e))

    def _generate_raw_thumb(self, source: Path, dest: Path) -> tuple[int, int]:
        """生成 RAW 图片缩略图（rawpy → Pillow）。"""
        try:
            import rawpy
            with rawpy.imread(str(source)) as raw:
                rgb = raw.postprocess(
                    use_camera_wb=True,
                    half_size=True,
                    no_auto_bright=True,
                    output_bps=8,
                )
            img = Image.fromarray(rgb)
            img.thumbnail((self._max_size, self._max_size), Image.LANCZOS)
            save_kwargs = {}
            if self._format.lower() == "jpg":
                save_kwargs["quality"] = self._quality
                save_kwargs["optimize"] = True
            pil_format = "JPEG" if self._format.lower() == "jpg" else self._format.upper()
            img.save(dest, format=pil_format, **save_kwargs)
            return img.size
        except Exception as e:
            raise ThumbnailGenerationError(str(source), str(e))

    def _generate_video_thumb(
        self,
        source: Path,
        dest: Path,
        preferred_ms: Optional[int] = None,
    ) -> tuple[int, int, str]:
        """生成视频缩略图（OpenCV）。

        策略：若传入有效的人脸帧时间戳 ``preferred_ms``，优先定位到该时间点截帧；
        否则（或定位失败/黑帧）按 30% 时长 → 第 1 秒 → 首帧依次回退。
        """
        cv2 = self._cv
        if not cv2:
            raise ThumbnailGenerationError(str(source), "OpenCV 不可用")

        cap = None
        try:
            cap = VideoCapture_unicode(source)
            if not cap.isOpened():
                raise ThumbnailGenerationError(str(source), "无法打开视频")

            ret, frame = False, None
            method = "opencv_mid"

            norm_pref = self._normalize_preferred_ms(preferred_ms)
            if norm_pref is not None:
                cap.set(cv2.CAP_PROP_POS_MSEC, float(norm_pref))
                ret, frame = cap.read()
                if ret and frame is not None and frame.mean() >= 10:
                    method = "opencv_face"
                else:
                    ret, frame = False, None

            if not ret or frame is None:
                total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                # 尝试 30% 位置
                target_frame = int(total_frames * 0.3)
                cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
                ret, frame = cap.read()

                # 回退到第 1 秒
                if not ret or frame is None or frame.mean() < 10:
                    cap.set(cv2.CAP_PROP_POS_MSEC, 1000)
                    ret, frame = cap.read()

                # 再回退到首帧
                if not ret or frame is None or frame.mean() < 10:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ret, frame = cap.read()

            if not ret or frame is None:
                raise ThumbnailGenerationError(str(source), "无法读取任何帧")

            # 转为 RGB 后使用 Pillow 缩放保存
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(rgb)
            pil_img.thumbnail((self._max_size, self._max_size), Image.LANCZOS)

            save_kwargs = {}
            pil_format = "JPEG" if self._format.lower() == "jpg" else self._format.upper()
            if self._format.lower() == "jpg":
                save_kwargs["quality"] = self._quality
                save_kwargs["optimize"] = True
            pil_img.save(dest, format=pil_format, **save_kwargs)
            return pil_img.size[0], pil_img.size[1], method

        except ThumbnailGenerationError:
            raise
        except Exception as e:
            raise ThumbnailGenerationError(str(source), str(e))
        finally:
            if cap is not None:
                cap.release()

    @staticmethod
    def _fix_orientation(img: Image.Image) -> Image.Image:
        """根据 EXIF 方向信息修正图片旋转。

        用 `ImageOps.exif_transpose`（而非手工读 `img._getexif()`）：
        Pillow 12 已移除 `Image.Image._getexif`，旧实现落在 `except: pass` 里
        **静默 no-op** —— 带 EXIF 方向的照片（iPhone HEIC/JPEG 几乎必然带）
        缩略图一直是歪的，而这里看不出任何异常。
        """
        try:
            transposed = ImageOps.exif_transpose(img)
            if transposed is not None:
                return transposed
        except Exception as e:
            logger.debug(f"EXIF 方向修正失败: {e}")
        return img
