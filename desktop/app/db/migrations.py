# -*- coding: utf-8 -*-
"""
数据库迁移与初始化。

负责首次创建所有表结构和后续数据库版本迁移。
"""

import logging
import os
from pathlib import Path
from typing import Optional

from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError

from app.db.engine import DatabaseManager
from app.db.models import Base, FolderRule
from app.utils.constants import EvidenceKind, ExcludeReason, MatchLevel, MatchType

logger = logging.getLogger(__name__)

# 当前数据库 Schema 版本号
CURRENT_SCHEMA_VERSION = 10

# v4→v5 重建 dedup_file_matches 用的建表语句。
# SQLite 不支持就地修改 CHECK 约束，只能"新建表 → 拷数据 → 换名"重建；
# 列定义、约束名、外键必须与 models.DedupFileMatch 的建表结果一致，
# CHECK 列表由 MatchType 枚举动态生成，避免与代码漂移。
_DEDUP_FILE_MATCHES_DDL = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    dedup_result_id INTEGER NOT NULL,
    file_a_id INTEGER NOT NULL,
    file_b_id INTEGER NOT NULL,
    similarity_score FLOAT NOT NULL,
    match_type VARCHAR(8) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_file_pair UNIQUE (dedup_result_id, file_a_id, file_b_id),
    CONSTRAINT ck_dedup_file_matches_type CHECK (match_type IN ({types})),
    FOREIGN KEY(dedup_result_id) REFERENCES dedup_results (id) ON DELETE CASCADE,
    FOREIGN KEY(file_a_id) REFERENCES media_files (id) ON DELETE CASCADE,
    FOREIGN KEY(file_b_id) REFERENCES media_files (id) ON DELETE CASCADE
)
"""


def init_db(db_path: Optional[Path] = None) -> None:
    """初始化数据库：创建引擎并建立所有表。

    如果数据库文件已存在且表已建好，则跳过（不重复创建）。

    参数:
        db_path: 数据库文件路径，默认使用 config.py 中的值。

    异常:
        RuntimeError: 数据库初始化失败。
    """
    if db_path is None:
        from config import AppConfig
        config = AppConfig()
        db_path = config.db_path

    logger.info(f"初始化数据库: {db_path}")
    DatabaseManager.initialize(db_path)

    # 创建所有表（如果不存在）
    engine = DatabaseManager.get_engine()
    Base.metadata.create_all(engine)
    logger.info("数据库表创建/验证完成")


def _get_schema_version(engine) -> int:
    """读取当前数据库的 Schema 版本。"""
    try:
        with engine.connect() as conn:
            result = conn.execute(text("PRAGMA user_version;")).scalar()
            return result or 0
    except OperationalError:
        return 0


def _set_schema_version(engine, version: int) -> None:
    """设置数据库 Schema 版本。"""
    with engine.connect() as conn:
        conn.execute(text(f"PRAGMA user_version = {int(version)};"))
        conn.commit()


def _backfill_content_modified_at(engine) -> None:
    """回填 resource_units.content_modified_at（v3→v4 迁移的存量数据修复）。

    对每个单元，stat 其 media_files 已记录的文件路径，取最新 st_mtime
    作为单元内容的真实修改日期。文件已不可访问（移动/离线/删除）时跳过；
    全部不可访问的单元保持 NULL，显示层回退到 created_at。
    幂等：重复执行结果一致。
    """
    from datetime import datetime

    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT resource_unit_id, path FROM media_files;"
        )).all()
        buckets: dict[int, float] = {}
        for uid, path in rows:
            try:
                m = os.stat(path).st_mtime
            except OSError:
                continue  # 文件缺失/离线，跳过
            buckets[uid] = max(buckets.get(uid, 0.0), m)
        for uid, m in buckets.items():
            conn.execute(
                text("UPDATE resource_units SET content_modified_at = :m WHERE id = :u"),
                {"m": datetime.fromtimestamp(m), "u": uid},
            )
        conn.commit()
    logger.info(f"回填 content_modified_at 完成: {len(buckets)} 个单元")


def _migrate_v4_to_v5(engine) -> None:
    """v4→v5: dedup_file_matches.match_type 增加 'video' 取值。

    视频帧级匹配此前复用 'phash' 落库（见 dedup_engine），导致界面无法区分
    "整图感知哈希命中"与"视频帧命中"。扩展 CHECK 约束后两者可分开记录。

    实现要点：SQLite 无法就地修改 CHECK 约束，按官方推荐走"重建表"——
    用 raw_connection 拿到 DBAPI 连接，先关外键（PRAGMA 在事务内会被忽略，
    必须赶在任何 DML 之前执行），拷数据、换名、重建索引。
    幂等：约束里已含 'video' 时直接返回。
    """
    inspector = inspect(engine)
    if "dedup_file_matches" not in inspector.get_table_names():
        return

    with engine.connect() as conn:
        ddl = conn.execute(text(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='dedup_file_matches'"
        )).scalar() or ""
    if "'video'" in ddl:
        return  # 已是新约束

    types = ", ".join(f"'{e.value}'" for e in MatchType)
    columns = ("id, dedup_result_id, file_a_id, file_b_id, "
               "similarity_score, match_type, created_at")

    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute(_DEDUP_FILE_MATCHES_DDL.format(table="_dfm_v5", types=types))
        cur.execute(
            f"INSERT INTO _dfm_v5 ({columns}) SELECT {columns} FROM dedup_file_matches"
        )
        cur.execute("DROP TABLE dedup_file_matches")
        cur.execute("ALTER TABLE _dfm_v5 RENAME TO dedup_file_matches")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_dedup_file_matches_result "
            "ON dedup_file_matches (dedup_result_id)"
        )
        raw.commit()
        cur.execute("PRAGMA foreign_keys=ON")
    except Exception:
        raw.rollback()
        logger.error("迁移 v4→v5 失败，dedup_file_matches 保持原样")
        raise
    finally:
        raw.close()
    logger.info("迁移 v4→v5: dedup_file_matches.match_type 支持 'video'")


def _migrate_v5_to_v6(engine) -> None:
    """v5→v6: dedup_results 增加 match_level（duplicate / related）。

    "疑似相关"（同演员/同场景/部分重叠）与"重复"共用同一张表与同一套处置语义
    （ignore/whitelist 对两者都适用），因此只是加一列而不是新开表。
    SQLite 的 ADD COLUMN 支持带 CHECK 约束，schema 与全新建库保持一致。
    幂等：列已存在时直接返回。
    """
    inspector = inspect(engine)
    if "dedup_results" not in inspector.get_table_names():
        return
    columns = [c["name"] for c in inspector.get_columns("dedup_results")]
    if "match_level" in columns:
        return

    levels = ", ".join(f"'{e.value}'" for e in MatchLevel)
    with engine.connect() as conn:
        conn.execute(text(
            f"ALTER TABLE dedup_results ADD COLUMN match_level VARCHAR(16) "
            f"NOT NULL DEFAULT '{MatchLevel.DUPLICATE.value}' "
            f"CHECK (match_level IN ({levels}))"
        ))
        conn.commit()
    logger.info("迁移 v5→v6: dedup_results 增加 match_level 列")


def _migrate_v6_to_v7(engine) -> None:
    """v6→v7: 查重分级修正 + 视频人脸多帧抽帧所需的四个新列。

    都是 ADD COLUMN（SQLite 支持带 CHECK 的加列），**不重建表**：

    1. `dedup_results.evidence_kind` —— 区分"有文件重叠的相关"与"只有人脸线索"。
    2. `dedup_file_matches.frame_support` —— 人脸线索的吻合帧数。
    3. `face_vectors.source_ms` —— 视频人脸取自第几毫秒。
    4. `media_files.face_scan_version` —— 该文件的人脸是按哪版抽帧策略扫的。

    必须回填的两处（否则界面会给出错误分类）：
    - `match_types` 为空的旧行只可能是"纯人脸线索"，标成 file 会让它们继续
      混在"疑似相关"里；同时把 match_count 归零 —— 旧值存的是
      evidence_count（含人脸），新语义下"计入判定的文件对数"就是 0。
    - 图片的人脸检测本来就是全图检测（等于"扫过且是最新策略"），
      标成 1 可避免补扫任务把 2085 张图片全部重扫一遍。
    幂等：列已存在时直接返回。
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "dedup_results" not in tables:
        return
    columns = [c["name"] for c in inspector.get_columns("dedup_results")]
    if "evidence_kind" in columns:
        return

    kinds = ", ".join(f"'{e.value}'" for e in EvidenceKind)
    # 按表逐个加列：迁移测试会造"只有 dedup_results"的精简旧库，
    # 因此每张表都要先确认存在，否则整条迁移会在中间炸掉。
    additions = [
        ("dedup_results",
         f"ALTER TABLE dedup_results ADD COLUMN evidence_kind VARCHAR(8) "
         f"NOT NULL DEFAULT '{EvidenceKind.FILE.value}' "
         f"CHECK (evidence_kind IN ({kinds}))"),
        ("dedup_file_matches",
         "ALTER TABLE dedup_file_matches ADD COLUMN frame_support INTEGER "
         "NOT NULL DEFAULT 1"),
        ("face_vectors",
         "ALTER TABLE face_vectors ADD COLUMN source_ms INTEGER"),
        ("media_files",
         "ALTER TABLE media_files ADD COLUMN face_scan_version INTEGER "
         "NOT NULL DEFAULT 0"),
    ]

    with engine.connect() as conn:
        for table, ddl in additions:
            if table not in tables:
                continue
            existing_cols = [c["name"] for c in inspector.get_columns(table)]
            target = ddl.split("ADD COLUMN ", 1)[1].split()[0]
            if target in existing_cols:
                continue
            conn.execute(text(ddl))
        # 回填纯人脸线索行（match_types 为空 ⇔ 无计数匹配）
        if "dedup_results" in tables:
            conn.execute(text(
                "UPDATE dedup_results SET evidence_kind = :face, match_count = 0 "
                "WHERE match_types IS NULL OR match_types = ''"
            ), {"face": EvidenceKind.FACE.value})
        # 图片无需重扫（全图检测不受抽帧策略影响）
        if "media_files" in tables:
            conn.execute(text(
                "UPDATE media_files SET face_scan_version = 1 WHERE media_type = 'image'"
            ))
        conn.commit()
    logger.info("迁移 v6→v7: 查重证据来源 + 人脸多帧抽帧所需字段")


