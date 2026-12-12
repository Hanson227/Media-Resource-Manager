# AGENTS.md

Repository instructions for AI coding agents (Antigravity, Codex, Cursor).
请使用简体中文回答；代码、文件名、API 名称保持英文。

## Mandatory Verification

- 任意代码修改：`python desktop/tests/test_flow.py`（自动包含 `test_preflight` 与 `test_invariants`）。
- 仅跑静态架构约束：`python desktop/tests/test_invariants.py`。
- 涉及 `web/` 修改：额外运行 `PYTHONIOENCODING=utf-8 python desktop/tests/test_web_playwright.py`（并补充对应测试用例）。
- 涉及便携版 / 能力降级 / 数据根 / 盘符改库 / 无 GUI 入口 / 打包：额外运行 `python desktop/tests/test_lite.py`。
- 涉及视频按需转码：额外运行 `python desktop/tests/test_transcode.py`。
- 测试按 `test_<NAME>()` 组织并在 `main()` 顺序调用；UI 信号用无窗口 `QApplication([])` + `action.trigger()` 验证。

## Docs Map (Read On Demand Only)

**不要预读 `docs/`；绝不读取 `docs/archive/`（除非用户显式 `@` 提及）。**

| 修改范围 | 按需阅读 |
|---|---|
| 查重 / 比对 / 人脸 / 阈值 / 分类 / 查重合并与 UI | `docs/active/dedup-pipeline.md` |
| HEIC 解码 / 转换 / 坏哈希修复 | `docs/active/heic.md` |
| `web/` 任意文件（含 `index.html` / `sw.js` / `style.css`） | `docs/active/web-frontend.md` |
| 扫描 / 单元生命周期 / 缩略图缓存 / 删除 / 回收站 / Qt 信号 | `docs/active/pitfalls.md` |
| 便携版 / 能力探测 / 数据根迁移 / 盘符改库 / 打包 | `docs/active/portable-lite.md` |
| HTTP 字段级契约与错误码 | `API.md` |

## Commands

```bash
conda activate media-manager

# Run (from repo root or desktop/)
python desktop/main.py                              # Desktop GUI + embedded API
python desktop/main_web.py                          # Portable Web/API only (no Qt)
python desktop/main_web.py --data-root E:\MediaData

# Tests
python desktop/tests/test_invariants.py             # Fast static architecture checks
python desktop/tests/test_flow.py                   # Backend / DB / API / UI signals
python desktop/tests/test_lite.py                   # Portable / capabilities / data_root / remap
python desktop/tests/test_transcode.py              # On-demand video transcoding
PYTHONIOENCODING=utf-8 python desktop/tests/test_web_playwright.py

# Portable packaging (Windows x64 onedir, from desktop/)
pyinstaller build_web.spec                          # Default (with cv2, no face models)
$env:MEDIA_BUILD_NO_CV2="1";    pyinstaller build_web.spec
$env:MEDIA_BUILD_WITH_FACE="1"; pyinstaller build_web.spec
```

## Architecture Quick Pointers

- `desktop/main.py`（PySide6 + API）与 `desktop/main_web.py`（无 GUI，仅 Web/API）共享同一套后端与能力集。
- `desktop/app/` 分层：`core/`（纯业务逻辑，无 UI/DB）→ `db/`（SQLite WAL，Session 注入 `queries.py`）→ `services/`（GUI 与 API 唯一共用写实现）→ `api/`（FastAPI）→ `ui/`（仅桌面档导入）→ `utils/`（`paths.py`、`capabilities.py`、`image_helpers.py`、`media_types.py`、`constants.py`）。
- `web/` 为无构建 Vue 3 SPA，本地 `vendor/` 离线优先，脚本按 `js-core → js-gesture → js-pages → js-setup → js-app` 串行加载；改应用壳必须同步 `sw.js` 的 `CACHE` 版本与 `PRECACHE`。
- 运行配置在 `desktop/config.json`（冻结 `AppConfig`）；`web_pin` 仅存于 gitignored `desktop/data/.web_pin`。

## Automated Checks (Do Not Duplicate as Prose)

以下规则已由 `desktop/tests/test_invariants.py` + `test_flow.py` + `test_lite.py` 自动拦截，CI/本地运行即报错：
HEIC 唯一注册入口（`pillow_heif` 仅 `image_helpers.py`）、`core/` 零 UI/DB 依赖、`services/` 零 Qt/模态框、禁 `._getexif`、禁绕过 `read_image_bgr` 调 `imread_unicode`/`cv2.imdecode`、OpenCV 日志仅走 `silence_ffmpeg_logs()`、`app/` 路径走 `app.utils.paths`、禁按 `profile` 分叉功能、便携版零 PySide6 依赖、`config.json` 无 `web_pin`、Web 模板禁 `_method()`、应用壳/SW/手机两列 CSS/JS 语法、无合并冲突标记、全模块未定义全局变量（symtable）。

