import json
import logging

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from ..core.config import settings
from .models import Base

logger = logging.getLogger(__name__)


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _install_sqlite_pragmas(engine: AsyncEngine) -> None:
    """B-7：给 SQLite 连接设置并发相关 PRAGMA（仅 sqlite 引擎调用）。

    - `journal_mode=WAL`：读写不再互相阻塞。默认的 rollback journal 下，
      build worker 每章多次 commit，会与 prepare 后台、JobTask 看门狗、API 请求
      抢同一把写锁，很容易触发 `database is locked`——而该异常在 worker 内会被
      当作「整章失败」降级成静音占位。
    - `busy_timeout=30000`：遇到锁时最多等 30s 再报错；长事务已尽量拆短，
      但 prepare 写回/构建仍可能与写作记账并发。
    - `synchronous=NORMAL`：WAL 下的推荐搭配，兼顾安全与写入吞吐。

    说明：这里**不**开启 `foreign_keys=ON`。本项目的级联删除全部由 ORM 的
    `cascade="all, delete-orphan"` 显式完成（见 delete_project 等），开启 FK
    强制校验收益很小，但若历史库中存在悬挂外键，会直接导致写入被拒 —— 风险
    大于收益，故暂不开启。
    """

    @event.listens_for(engine.sync_engine, "connect")
    def _set_pragmas(dbapi_conn, _connection_record):  # noqa: ANN001
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        is_sqlite = "sqlite" in settings.DATABASE_URL
        _engine = create_async_engine(
            settings.DATABASE_URL,
            echo=False,
            future=True,
            connect_args={"check_same_thread": False, "timeout": 30} if is_sqlite else {},
        )
        if is_sqlite:
            _install_sqlite_pragmas(_engine)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            get_engine(),
            expire_on_commit=False,
            class_=AsyncSession,
        )
    return _session_factory


# Job 表新增字段（用于从旧 schema 迁移）
# 列名 -> CREATE TABLE 时的 DDL 定义
_JOB_NEW_COLUMNS = {
    "is_book": "BOOLEAN DEFAULT 0",
    "source_filename": "VARCHAR(256)",
    "book_title": "VARCHAR(256)",
    "book_status": "VARCHAR(32)",
    "completed_chapters": "INTEGER DEFAULT 0",
    "progress_msg": "VARCHAR(256)",
    "chapters_json": "TEXT",
    "total_size_bytes": "INTEGER",
    "zip_filename": "VARCHAR(256)",
}

# Doubao 扩展：项目/构建新增列（FR-18/FR-19）
_PROJECT_NEW_COLUMNS = {
    "source_file_key": "VARCHAR(512)",
    "book_category": "VARCHAR(64)",
    "selling_points": "TEXT",
    "ximalaya_tags_json": "TEXT",
    "cover_key": "VARCHAR(512)",
    "cover_status": "VARCHAR(24)",
    "cover_progress": "INTEGER DEFAULT 0",
    "cover_error": "VARCHAR(512)",
    "default_tts_provider": "VARCHAR(32)",
    "default_build_mode": "VARCHAR(32)",
    # P1 #5：资源归属字段
    "owner_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
}
_BUILD_NEW_COLUMNS = {
    # 注意：必须保留 SQL 级默认值，旧行自动补齐 classic / minimax（符合 T-TR3 向后兼容）
    "mode": "VARCHAR(32) DEFAULT 'classic'",
    "tts_provider": "VARCHAR(32) DEFAULT 'minimax'",
    "default_male_voice_id": "VARCHAR(128) DEFAULT ''",
    "default_female_voice_id": "VARCHAR(128) DEFAULT ''",
    "tts_model_id": "VARCHAR(64) DEFAULT ''",
    # 情感/语气配置快照 + TTS 用量
    "narrator_emotion": "VARCHAR(32) DEFAULT ''",
    "narrator_instruction": "VARCHAR(512) DEFAULT ''",
    "tts_calls": "INTEGER DEFAULT 0",
    "tts_chars": "INTEGER DEFAULT 0",
    # F-7：ZIP 分片清单（JSON）；NULL = 老库单包
    "zip_filenames_json": "TEXT",
    # H-4/H-5：结构化进度元数据（phase / rate / remaining / quality）
    "progress_meta_json": "TEXT",
}
# 对白：逐段语音指令（豆包 2.0 context_texts，旧库补列；空串=不下发）
_PROJECT_DIALOGUES_NEW_COLUMNS = {
    "instruction": "VARCHAR(512) DEFAULT ''",
    # 逐段情绪标签（MiniMax 用）：happy/sad/angry/fearful/surprised/disgusted/calm
    "emotion": "VARCHAR(16) DEFAULT ''",
}

# CreationJob 扩展（novel 创作归属 / 进度）——create_all 不会给旧表加列，需显式补列
_CREATION_JOB_NEW_COLUMNS = {
    "owner_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
    "progress_json": "TEXT",
    "final_md_key": "VARCHAR(512)",
    # W405：小说起名槽位快照 + 改名计数 + 跳过起名；旧行 NULL / 0 / 0
    "name_slots_json": "TEXT",
    "names_version": "INTEGER DEFAULT 0",
    "names_skipped": "BOOLEAN DEFAULT 0",
}

