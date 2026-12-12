# -*- coding: utf-8 -*-
"""
架构与代码不变量静态检查（从文档规则沉淀为可执行测试）。

覆盖从 AGENTS.md / docs/ 中收敛出的可机械校验约束：
1. HEIC 解码注册唯一入口（仅 app/utils/image_helpers.py 可导入 pillow_heif）
2. app/core/ 层纯净性（禁止依赖 Qt / DB / FastAPI / services）
3. app/services/ 禁止导入 PySide6 或 Qt 模态框（避免测试/后台线程挂起与破坏无 GUI 便携版）
4. 禁止调用 Pillow 12 已移除的 Image._getexif（统一走 ImageOps.exif_transpose）
5. 禁止在 image_helpers.py 之外直接调用 imread_unicode / cv2.imdecode（必须走 read_image_bgr）
6. 禁止在 image_helpers.py 之外设置 OPENCV_FFMPEG_LOGLEVEL / OPENCV_LOG_LEVEL
7. app/ 运行时模块禁止直接 Path(__file__) 定位资源（必须走 app.utils.paths）
8. API/服务层禁止按 profile == "lite"/"full" 分叉功能（必须走 app.utils.capabilities）
9. desktop/config.json 不得包含明文 web_pin
10. Web 应用壳脚本顺序、sw.js 预缓存一致性、窄屏两列 CSS 约束、JS 语法检查
11. 全库源码无残留 Git 合并冲突标记（<<<<<<< / ======= / >>>>>>>）
12. Qt 生命周期事件（resizeEvent 等）内禁止调用 .connect()（会随事件重复累积绑定）

可独立运行：
    python desktop/tests/test_invariants.py
也会在 desktop/tests/test_flow.py 预检阶段自动执行。
"""

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable, Optional

DESKTOP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DESKTOP_DIR.parent
APP_DIR = DESKTOP_DIR / "app"
WEB_DIR = REPO_ROOT / "web"


def _iter_py_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        files.append(p)
    return files


