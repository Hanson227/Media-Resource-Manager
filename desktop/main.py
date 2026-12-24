# -*- coding: utf-8 -*-
"""
影视资源管理器 —— 程序入口。

初始化顺序：
1. 加载配置
2. 初始化数据库
3. 启动 API 服务器（可选）
4. 启动 GUI 主窗口
5. 设置文件监控（可选）
"""

import os
import sys
import inspect
import logging
from pathlib import Path

# 抑制 OpenCV/FFmpeg 的解码日志噪音（损坏视频会逐帧刷红色 h264 告警，
# 把真正的日志淹掉）。**不能**在这里直接写 os.environ —— 在 Windows 上它
# 传不进 OpenCV 的 ffmpeg DLL，必须走 CRT 的 _putenv_s，
# 细节见 app/utils/image_helpers.silence_ffmpeg_logs。
from app.utils.image_helpers import ensure_heif_support, silence_ffmpeg_logs  # noqa: E402

silence_ffmpeg_logs()

# 导入 app.utils.image_helpers 时已自动注册 HEIC/HEIF 解码器
# （ensure_heif_support，幂等）—— 这里只是取回状态用于日志。
_HEIF_OK = ensure_heif_support()

# ============================================================
# 编码修复 —— 必须在所有其他导入之前执行
# ============================================================

def _fix_windows_encoding():
    """修复 Windows 终端 GBK 编码导致的乱码问题。"""
    import io
    # 确保标准输出使用 UTF-8 编码
    if sys.stdout.encoding != 'utf-8':
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            sys.stdout = io.TextIOWrapper(
                sys.stdout.buffer, encoding='utf-8', errors='replace'
            )
    if sys.stderr.encoding != 'utf-8':
        try:
            sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            sys.stderr = io.TextIOWrapper(
                sys.stderr.buffer, encoding='utf-8', errors='replace'
            )

_fix_windows_encoding()

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QIcon

from config import AppConfig
from app.db.engine import DatabaseManager
from app.db.migrations import init_db, migrate_db
from app.api.server import APIServer