# 小说章节草稿：正文对象存储 key（本地 body_path 语义不变）
_NOVEL_CHAPTER_DRAFT_NEW_COLUMNS = {
    "body_key": "VARCHAR(512)",
}

# DramaProject 扩展（AI 漫剧 §6.1）——旧库启动自动 ALTER 补列
_DRAMA_PROJECT_NEW_COLUMNS = {
    "source_type": "VARCHAR(16) DEFAULT 'manual'",
    "script_source_text": "TEXT",
    "narrator_voice_id": "VARCHAR(64)",
    "budget_cny": "REAL DEFAULT 8.0",
    "spent_cny": "REAL DEFAULT 0.0",
    "prompt_version": "VARCHAR(16)",
    "outline_json": "TEXT",
    "libtv_project_uuid": "VARCHAR(64)",
    # W246 项目冻结（null = 未冻结）；旧行默认 NULL
    "frozen_at": "DATETIME",
    "frozen_reason": "VARCHAR(512)",
    # W250 D：项目级原创风险 + 最近一次证据；旧行默认 NULL
    "originality_risk": "VARCHAR(8)",
    "originality_check_id": "INTEGER",
    # W399：起名槽位快照 + 改名计数 + 跳过起名；旧行 NULL / 0 / 0
    "name_slots_json": "TEXT",
    "names_version": "INTEGER DEFAULT 0",
    "names_skipped": "BOOLEAN DEFAULT 0",
}

# 五层剧本结构新增列（§6.2.1）——旧库启动自动 ALTER 补列
_DRAMA_EPISODE_NEW_COLUMNS = {
    "script_json": "TEXT",
    "scenes_json": "TEXT",
    "compose_key": "VARCHAR(512)",
    # 三层大纲 / 千集结构（W66 阶段 1）
    "volume_id": "VARCHAR(64)",
    "logline": "TEXT",
    "outline_json": "TEXT",
    "continuity_state_json": "TEXT",
    "text_status": "VARCHAR(32) DEFAULT 'draft'",
    # W107 结构重复风险报告（只告警，见 services/drama/risk.py）
    "risk_warn_json": "TEXT",
    # W204：下游失效标记（§A.5）与本集自动质量重试计数（§E.1）。旧行默认空/0。
    "content_stale_json": "TEXT NOT NULL DEFAULT '{}'",
    "quality_retry_count": "INTEGER NOT NULL DEFAULT 0",
}
_DRAMA_ASSET_NEW_COLUMNS = {
    "image_key": "VARCHAR(512)",
    "role_type": "VARCHAR(32)",
    "drama_function": "VARCHAR(256)",
    "profile_json": "TEXT DEFAULT '{}'",
    "first_episode": "INTEGER",
    "key_episodes_json": "TEXT DEFAULT '[]'",
    "voice_speed": "REAL",
    "voice_pitch": "REAL",
}
_INSPIRATION_ITEM_NEW_COLUMNS = {
    # W248 A：需求格 id；W248 C5：跨天重复指向最早条目（不删条）
    "demand_cell_id": "VARCHAR(32)",
    "duplicate_of_id": "INTEGER",
    # W250 D：原创闸门状态；旧行默认 unchecked（未检查 ≠ 通过）
    "originality_status": "VARCHAR(16) NOT NULL DEFAULT 'unchecked'",
    # W393：起名槽位规格（只存规格，不存候选）；旧行 NULL，无默认值
    "name_slots_json": "TEXT",
    # W452：长线目标结构 JSON；旧行为 NULL，读侧按 {} 兜底
    "story_arc_json": "TEXT",
}
_INSPIRATION_RUN_NEW_COLUMNS = {
    # W248 C3：query 矩阵落库，指标脚本算周覆盖
    "query_plan_json": "TEXT DEFAULT '{}'",
    # W250 D4：adopted 重新生成必须显式 force + 原因，原因随 run 留痕
    "regenerate_reason": "VARCHAR(512)",
}
_INSPIRATION_SOURCE_NEW_COLUMNS = {
    # W143：失败类型另存一列，页面/接口不必依赖退避 JSON（手测失败不写退避）
    "last_error_kind": "VARCHAR(32)",
}
_DRAMA_SHOT_NEW_COLUMNS = {
    "scene_no": "VARCHAR(16)",
    "image_key": "VARCHAR(512)",
    "audio_key": "VARCHAR(512)",
    "video_key": "VARCHAR(512)",
    "audio_warn": "VARCHAR(256)",
    "speaker_warn_json": "TEXT DEFAULT '[]'",
    # 一场一镜（scene 模式）：参考图清单 + 拆段尾帧续接来源（L1 契约 / 段间拼接检查用）
    "ref_manifest_json": "TEXT DEFAULT '[]'",
    "preflight_warn_json": "TEXT DEFAULT '[]'",
    # W86 镜头语言（LibTV 物理列名）
    "shotSize": "VARCHAR(16) NOT NULL DEFAULT ''",
    "characterAction": "TEXT NOT NULL DEFAULT ''",
    "sceneTags": "TEXT NOT NULL DEFAULT '[]'",
    "lightingAndAtmosphere": "TEXT NOT NULL DEFAULT ''",
    "audioEffects": "TEXT NOT NULL DEFAULT ''",
    "shot_language_json": "TEXT NOT NULL DEFAULT '{}'",
    # W123 站位与视线（JSON 投影；老行读回 {}，渲染时确定性补默认值）
    "staging": "TEXT NOT NULL DEFAULT '{}'",
    "eyeline": "TEXT NOT NULL DEFAULT '{}'",
    "chain_from_shot_id": "INTEGER",
    # W78 资产状态版本：本镜锁定的 {asset_id: drama_asset_states.id}（空 = 回退 default）
    "asset_state_map_json": "TEXT DEFAULT '{}'",
    # W204：自动质量重试次数 + 最近一次完整 image_qa 结果（§D/§E）。旧行 0 / NULL。
    "image_attempt": "INTEGER NOT NULL DEFAULT 0",
    "image_qa_json": "TEXT",
    # W229：本次出图使用的提示词模板版本（旧行 NULL，不回填）。
    "image_prompt_version": "VARCHAR(32)",
}

