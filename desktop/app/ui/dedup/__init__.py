# -*- coding: utf-8 -*-
"""桌面端查重工作区组件包。"""

from app.ui.dedup.thumb_loader import DedupThumbLoader
from app.ui.dedup.merge_dialog import DedupMergeDialog, MergeWorker
from app.ui.dedup.detail_widget import DedupDetailWidget
from app.ui.dedup.workspace import DedupWorkspaceWidget

__all__ = [
    "DedupThumbLoader",
    "DedupMergeDialog",
    "MergeWorker",
    "DedupDetailWidget",
    "DedupWorkspaceWidget",
]