def _needs_data_location_context(prompt) -> bool:
    """prompt 是否接受 (config, resolved) 上下文（新签名）。

    启动期提示需要把当前配置交给「选择数据位置」对话框；但老测试与其它调用
    方传的是 3 参可调用对象，按签名探测而不是靠 TypeError 猜。
    """
    try:
        sig = inspect.signature(prompt)
    except (TypeError, ValueError):
        return False
    params = [
        p for p in sig.parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    return len(params) >= 5


def _ask_startup(prompt, title, text, informative, config, resolved):
    """调用启动期提示，兼容 3 参与 5 参两种签名。"""
    if _needs_data_location_context(prompt):
        return prompt(title, text, informative, config, resolved)
    return prompt(title, text, informative)


def _adopt_choice(decision, config, data_root_override, resolve, apply_resolved):
    """用户选了新数据位置时，按新配置重解析。

    返回 (config, resolved, override)；override 必须清空 —— 命令行/环境变量
    指定的数据根优先级最高，不清掉会一直把我们带回那个"不存在"的旧路径，
    变成选了也白选（死循环）。
    """
    logger.info(f"用户选择了新的数据位置: {decision.data_root}")
    config = decision
    resolved = resolve(config, explicit_data_root=None)
    config = apply_resolved(config, resolved)
    return config, resolved, None


def _ensure_database_ready(config, resolved, data_root_override, prompt,
                           resolve, apply_resolved,
                           init=init_db, migrate=migrate_db,
                           base_config=None):
    """确保数据库可用；数据盘没插时允许重试/换数据位置，而不是闪退。

    抽成纯函数（prompt/resolve/init 都可注入）便于测试：
    返回 (ok, config, resolved)。

    `base_config` 为未展开相对路径的配置基线：首次解析失败（missing_expected）
    时 `config.db_path` 会临时回退到应用目录绝对路径，重试必须基于 `base_config`
    重新解析，否则插盘后点「重试」仍会沿用本机旧库的绝对路径。

    `prompt` 的返回值三态：
      True / 其它真值 → 重试（重新解析数据根）；
      False / None    → 退出；
      AppConfig 实例  → 用户选了新的数据位置，用它继续（不再退出）。
    """
    from app.utils import paths as app_paths

    retry_base = base_config if base_config is not None else config
    while True:
        if resolved.data_root is None:
            logger.error(
                f"未找到数据盘上的数据根（期望: {resolved.expected_data_root}）；"
                "不会在本机新建空库，避免误以为数据丢失")
            decision = _ask_startup(
                prompt,
                "数据盘未连接",
                "没有找到媒体数据所在的数据目录。",
                "请插入/连接数据盘，或确认盘符后点「重试」。\n"
                "也可以点「选择数据位置…」在本机另选/新建一个数据根，直接进入软件。",
                config, resolved,
            )
            if isinstance(decision, AppConfig):
                config, resolved, data_root_override = _adopt_choice(
                    decision, config, data_root_override, resolve, apply_resolved)
                retry_base = app_paths.relativize_for_config(decision)
                continue
            if not decision:
                logger.info("用户选择退出（数据盘未连接）")
                return False, config, resolved
            resolved = resolve(retry_base, explicit_data_root=data_root_override)
            config = apply_resolved(retry_base, resolved)
            continue

        try:
            init(config.db_path)
            migrate()
            logger.info(f"数据库已初始化: {config.db_path}")
            return True, config, resolved
        except Exception as e:
            logger.error(f"数据库初始化失败: {e}", exc_info=True)
            decision = _ask_startup(
                prompt,
                "数据库无法打开",
                f"无法打开数据库：{e}",
                "请检查数据盘是否已连接、文件是否被其它程序占用，然后点「重试」。\n"
                "也可以点「选择数据位置…」换一个数据根。",
                config, resolved,
            )
            if isinstance(decision, AppConfig):
                config, resolved, data_root_override = _adopt_choice(
                    decision, config, data_root_override, resolve, apply_resolved)
                retry_base = app_paths.relativize_for_config(decision)
                continue
            if not decision:
                logger.info("用户选择退出（数据库初始化失败）")
                return False, config, resolved
            resolved = resolve(retry_base, explicit_data_root=data_root_override)
            config = apply_resolved(retry_base, resolved)


def _startup_data_prompt(title: str, text: str, informative: str,
                         config=None, resolved=None):
    """启动期阻塞错误的三选一：重试 / 选择数据位置 / 退出。

    返回 True=重试，False=退出，AppConfig=用这个新配置继续。

    为什么要有「选择数据位置」：数据放在移动硬盘上，拔盘后旧版只有
    「重试 / 退出」——用户进不了软件，也就进不了设置去改数据位置（死锁）。
    现在可以直接在这里接管盘上已有的数据根，或在别的目录新建一个。
    """
    from PySide6.QtWidgets import QMessageBox

    if QApplication.instance() is None:
        QApplication(sys.argv)
    while True:
        box = QMessageBox()
        box.setIcon(QMessageBox.Critical)
        box.setWindowTitle(title)
        box.setText(text)
        box.setInformativeText(informative)
        retry = box.addButton("重试", QMessageBox.AcceptRole)
        pick = box.addButton("选择数据位置…", QMessageBox.ActionRole)
        box.addButton("退出", QMessageBox.RejectRole)
        box.setDefaultButton(pick)
        box.exec()
        clicked = box.clickedButton()
        if clicked is retry:
            return True
        if clicked is pick:
            from app.ui.dialogs.data_location import choose_data_location

            chosen = choose_data_location(
                config, resolved, None,
                title="选择数据位置",
                message=text + "\n\n" + informative)
            if chosen is not None:
                return chosen
            continue        # 取消选择 → 回到同一个提示框，不退出
        return False


# 日志配置 —— 指定 UTF-8 编码的 StreamHandler
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
# 确保 root logger 的处理器也使用 UTF-8
for handler in logging.root.handlers:
    if isinstance(handler, logging.StreamHandler):
        handler.setStream(sys.stdout)

logger = logging.getLogger(__name__)

# 确认 HEIC 支持状态
if _HEIF_OK:
    logger.info("HEIC/HEIF 格式支持已加载")
else:
    logger.warning("pillow-heif 未安装，HEIC/HEIF 文件无法识别")


def _parse_data_root_arg(argv) -> "Path | None":
    """从命令行/环境变量取数据根覆盖值（便携部署时用来显式指定）。

    只认 `--data-root <路径>` 与 `--data-root=<路径>`；其余参数原样留给 Qt
    （QApplication 会处理自己的参数）。优先级：命令行 > MEDIA_DATA_ROOT 环境变量。
    """
    override = None
    for index, arg in enumerate(list(argv)):
        if arg == "--data-root" and index + 1 < len(argv):
            override = argv[index + 1]
            del argv[index:index + 2]
            break
        if arg.startswith("--data-root="):
            override = arg.split("=", 1)[1]
            del argv[index]
            break
    if not override:
        override = os.environ.get("MEDIA_DATA_ROOT") or None
    return Path(override) if override else None


def main() -> None:
    """程序主入口。"""
    from app.utils import paths as app_paths

    # 切换到应用目录，确保相对路径（config.json, data/ 等）正确；
    # 打包态必须是 exe 所在目录（__file__ 在冻结包里不可靠）。
    os.chdir(app_paths.app_dir())

    data_root_override = _parse_data_root_arg(sys.argv)

    logger.info("=" * 50)
    logger.info("影视资源管理器 v0.1.0 启动中...")
    logger.info("=" * 50)

    # ============================================================
    # 1. 加载配置
    # ============================================================
    config_path = app_paths.default_config_path()
    if config_path.exists():
        try:
            config = AppConfig.from_file(config_path)
            logger.info(f"已加载配置文件: {config_path}")
        except Exception as e:
            logger.warning(f"配置文件加载失败: {e}，使用默认配置")
            config = AppConfig()
    else:
        config = AppConfig()

    # ============================================================
    # 1.1 数据根解析（数据库 / 缩略图 / PIN 可能放在移动盘上）
    # ============================================================
    original_root = config.data_root
    original_id = config.data_root_id
    base_config = config   # 落盘基线：保留用户写的相对路径，不写解析出的绝对路径

    resolved = app_paths.resolve_paths(config, explicit_data_root=data_root_override)
    for message in resolved.warnings:
        logger.warning(message)
    config = app_paths.apply_resolved_paths(config, resolved)
    logger.info(f"数据根: {resolved.data_root or '（未启用，使用应用目录）'}"
                f"  来源={resolved.data_root_source}")
    if not resolved.ok:
        logger.error(
            f"未找到数据盘上的数据根（期望: {resolved.expected_data_root}）；"
            "等待用户连接数据盘或选择数据位置")
    # 记住本次发现的数据根/身份（换盘符后才能认出"还是同一个数据盘"）。
    # 只更新数据根字段：db_path / thumbnail_cache_dir 保持相对形式，
    # 否则 config.json 会被钉死在当前盘符上（换机器/换盘即失效）。
    persisted_root = original_root
    persisted_id = original_id
    if ((config.data_root != original_root) or (config.data_root_id != original_id)
            or not config_path.exists()):
        try:
            base_config.with_updates(
                data_root=config.data_root,
                data_root_id=config.data_root_id,
                # 路径解析后才读到数据根 PIN，不能用初读配置中的空值/旧值覆盖。
                web_pin=config.web_pin).to_file(
                    config_path,
                    omit=() if app_paths.read_explicit_profile(config_path)
                    else ("profile",))
            persisted_root = config.data_root
            persisted_id = config.data_root_id
            logger.info(f"已记住数据根: {config.data_root}")
        except OSError as e:
            logger.warning(f"配置写入失败: {e}")

    # ============================================================
    # 2. 初始化数据库（数据盘没插时给出可重试提示，而不是闪退）
    # ============================================================
    ok, config, resolved = _ensure_database_ready(
        config, resolved, data_root_override,
        prompt=_startup_data_prompt,
        resolve=app_paths.resolve_paths,
        apply_resolved=app_paths.apply_resolved_paths,
        base_config=base_config,
    )
    if not ok:
        return 1

    # 重试或换盘符发现新数据根后，及时写回 config.json（保持相对路径与 profile 语义）
    if ((config.data_root != persisted_root) or (config.data_root_id != persisted_id)
            or not config_path.exists()):
        try:
            base_config.with_updates(
                data_root=config.data_root,
                data_root_id=config.data_root_id,
                web_pin=config.web_pin).to_file(
                    config_path,
                    omit=() if app_paths.read_explicit_profile(config_path)
                    else ("profile",))
            logger.info(f"已记住数据根: {config.data_root}")
        except OSError as e:
            logger.warning(f"配置写入失败: {e}")


    # 启动后自动清理孤儿缩略图（DB 中已删除文件的残留缓存）
    try:
        from app.services.cleanup_service import (
            CleanupService, configure_thumbnail_cache_dir,
        )
        # 注入配置的缓存目录，否则清理/失效会打到错误的目录
        configure_thumbnail_cache_dir(config.thumbnail_cache_dir)
        purged = CleanupService.purge_orphaned_thumbnails()
        if purged > 0:
            logger.info(f"已清理 {purged} 个孤儿缩略图")
    except Exception as e:
        logger.warning(f"孤儿缩略图清理失败: {e}")

    # ============================================================
    # 3. 启动 API 服务器
    # ============================================================
    api_server: APIServer | None = None
    if config.api_enabled:
        # 监听 0.0.0.0 时若没有 PIN，自动生成（否则同一 WiFi 下任何人可
        # 浏览/删除媒体库；桌面端用户可在设置里查看/修改）。
        from app.services.web_security_service import ensure_web_pin
        config = ensure_web_pin(config, config_path, config.api_host)
        try:
            api_server = APIServer(config, runtime={
                "data_root": str(resolved.data_root or ""),
                "data_root_status": resolved.data_root_source,
                "expected_data_root": str(resolved.expected_data_root or ""),
                "config_path": str(config_path),
            })
            api_server.start()
        except Exception as e:
            logger.error(f"API 服务器启动失败: {e}")

    # ============================================================
    # 4. 启动 GUI
    # ============================================================
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(config.window_title)
    app.setApplicationVersion("0.1.0")
    # 统一字体：QSS 只对部分控件设了字体，原生对话框/未覆盖控件会回落到系统默认
    from PySide6.QtGui import QFont
    app.setFont(QFont("Microsoft YaHei UI", 10))
    # 树展开/收起指示器由 FolderTreeView 自定义绘制（干净三角形 ▶/▼）

    # 应用主题（token + 调色板 + 模板化 style.qss）
    from app.ui.theme import apply_theme, apply_window_titlebar_theme
    effective_theme = apply_theme(app)
    logger.info(f"已应用桌面主题: {effective_theme}")

    # 设置应用图标
    icon_path = Path(__file__).parent / "app" / "resources" / "icon.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
        logger.info(f"已加载应用图标: {icon_path}")

    from app.ui.main_window import MainWindow
    main_window = MainWindow(config)
    apply_window_titlebar_theme(main_window)
    main_window.show()

    # Web/API 改了配置（数据根/缓存目录）时把新配置送回 GUI。
    # 用 Qt 信号跨线程投递：API 在 uvicorn 线程里回调，直接改控件会崩。
    class _ApiConfigBridge(QObject):
        changed = Signal(object)

    _bridge = _ApiConfigBridge()
    _bridge.changed.connect(main_window.apply_external_config)
    if api_server:
        api_server.set_config_changed_callback(_bridge.changed.emit)
        main_window.apply_api_status(api_server.is_running, config.api_port)
    else:
        main_window.apply_api_status(False)

    logger.info("GUI 主窗口已显示")

    # ============================================================
    # 5. 程序退出清理
    # ============================================================
    def on_exit() -> None:
        """程序退出时的清理工作。"""
        logger.info("程序退出，执行清理...")
        # 先停后台线程：worker 仍在写库时 dispose 引擎会丢数据甚至崩溃。
        # 正常关窗由 MainWindow.closeEvent 处理，这里覆盖托盘退出等其它路径。
        try:
            main_window.stop_background_workers()
        except Exception as e:  # noqa: BLE001 — 退出流程不应再抛错
            logger.warning(f"停止后台任务失败: {e}")
        if api_server:
            api_server.stop()
        DatabaseManager.dispose()
        logger.info("清理完成，再见！")

    app.aboutToQuit.connect(on_exit)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