# 漫剧成本账本扩展（W150）：LibTV 积分记账。
# credits 可空：单价缺失时写 NULL（未知），历史行不回填；cny_unknown 标记 CNY 未知。
_DRAMA_USAGE_NEW_COLUMNS = {
    "credits": "REAL",
    "cny_unknown": "INTEGER NOT NULL DEFAULT 0",
    # W193：生成三态记账。旧行按 ALTER 的 DEFAULT 回填 succeeded/1，无需数据迁移。
    "status": "VARCHAR(16) NOT NULL DEFAULT 'succeeded'",
    "attempt": "INTEGER NOT NULL DEFAULT 1",
    "reason": "VARCHAR(256)",
    "refunded_credits": "REAL",
    # W204：退款确认态 + 记账对象（旧行默认 not_applicable / NULL，不回填）。
    "refund_state": "VARCHAR(16) NOT NULL DEFAULT 'not_applicable'",
    "object_type": "VARCHAR(16)",
    "object_id": "VARCHAR(64)",
}

# 需要在旧库上补建的索引（SQLAlchemy 的 create_all 只对「新建的表」建索引，
# 已存在的表不会补建 → 必须显式 CREATE INDEX IF NOT EXISTS）。
# 命名与 models.py 的 Index(...) 保持一致，便于对照。
_NEW_INDEXES: tuple[tuple[str, str, str], ...] = (
    (
        "ix_project_dialogues_project_chapter",
        "project_dialogues",
        "CREATE INDEX IF NOT EXISTS ix_project_dialogues_project_chapter "
        "ON project_dialogues (project_id, chapter_idx)",
    ),
    # 「灵感」功能（inspiration）—— 见 docs/inspiration-ps.md §6。
    # 表是新建的，create_all 会建索引；这里补一份幂等 DDL 兜底「表已存在但
    # 索引缺失」的中间部署状态（与 create_all 只对新建表建索引的语义一致）。
    (
        "ix_inspiration_runs_owner_date",
        "inspiration_runs",
        "CREATE INDEX IF NOT EXISTS ix_inspiration_runs_owner_date "
        "ON inspiration_runs (owner_user_id, run_date)",
    ),
    (
        "ux_inspiration_runs_auto_date",
        "inspiration_runs",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_inspiration_runs_auto_date "
        "ON inspiration_runs (run_date) WHERE trigger IN ('auto','auto_catchup')",
    ),
    (
        "ix_inspiration_items_owner_date",
        "inspiration_items",
        "CREATE INDEX IF NOT EXISTS ix_inspiration_items_owner_date "
        "ON inspiration_items (owner_user_id, item_date)",
    ),
    (
        "ix_inspiration_items_status",
        "inspiration_items",
        "CREATE INDEX IF NOT EXISTS ix_inspiration_items_status "
        "ON inspiration_items (status)",
    ),
    (
        "ix_inspiration_items_dedupe",
        "inspiration_items",
        "CREATE INDEX IF NOT EXISTS ix_inspiration_items_dedupe "
        "ON inspiration_items (dedupe_key)",
    ),
    (
        "ix_inspiration_item_sources_item",
        "inspiration_item_sources",
        "CREATE INDEX IF NOT EXISTS ix_inspiration_item_sources_item "
        "ON inspiration_item_sources (item_id)",
    ),
    # W250：原创证据表（新表由 create_all 建；这里幂等兜底中间部署状态）
    # W393：起名台账（新表由 create_all 建；这两条幂等兜底部分唯一索引）
    (
        "ux_name_ledger_slot",
        "name_ledger",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_name_ledger_slot "
        "ON name_ledger (owner_type, owner_id, slot) WHERE superseded = 0",
    ),
    (
        "ux_name_ledger_active_name",
        "name_ledger",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_name_ledger_active_name "
        "ON name_ledger (owner_type, owner_id, normalized_name) "
        "WHERE superseded = 0 AND name IS NOT NULL",
    ),
    (
        "ix_orig_check_item",
        "inspiration_originality_check",
        "CREATE INDEX IF NOT EXISTS ix_orig_check_item "
        "ON inspiration_originality_check (item_id, is_current)",
    ),
    (
        "ix_orig_check_status",
        "inspiration_originality_check",
        "CREATE INDEX IF NOT EXISTS ix_orig_check_status "
        "ON inspiration_originality_check (status)",
    ),
    (
        "ix_orig_check_hash",
        "inspiration_originality_check",
        "CREATE INDEX IF NOT EXISTS ix_orig_check_hash "
        "ON inspiration_originality_check (item_id, elements_hash, is_current)",
    ),
    (
        "ux_drama_projects_source_insp",
        "drama_projects",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_projects_source_insp "
        "ON drama_projects (source_inspiration_id) WHERE source_inspiration_id IS NOT NULL",
    ),
    # 「AI 漫剧」新表索引（§6.2）—— 幂等兜底（create_all 只对新建表建索引）
    (
        "ux_drama_episodes_drama_idx",
        "drama_episodes",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_episodes_drama_idx "
        "ON drama_episodes (drama_id, idx)",
    ),
    (
        "ix_drama_assets_drama",
        "drama_assets",
        "CREATE INDEX IF NOT EXISTS ix_drama_assets_drama ON drama_assets (drama_id)",
    ),
    (
        "ux_drama_shots_ep_idx",
        "drama_shots",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_shots_ep_idx "
        "ON drama_shots (episode_id, idx)",
    ),
    (
        "ix_drama_shots_drama_ep",
        "drama_shots",
        "CREATE INDEX IF NOT EXISTS ix_drama_shots_drama_ep "
        "ON drama_shots (drama_id, episode_id)",
    ),
    (
        "ix_drama_task_drama",
        "drama_generation_task",
        "CREATE INDEX IF NOT EXISTS ix_drama_task_drama "
        "ON drama_generation_task (drama_id, created_at)",
    ),
    # 千集结构新表索引（新表由 create_all 建；这里幂等兜底）
    (
        "ux_drama_volumes_drama_seq",
        "drama_volumes",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_volumes_drama_seq "
        "ON drama_volumes (drama_id, seq)",
    ),
    (
        "ux_drama_facts_drama_key",
        "drama_facts",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_facts_drama_key "
        "ON drama_facts (drama_id, fact_key)",
    ),
    (
        "ix_drama_fact_usage_episode",
        "drama_fact_usage",
        "CREATE INDEX IF NOT EXISTS ix_drama_fact_usage_episode "
        "ON drama_fact_usage (episode_id)",
    ),
    (
        "ix_drama_fact_usage_key",
        "drama_fact_usage",
        "CREATE INDEX IF NOT EXISTS ix_drama_fact_usage_key "
        "ON drama_fact_usage (fact_key)",
    ),
    (
        "ix_drama_task_status",
        "drama_generation_task",
        "CREATE INDEX IF NOT EXISTS ix_drama_task_status "
        "ON drama_generation_task (status)",
    ),
    (
        "ix_drama_queue_status",
        "drama_queue_items",
        "CREATE INDEX IF NOT EXISTS ix_drama_queue_status ON drama_queue_items (status)",
    ),
    (
        "ix_drama_usage_drama",
        "drama_usage",
        "CREATE INDEX IF NOT EXISTS ix_drama_usage_drama ON drama_usage (drama_id, created_at)",
    ),
    (
        "ix_drama_usage_episode",
        "drama_usage",
        "CREATE INDEX IF NOT EXISTS ix_drama_usage_episode ON drama_usage (episode_id)",
    ),
    # 五层剧本：资产业务键唯一（id 稳定性依赖；补建前需先去重，§6.2.1）
    (
        "ux_drama_assets_drama_kind_name",
        "drama_assets",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_assets_drama_kind_name "
        "ON drama_assets (drama_id, kind, name)",
    ),
    # W78 资产状态版本：业务键 (asset_id, state_key, version) 唯一 + 按资产取版本
    (
        "ux_drama_asset_states_ver",
        "drama_asset_states",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_asset_states_ver "
        "ON drama_asset_states (asset_id, state_key, version)",
    ),
    (
        "ix_drama_asset_states_asset_key",
        "drama_asset_states",
        "CREATE INDEX IF NOT EXISTS ix_drama_asset_states_asset_key "
        "ON drama_asset_states (asset_id, state_key)",
    ),
    # W204：按对象追溯 attempt / 对账（旧表补列后必须显式补索引，create_all 不管旧表）
    (
        "ix_drama_usage_object",
        "drama_usage",
        "CREATE INDEX IF NOT EXISTS ix_drama_usage_object "
        "ON drama_usage (drama_id, object_type, object_id, kind)",
    ),
    # W204：三张新表（create_all 只对新建的表建索引；这里幂等兜底「表在、索引缺」）
    (
        "ux_drama_content_version",
        "drama_content_version",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_content_version "
        "ON drama_content_version (drama_id, target_type, target_id, version)",
    ),
    (
        "ix_drama_content_version_target",
        "drama_content_version",
        "CREATE INDEX IF NOT EXISTS ix_drama_content_version_target "
        "ON drama_content_version (drama_id, target_type, target_id, version)",
    ),
    (
        "ix_drama_content_version_drama_id",
        "drama_content_version",
        "CREATE INDEX IF NOT EXISTS ix_drama_content_version_drama_id "
        "ON drama_content_version (drama_id)",
    ),
    (
        "ix_drama_content_invalidation_drama",
        "drama_content_invalidation",
        "CREATE INDEX IF NOT EXISTS ix_drama_content_invalidation_drama "
        "ON drama_content_invalidation (drama_id)",
    ),
    (
        "ux_drama_shot_candidates_attempt",
        "drama_shot_candidates",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_drama_shot_candidates_attempt "
        "ON drama_shot_candidates (shot_id, kind, attempt)",
    ),
    (
        "ix_drama_shot_candidates_shot_kind_status",
        "drama_shot_candidates",
        "CREATE INDEX IF NOT EXISTS ix_drama_shot_candidates_shot_kind_status "
        "ON drama_shot_candidates (shot_id, kind, status)",
    ),
    (
        "ix_drama_shot_candidates_drama_id",
        "drama_shot_candidates",
        "CREATE INDEX IF NOT EXISTS ix_drama_shot_candidates_drama_id "
        "ON drama_shot_candidates (drama_id)",
    ),
    (
        "ix_drama_shot_candidates_episode_id",
        "drama_shot_candidates",
        "CREATE INDEX IF NOT EXISTS ix_drama_shot_candidates_episode_id "
        "ON drama_shot_candidates (episode_id)",
    ),
    (
        "ix_drama_shot_candidates_shot_id",
        "drama_shot_candidates",
        "CREATE INDEX IF NOT EXISTS ix_drama_shot_candidates_shot_id "
        "ON drama_shot_candidates (shot_id)",
    ),
)