def _runtime_py_files() -> list[Path]:
    files = _iter_py_files(APP_DIR)
    for name in ("main.py", "main_web.py", "config.py"):
        candidate = DESKTOP_DIR / name
        if candidate.is_file():
            files.append(candidate)
    return sorted(files)


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _parse_ast(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


def _imported_modules_and_names(tree: ast.AST) -> Iterable[tuple[int, str, str]]:
    """产出 (lineno, module_name, imported_name)。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield (node.lineno, alias.name, alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                yield (node.lineno, mod, alias.name)


def check_single_heif_registration_entry() -> list[str]:
    allowed = "desktop/app/utils/image_helpers.py"
    violations: list[str] = []
    for path in _runtime_py_files():
        rel = _rel(path)
        if rel == allowed:
            continue
        tree = _parse_ast(path)
        for lineno, mod, _ in _imported_modules_and_names(tree):
            if mod == "pillow_heif" or mod.startswith("pillow_heif."):
                violations.append(f"{rel}:{lineno} 直接导入 pillow_heif")
    return violations


def check_core_layer_purity() -> list[str]:
    forbidden_roots = {"PySide6", "sqlalchemy", "fastapi", "starlette"}
    forbidden_prefixes = ("app.db", "app.ui", "app.api", "app.services")
    violations: list[str] = []
    for path in _iter_py_files(APP_DIR / "core"):
        rel = _rel(path)
        tree = _parse_ast(path)
        for lineno, mod, _ in _imported_modules_and_names(tree):
            root = mod.split(".", 1)[0]
            if root in forbidden_roots or any(
                mod == pref or mod.startswith(pref + ".") for pref in forbidden_prefixes
            ):
                violations.append(f"{rel}:{lineno} core 层禁止依赖 {mod}")
    return violations


def check_services_no_qt_modal_dialogs() -> list[str]:
    forbidden_names = {"QMessageBox", "QDialog", "QFileDialog"}
    violations: list[str] = []
    for path in _iter_py_files(APP_DIR / "services"):
        rel = _rel(path)
        tree = _parse_ast(path)
        for lineno, mod, name in _imported_modules_and_names(tree):
            if mod == "PySide6" or mod.startswith("PySide6.") or name in forbidden_names:
                violations.append(f"{rel}:{lineno} services 层禁止导入 {mod}.{name}")
    return violations


def check_no_deprecated_getexif_calls() -> list[str]:
    violations: list[str] = []
    for path in _runtime_py_files():
        rel = _rel(path)
        tree = _parse_ast(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_getexif":
                violations.append(f"{rel}:{node.lineno} 禁止调用已移除的 ._getexif")
    return violations


def check_no_direct_imread_unicode_outside_image_helpers() -> list[str]:
    allowed = "desktop/app/utils/image_helpers.py"
    violations: list[str] = []
    for path in _runtime_py_files():
        rel = _rel(path)
        if rel == allowed:
            continue
        tree = _parse_ast(path)
        for lineno, _, name in _imported_modules_and_names(tree):
            if name == "imread_unicode":
                violations.append(f"{rel}:{lineno} 禁止导入 imread_unicode（请使用 read_image_bgr）")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "imread_unicode":
                violations.append(f"{rel}:{node.lineno} 禁止直接调用 imread_unicode")
            elif isinstance(node, ast.Attribute) and node.attr in ("imread_unicode", "imdecode"):
                violations.append(f"{rel}:{node.lineno} 禁止直接调用 .{node.attr}（请使用 read_image_bgr）")
    return violations


def check_opencv_log_env_only_in_image_helpers() -> list[str]:
    allowed = "desktop/app/utils/image_helpers.py"
    targets = {"OPENCV_FFMPEG_LOGLEVEL", "OPENCV_LOG_LEVEL"}
    violations: list[str] = []
    for path in _runtime_py_files():
        rel = _rel(path)
        if rel == allowed:
            continue
        tree = _parse_ast(path)
        doc_ids = _docstring_node_ids(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in targets
                and id(node) not in doc_ids
            ):
                violations.append(
                    f"{rel}:{node.lineno} 禁止直接引用 {node.value}（请走 image_helpers.silence_ffmpeg_logs）"
                )
    return violations


def check_paths_via_utils_paths() -> list[str]:
    allowed = {
        "desktop/app/utils/paths.py",
        "desktop/app/resources/generate_icon.py",  # 离线图标生成脚本，不随运行时执行
    }
    violations: list[str] = []
    for path in _iter_py_files(APP_DIR):
        rel = _rel(path)
        if rel in allowed:
            continue
        tree = _parse_ast(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            is_path_ctor = (
                (isinstance(node.func, ast.Name) and node.func.id == "Path")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "Path")
            )
            if not is_path_ctor:
                continue
            if any(isinstance(arg, ast.Name) and arg.id == "__file__" for arg in node.args):
                violations.append(f"{rel}:{node.lineno} 禁止在 app/ 内使用 Path(__file__)（请走 app.utils.paths）")
    return violations


def check_no_profile_based_feature_gating() -> list[str]:
    violations: list[str] = []
    scan_dirs = (APP_DIR / "api", APP_DIR / "services")
    for base in scan_dirs:
        for path in _iter_py_files(base):
            rel = _rel(path)
            tree = _parse_ast(path)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Compare):
                    continue
                parts = [node.left, *node.comparators]
                has_profile = any(
                    (isinstance(p, ast.Name) and p.id == "profile")
                    or (isinstance(p, ast.Attribute) and p.attr == "profile")
                    for p in parts
                )
                has_tier_literal = any(
                    isinstance(p, ast.Constant) and p.value in ("lite", "full")
                    for p in parts
                )
                if has_profile and has_tier_literal:
                    violations.append(
                        f"{rel}:{node.lineno} 禁止按 profile 档位判断功能（必须走 app.utils.capabilities）"
                    )
    return violations


def check_web_pin_absent_from_tracked_config() -> list[str]:
    cfg_path = DESKTOP_DIR / "config.json"
    if not cfg_path.is_file():
        return []
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    if "web_pin" in data:
        return ["desktop/config.json 包含 web_pin（必须只存在 gitignored data/.web_pin）"]
    return []


def check_web_shell_sw_and_css_invariants() -> list[str]:
    violations: list[str] = []
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    sw = (WEB_DIR / "sw.js").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")

    local_match = re.search(r"var\s+LOCAL\s*=\s*\[(.*?)\];", html, re.S)
    if not local_match:
        violations.append("web/index.html 缺少 var LOCAL = [...] 引导清单")
        local_scripts: list[str] = []
    else:
        local_scripts = re.findall(r"['\"]([^'\"]+)['\"]", local_match.group(1))
        expected = ["js-core.js", "js-gesture.js", "js-pages.js", "js-setup.js", "js-app.js"]
        if local_scripts != expected:
            violations.append(f"web/index.html LOCAL 顺序异常: {local_scripts} != {expected}")

    precache_match = re.search(r"const\s+PRECACHE\s*=\s*\[(.*?)\];", sw, re.S)
    if not precache_match:
        violations.append("web/sw.js 缺少 const PRECACHE = [...]")
        precache: set[str] = set()
    else:
        precache = set(re.findall(r"['\"]([^'\"]+)['\"]", precache_match.group(1)))

    for script in local_scripts:
        if not (WEB_DIR / script).is_file():
            violations.append(f"web/{script} 在 index.html LOCAL 中声明但文件不存在")
        if f"/{script}" not in precache:
            violations.append(f"web/sw.js PRECACHE 缺少 /{script}")

    if ".file-grid" in css:
        violations.append("web/style.css 出现死选择器 .file-grid")

    media_blocks = re.findall(r"@media\s*\(max-width:\s*419px\)\s*\{([^}]*(?:\{[^}]*\}[^}]*)*)\}", css, re.S)
    for block in media_blocks:
        if "grid-template-columns" in block:
            violations.append("web/style.css @media (max-width: 419px) 不得改写 .unit-grid 列数（手机竖屏保持两列）")

    node_bin = shutil.which("node")
    if node_bin:
        for js_file in sorted(WEB_DIR.glob("js-*.js")):
            proc = subprocess.run(
                [node_bin, "--check", str(js_file)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip().splitlines()[:2]
                violations.append(f"{_rel(js_file)} JS 语法错误: {' | '.join(msg)}")

    return violations


def check_no_git_conflict_markers() -> list[str]:
    marker_re = re.compile(r"^(?:<{7} |={7}$|>{7} )")
    targets: list[Path] = list(_runtime_py_files())
    for ext in ("*.html", "*.js", "*.css"):
        for p in sorted(WEB_DIR.glob(ext)):
            targets.append(p)

    violations: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if marker_re.match(line):
                violations.append(f"{_rel(path)}:{lineno} 发现未解决的合并冲突标记")
    return violations


def check_no_qt_connect_in_lifecycle_events() -> list[str]:
    event_methods = {"resizeEvent", "paintEvent", "showEvent", "hideEvent", "moveEvent"}
    violations: list[str] = []
    for path in _iter_py_files(APP_DIR / "ui"):
        rel = _rel(path)
        tree = _parse_ast(path)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if fn.name not in event_methods:
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "connect"
                ):
                    violations.append(
                        f"{rel}:{node.lineno} 禁止在 Qt 事件方法 {fn.name} 内调用 .connect()（会随事件重复累积绑定）"
                    )
    return violations


def check_single_send2trash_entry() -> list[str]:
    allowed = {"desktop/app/services/file_ops.py"}
    violations: list[str] = []
    for path in _iter_py_files(APP_DIR):
        rel = _rel(path)
        if rel in allowed:
            continue
        tree = _parse_ast(path)
        for lineno, mod, _ in _imported_modules_and_names(tree):
            if mod == "send2trash" or mod.startswith("send2trash."):
                violations.append(
                    f"{rel}:{lineno} 禁止在 file_ops.py 之外直接导入 send2trash"
                )
    return violations


INVARIANTS: list[tuple[str, Callable[[], list[str]]]] = [
    ("HEIC 解码注册唯一入口（仅 image_helpers.py 可导入 pillow_heif）", check_single_heif_registration_entry),
    ("core 层纯净性（无 Qt / DB / API / services 依赖）", check_core_layer_purity),
    ("services 层无 Qt / 模态框依赖", check_services_no_qt_modal_dialogs),
    ("无已废弃的 Image._getexif 调用", check_no_deprecated_getexif_calls),
    ("无绕过 read_image_bgr 的 imread_unicode / cv2.imdecode 调用", check_no_direct_imread_unicode_outside_image_helpers),
    ("OpenCV 日志环境变量仅在 image_helpers.py 中设置", check_opencv_log_env_only_in_image_helpers),
    ("app/ 运行时模块经 app.utils.paths 取路径（无 Path(__file__)）", check_paths_via_utils_paths),
    ("API/服务层无 profile 档位分叉（功能开关仅来自 capabilities）", check_no_profile_based_feature_gating),
    ("desktop/config.json 不包含明文 web_pin", check_web_pin_absent_from_tracked_config),
    ("Web 应用壳脚本顺序、sw.js 预缓存、手机两列 CSS 与 JS 语法", check_web_shell_sw_and_css_invariants),
    ("源码无 Git 合并冲突标记残留", check_no_git_conflict_markers),
    ("Qt 生命周期事件（resizeEvent 等）内禁止调用 .connect()", check_no_qt_connect_in_lifecycle_events),
    ("删除/回收站唯一入口（仅 file_ops.py 可导入 send2trash）", check_single_send2trash_entry),
]


def run_all(check_fn: Optional[Callable[[str, bool], None]] = None) -> bool:
    """运行全部架构不变量检查；可注入 test_flow.check 或独立运行。"""
    ok = True
    for label, fn in INVARIANTS:
        violations = fn()
        passed = len(violations) == 0
        if check_fn is not None:
            check_fn(label, passed)
        else:
            status = "PASS" if passed else "FAIL"
            print(f"  [{status}] {label}")
        if not passed:
            ok = False
            for item in violations:
                print(f"      -> {item}")
    return ok


if __name__ == "__main__":
    print("=== 架构与代码不变量静态检查 ===")
    passed = run_all()
    print(f"=== 结果: {'全部通过' if passed else '存在违规'} ({len(INVARIANTS)} 项) ===")
    sys.exit(0 if passed else 1)