## Behavioral Invariants

1. **同一件事只写一份实现**：扫描（`scan_service`）、查重（`dedup_service`）、合并（`merge_service`）、删除（`file_ops`）、单元写操作（`unit_service`）、根写操作（`library_service`）均在 `services/` 实现，GUI 槽函数与 API 路由共用。
2. **产生与清理必须同源**：扫描落库只走 `scan_service.save_scan_result`；`restore_units_produced_by_scan` 在写统计前、`exclude_empty_units` 在删失效文件后执行。→ `docs/active/pitfalls.md`
3. **区分“文件没了”与“磁盘没连”**：删除与缺失清理先过 `file_ops.volume_available()`；卷离线返回 `409` 并保留记录，绝不删库或批量排除。排除状态必须落 `exclude_reason`（`user`/`missing`/`empty`）。→ `docs/active/pitfalls.md`
4. **回收站不可用绝不静默永久删除**：`file_ops.DELETE_MODES` 是唯一来源，`delete` 只能由用户显式确认。→ `docs/active/pitfalls.md`
5. **缩略图缓存必须校验归属**：任何直返缓存先过 `ThumbnailGenerator.is_cache_valid()`；清理时 `.jpg` 与 `.jpg.meta` 成对处理。→ `docs/active/pitfalls.md`
6. **查重分类变更与证据隔离**：`evidence_kind`（`file`/`face`）分离、人脸不计杰卡德；规则变更后跑 `prune_stale_dedup_results`，旧结论标 `stale` 不展示旧数字；合并必须三阶段、先盘后库、幂等可重试。→ `docs/active/dedup-pipeline.md`
7. **找不到数据根绝不静默建空库**：便携版缺根走 `blocked_no_root`（数据端点 409 → `#/setup`）；桌面档弹「重试 / 选择数据位置… / 退出」；运行期切根必须同时 `DatabaseManager.switch_to` 并失败回滚。→ `docs/active/portable-lite.md`
8. **换盘符只能改库，不能重扫**：改库前 dry-run + 备份 + 同步改写缩略图 `.meta`；判“内容没了”前须过 `path_remap_service.detect_letter_change()` 防冒名目录误排除。→ `docs/active/portable-lite.md`
9. **便携版默认监听 `0.0.0.0`**：仅认 `config.json` 显式配置的 `api_host`（不把 dataclass 默认 `127.0.0.1` 落盘当用户选择）。→ `docs/active/portable-lite.md`
10. **Web 长任务与跨路由状态放模块级**：运行态/进度/Tab/展开状态不放组件 `data`，配后端 `active-task`（按 `kind` 隔离）；工具入口统一放「设置」页，不新开导航 Tab。→ `docs/active/web-frontend.md`
11. **底层函数不弹模态框**：`QMessageBox` 仅允许在按钮槽函数层弹出，底层方法返回错误原因（否则无事件循环测试会永久挂起）。→ `docs/active/pitfalls.md`

## Bug Fix & UI Verification Discipline

1. **追踪完整数据流**：先沿 请求 → 端点 → 服务/存储 → 返回 逐步验证，不假设中间环节正确。
2. **单次只修一个 bug**：控制改动范围，不混修无关模块。
3. **复现测试先 FAIL**：先写最小复现测试证明 bug 存在，修复后确认变 PASS，不放宽断言绕过。
4. **三次失败换思路**：连续两次未根治时，停止打补丁，先做架构级根因分析。
5. **UI 视觉验证**：
   - **Web 端（`web/` 及相关界面改动）**：由 Agent 启动独立临时库服务端并用内置浏览器（`browser` subagent）亲自打开页面验证渲染、布局、按钮交互与控制台报错；除 iOS 真机 Safari/PWA 专项外，**不让用户代测 Web 端**。
   - **桌面端**：`test_flow.py` 测不到视觉效果；涉及桌面端信号链、选中态、滚动定位、动画的改动须启动桌面端核验。

## Doc Maintenance

- 保持本文件 **< 150 行**；仅保留跨轮必用约束与按需索引。
- 新增踩坑或领域规格写进 `docs/active/` 对应文档，优先转成 `test_invariants.py` 静态检查或回归测试；无法静态化的才在此追加一行规则 + 指针。