def _dedupe_drama_assets_sync(conn, tables) -> None:
    """补建 (drama_id, kind, name) 唯一索引前先合并存量重复资产。

    旧逻辑每次整批替换资产，理论上不会残留重复；这里做防御性处理：保留 id
    最小的一行，把分镜里对重复 id 的引用改指向保留行，再删除重复行。
    任何一步失败只告警，不中断启动（索引建不上会在下次启动再试）。
    """
    if "drama_assets" not in tables:
        return
    try:
        groups = conn.execute(text(
            "SELECT drama_id, kind, name, MIN(id) AS keep_id FROM drama_assets "
            "GROUP BY drama_id, kind, name HAVING COUNT(*) > 1"
        )).fetchall()
    except Exception as e:  # noqa: BLE001
        logger.warning("[schema] 检查重复漫剧资产失败: %s", e)
        return
    if not groups:
        return
    merged = 0
    for drama_id, kind, name, keep_id in groups:
        try:
            rows = conn.execute(text(
                "SELECT id FROM drama_assets WHERE drama_id=:d AND kind=:k "
                "AND name=:n AND id<>:keep"
            ), {"d": drama_id, "k": kind, "n": name, "keep": int(keep_id)}).fetchall()
        except Exception as e:  # noqa: BLE001
            logger.warning("[schema] 查询重复漫剧资产失败: %s", e)
            continue
        dup_ids = [int(r[0]) for r in rows]
        if not dup_ids:
            continue
        if "drama_shots" in tables:
            try:
                shots = conn.execute(text(
                    "SELECT id, asset_ids_json, scene_asset_id FROM drama_shots "
                    "WHERE drama_id=:d"
                ), {"d": drama_id}).fetchall()
            except Exception as e:  # noqa: BLE001
                logger.warning("[schema] 读取分镜引用失败: %s", e)
                shots = []
            for shot_id, ids_json, scene_asset_id in shots:
                try:
                    ids = json.loads(ids_json or "[]")
                    if not isinstance(ids, list):
                        ids = []
                except (TypeError, ValueError):
                    ids = []
                new_ids = [int(keep_id) if (isinstance(x, int) and x in dup_ids) else x
                           for x in ids]
                new_scene = int(keep_id) if scene_asset_id in dup_ids else scene_asset_id
                if new_ids != ids or new_scene != scene_asset_id:
                    conn.execute(text(
                        "UPDATE drama_shots SET asset_ids_json=:j, scene_asset_id=:s "
                        "WHERE id=:i"
                    ), {"j": json.dumps(new_ids, ensure_ascii=False),
                        "s": new_scene, "i": shot_id})
        for dup in dup_ids:
            conn.execute(text("DELETE FROM drama_assets WHERE id=:i"), {"i": dup})
        merged += len(dup_ids)
    if merged:
        logger.warning("[schema] 合并重复漫剧资产 %d 行后补建唯一索引", merged)