def _migrate_v7_to_v8(engine) -> None:
    """v7→v8: dedup_results 增加 computed_version（区分"旧规则的结论"）。

    v7 迁移只做了"分类搬迁"（把纯人脸行标成 face），**没有也无法重算** ——
    重算需要哈希/人脸向量与引擎，只能在应用里跑。于是升级后用户会看到
    一批"疑似相关"仍是旧规则的结论，甚至出现 match_count(46) > 单元文件数(33)
    这种新规则下不可能的比例。加一列版本号，界面才能提示"需要重新查重"。

    存量行默认 0（= 旧规则），重跑查重时由 upsert 写入当前版本。
    幂等：列已存在时直接返回。
    """
    inspector = inspect(engine)
    if "dedup_results" not in inspector.get_table_names():
        return
    columns = [c["name"] for c in inspector.get_columns("dedup_results")]
    if "computed_version" in columns:
        return

    with engine.connect() as conn:
        conn.execute(text(
            "ALTER TABLE dedup_results ADD COLUMN computed_version INTEGER "
            "NOT NULL DEFAULT 0"
        ))
        conn.commit()
    logger.info("迁移 v7→v8: dedup_results 增加 computed_version（旧结论标记）")


def _migrate_v8_to_v9(engine) -> None:
    """v8→v9: resource_units 增加 exclude_reason（排除起因）。

    为什么必须落库：`status=excluded` 只有一种取值，却有两种恢复语义相反的起因
    （用户手动排除 vs 扫描判定内容消失）。旧实现只能靠 `file_count == 0` 猜后者，
    于是"目录不可达 → 自动排除，但文件记录被刻意保留（file_count > 0）"的记录
    永远无法自动恢复 —— 实测事故：忘插移动盘启动一次，整库进"已忽略"，
    插回盘刷新也回不来（背景见 `docs/active/pitfalls.md`）。

    存量 `excluded` 行保持 NULL（起因不可考）：一律**不**自动恢复，避免升级时
    把用户当年的手动排除悄悄抹掉；要不要恢复由用户在「管理已排除文件夹」里
    显式决定（对话框提供批量恢复）。

    SQLite 的 ADD COLUMN 支持带 CHECK，schema 与全新建库保持一致。
    幂等：列已存在时直接返回。
    """
    inspector = inspect(engine)
    if "resource_units" not in inspector.get_table_names():
        return
    columns = [c["name"] for c in inspector.get_columns("resource_units")]
    if "exclude_reason" in columns:
        return

    reasons = ", ".join(f"'{e.value}'" for e in ExcludeReason)
    with engine.connect() as conn:
        conn.execute(text(
            f"ALTER TABLE resource_units ADD COLUMN exclude_reason VARCHAR(16) "
            f"CHECK (exclude_reason IS NULL OR exclude_reason IN ({reasons}))"
        ))
        conn.commit()
    logger.info("迁移 v8→v9: resource_units 增加 exclude_reason（排除起因）")


