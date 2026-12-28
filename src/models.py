"""核心数据模型定义。"""

from __future__ import annotations

from dataclasses import dataclass, field


STATUS_READY = "ready"
STATUS_DUPLICATE_BATCH = "duplicate_in_batch"
STATUS_ALREADY_IN_VAULT = "already_in_vault"
STATUS_BLOCKED_SENSITIVE = "blocked_sensitive"
STATUS_LOW_DENSITY = "low_density"
STATUS_SKIPPED_UNSUPPORTED = "skipped_unsupported"

STATUS_LABELS: dict[str, str] = {
    STATUS_READY: "待蒸馏",
    STATUS_DUPLICATE_BATCH: "批内重复",
    STATUS_ALREADY_IN_VAULT: "库内已收录",
    STATUS_BLOCKED_SENSITIVE: "敏感拦截",
    STATUS_LOW_DENSITY: "信息过少",
    STATUS_SKIPPED_UNSUPPORTED: "格式跳过",
}


@dataclass(frozen=True)
class VaultPreset:
    """目标知识库目录规范预设。"""

    preset_id: str
    display_name: str
    type_dirs: dict[str, str]
    index_rel_path: str
    log_rel_path: str
    raw_sources_rel_dir: str = "raw/sources"
    report_rel_path: str = "蒸馏体检报告.md"


@dataclass
class RedactionSummary:
    """单份资料的正文隐私脱敏统计。"""

    phone: int = 0
    id_card: int = 0
    email: int = 0
    api_key: int = 0
    bank_card: int = 0

    @property
    def total(self) -> int:
        return self.phone + self.id_card + self.email + self.api_key + self.bank_card

    def format_brief(self) -> str:
        parts: list[str] = []
        if self.api_key:
            parts.append(f"API密钥×{self.api_key}")
        if self.id_card:
            parts.append(f"身份证×{self.id_card}")
        if self.phone:
            parts.append(f"手机号×{self.phone}")
        if self.email:
            parts.append(f"邮箱×{self.email}")
        if self.bank_card:
            parts.append(f"银行卡×{self.bank_card}")
        return "、".join(parts) if parts else "无"


@dataclass
class VaultContext:
    """只读扫描目标知识库得到的索引上下文。"""

    vault_path: str = ""
    existing_titles: list[str] = field(default_factory=list)
    existing_hashes: set[str] = field(default_factory=set)
    existing_source_names: set[str] = field(default_factory=set)
    title_snippets: dict[str, str] = field(default_factory=dict)


@dataclass
class ScannedFile:
    """第 1 层扫描体检后的单个文件记录。"""

    source_path: str
    filename: str
    relative_name: str
    extension: str
    file_size_bytes: int
    status: str
    reason: str
    default_selected: bool
    raw_char_count: int = 0
    cleaned_text: str = ""
    content_sha256: str = ""
    redaction: RedactionSummary = field(default_factory=RedactionSummary)
    estimated_tokens: int = 0
    estimated_cost_cny: float = 0.0
    raw_bytes: bytes | None = None

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)


@dataclass
class AIConfig:
    """第 2 层可选在线大模型配置。"""

    enabled: bool = False
    provider: str = "gemini"  # "gemini" | "openai"
    api_key: str = ""
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "gemini-2.5-flash"
    timeout_seconds: int = 30
    max_input_chars: int = 12000


@dataclass
class DistilledCard:
    """单份资料蒸馏后的结构化知识卡片。"""

    source_path: str
    source_filename: str
    source_sha256: str
    title: str
    doc_type: str  # "source" | "concept" | "entity" | "synthesis"
    one_line_summary: str
    key_points: list[str]
    action_items: list[str]
    tags: list[str]
    related_links: list[str]
    conflict_notes: list[str]
    distill_mode: str  # "offline" | "online" | "offline_fallback"
    fallback_reason: str = ""
    duration_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_cny: float = 0.0
    redaction_brief: str = "无"
    truncated_for_llm: bool = False
    suggested_filename: str = ""
    markdown_content: str = ""


@dataclass
class DistillMetrics:
    """整批蒸馏的量化评测指标。"""

    total_scanned: int = 0
    distilled_count: int = 0
    duplicate_in_batch_count: int = 0
    already_in_vault_count: int = 0
    blocked_sensitive_count: int = 0
    total_redactions: int = 0
    skipped_unsupported_count: int = 0
    low_density_count: int = 0
    online_attempts: int = 0
    json_first_pass_ok: int = 0
    fallback_count: int = 0
    saved_tokens_by_dedup: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_duration_seconds: float = 0.0
    total_estimated_cost_cny: float = 0.0

    @property
    def dedup_saving_rate(self) -> float:
        denom = self.total_scanned - self.blocked_sensitive_count - self.skipped_unsupported_count
        if denom <= 0:
            return 0.0
        return (self.duplicate_in_batch_count + self.already_in_vault_count) / denom

    @property
    def json_compliance_rate(self) -> float:
        if self.online_attempts <= 0:
            return 1.0
        return self.json_first_pass_ok / self.online_attempts


@dataclass
class DistillBatchResult:
    """整批蒸馏输出包。"""

    cards: list[DistilledCard]
    metrics: DistillMetrics
    scanned_files: list[ScannedFile]


@dataclass
class SyncResult:
    """安全增量并入目标知识库的结果记录。"""

    added_files: list[str] = field(default_factory=list)
    conflict_renamed: list[str] = field(default_factory=list)
    raw_copied: list[str] = field(default_factory=list)
    index_updated: bool = False
    log_updated: bool = False
    skipped_items: list[str] = field(default_factory=list)