def _drop_stale_notnull_columns_sync(conn, insp, tables) -> tuple[list[str], list[str]]:
    """H-29：删除「表里有、ORM 没有、NOT NULL 且无默认值」的僵尸列。

    返回 (已删列, 删不掉仍残留的列)。残留场景：SQLite < 3.35 不支持
    DROP COLUMN（现在极罕见）或权限异常——此时把列名记进
    _SCHEMA_ISSUES，prepare 入口会 fail-fast 拒跑（零 LLM 消耗），
    绝不让「全量跑完才在写库时炸」的烧钱循环再发生。
    """
    dropped: list[str] = []
    kept: list[str] = []
    for table_name, orm_table in Base.metadata.tables.items():
        if table_name not in tables:
            continue
        orm_cols = set(orm_table.columns.keys())
        # PRAGMA table_info 行: (cid, name, type, notnull, dflt_value, pk)
        for row in conn.execute(text(f'PRAGMA table_info("{table_name}")')):
            col_name, notnull, dflt, pk = row[1], row[3], row[4], row[5]
            if pk or col_name in orm_cols:
                continue
            if not notnull or dflt is not None:
                continue  # 可空或带默认：INSERT 能成功，留着无害
            try:
                conn.execute(
                    text(f'ALTER TABLE "{table_name}" DROP COLUMN "{col_name}"')
                )
                dropped.append(f"{table_name}.{col_name}")
            except Exception as e:
                kept.append(f"{table_name}.{col_name}")
                logger.error(
                    f"[migrate] H-29 无法删除遗留 NOT NULL 列 "
                    f"{table_name}.{col_name}（{type(e).__name__}: {e}）。"
                    f"prepare 将被阻止以免烧 LLM 配额后写库报废；"
                    f"请升级 SQLite(≥3.35) 或手动执行: "
                    f'ALTER TABLE "{table_name}" DROP COLUMN "{col_name}";'
                )
    return dropped, kept