def _migrate_v9_to_v10(engine) -> None:
    """v9→v10: resource_units 增加 is_loose，新增 folder_rules 表。

    幂等：列/表已存在时直接跳过。
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "resource_units" in tables:
        columns = [c["name"] for c in inspector.get_columns("resource_units")]
        if "is_loose" not in columns:
            with engine.connect() as conn:
                conn.execute(text(
                    "ALTER TABLE resource_units ADD COLUMN is_loose BOOLEAN "
                    "NOT NULL DEFAULT 0"
                ))
                conn.commit()
            logger.info("迁移 v9→v10: resource_units 增加 is_loose 列")
    if "folder_rules" not in tables:
        FolderRule.__table__.create(bind=engine, checkfirst=True)
        logger.info("迁移 v9→v10: 创建 folder_rules 表")


def migrate_db() -> None:
    """执行数据库迁移（当 Schema 版本变更时）。"""
    engine = DatabaseManager.get_engine()
    current = _get_schema_version(engine)
    logger.info(f"数据库当前版本: v{current}，目标版本: v{CURRENT_SCHEMA_VERSION}")

    if current >= CURRENT_SCHEMA_VERSION:
        return

    # 逐版本迁移
    if current < 1:
        _set_schema_version(engine, 1)
        current = 1

    if current < 2:
        inspector = inspect(engine)
        columns = [c["name"] for c in inspector.get_columns("resource_units")]
        if "cover_path" not in columns:
            with engine.connect() as conn:
                conn.execute(text(
                    "ALTER TABLE resource_units ADD COLUMN cover_path VARCHAR(2048);"
                ))
                conn.commit()
                logger.info("迁移 v1→v2: 添加 resource_units.cover_path 列")
        _set_schema_version(engine, 2)
        current = 2

    if current < 3:
        inspector = inspect(engine)
        tables = [t for t in inspector.get_table_names()]
        if "file_tags" not in tables:
            with engine.connect() as conn:
                conn.execute(text("""
                    CREATE TABLE file_tags (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name VARCHAR(64) NOT NULL UNIQUE,
                        color VARCHAR(7),
                        created_at DATETIME NOT NULL DEFAULT (CURRENT_TIMESTAMP)
                    );
                """))
                conn.execute(text("""
                    CREATE TABLE file_tag_mappings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        file_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
                        tag_id INTEGER NOT NULL REFERENCES file_tags(id) ON DELETE CASCADE,
                        created_at DATETIME NOT NULL DEFAULT (CURRENT_TIMESTAMP),
                        UNIQUE(file_id, tag_id)
                    );
                """))
                conn.execute(text("CREATE INDEX ix_file_tag_mappings_file ON file_tag_mappings(file_id);"))
                conn.execute(text("CREATE INDEX ix_file_tag_mappings_tag ON file_tag_mappings(tag_id);"))
                conn.commit()
                logger.info("迁移 v2→v3: 创建 file_tags 和 file_tag_mappings 表")
        _set_schema_version(engine, 3)
        current = 3

    if current < 4:
        inspector = inspect(engine)
        columns = [c["name"] for c in inspector.get_columns("resource_units")]
        if "content_modified_at" not in columns:
            with engine.connect() as conn:
                conn.execute(text(
                    "ALTER TABLE resource_units ADD COLUMN content_modified_at DATETIME;"
                ))
                conn.commit()
                logger.info("迁移 v3→v4: 添加 resource_units.content_modified_at 列")
        # 存量数据回填（幂等）：以文件真实 mtime 修复单元内容日期
        _backfill_content_modified_at(engine)
        _set_schema_version(engine, 4)
        current = 4

    if current < 5:
        _migrate_v4_to_v5(engine)
        _set_schema_version(engine, 5)
        current = 5

    if current < 6:
        _migrate_v5_to_v6(engine)
        _set_schema_version(engine, 6)
        current = 6

    if current < 7:
        _migrate_v6_to_v7(engine)
        _set_schema_version(engine, 7)
        current = 7

    if current < 8:
        _migrate_v7_to_v8(engine)
        _set_schema_version(engine, 8)
        current = 8

    if current < 9:
        _migrate_v8_to_v9(engine)
        _set_schema_version(engine, 9)
        current = 9

    if current < 10:
        _migrate_v9_to_v10(engine)
        _set_schema_version(engine, 10)
        current = 10

    logger.info(f"数据库迁移完成，当前版本: v{current}")


def drop_all_tables() -> None:
    """删除所有表（仅限开发调试使用，生产环境勿调用）。"""
    engine = DatabaseManager.get_engine()
    Base.metadata.drop_all(engine)
    logger.warning("所有数据库表已被删除！")


def reset_db(db_path: Optional[Path] = None) -> None:
    """重置数据库：删除所有数据并重建表结构。

    参数:
        db_path: 数据库文件路径，默认使用配置中的值。
    """
    if db_path is None:
        from config import AppConfig
        config = AppConfig()
        db_path = config.db_path

    logger.info(f"正在重置数据库: {db_path}")
    DatabaseManager.dispose()

    # 删除数据库文件（如果存在）
    if db_path.exists():
        try:
            db_path.unlink()
            logger.info(f"已删除数据库文件: {db_path}")
        except PermissionError as e:
            logger.error(f"无法删除数据库文件: {e}")
            raise

    # 重新初始化（重建引擎和表结构）
    init_db(db_path)
    logger.info("数据库重置完成")
