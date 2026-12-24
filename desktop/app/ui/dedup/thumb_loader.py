# -*- coding: utf-8 -*-
"""查重页异步缩略图加载器。

严格遵循缩略图缓存归属校验约束：命中直返前必须经过
`ThumbnailGenerator.valid_cache_path()` 检查 `.meta`，未命中再按需生成。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QThread, Signal

from config import AppConfig
from app.core.thumbnail_generator import ThumbnailGenerator

logger = logging.getLogger(__name__)


class DedupThumbLoader(QThread):
    """后台加载一批媒体文件的缩略图（支持中断取消）。"""

    thumb_ready = Signal(int, str)

    def __init__(
        self,
        items: list[dict],
        cache_dir: Path,
        config: AppConfig,
        preferred_ms_map: Optional[dict[int, int]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._items = list(items)
        self._cache_dir = Path(cache_dir)
        self._preferred_ms_map = dict(preferred_ms_map or {})
        self._generator = ThumbnailGenerator(
            max_size=config.thumbnail_max_size,
            format=config.thumbnail_format,
            quality=config.thumbnail_quality,
        )

    def run(self) -> None:
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.debug(f"创建缩略图缓存目录失败: {e}")
            return

        seen: set[int] = set()
        for item in self._items:
            if self.isInterruptionRequested():
                break
            fid = int(item.get("id") or 0)
            raw_path = item.get("path") or ""
            if fid <= 0 or not raw_path or fid in seen:
                continue
            seen.add(fid)

            fpath = Path(raw_path)
            if not fpath.is_file():
                continue

            is_video = (item.get("media_type") or "") == "video"
            pref_ms = self._preferred_ms_map.get(fid) if is_video else None
            try:
                cached = self._generator.valid_cache_path(
                    fid, self._cache_dir, fpath, preferred_ms=pref_ms,
                )
                if cached is not None:
                    self.thumb_ready.emit(fid, str(cached))
                    continue
                if self.isInterruptionRequested():
                    break
                info = self._generator.generate(
                    fpath, self._cache_dir, file_id=fid, preferred_ms=pref_ms,
                )
                if info.thumbnail_path.exists():
                    self.thumb_ready.emit(fid, str(info.thumbnail_path))
            except Exception as e:  # noqa: BLE001 — 单文件缩略图失败不影响其余卡片
                logger.debug(f"查重缩略图生成跳过 file_id={fid}: {e}")

    @staticmethod
    def stop_worker(worker: Optional[QThread], timeout_ms: int = 2000) -> None:
        """安全停止后台线程（先中断再等待退出）。"""
        if worker is None:
            return
        if worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(timeout_ms):
                logger.debug(f"{type(worker).__name__} 未在 {timeout_ms}ms 内退出")