def _verify_schema_health_sync(conn, kept_stale: list[str]) -> None:
    """H-29：迁移后校验核心表可写性，残留问题记入进程级 _SCHEMA_ISSUES。

    prepare 入口（trigger_prepare_project）每次启动前调 schema_issues()
    检查——有残留问题时直接 fail 项目，last_error 给出手动修复指引，
    保证零 LLM 消耗（而不是烧完整轮配额后才在收尾写库时 IntegrityError）。
    """
    global _SCHEMA_ISSUES
    issues: list[str] = list(kept_stale)
    if issues:
        _SCHEMA_ISSUES = issues
        logger.error(
            f"[migrate] H-29 检测到 {len(issues)} 个无法自动清理的 schema 残留列，"
            f"prepare 将 fail-fast 拒跑: {issues}"
        )
    else:
        _SCHEMA_ISSUES = []


# 进程级 schema 残留问题（H-29 fail-fast 用；None=未检查，[]=健康）
_SCHEMA_ISSUES: list[str] | None = None


def schema_issues() -> list[str]:
    """H-29：返回启动迁移后仍残留的 schema 问题（空列表 = 健康/未启用 DB）。"""
    return list(_SCHEMA_ISSUES or [])


def _backfill_drama_three_layer_sync(conn, tables) -> None:
    """旧库回填：按 DRAMA_VOLUME_SIZE 给已有集分配卷、按 script_json 推断 text_status。

    幂等：只处理 volume_id 为空的集；text_status 只把「已有 script_json 但仍是 draft」
    的集升级为 scripted，不覆盖 outline_ready/confirmed/degraded 等业务状态。
    """
    if "drama_episodes" not in tables:
        return
    try:
        conn.execute(text(
            "UPDATE drama_episodes SET text_status='scripted' "
            "WHERE script_json IS NOT NULL AND TRIM(script_json) != '' "
            "AND (text_status IS NULL OR text_status = 'draft')"
        ))
    except Exception as e:  # noqa: BLE001
        logger.warning("[migrate] W66 text_status 回填失败: %s: %s", type(e).__name__, e)

    if "drama_volumes" not in tables:
        return
    try:
        size = max(1, int(getattr(settings, "DRAMA_VOLUME_SIZE", 20) or 20))
        dramas = [
            r[0] for r in conn.execute(text(
                "SELECT DISTINCT drama_id FROM drama_episodes WHERE volume_id IS NULL"
            )).fetchall()
        ]
        if not dramas:
            return
        from datetime import datetime as _dt
        import uuid as _uuid
        now = _dt.utcnow()
        for did in dramas:
            vol_rows = conn.execute(
                text("SELECT id, seq FROM drama_volumes WHERE drama_id = :d"), {"d": did},
            ).fetchall()
            by_seq = {int(r[1]): r[0] for r in vol_rows}
            eps = conn.execute(text(
                "SELECT id, idx FROM drama_episodes WHERE drama_id = :d AND volume_id IS NULL"
            ), {"d": did}).fetchall()
            for ep_id, idx in eps:
                seq = (int(idx) + size - 1) // size
                vid = by_seq.get(seq)
                if not vid:
                    vid = _uuid.uuid4().hex
                    conn.execute(text(
                        "INSERT INTO drama_volumes "
                        "(id, drama_id, seq, title, summary, status, created_at, updated_at) "
                        "VALUES (:id, :d, :s, :t, NULL, 'draft', :now, :now)"
                    ), {"id": vid, "d": did, "s": seq, "t": f"第 {seq} 卷", "now": now})
                    by_seq[seq] = vid
                conn.execute(
                    text("UPDATE drama_episodes SET volume_id = :v WHERE id = :e"),
                    {"v": vid, "e": ep_id},
                )
        logger.info("[migrate] W66 已为 %d 个项目回填卷归属", len(dramas))
    except Exception as e:  # noqa: BLE001
        logger.warning("[migrate] W66 卷归属回填失败（读取侧会按 idx 推导）: %s: %s",
                       type(e).__name__, e)


