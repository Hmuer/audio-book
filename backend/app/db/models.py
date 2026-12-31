from datetime import date, datetime, UTC
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


# =====================================================================
# 用户与鉴权
# =====================================================================

class User(Base):
    """登录用户。启动时自动 seed admin/admin（密码 bcrypt 加密）。"""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 默认密码（seed 的 admin/admin）需要首次登录后强制修改，避免被默认口令扫
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


# =====================================================================
# 单章模式（保留旧 Job 表，兼容单章流程）
# =====================================================================

class Job(Base):
    __tablename__ = "jobs"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="preparing")
    raw_text: Mapped[str] = mapped_column(Text, default="")
    polished_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    polish_warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    chapter_count: Mapped[int] = mapped_column(Integer, default=1)
    final_audio_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    final_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    # ---------- 整本小说相关字段（兼容旧 book 流程，新项目模式走 Project/Build 表）----------
    is_book: Mapped[bool] = mapped_column(default=False)
    source_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    book_title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    book_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    completed_chapters: Mapped[int] = mapped_column(Integer, default=0)
    progress_msg: Mapped[str | None] = mapped_column(String(256), nullable=True)
    chapters_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    total_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    zip_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)

    characters: Mapped[list["Character"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )
    dialogues: Mapped[list["Dialogue"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )
    chapter_results: Mapped[list["ChapterResult"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


# =====================================================================
# 项目制模式（新架构）
# =====================================================================

class Project(Base):
    """一本书一个项目。"""
    __tablename__ = "projects"

    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    book_title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    source_file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_file_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_charset: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # 项目状态机：draft → importing → imported → preparing → ready → synthesizing → done → failed
    status: Mapped[str] = mapped_column(String(32), default="draft")
    chapters_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    chapter_count: Mapped[int] = mapped_column(Integer, default=0)

    # P1 #5 修复 — 资源归属。
    # nullable=True 是为兼容旧项目（DB 演进）；历史 NULL owner 在启动时一次性
    # 由 claim_orphan_projects() 归属到 SEED_ADMIN_USER。新建项目永远显式写 owner。
    # 0 表示"管理员孤儿池"（任意登录用户可读；仅 admin 可写/删），
    # 正常用户项目 owner_user_id = 当前 User.id。
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Prepare 进度 checkpoint（prepare_project 中断后重跑可恢复）
    # 结构：
    # {
    #   "version": 1,
    #   "stage": "characters" | "dedup" | "dialogues" | "voice_recs" | "done" | "failed",
    #   "char_slice_completed": [0,1,2,...],        # 已完成角色识别的切片 index
    #   "char_extract_raw_json": "[{name,...},...]"  # 已提取但未 dedup 的角色原始结果
    #   "dialogue_completed_chapters": [0,1,5,...],  # 已完成对白归属的章节 index
    #   "updated_at": "2025-..."
    # }
    progress_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 项目级默认配置
    default_narrator_voice_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    default_speed: Mapped[float] = mapped_column(Float, default=1.0)
    # 项目级 TTS 厂商 + 构建模式默认值（可被 start_build 入参覆写）
    default_tts_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    default_build_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # 元信息
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[str | None] = mapped_column(String(256), nullable=True)
    book_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    selling_points: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 喜马拉雅专辑标签的结构化选择（分类路径 + 情节/角色/风格/背景/自定义）
    ximalaya_tags_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cover_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    cover_progress: Mapped[int] = mapped_column(Integer, default=0)
    cover_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cover_color: Mapped[str | None] = mapped_column(String(16), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    builds: Mapped[list["Build"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    project_characters: Mapped[list["ProjectCharacter"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    project_dialogues: Mapped[list["ProjectDialogue"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    pronunciation_rules: Mapped[list["ProjectPronunciationRule"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )


class Build(Base):
    """一次生成任务（类似 GitHub Actions Run）。"""
    __tablename__ = "builds"

    build_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.project_id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(32), default="queued")
    # queued / running / success / partial_success / failed / cancelled
    progress_msg: Mapped[str | None] = mapped_column(String(256), nullable=True)
    completed_chapters: Mapped[int] = mapped_column(Integer, default=0)
    total_chapters: Mapped[int] = mapped_column(Integer, default=0)
    # 失败章节索引列表（JSON int list），retry-failed 接口只合成这里面的章
    failed_chapters_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 是否是 retry-failed 产生的 build（用于前端展示"重试"标签）
    is_retry: Mapped[bool] = mapped_column(Boolean, default=False)

    # 本次配置快照
    narrator_voice_id: Mapped[str] = mapped_column(String(128), default="")
    default_male_voice_id: Mapped[str] = mapped_column(String(128), default="")
    default_female_voice_id: Mapped[str] = mapped_column(String(128), default="")
    tts_model_id: Mapped[str] = mapped_column(String(64), default="")
    speed: Mapped[float] = mapped_column(Float, default=1.0)
    voice_assignments_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 多厂商 + 构建模式（历史值 classic/multicast；multicast 已下线，新构建恒为 classic）
    mode: Mapped[str] = mapped_column(String(32), default="classic")
    tts_provider: Mapped[str] = mapped_column(String(32), default="minimax")

    # 配置哈希：同一个 project + (narrator,speed,voice_assignments) 相同 → 若上次 build 成功，
    # 可直接返回已存在的 build_id（Synthesize 幂等第一层去重）；
    # 细粒度的段级缓存走段级 sha256，不在这里比。
    config_digest: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    # 情感/语气配置快照：narrator 的 emotion/instruction。角色不绑定语气——
    # 对白语气由每句 ProjectDialogue.instruction（按对白内容生成）自动决定。
    # 与 voice_assignments_json 同属"本次配置快照"。
    narrator_emotion: Mapped[str] = mapped_column(String(32), default="")
    narrator_instruction: Mapped[str] = mapped_column(String(512), default="")

    # 本次 build 的 TTS 用量（真实供应商调用，不含段级缓存命中）
    tts_calls: Mapped[int] = mapped_column(Integer, default=0)
    tts_chars: Mapped[int] = mapped_column(Integer, default=0)

    # 产出
    zip_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # F-7：ZIP 分片清单（JSON 数组，每项 {"filename","start","end","size_bytes"}，
    # start/end 为 0-based 章节下标）。zip_filename 保留为「第一个分片」，
    # 以便旧代码路径（媒体签名 / 删除 / 历史复用）无需改动。NULL → 视为单包（老库）。
    zip_filenames_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # H-4/H-5：结构化进度元数据（phase / rate_ch_per_min / remaining / quality 等）。
    # 与 progress_msg（自由文本）互补：给前端一个稳定 schema 做 ETA 与徽标。
    progress_meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    total_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    project: Mapped[Project] = relationship(back_populates="builds")
    artifacts: Mapped[list["BuildArtifact"]] = relationship(
        back_populates="build", cascade="all, delete-orphan"
    )


class BuildArtifact(Base):
    """每次 Build 的每章产出。"""
    __tablename__ = "build_artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    build_id: Mapped[str] = mapped_column(String(64), ForeignKey("builds.build_id", ondelete="CASCADE"))
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(256), default="")
    # pending / synthesizing / done / failed
    status: Mapped[str] = mapped_column(String(16), default="pending")
    audio_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    audio_url: Mapped[str | None] = mapped_column(String(256), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    build: Mapped[Build] = relationship(back_populates="artifacts")


class ProjectCharacter(Base):
    """项目级角色识别结果。"""
    __tablename__ = "project_characters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.project_id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    gender: Mapped[str] = mapped_column(String(16), default="未知")
    age: Mapped[str] = mapped_column(String(64), default="")
    personality: Mapped[str] = mapped_column(String(512), default="")
    canonical_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    assigned_voice_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    project: Mapped[Project] = relationship(back_populates="project_characters")


class ProjectDialogue(Base):
    """项目级对白归属。"""
    __tablename__ = "project_dialogues"
    # F-2：所有查询都是 WHERE project_id=? [AND chapter_idx=?]（章节详情、歌词生成、
    # 未知说话人音色兜底…）。没有索引时是整表扫描，10 万行级下每次查询都要秒级；
    # 而且在「按章生成歌词」这类循环调用里会被放大成平方级开销。
    __table_args__ = (
        Index("ix_project_dialogues_project_chapter", "project_id", "chapter_idx"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.project_id", ondelete="CASCADE"))
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    segment_index: Mapped[int] = mapped_column(Integer, default=0)
    anchor_start: Mapped[int] = mapped_column(Integer, default=0)
    anchor_end: Mapped[int] = mapped_column(Integer, default=0)
    anchor_text: Mapped[str] = mapped_column(Text, default="")
    speaker: Mapped[str] = mapped_column(String(128), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    # 该句对白的豆包 2.0 语音指令（TTS 的 context_texts），由 LLM 在 prepare 的
    # instructions 阶段逐段生成；空串 = 不下发指令（用音色默认语气）。
    # 对白语气只来自这里，不与角色绑定。
    instruction: Mapped[str] = mapped_column(String(512), default="")
    # 该句对白的情绪标签（MiniMax 等「按情绪参数合成」的厂商用）：
    # happy/sad/angry/fearful/surprised/disgusted/calm 之一；空串 = 用厂商默认（calm）。
    # 由 prepare 的 emotion 阶段逐段生成；与豆包 instruction 互补（不同厂商各取所需）。
    emotion: Mapped[str] = mapped_column(String(16), default="")

    project: Mapped[Project] = relationship(back_populates="project_dialogues")


class ProjectChapter(Base):
    """项目章节正文（F-4：从 `Project.chapters_json` 单列拆出来）。

    动机：`chapters_json` 把整本书正文塞进**一列**，于是任何一次「取章节列表 /
    看单章详情 / 生成歌词」都得反序列化**全书**（数千章时是几十 MB）。
    拆表后：列表只读 `text_len`（不碰正文），单章只读一行。

    `Project.chapters_json` 保留为**兼容快照**（老代码路径 / 回滚用），不再是读取主路径。
    """
    __tablename__ = "project_chapters"
    __table_args__ = (
        Index("ix_project_chapters_project_idx", "project_id", "idx"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), index=True
    )
    idx: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(512), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    # 冗余字数：章节列表只要字数，不该为了 len() 去读整段正文
    text_len: Mapped[int] = mapped_column(Integer, default=0)


class ProjectPronunciationRule(Base):
    """项目级发音规则（别名替换 / 正则替换）。

    - type=alias  : 简单字符串替换（pattern → replacement）
    - type=regex  : 正则替换（pattern 为正则，replacement 支持 \1 等回引）
    - character_id: 关联到 project_characters.id；为 NULL 时表示全局规则
    """
    __tablename__ = "project_pronunciation_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.project_id", ondelete="CASCADE"))
    character_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("project_characters.id", ondelete="CASCADE"), nullable=True)
    rule_type: Mapped[str] = mapped_column(String(16), default="alias")   # alias | regex
    pattern: Mapped[str] = mapped_column(String(512))
    replacement: Mapped[str] = mapped_column(String(512))
    priority: Mapped[int] = mapped_column(Integer, default=0)            # 越小越先执行
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[str] = mapped_column(String(32), default=lambda: datetime.now().isoformat(timespec="seconds"))
    updated_at: Mapped[str] = mapped_column(String(32), default=lambda: datetime.now().isoformat(timespec="seconds"))

    project: Mapped[Project] = relationship(back_populates="pronunciation_rules")


# =====================================================================
# 单章模式旧表（Character/Dialogue/ChapterResult 仍关联到 jobs）
# =====================================================================

class Character(Base):
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.job_id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    gender: Mapped[str] = mapped_column(String(16), default="未知")
    age: Mapped[str] = mapped_column(String(64), default="")
    personality: Mapped[str] = mapped_column(String(512), default="")
    canonical_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    assigned_voice_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    job: Mapped[Job] = relationship(back_populates="characters")


class Dialogue(Base):
    __tablename__ = "dialogues"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.job_id", ondelete="CASCADE"))
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    segment_index: Mapped[int] = mapped_column(Integer, default=0)
    anchor_start: Mapped[int] = mapped_column(Integer, default=0)
    anchor_end: Mapped[int] = mapped_column(Integer, default=0)
    anchor_text: Mapped[str] = mapped_column(Text, default="")
    speaker: Mapped[str] = mapped_column(String(128), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    voice_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    audio_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    job: Mapped[Job] = relationship(back_populates="dialogues")


class ChapterResult(Base):
    """整本合成时的每章结果记录（仅 is_book=True 的旧 Job 用，新项目模式走 BuildArtifact）。"""
    __tablename__ = "chapter_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("jobs.job_id", ondelete="CASCADE"))
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(256), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    audio_filename: Mapped[str | None] = mapped_column(String(256), nullable=True)
    audio_url: Mapped[str | None] = mapped_column(String(256), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    job: Mapped[Job] = relationship(back_populates="chapter_results")


# P1 #6 / B-6：媒体签名 URL（资源绑定 + 短时 + **TTL 内可重复使用**），
# 用于避免在 URL 里携带完整登录 JWT。
class MediaSignToken(Base):
    __tablename__ = "media_sign_tokens"

    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    build_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16))   # chapter_mp3 | all_zip
    chapter_idx: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # 首次消费时间（审计/清理参考）；**不再**作为「已用即拒」的判据 —— B-6：
    # `<audio>` 拖动进度条会对同一 URL 重复发 Range 请求，单用途会导致播放中断。
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)


# P1 #7：后台任务持久化表 —— 用于服务重启 / 进程崩溃后，
# 把"上次没跑完"的后台作业自动恢复/标记失败，避免 UI 永远显示"合成中"。
#
# 关键设计：
# - 后台 worker 启动时 register(pending → running)，结束 write_terminal(success/failed/cancelled)
# - worker 每隔 ~HEARTBEAT_INTERVAL_SECONDS 更新 last_heartbeat_at
# - lifespan startup 扫 `status=running AND last_heartbeat_at < now - ORPHAN_THRESHOLD` → 视为孤儿
#   - prepare 孤儿 → 走 _recover_one_preparing_project 从 progress_json checkpoint 恢复
#   - build 孤儿 → 走 _run_build_inner 从 BuildArtifact 已 done 章跳过继续
#   - 其它 kind → 直接置 failed 写 last_error
# - 与现有 _prepare_running_tasks / _ACTIVE_BUILDS 进程锁兼容：
#   - 启动恢复时如果发现本进程内已经有同 target 的活跃 task，跳过注册，避免双跑
class JobTask(Base):
    __tablename__ = "job_tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # prepare | build | media_clean | …（便于未来扩展更多后台任务）
    kind: Mapped[str] = mapped_column(String(32), index=True)
    # project_id / build_id / task_id：分别对应不同 kind 的"业务实体 id"
    target_id: Mapped[str] = mapped_column(String(64), index=True)
    # pending / running / success / failed / cancelled
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # 触发来源：api / startup / watchdog / retry
    trigger: Mapped[str] = mapped_column(String(32), default="api")
    # 重启次数：服务恢复 / 看门狗检测到孤儿后递增；前端可显示"已自动恢复 N 次"
    restart_count: Mapped[int] = mapped_column(Integer, default=0)
    # 心跳：worker 周期性写当前时间；与 now 差 > 阈值视为孤儿
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 透传进度（白名单 JSON，例如 prepare 的 stage / dialogue_completed_chapters_count）
    progress_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


# 用量记录：prepare（LLM）与 build（TTS）对供应商的真实调用汇总。
# - kind='llm'：prepare 各阶段（角色识别/去重/对白归属/音色推荐）完成时写一条
# - kind='tts'：build 完成时写一条（与 Build.tts_calls/tts_chars 同源冗余，便于项目级聚合）
# chars = 发送给供应商的字符数（prompt/合成文本），是计费的主要量纲。
class UsageEvent(Base):
    __tablename__ = "usage_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    build_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # llm | tts
    detail: Mapped[str] = mapped_column(String(64), default="")  # 阶段说明，如 characters / build_classic
    calls: Mapped[int] = mapped_column(Integer, default=0)
    chars: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# =====================================================================
# 运行时配置（KV 表，存 app.db）
# =====================================================================
# 替代旧 data/runtime_settings.json。
# - key：settings 字段名（与 Pydantic BaseSettings 属性一一对应）
# - value：JSON 字符串（统一一种类型，避免多列多类型；int/str/bool/list/obj 都序列化）
# - updated_at：审计
class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)



# =====================================================================
# DSH Agent 创作任务（/api/agent/*）
# =====================================================================
# 设计要点：
# - **后端是唯一写者**：DSH 插件只通过 HTTP 接口读写，不直连数据库；
# - `creation_jobs` 是一条"内容创作流水线"的持久化状态机（选题 → 文案 →
#   封面 → 人工确认 → 构建 → 质检 → 人工试听 → 发布），进程重启后仍可续跑；
# - `agent_runs` 是每次模型调用的审计流水（模型 / prompt 版本 / token / 成本），
#   用于成本熔断和"同一输入可复现"的追溯。
#
# status 取值：
#   draft      已创建，等待选题
#   in_review  等人工确认（文案+封面 / 成品试听）
#   approved   人工确认通过
#   building   构建中（后端异步任务，job 只跟踪，不阻塞）
#   ready      成品可用（build success / partial_success）
#   published  已发布（人工执行）
#   failed     失败
#   cancelled  人工取消
#   blocked    预算/质量熔断
class CreationJob(Base):
    __tablename__ = "creation_jobs"
    __table_args__ = (
        Index("ix_creation_jobs_status_stage", "status", "stage"),
        Index("ix_creation_jobs_content_created", "content_type", "created_at"),
    )

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 内容类型：audiobook | short_drama | ...（v1 只有 audiobook）
    content_type: Mapped[str] = mapped_column(String(32), default="audiobook", index=True)
    # 编排脚本版本：prompt / 阶段模板变更时递增，便于解释历史结果
    workflow_version: Mapped[str] = mapped_column(String(32), default="v1")
    # 当前阶段：topic | copy | cover | copy_review | build | qa | final_review | publish | done
    stage: Mapped[str] = mapped_column(String(32), default="topic")
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)

    # 关联的业务项目（选题确认后创建）；选题阶段为空
    project_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(256), default="")

    # 创作归属（浏览器多用户鉴权用；DSH 系统任务可为 NULL，按 admin/system 处理）
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 进度快照（novel 创作编排单写者更新，稳定 schema 供前端轮询）
    progress_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 幂等键：插件重试 / 重放时复用同一 job；NULL 表示不参与幂等
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True
    )

    # 阶段产物（brief/copy/cover prompt/qa 结果）JSON；schema 由 workflow 版本决定
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 小说成稿 final.md 的对象存储 key（本地路径见 result_json.final_md）
    final_md_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # W405：小说起名阶段——灵感带入的槽位规格快照（只存规格，不存候选）；
    # 旧行 NULL = 无槽位，起名阶段跳过、不追溯、不阻塞。
    name_slots_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 改名计数：选名/改名的失效标记（小说不建 content_invalidation 表，见 services/novel/names.py）
    names_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 跳过起名：回退旧行为（LLM 自造名），占位符在进 LLM/导出前被清掉
    names_skipped: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # 成本控制（元）：上报 run 累加；超过 budget 后置 blocked
    budget_cny: Mapped[float] = mapped_column(Float, default=0.0)
    spent_cny: Mapped[float] = mapped_column(Float, default=0.0)

    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow
    )


class AgentRun(Base):
    """一次 DSH 模型调用的审计记录（成本 / 可复现追溯）。

    与 UsageEvent 的区别：UsageEvent 记录的是**本服务自己发起**的
    prepare/build 供应商调用；AgentRun 记录的是**DSH 编排器发起**的
    创作调用，两者账本分开，便于分别核对。
    """

    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("ix_agent_runs_job_created", "job_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 选题阶段还没有 job 时允许为空；一旦建 job 就应回填
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 角色：topic | copy | cover | audio | qa | publish
    role: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_version: Mapped[str] = mapped_column(String(64), default="")
    # 输入指纹（工作流可对同一输入去重/重放）
    input_hash: Mapped[str] = mapped_column(String(64), default="")
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok | failed
    output_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class TaskQueueItem(Base):
    """识别 / 构建 的任务队列（两条独立车道，各自串行 1 并发）。

    kind='prepare' 时 project_id 指向项目、build_id 为空；
    kind='build'   时 build_id 指向已创建（status=queued）的 Build。
    status: queued | running | success | failed | cancelled
    """
    __tablename__ = "task_queue"
    __table_args__ = (
        Index("ix_task_queue_kind_status", "kind", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    build_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


# =====================================================================
# AI 小说创作（novel）— P0
# 说明：以 CreationJob(content_type="novel") 为编排根；以下为小说专用表。
# 正文落文件/对象存储，novel_chapter_draft 存 body_path + 元数据。
# =====================================================================

class NovelOutline(Base):
    """分层大纲：series / volume / arc / chapter 四级（树）。"""
    __tablename__ = "novel_outline"
    __table_args__ = (
        UniqueConstraint("job_id", "level", "parent_id", "idx", name="uq_novel_outline_pos"),
        Index("ix_novel_outline_job", "job_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    level: Mapped[str] = mapped_column(String(16), default="chapter")  # series|volume|arc|chapter
    parent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idx: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(256), default="")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    data_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="planned")  # planned|frozen|done
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelChapterDraft(Base):
    """章节草稿（多版本）。当前版本 = MAX(version) WHERE job_id+chapter_idx。"""
    __tablename__ = "novel_chapter_draft"
    __table_args__ = (
        UniqueConstraint("job_id", "chapter_idx", "version", name="uq_novel_draft_version"),
        Index("ix_novel_draft_job_ch", "job_id", "chapter_idx"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    volume_idx: Mapped[int] = mapped_column(Integer, default=0)
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(256), default="")
    body_path: Mapped[str] = mapped_column(String(512), default="")
    body_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|revising|qa_failed|needs_human|final
    qa_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelGenerationTask(Base):
    """章级/阶段级生成任务（幂等 + checkpoint 聚合）。"""
    __tablename__ = "novel_generation_task"
    __table_args__ = (
        UniqueConstraint("job_id", "chapter_idx", "stage", "params_hash", name="uq_novel_task"),
        Index("ix_novel_task_job", "job_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    stage: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    params_hash: Mapped[str] = mapped_column(String(64), default="")
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    checkpoint_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelQueueItem(Base):
    """小说独立队列（串行1）。不复用 TaskQueueItem（其 project_id 非空、车道硬编码）。"""
    __tablename__ = "novel_queue_items"
    __table_args__ = (
        UniqueConstraint("job_id", "chapter_idx", "stage", "params_hash", name="uq_novel_queue"),
        Index("ix_novel_queue_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    stage: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    params_hash: Mapped[str] = mapped_column(String(64), default="")
    checkpoint_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelLlmUsage(Base):
    """小说创作 LLM 用量账本（UsageEvent 无 token/cost 字段，单独记账）。"""
    __tablename__ = "novel_llm_usage"
    __table_args__ = (Index("ix_novel_usage_job", "job_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    stage: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# =====================================================================
# AI 小说创作 P1：故事圣经 / 角色状态 / 章节摘要 / 事实台账 / 质检报告
# =====================================================================

class NovelBible(Base):
    """设定圣经（每 job 一份）。"""
    __tablename__ = "novel_bible"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    world_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    power_system_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    timeline_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    factions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    glossary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelCharacter(Base):
    """角色卡 + 当前状态（每章可回写 state_json）。"""
    __tablename__ = "novel_character"
    __table_args__ = (Index("ix_novel_character_job", "job_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    role: Mapped[str] = mapped_column(String(32), default="supporting")
    profile_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    state_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_appear_idx: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelChapterSummary(Base):
    """结构化章摘要（记忆压缩 + RAG 检索源）。"""
    __tablename__ = "novel_chapter_summary"
    __table_args__ = (UniqueConstraint("job_id", "chapter_idx", name="uq_novel_summary"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class NovelFactLedger(Base):
    """事实台账（fact/foreshadow/resource/knowledge 条目，双轨 + 伏笔回收）。"""
    __tablename__ = "novel_fact_ledger"
    __table_args__ = (Index("ix_novel_ledger_job_kind", "job_id", "kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="fact")
    key: Mapped[str] = mapped_column(String(256), default="")
    value_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    opened_idx: Mapped[int] = mapped_column(Integer, default=0)
    planned_close_idx: Mapped[int | None] = mapped_column(Integer, nullable=True)
    closed_idx: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open|closed|dropped
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class NovelQaReport(Base):
    """章节质检报告。"""
    __tablename__ = "novel_qa_report"
    __table_args__ = (Index("ix_novel_qa_job_ch", "job_id", "chapter_idx"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    chapter_idx: Mapped[int] = mapped_column(Integer, default=0)
    scores_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    issues_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    verdict: Mapped[str] = mapped_column(String(16), default="pass")
    model: Mapped[str] = mapped_column(String(128), default="")
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# =====================================================================
# 「灵感」功能（每日选题情报）—— P2
# 表说明见 docs/inspiration-ps.md §6 数据模型。
# owner_user_id 统一：nullable=True + ForeignKey(users.id, ondelete="SET NULL")。
# 删除语义：本项目 SQLite 未开启 foreign_keys=ON，ON DELETE 不会被执行，
# 级联删除必须靠 ORM relationship 显式处理（见 InspirationItem.sources）。
# =====================================================================

class InspirationSource(Base):
    """采集源：rss | html | api。"""
    __tablename__ = "inspiration_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128))
    source_type: Mapped[str] = mapped_column(String(16))  # rss | html | api
    url: Mapped[str] = mapped_column(String(1024))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    headers_json: Mapped[str] = mapped_column(Text, default="{}")
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # ok | error
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 最近一次失败的机器可读类型（W143）：timeout / http_429 / no_tool_call /
    # no_sources / provider_quota …；成功与存量行为空串或 NULL
    last_error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class InspirationRun(Base):
    """一次「采集 → 去重 → 打分 → 提炼 → 入库」的运行记录。"""
    __tablename__ = "inspiration_runs"
    __table_args__ = (
        Index("ix_inspiration_runs_owner_date", "owner_user_id", "run_date"),
        # 同一天最多一条自动运行（auto / auto_catchup 共享坑位），成功失败都占坑。
        Index(
            "ux_inspiration_runs_auto_date",
            "run_date",
            unique=True,
            sqlite_where=text("trigger IN ('auto','auto_catchup')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    run_date: Mapped[date] = mapped_column(Date)
    trigger: Mapped[str] = mapped_column(String(16))  # auto | manual | auto_catchup
    status: Mapped[str] = mapped_column(String(16))  # running | success | failed
    stage: Mapped[str] = mapped_column(String(24))  # collect|dedupe|score|distill|persist|done|failed
    progress: Mapped[int] = mapped_column(Integer, default=0)
    signals_fetched: Mapped[int] = mapped_column(Integer, default=0)
    signals_after_dedupe: Mapped[int] = mapped_column(Integer, default=0)
    item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 重新生成：完成后把 regenerate_from_item_id 指向的旧条目标 superseded，
    # 新条目写 regenerated_from_id 指向旧条目（见 PS §5.2 / §7.7）。
    regenerate_from_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # PS §5.6/§7.9：运行详情弹窗需要「阶段耗时」。§6 DDL 未定义该列，
    # 这里按 additive 方式补一列（JSON：{"collect": {"elapsed_ms": 123}, ...}）。
    stage_timings_json: Mapped[str] = mapped_column(Text, default="{}")
    # W248 C3：本轮 api query 矩阵（{"date","queries"}），供指标脚本算周覆盖
    query_plan_json: Mapped[str] = mapped_column(Text, default="{}")
    # W250 D4：adopted 重新生成时用户给出的显式原因（审计用）
    regenerate_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # PS §5.2「生成信息」需要展示模型名：记录本次运行实际使用的 LLM 模型
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_tail: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class InspirationItem(Base):
    """灵感条目（选题卡 + 小说/漫剧双 payload）。"""
    __tablename__ = "inspiration_items"
    __table_args__ = (
        Index("ix_inspiration_items_owner_date", "owner_user_id", "item_date"),
        Index("ix_inspiration_items_status", "status"),
        Index("ix_inspiration_items_dedupe", "dedupe_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    run_id: Mapped[str] = mapped_column(String(64))
    item_date: Mapped[date] = mapped_column(Date)
    title: Mapped[str] = mapped_column(String(256))
    logline: Mapped[str] = mapped_column(String(512))
    recommended_type: Mapped[str] = mapped_column(String(16))  # drama | novel
    audience: Mapped[str] = mapped_column(String(32))  # male | female
    audience_detail: Mapped[str | None] = mapped_column(String(256), nullable=True)
    genre_major: Mapped[str] = mapped_column(String(64))
    genre_minor: Mapped[str] = mapped_column(String(64))
    theme: Mapped[str] = mapped_column(String(2048))
    hook: Mapped[str] = mapped_column(String(1024))
    protagonist_json: Mapped[str] = mapped_column(Text, default="{}")
    rhythm: Mapped[str | None] = mapped_column(String(512), nullable=True)
    platform_advice: Mapped[str | None] = mapped_column(String(512), nullable=True)
    monetization_advice: Mapped[str | None] = mapped_column(String(512), nullable=True)
    scale_json: Mapped[str] = mapped_column(Text, default="{}")
    novel_payload_json: Mapped[str] = mapped_column(Text, default="{}")
    drama_payload_json: Mapped[str] = mapped_column(Text, default="{}")
    payload_version: Mapped[int] = mapped_column(Integer, default=1)
    score_heat: Mapped[int] = mapped_column(Integer, default=0)
    score_competition: Mapped[int] = mapped_column(Integer, default=0)
    score_gap: Mapped[int] = mapped_column(Integer, default=0)
    score_feasibility: Mapped[int] = mapped_column(Integer, default=0)
    score_total: Mapped[int] = mapped_column(Integer, default=0)
    score_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="new")  # new | adopted | rejected | superseded
    created_project_type: Mapped[str | None] = mapped_column(String(16), nullable=True)  # novel | drama
    created_project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    regenerated_from_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(64))
    # W248：来源需求格 id（输入端隔离后不再逐条送 LLM）；跨天重复指向最早条目
    demand_cell_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duplicate_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # W250：原创风险状态；unchecked|passed|review|blocked|unknown。
    # high 风险落 blocked（枚举没有 high，风险等级放证据表 risk_level）。
    originality_status: Mapped[str] = mapped_column(
        String(16), default="unchecked", server_default="unchecked"
    )
    # W393：槽位规格（slot/kind/role/gender/era/tone/count），UI 不可写；旧行保持 NULL
    name_slots_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # W452：长线目标结构（endgame_goal/stakes/stages/escalation/why_this_length）；
    # 旧行为 NULL（读侧按 {} 兜底），不回填
    story_arc_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    sources: Mapped[list["InspirationItemSource"]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )


class InspirationItemSource(Base):
    """灵感 ↔ 来源证据（冗余存储标题/链接/摘录，不联动来源表）。"""
    __tablename__ = "inspiration_item_sources"
    __table_args__ = (Index("ix_inspiration_item_sources_item", "item_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("inspiration_items.id", ondelete="CASCADE")
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String(512))
    url: Mapped[str] = mapped_column(String(1024))
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime)
    excerpt: Mapped[str] = mapped_column(String(512))  # ≤300 字
    credibility: Mapped[str] = mapped_column(String(16), default="medium")  # high | medium | low
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    item: Mapped[InspirationItem] = relationship(back_populates="sources")


class InspirationOriginalityCheck(Base):
    """W250：原创闸门证据表（追加式；每次检查一行，is_current=1 为最新）。

    与 `inspiration_item_sources` 分离：后者是「灵感 → 采集信号」的来源证据，
    没有查询/风险等级/要素引用字段，不能当原创证据表。
    """
    __tablename__ = "inspiration_originality_check"
    __table_args__ = (
        Index("ix_orig_check_item", "item_id", "is_current"),
        Index("ix_orig_check_status", "status"),
        Index("ix_orig_check_hash", "item_id", "elements_hash", "is_current"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("inspiration_items.id", ondelete="CASCADE")
    )
    # premise|item|project|manual
    gate_scope: Mapped[str] = mapped_column(String(16), default="item")
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    status: Mapped[str] = mapped_column(String(16))  # unchecked|passed|review|blocked|unknown
    risk_level: Mapped[str] = mapped_column(String(8))  # high|medium|low|unknown
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    elements_hash: Mapped[str] = mapped_column(String(64), default="")
    elements_json: Mapped[str] = mapped_column(Text, default="{}")
    queries_json: Mapped[str] = mapped_column(Text, default="[]")
    hits_json: Mapped[str] = mapped_column(Text, default="[]")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_cny: Mapped[float | None] = mapped_column(Float, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")


class InspirationSnapshot(Base):
    """W255：每日榜单快照的**单条结构化记录**（历史只能从采集日开始累积）。

    与 `inspiration_items` 完全分离：这里只做「原始榜单的日切片」，
    不进任何生成/提炼提示词。title/summary/author 仅作库内溯源，
    由测试保证 prompt 模块不读取本表；不存整页 HTML，只存解析后字段。
    """
    __tablename__ = "inspiration_snapshots"
    __table_args__ = (
        # 同源同日同条目幂等：重复采集只更新 rank/热度，不新增行。
        UniqueConstraint(
            "source_key", "snapshot_date", "item_key",
            name="ux_inspiration_snapshots_item",
        ),
        Index("ix_inspiration_snapshots_date_source", "snapshot_date", "source_key"),
        Index("ix_inspiration_snapshots_item_date", "item_key", "snapshot_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_key: Mapped[str] = mapped_column(String(64))
    snapshot_date: Mapped[date] = mapped_column(Date)
    # 默认 sha256(platform + ":" + normalized_url)[:16]；爱奇艺用 iqiyi:{aid}。
    item_key: Mapped[str] = mapped_column(String(32))
    platform: Mapped[str] = mapped_column(String(32))
    rank_pos: Mapped[int | None] = mapped_column(Integer, nullable=True)
    list_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 解析后的白名单字段（title/summary/url/author/category/heat/votes/...）；
    # 不是整页 HTML，也不是可直接进提示词的信号。
    fields_json: Mapped[str] = mapped_column(Text, default="{}")
    raw_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parse_version: Mapped[str] = mapped_column(String(16), default="snap-v1")


class InspirationSnapshotRun(Base):
    """W255：每个 source_key × snapshot_date 的采集状态（成功/空/失败都留痕）。

    单独建表的原因：源失败或 0 行时没有 item 可写，不能用假 item_key
    污染 `inspiration_snapshots` 的唯一键。这个表只记录运行事实，不含榜单正文。
    """
    __tablename__ = "inspiration_snapshot_runs"
    __table_args__ = (
        UniqueConstraint(
            "source_key", "snapshot_date",
            name="ux_inspiration_snapshot_runs_source_date",
        ),
        Index("ix_inspiration_snapshot_runs_date", "snapshot_date", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_key: Mapped[str] = mapped_column(String(64))
    snapshot_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16))  # ok | empty | failed
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    parse_version: Mapped[str] = mapped_column(String(16), default="snap-v1")


class DramaProject(Base):
    """漫剧草稿项目（最小契约，供灵感一键创建）。"""
    __tablename__ = "drama_projects"
    __table_args__ = (
        Index(
            "ux_drama_projects_source_insp",
            "source_inspiration_id",
            unique=True,
            sqlite_where=text("source_inspiration_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(256))
    logline: Mapped[str | None] = mapped_column(String(512), nullable=True)
    audience: Mapped[str | None] = mapped_column(String(32), nullable=True)
    genre_major: Mapped[str | None] = mapped_column(String(64), nullable=True)
    genre_minor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    theme: Mapped[str | None] = mapped_column(Text, nullable=True)
    hook: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    protagonist_json: Mapped[str] = mapped_column(Text, default="{}")
    style: Mapped[str] = mapped_column(String(128), default="2D国漫厚涂")
    episodes_target: Mapped[int] = mapped_column(Integer, default=10)
    duration_target_sec: Mapped[int] = mapped_column(Integer, default=90)
    aspect_ratio: Mapped[str] = mapped_column(String(16), default="9:16")
    status: Mapped[str] = mapped_column(String(16), default="draft")
    source_inspiration_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    # ---- AI 漫剧扩展列（§6.1；旧库启动自动 ALTER 补列）----
    source_type: Mapped[str] = mapped_column(String(16), default="manual")  # manual | inspiration | novel
    script_source_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    narrator_voice_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    budget_cny: Mapped[float] = mapped_column(Float, default=8.0)
    spent_cny: Mapped[float] = mapped_column(Float, default=0.0)
    prompt_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # ① 故事大纲（JSON，含 _sources；§8.1.1）；NULL = 尚未生成 outline
    outline_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # LibTV 画布 UUID（参考图/视频通道；首次需要时创建并回写，幂等）
    libtv_project_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # W246 项目冻结：非空 = 冻结（一切产生费用/新媒体产物的入口被拒；文本编辑不受影响）
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    frozen_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # W250 D：项目级原创风险（high 时付费入口拒绝；null = 未标记）
    originality_risk: Mapped[str | None] = mapped_column(String(8), nullable=True)
    originality_check_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # W399：起名槽位快照（创建项目时从灵感 name_slots_json 复制；旧项目 NULL）
    name_slots_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # W399：非首次起名（改名）次数；改名时 +1 并走 asset_profile 下游失效
    names_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # W399：用户显式跳过起名 → 走旧行为（LLM 自造名；进入 LLM 前清掉占位符）
    names_skipped: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


# =====================================================================
# AI 漫剧（§6.2 新增表）
# =====================================================================

class DramaEpisode(Base):
    """漫剧的一集。status 9 值推进；视频子状态由 video_status 表达。"""
    __tablename__ = "drama_episodes"
    __table_args__ = (
        Index("ux_drama_episodes_drama_idx", "drama_id", "idx", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    drama_id: Mapped[str] = mapped_column(String(64))
    idx: Mapped[int] = mapped_column(Integer)  # 1..N
    title: Mapped[str] = mapped_column(String(256), default="")
    synopsis: Mapped[str | None] = mapped_column(Text, nullable=True)
    prev_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ⑤ 本集元信息 JSON（genre_taste/beats/atmosphere/carry_over/hook/asset_refs + _sources）
    script_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ⑤ 分场正文数组 JSON（供人阅读校对）
    scenes_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 合成成片在对象存储的 key（本地路径仍由派生规则/本地缓存表达）
    compose_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    duration_actual_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="draft")  # 9 值
    video_status: Mapped[str] = mapped_column(String(24), default="pending_model")
    shots_version: Mapped[int] = mapped_column(Integer, default=0)
    # ---- 三层大纲 / 千集结构（W66 阶段 1）----
    volume_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    logline: Mapped[str | None] = mapped_column(Text, nullable=True)          # 集纲一句话主线
    outline_json: Mapped[str | None] = mapped_column(Text, nullable=True)     # 集纲结构化
    continuity_state_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # 集末状态快照
    # draft|queued|outline_ready|scripted|confirmed|degraded
    text_status: Mapped[str] = mapped_column(String(32), default="draft")
    # W107：结构重复风险报告（只告警；与 error 分开，避免污染错误语义）
    risk_warn_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # W204：下游失效标记（§A.5）。{"text_stale","script_stale","assets_stale",
    # "shots_stale","continuity_stale","sources":[...],"marked_at"}；空 {} = 无失效。
    # 注意：不新增 text_status 的 stale 枚举值，待重生成只由本列与失效记录表达。
    content_stale_json: Mapped[str] = mapped_column(Text, default="{}")
    # W204：本集已消耗的自动质量重试次数（§E.1，跨镜累计）。
    quality_retry_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    shots: Mapped[list["DramaShot"]] = relationship(
        back_populates="episode", cascade="all, delete-orphan", order_by="DramaShot.idx"
    )


class DramaAsset(Base):
    """角色 / 场景 / 道具资产：结构化设定 + 定妆图（道具无图）+ 固定 seed + 音色（角色）。"""
    __tablename__ = "drama_assets"
    __table_args__ = (
        Index("ix_drama_assets_drama", "drama_id"),
        # 业务键 utf8：id 稳定性依赖（重跑 outline 按 kind+name upsert，不删重建）
        Index("ux_drama_assets_drama_kind_name", "drama_id", "kind", "name", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    drama_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))  # character | scene
    name: Mapped[str] = mapped_column(String(128))
    gender: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 按 kind 解释：角色 protagonist|antagonist|supporting|functional；场景 interior|exterior；道具 key|ambience
    role_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    drama_function: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # 完整结构化设定 + _sources + _locked_by_user（§8.1.2–8.1.4）
    profile_json: Mapped[str] = mapped_column(Text, default="{}")
    desc_json: Mapped[str] = mapped_column(Text, default="{}")
    voice_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 配音微调（选角产物）：voice_speed 倍率 0.85~1.1；voice_pitch 半音 -12~12
    voice_speed: Mapped[float | None] = mapped_column(Float, nullable=True)
    voice_pitch: Mapped[float | None] = mapped_column(Float, nullable=True)
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    image_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    image_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_episode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    key_episodes_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | imaged | failed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class DramaAssetState(Base):
    """资产「剧情状态」的不可变图片版本（W78，方案 B：独立状态版本表）。

    三个维度分离：角色身份（`drama_assets`）/ 剧情状态（本表 `state_key`）/
    图片版本（本表一行）。一行 = 该状态的一个**不可变**版本，当前版本 =
    同 (asset_id, state_key) 下 `MAX(version)`；分镜用 `asset_state_map_json`
    锁定具体行 id，因此改当前状态不会回写历史镜头用过的图。

    `locked_prompt` 为该状态出图用的文字锚（空 = 回退 `drama_assets.desc_json` 的
    locked_prompt）；`overrides_json` 预留给结构化差异（服装/伤势等），本轮不参与 prompt。
    """
    __tablename__ = "drama_asset_states"
    __table_args__ = (
        UniqueConstraint("asset_id", "state_key", "version", name="ux_drama_asset_states_ver"),
        Index("ix_drama_asset_states_asset_key", "asset_id", "state_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    asset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("drama_assets.id", ondelete="CASCADE")
    )
    state_key: Mapped[str] = mapped_column(String(64))  # default | 服装/受伤/年龄等业务键
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    overrides_json: Mapped[str] = mapped_column(Text, default="{}")
    locked_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    image_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    image_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_status: Mapped[str] = mapped_column(String(16), default="pending")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class DramaShot(Base):
    """集内的一个分镜（图 / 音 / 视频最小单元）。"""
    __tablename__ = "drama_shots"
    __table_args__ = (
        Index("ux_drama_shots_ep_idx", "episode_id", "idx", unique=True),
        Index("ix_drama_shots_drama_ep", "drama_id", "episode_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    drama_id: Mapped[str] = mapped_column(String(64))
    episode_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("drama_episodes.id", ondelete="CASCADE")
    )
    idx: Mapped[int] = mapped_column(Integer)
    # 所属分场号（如 1-1），可空；与 drama_episodes.scenes_json 对照
    scene_no: Mapped[str | None] = mapped_column(String(16), nullable=True)
    scene_desc: Mapped[str] = mapped_column(String(1024))
    asset_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    scene_asset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    emotion: Mapped[str | None] = mapped_column(String(32), nullable=True)
    camera_move: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duration_sec: Mapped[int] = mapped_column(Integer, default=5)
    lines_json: Mapped[str] = mapped_column(Text, default="[]")
    image_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    image_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    image_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # W229：本次出图实际使用的提示词模板版本（shot_language.PROMPT_VERSION）；旧行为 NULL。
    # 用于事后判断「某个缺陷是不是模板造成的」，不回填、不参与幂等键。
    image_prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    image_status: Mapped[str] = mapped_column(String(16), default="pending")
    audio_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    audio_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    audio_status: Mapped[str] = mapped_column(String(16), default="pending")
    # 配音容量校验标注：超长/过短的人读说明（空 = 正常）
    audio_warn: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # 说话人绑定告警（JSON 数组：line_index / speaker_asset_id / text / note）
    speaker_warn_json: Mapped[str] = mapped_column(Text, default="[]")
    # 本镜锁定的资产状态版本（W78）：{asset_id: drama_asset_states.id}；
    # 空 = 回退该资产的 default 当前版本（旧分镜一律回退 default）
    asset_state_map_json: Mapped[str] = mapped_column(Text, default="{}")
    # 本次出图实际使用的参考图清单（L1 契约断言 / 复现依据）：
    # [{"source":"character|scene|prop|prev_shot","asset_id":int|null,"shot_id":int|null,
    #   "hash":str,"width":int,"height":int}]
    ref_manifest_json: Mapped[str] = mapped_column(Text, default="[]")
    # 生成前自检告警（W76，JSON 数组：[{where,rule,kind,msg}]；L0 阻断、L1 只留痕）
    preflight_warn_json: Mapped[str] = mapped_column(Text, default="[]")
    # 镜头语言（W86）：字段名对齐 LibTV scriptText；physical 列名保留 LibTV 拼写
    shot_size: Mapped[str] = mapped_column("shotSize", String(16), default="")
    character_action: Mapped[str] = mapped_column("characterAction", Text, default="")
    scene_tags: Mapped[str] = mapped_column("sceneTags", Text, default="[]")
    lighting_and_atmosphere: Mapped[str] = mapped_column(
        "lightingAndAtmosphere", Text, default="")
    audio_effects: Mapped[str] = mapped_column("audioEffects", Text, default="")
    shot_language_json: Mapped[str] = mapped_column(Text, default="{}")
    # 站位与视线（W123）：shot_language_json.normalized.staging/eyeline 的 JSON 投影，
    # 供 HITL 查询与旧字段兜底；空 {} = 渲染时按资产确定性补默认值
    staging: Mapped[str] = mapped_column(Text, default="{}")
    eyeline: Mapped[str] = mapped_column(Text, default="{}")
    # 链式续接来源：本镜首帧取自哪一镜成片尾帧（同场拆段 30+15 的第二段）
    chain_from_shot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    video_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    video_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    video_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    video_status: Mapped[str] = mapped_column(String(16), default="pending")
    video_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # W204：已消耗的自动质量重试次数（§E.1，只统计 quality_rejected 引起的重试）。
    image_attempt: Mapped[int] = mapped_column(Integer, default=0)
    # W204：最近一次完整 image_qa 结果（§D.1 schema，JSON 文本；未质检为 NULL）。
    image_qa_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    episode: Mapped[DramaEpisode] = relationship(back_populates="shots")


class DramaGenerationTask(Base):
    """漫剧阶段任务（车道条目 + 断点）。"""
    __tablename__ = "drama_generation_task"
    __table_args__ = (
        Index("ix_drama_task_drama", "drama_id", "created_at"),
        Index("ix_drama_task_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    drama_id: Mapped[str] = mapped_column(String(64))
    episode_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stage: Mapped[str] = mapped_column(String(16))  # script|assets|shots|tts|video|compose
    status: Mapped[str] = mapped_column(String(16), default="queued")
    progress_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class DramaQueueItem(Base):
    """漫剧独立车道（仿 novel_queue_items）。"""
    __tablename__ = "drama_queue_items"
    __table_args__ = (Index("ix_drama_queue_status", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64))
    drama_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|running|done
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DramaVolume(Base):
    """漫剧分卷（千集结构，W66）：一个卷 20 集左右，承载卷纲与卷级进度。"""
    __tablename__ = "drama_volumes"
    __table_args__ = (
        Index("ux_drama_volumes_drama_seq", "drama_id", "seq", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    drama_id: Mapped[str] = mapped_column(String(64), index=True)
    seq: Mapped[int] = mapped_column(Integer)  # 卷号 1..N
    title: Mapped[str] = mapped_column(String(256), default="")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)  # 卷纲
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|generating|ready|failed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class DramaFact(Base):
    """事实库当前值（粗粒度）：每项目几十条，跨集追踪人物/关系/道具/时间线/伏笔/地点。"""
    __tablename__ = "drama_facts"
    __table_args__ = (
        Index("ux_drama_facts_drama_key", "drama_id", "fact_key", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drama_id: Mapped[str] = mapped_column(String(64), index=True)
    fact_key: Mapped[str] = mapped_column(String(160))
    fact_value: Mapped[str] = mapped_column(Text, default="")
    # character|relation|prop|timeline|foreshadow|location
    fact_type: Mapped[str] = mapped_column(String(32), default="timeline")
    first_episode_idx: Mapped[int] = mapped_column(Integer, default=1)
    updated_episode_idx: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class DramaFactUsage(Base):
    """事实使用记录：哪一集用了哪条事实的哪个值（粗粒度，一集 20–40 条）。"""
    __tablename__ = "drama_fact_usage"
    __table_args__ = (
        Index("ix_drama_fact_usage_episode", "episode_id"),
        Index("ix_drama_fact_usage_key", "fact_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    episode_id: Mapped[str] = mapped_column(String(64))
    fact_key: Mapped[str] = mapped_column(String(160))
    fact_value_snapshot: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class DramaUsage(Base):
    """漫剧成本账本（独立表，仿 NovelLlmUsage）。"""
    __tablename__ = "drama_usage"
    __table_args__ = (
        Index("ix_drama_usage_drama", "drama_id", "created_at"),
        Index("ix_drama_usage_episode", "episode_id"),
        # W204：按「对象」追溯 attempt / 对账（旧行 object_type/object_id 为 NULL，不回填）。
        Index("ix_drama_usage_object", "drama_id", "object_type", "object_id", "kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    drama_id: Mapped[str] = mapped_column(String(64))
    episode_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stage: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(128), default="")
    kind: Mapped[str] = mapped_column(String(16))  # llm|image|tts|video
    calls: Mapped[int] = mapped_column(Integer, default=0)
    chars: Mapped[int] = mapped_column(Integer, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    # W150：LibTV 站内积分。NULL = 单价缺失/未知（老行不回填），绝不写 0 冒充免费。
    credits: Mapped[float | None] = mapped_column(Float, nullable=True)
    # W150：CNY 未知标记（积分汇率未配置时必须置 1，页面不得把 0 元当免费）。
    cny_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    estimated: Mapped[bool] = mapped_column(Boolean, default=True)
    # W193：生成三态（是否真实消耗）——与 estimated（价格准确性）互相独立。
    # succeeded=正常计费；upstream_failed=上游失败、平台退积分，credits 记 0；
    # quality_rejected=产物成功但本地质检不合格，照常计费且计入重试次数。
    status: Mapped[str] = mapped_column(String(16), default="succeeded")
    # 第几次尝试（同一镜/同一定妆图的重试序号；质检不合格也算一次）
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # 上游失败时平台自动退回的积分（NULL = 未发生退款或退款额未知）
    refunded_credits: Mapped[float | None] = mapped_column(Float, nullable=True)
    # W204：退款确认态 not_applicable / terminal_confirmed / amount_unknown（§C.2）。
    # refunded_credits 只证明金额；本列证明退款依据是否已被上游终态确认，
    # 避免把「估算应退」写成「平台已退」。
    refund_state: Mapped[str] = mapped_column(String(16), default="not_applicable")
    # W204：记账对象类型 shot / asset_state / episode / project（旧行为 NULL）。
    object_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # W204：对应对象主键字符串（如 shot_id）；旧行为 NULL。
    object_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# =====================================================================
# W204：内容编辑/版本 + 失效 + 出图候选（P0 数据库层）
# 契约：docs/research/drama-2026-12/contracts-editing-versioning-qa.md §B/§A/§D
# =====================================================================

class DramaContentVersion(Base):
    """内容版本快照（追加式，§B.1）。

    当前版本 = 同 (drama_id, target_type, target_id) 的 MAX(version)，不设指针列。
    唯一约束保证并发双写只能成功一笔（服务端捕获 IntegrityError → 409）。
    """

    __tablename__ = "drama_content_version"
    __table_args__ = (
        UniqueConstraint(
            "drama_id", "target_type", "target_id", "version",
            name="ux_drama_content_version",
        ),
        Index(
            "ix_drama_content_version_target",
            "drama_id", "target_type", "target_id", "version",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drama_id: Mapped[str] = mapped_column(String(64), index=True)
    # project_outline | volume_outline | episode_outline | episode_script | shot_prompts
    # | asset_profile | asset_state（§A.2 枚举）
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(64))
    # 同对象内 1-based 连续递增；回滚也递增，不回填旧号
    version: Mapped[int] = mapped_column(Integer)
    # 完整快照（非 diff）
    content_json: Mapped[str] = mapped_column(Text)
    # canonical JSON（键排序/UTF-8/无多余空白）的 sha256；同 hash 幂等不新增版本
    content_hash: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16))  # ai | human | rollback
    # 人工/回滚基于哪一版；AI 首版为 NULL
    base_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 触发本次 AI 写入的 drama_generation_task.id；人工为空
    task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    edit_note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # 人工保存默认 1；AI 写入 0（覆盖前需检查 locked）
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class DramaContentInvalidation(Base):
    """内容保存触发的下游失效记录（§A.5），一次保存一条。"""

    __tablename__ = "drama_content_invalidation"
    __table_args__ = (
        Index("ix_drama_content_invalidation_drama", "drama_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drama_id: Mapped[str] = mapped_column(String(64))
    source_version_id: Mapped[int] = mapped_column(Integer)
    source_target_type: Mapped[str] = mapped_column(String(32))
    source_target_id: Mapped[str] = mapped_column(String(64))
    # 语义受影响集 / 镜（JSON 数组，去重升序）
    affected_episode_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    affected_shot_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    # pending / kept_all / discarded_all / discarded_selected
    status: Mapped[str] = mapped_column(String(16), default="pending")
    decision_note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    decided_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DramaAuthorization(Base):
    """W315：消费式授权留痕（append-only）。

    - 强制理由：`reason_code` + 非空 `reason`（≤200，禁纯空格/纯数字/敏感词），由服务层校验；
    - `scope_ids_json` **故意不建外键**：项目/集/镜删除后，授权证据仍要保留；
    - `actor_kind=user|system`；系统任务禁止占位用户（actor_user_id 为空）；
    - 与被授权动作同一事务写入；`authorization_id` 落到任务 `progress_json`。
    """
    __tablename__ = "drama_authorizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action: Mapped[str] = mapped_column(String(32), index=True)
    reason_code: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(200))
    actor_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_kind: Mapped[str] = mapped_column(String(8), default="user")
    scope_kind: Mapped[str] = mapped_column(String(16))
    scope_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    evidence_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class DramaShotCandidate(Base):
    """每镜每次出图/出视频的候选（§D.2），保留历史供人工挑选。

    唯一键 (shot_id, kind, attempt) 保证 attempt 不重复；文件按
    `shots/candidates/shot_{shot_id}_a{attempt}_{hash8}.png` 命名。
    """

    __tablename__ = "drama_shot_candidates"
    __table_args__ = (
        UniqueConstraint("shot_id", "kind", "attempt",
                         name="ux_drama_shot_candidates_attempt"),
        Index("ix_drama_shot_candidates_shot_kind_status",
              "shot_id", "kind", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drama_id: Mapped[str] = mapped_column(String(64), index=True)
    episode_id: Mapped[str] = mapped_column(String(64), index=True)
    shot_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(8))  # image | video
    # 本对象本 kind 的第几次生成（含上游失败后的重试），≥1
    attempt: Mapped[int] = mapped_column(Integer)
    path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    prompt_hash: Mapped[str] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    qa_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # generated / qa_passed / qa_failed / qa_unknown / selected / superseded
    status: Mapped[str] = mapped_column(String(16), default="generated")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    selected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    selected_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class DramaProperCheck(Base):
    """W375：漫剧专名查重检查记录（**append-only**：只 INSERT，不 UPDATE/DELETE）。

    每次检查追加一行（本地查重 scope=local / 检索查重 scope=search），
    最新一条 = `ORDER BY id DESC`。结构化命中写在 `hits_json` / `warnings_json`
    （每条带 `proper_collision: true` / `collision_kind` / `matched_title`），
    **不塞进 `error` 字符串**；`error` 只放检索失败/候选不足等原因。
    """

    __tablename__ = "drama_proper_check"
    __table_args__ = (
        Index("ix_drama_proper_check_drama", "drama_id", "id"),
        Index("ix_drama_proper_check_hash", "drama_id", "names_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drama_id: Mapped[str] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String(16), default="search")  # local | search
    status: Mapped[str] = mapped_column(String(16), default="passed")
    # passed | review | blocked | unknown
    risk_level: Mapped[str] = mapped_column(String(8), default="low")
    # low | medium | high | unknown
    proper_collision: Mapped[bool] = mapped_column(Boolean, default=False)
    names_hash: Mapped[str] = mapped_column(String(64), default="")
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    names_json: Mapped[str] = mapped_column(Text, default="[]")
    queries_json: Mapped[str] = mapped_column(Text, default="[]")
    hits_json: Mapped[str] = mapped_column(Text, default="[]")
    warnings_json: Mapped[str] = mapped_column(Text, default="[]")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


# =====================================================================
# 起名台账（W393）
# =====================================================================

class NameLedger(Base):
    """项目内的「名称槽位 → 已定名」台账。

    一个 (owner_type, owner_id, slot) 只允许一行活跃记录（`superseded = 0`）；
    同一个项目里归一化后同名的活跃记录也只允许一行（部分唯一索引）。
    **跨项目不阻断**：生成时只做「优先避开」，写入时不查别的项目。
    历史行不删（`superseded = 1` 保留换名轨迹），因此没有 DELETE。
    """

    __tablename__ = "name_ledger"
    __table_args__ = (
        Index("ix_name_ledger_owner", "owner_type", "owner_id"),
        Index("ix_name_ledger_name", "owner_type", "owner_id", "normalized_name"),
        # 一个槽位只留一行活跃记录
        Index(
            "ux_name_ledger_slot",
            "owner_type",
            "owner_id",
            "slot",
            unique=True,
            sqlite_where=text("superseded = 0"),
        ),
        # 同项目不重名（空名槽位不参与）
        Index(
            "ux_name_ledger_active_name",
            "owner_type",
            "owner_id",
            "normalized_name",
            unique=True,
            sqlite_where=text("superseded = 0 AND name IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    owner_type: Mapped[str] = mapped_column(String(16))  # inspiration | novel | drama
    owner_id: Mapped[str] = mapped_column(String(64))
    slot: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    normalized_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name_pinyin: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tone_json: Mapped[str] = mapped_column(Text, default="[]")
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    source: Mapped[str] = mapped_column(String(16), default="auto", server_default="auto")
    locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    superseded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    naming_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stage_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