def _backfill_drama_asset_states_sync(conn, tables) -> None:
    """W78 旧库回填：每条既有资产补一条 default 状态（state_key='default', version=1）。

    幂等：只处理「还没有任何状态行」的资产（NOT EXISTS 子查询），重复启动不重复插入。
    字段来源：locked_prompt ← `desc_json.locked_prompt`；image_path / image_key /
    image_seed ← 资产同名字段（default 状态首次沿用既有文件，不重出图）；
    image_status：有图 imaged，无图 pending。
    """
    if "drama_assets" not in tables or "drama_asset_states" not in tables:
        return
    try:
        rows = conn.execute(text(
            "SELECT a.id, a.desc_json, a.image_path, a.image_key, a.image_seed "
            "FROM drama_assets a WHERE NOT EXISTS ("
            "SELECT 1 FROM drama_asset_states st WHERE st.asset_id = a.id)"
        )).fetchall()
    except Exception as e:  # noqa: BLE001 - 回填失败不阻断启动（读取侧有 default 回落）
        logger.warning("[migrate] W78 资产状态回填读取失败: %s: %s", type(e).__name__, e)
        return
    if not rows:
        return
    from datetime import datetime as _dt

    now = _dt.utcnow()
    inserted = 0
    for asset_id, desc_json, image_path, image_key, image_seed in rows:
        locked = ""
        try:
            desc = json.loads(desc_json or "{}")
        except (TypeError, ValueError):
            desc = {}
        if isinstance(desc, dict):
            locked = str(desc.get("locked_prompt") or "")
        has_image = bool(str(image_path or "").strip())
        try:
            conn.execute(text(
                "INSERT INTO drama_asset_states "
                "(asset_id, state_key, label, overrides_json, locked_prompt, image_path, "
                " image_key, image_seed, image_status, version, created_at, updated_at) "
                "VALUES (:aid, 'default', '默认', '{}', :locked, :path, :key, :seed, "
                " :status, 1, :now, :now)"
            ), {
                "aid": asset_id, "locked": locked or None, "path": image_path,
                "key": image_key, "seed": image_seed,
                "status": "imaged" if has_image else "pending", "now": now,
            })
            inserted += 1
        except Exception as e:  # noqa: BLE001 - 逐条容错
            logger.warning("[migrate] W78 资产 %s 默认状态回填失败: %s: %s",
                           asset_id, type(e).__name__, e)
    if inserted:
        logger.info("[migrate] W78 已为 %d 条资产 backfill default 状态 v1", inserted)


def _migrate_existing_sync(conn) -> None:
    """检测旧 schema 的 jobs/projects/builds 表，自动 ALTER TABLE 补齐缺失字段。"""
    insp = inspect(conn)
    tables = insp.get_table_names()

    # H-29：清理「ORM 已删除、表里残留」的 NOT NULL 无默认列。
    #
    # 背景（用户实测 2026-10-12）：旧版角色模型有 emotion 字段（角色绑定语气），
    # 后来重构为「角色不绑语气、对白指令逐段生成」时 ORM 删掉了它——但旧库的
    # project_characters 表里 emotion TEXT NOT NULL 还在（本迁移只补列、从不
    # 删列）。后果：prepare 全流程跑完（大书一轮烧上千万字符 LLM）到最后
    # 收尾写库时 INSERT 缺列 → IntegrityError → 事务回滚 → **全部成果报废**。
    # 配额自动重试再拉起 → 又全量烧一遍 → 又炸 → 无限循环烧钱（用户账单
    # 5 小时连续 7M/小时）。确定性失败烧光配额窗口比 402 本身危害大得多。
    #
    # 修复：启动迁移时把这类「僵尸列」直接 DROP（SQLite ≥ 3.35 支持）。
    # 通用规则（不只针对 emotion）：ORM 没有且 NOT NULL 无默认的列 INSERT 必炸，
    # 一律清理；可空列/带默认值列 INSERT 能成功，留着无害（兼容用户回滚代码）。
    _dropped, _kept = _drop_stale_notnull_columns_sync(conn, insp, tables)
    if _dropped:
        logger.warning(
            f"[migrate] H-29 已删除 ORM 不再使用且 NOT NULL 无默认的遗留列: {_dropped}"
        )
    _verify_schema_health_sync(conn, _kept)

    if "jobs" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("jobs")}
        for col, ddl in _JOB_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}"))

    if "projects" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("projects")}
        for col, ddl in _PROJECT_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE projects ADD COLUMN {col} {ddl}"))

    if "builds" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("builds")}
        for col, ddl in _BUILD_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE builds ADD COLUMN {col} {ddl}"))

    if "project_dialogues" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("project_dialogues")}
        for col, ddl in _PROJECT_DIALOGUES_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE project_dialogues ADD COLUMN {col} {ddl}"))

    if "creation_jobs" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("creation_jobs")}
        for col, ddl in _CREATION_JOB_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE creation_jobs ADD COLUMN {col} {ddl}"))

    if "novel_chapter_draft" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("novel_chapter_draft")}
        for col, ddl in _NOVEL_CHAPTER_DRAFT_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE novel_chapter_draft ADD COLUMN {col} {ddl}"))

    if "drama_projects" in tables:
        existing_cols = {c["name"] for c in insp.get_columns("drama_projects")}
        for col, ddl in _DRAMA_PROJECT_NEW_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE drama_projects ADD COLUMN {col} {ddl}"))

    for _table, _columns in (
        ("inspiration_items", _INSPIRATION_ITEM_NEW_COLUMNS),
        ("inspiration_runs", _INSPIRATION_RUN_NEW_COLUMNS),
        ("inspiration_sources", _INSPIRATION_SOURCE_NEW_COLUMNS),
        ("drama_episodes", _DRAMA_EPISODE_NEW_COLUMNS),
        ("drama_assets", _DRAMA_ASSET_NEW_COLUMNS),
        ("drama_shots", _DRAMA_SHOT_NEW_COLUMNS),
        ("drama_usage", _DRAMA_USAGE_NEW_COLUMNS),
    ):
        if _table in tables:
            existing_cols = {c["name"] for c in insp.get_columns(_table)}
            for col, ddl in _columns.items():
                if col not in existing_cols:
                    conn.execute(text(f"ALTER TABLE {_table} ADD COLUMN {col} {ddl}"))

    # 五层剧本：唯一索引前先合并重复资产（否则 CREATE UNIQUE INDEX 失败）
    _dedupe_drama_assets_sync(conn, tables)

    # F-2：补建缺失索引。CREATE INDEX IF NOT EXISTS 本身幂等，重复启动无副作用；
    # 仍先确认表存在，避免在极老/残缺库上报错中断整个迁移。
    for _name, table, ddl in _NEW_INDEXES:
        if table in tables:
            conn.execute(text(ddl))

    # W66：旧库回填卷归属 + text_status（幂等；新库无旧数据时是空操作）
    _backfill_drama_three_layer_sync(conn, tables)

    # W78：旧库给每条资产补一条 default 状态版本（幂等；已有状态行的资产跳过）
    _backfill_drama_asset_states_sync(conn, tables)

    # F-4：把老库的 Project.chapters_json 快照回填进 project_chapters（一行一章）。
    # 读取侧保留了 chapters_json 回落，所以这里失败只丢优化、不影响功能 —— 逐项目容错，
    # 绝不因为某本书解析失败就中断启动。
    if "projects" in tables and "project_chapters" in tables:
        try:
            rows = conn.execute(text(
                "SELECT project_id, chapters_json FROM projects "
                "WHERE chapters_json IS NOT NULL AND chapters_json != ''"
            )).fetchall()
        except Exception:
            rows = []
        for _pid, _raw in rows:
            try:
                exists = conn.execute(
                    text("SELECT 1 FROM project_chapters WHERE project_id = :p LIMIT 1"),
                    {"p": _pid},
                ).fetchone()
                if exists:
                    continue
                from ..services.chapter_store import backfill_rows_sync
                _n = backfill_rows_sync(conn, _pid, _raw)
                if _n:
                    logger.info(
                        f"[migrate] F-4 回填 project_chapters project_id={str(_pid)[:8]}... rows={_n}"
                    )
            except Exception as e:
                logger.warning(
                    f"[migrate] F-4 回填失败（不影响功能，读取侧会回落 chapters_json）"
                    f" project_id={str(_pid)[:8]}...: {type(e).__name__}: {e}"
                )

    # 音色池收敛为普通话后，历史数据可能仍指向已移除的粤语（zh-HK）音色
    # （project_characters.assigned_voice_id / builds 音色快照 / projects 的
    # prepare 推荐音色），合成时会拿到未知音色。这里做一次性幂等修复；
    # 逐行容错 + 整段 try/except：任何失败都只记日志，绝不阻断启动。
    if "project_characters" in tables:
        try:
            from .voice_cleanup import cleanup_non_mandarin_voice_refs

            _voice_counts = cleanup_non_mandarin_voice_refs(conn)
            if any(_voice_counts.values()):
                logger.warning(
                    "[migrate] 非普通话音色引用清理完成: "
                    f"project_characters={_voice_counts.get('project_characters', 0)} "
                    f"builds={_voice_counts.get('builds', 0)} "
                    f"projects={_voice_counts.get('projects', 0)}"
                )
        except Exception as e:  # noqa: BLE001 - 启动迁移绝不能被音色清理拖垮
            logger.warning(
                f"[migrate] 非普通话音色引用清理失败（不影响启动）: "
                f"{type(e).__name__}: {e}"
            )


async def init_db() -> None:
    # 确保 data dir 存在
    from pathlib import Path
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    settings.AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # 旧库迁移：补齐 Job 表新字段
        await conn.run_sync(_migrate_existing_sync)

    # app.db 现在可能包含敏感字段（API Key 等），收紧权限 0600。
    # 仅当 backend 用的是 SQLite 且文件存在时执行；其他数据库或首次 create_all
    # 未刷盘时静默忽略。
    try:
        if "sqlite" in settings.DATABASE_URL:
            from sqlalchemy.engine.url import make_url
            from ..core.config import settings as _s
            url = make_url(_s.DATABASE_URL)
            db_path = url.database
            if db_path:
                from pathlib import Path as _P
                import os as _os
                p = _P(db_path)
                # 主库 + WAL/SHM 伴生文件（启用 WAL 后会出现）都可能含敏感数据，
                # 一律收紧到 0600，避免只收主库、留下可读的 -wal/-shm。
                targets = [
                    p,
                    p.with_name(p.name + "-wal"),
                    p.with_name(p.name + "-shm"),
                ]
                for target in targets:
                    if target.is_file():
                        _os.chmod(target, 0o600)
    except Exception:
        pass
