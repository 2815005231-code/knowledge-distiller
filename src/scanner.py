"""第 1 层：只读扫描体检、目标库查重、两级隐私脱敏与 Token/成本预估。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
from typing import Callable

from src.extractor import (
    RELEVANT_DOC_EXTENSIONS,
    SUPPORTED_EXTENSIONS,
    describe_unsupported,
    extract_text_from_bytes,
)
from src.models import (
    STATUS_ALREADY_IN_VAULT,
    STATUS_BLOCKED_SENSITIVE,
    STATUS_DUPLICATE_BATCH,
    STATUS_LOW_DENSITY,
    STATUS_READY,
    STATUS_SKIPPED_UNSUPPORTED,
    RedactionSummary,
    ScannedFile,
    VaultContext,
)

IGNORED_DIRS_LOWER = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".obsidian",
    ".agents",
    ".claudian",
    ".cache",
    "dist",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "windowsapps",
    "wpsystem",
    "$recycle.bin",
    "system volume information",
    "appdata",
    ".pnpm-store",
    "wechat files",
    "xwechat_files",
    "steam",
    "wegameapps",
    "nvidia",
    "adobe",
    "deliveryoptimization",
    "wudownloadcache",
    "cache",
    "temp",
    "tmp",
}

EXCLUDED_VAULT_FILENAMES = {
    "目录索引.md",
    "更新日志.md",
    "AGENTS.md",
    "README.md",
    "readme.md",
}

# 文件名/目录名高危隐私黑名单
SENSITIVE_FILENAME_RE = re.compile(
    r"(密钥|密码|口令|私钥|证件|身份证|护照|银行卡|password|passwd|secret|token|apikey|api_key|private_key|\.env)",
    re.IGNORECASE,
)

# 正文脱敏正则规则（仅作用在内存副本，绝不修改原文件）
_API_KEY_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}\b"),
]
_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_BANK_CARD_CTX_RE = re.compile(
    r"((?:银行卡|卡号|账号|账户|bank\s*card|card\s*no)[^0-9\n]{0,8})(\d{16,19})(?!\d)",
    re.IGNORECASE,
)

# 估算单价（按人民币/千 Token 粗估，对齐 Gemini Flash / DeepSeek 量级）
DEFAULT_INPUT_CNY_PER_1K = 0.001
DEFAULT_OUTPUT_CNY_PER_1K = 0.002


def is_sensitive_filename(relative_name: str) -> bool:
    """检查文件名或父路径是否命中高危敏感黑名单。"""
    return bool(SENSITIVE_FILENAME_RE.search(relative_name))


def redact_text(text: str) -> tuple[str, RedactionSummary]:
    """对正文内存副本做隐私脱敏打码，返回 (脱敏文本, 各类打码计数)。"""
    summary = RedactionSummary()
    result = text

    for pattern in _API_KEY_PATTERNS:
        result, count = pattern.subn("[已脱敏-API密钥]", result)
        summary.api_key += count

    result, count = _ID_CARD_RE.subn("[已脱敏-身份证]", result)
    summary.id_card += count

    result, count = _PHONE_RE.subn("[已脱敏-手机号]", result)
    summary.phone += count

    result, count = _EMAIL_RE.subn("[已脱敏-邮箱]", result)
    summary.email += count

    result, count = _BANK_CARD_CTX_RE.subn(r"\1[已脱敏-银行卡]", result)
    summary.bank_card += count

    return result, summary


def normalize_for_hash(text: str) -> str:
    """归一化空白符，避免因换行符差异漏掉完全相同的重复副本。"""
    return re.sub(r"\s+", " ", text).strip()


def compute_sha256(text: str) -> str:
    return hashlib.sha256(normalize_for_hash(text).encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """兼顾中文与英文的轻量 Token 估算器。"""
    if not text:
        return 0
    cjk_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    other_chars = max(0, len(text) - cjk_chars)
    # 经验值：1 个中文约 1.1 token，英文/符号约 4 字符 1 token
    return max(1, int(cjk_chars * 1.1 + other_chars / 3.8))


def estimate_cost_cny(input_tokens: int, output_tokens: int = 600) -> float:
    cost = (
        (input_tokens / 1000.0) * DEFAULT_INPUT_CNY_PER_1K
        + (output_tokens / 1000.0) * DEFAULT_OUTPUT_CNY_PER_1K
    )
    return round(cost, 6)


def _parse_frontmatter(md_text: str) -> tuple[dict[str, str], list[str], str]:
    """轻量解析 Markdown YAML Frontmatter，提取标量字段、sources 列表和正文。"""
    if not md_text.startswith("---"):
        return {}, [], md_text
    parts = md_text.split("---", 2)
    if len(parts) < 3:
        return {}, [], md_text
    raw_yaml, body = parts[1], parts[2].strip()
    meta: dict[str, str] = {}
    sources: list[str] = []
    in_sources = False
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if in_sources:
            if stripped.startswith("- "):
                val = stripped[2:].strip().strip('"').strip("'")
                if val:
                    sources.append(val)
                continue
            else:
                in_sources = False
        if ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key == "sources":
                in_sources = True
                if val:
                    sources.append(val)
            else:
                meta[key] = val
    return meta, sources, body


def inspect_target_vault(vault_dir: Path | None) -> VaultContext:
    """严格只读扫描目标知识库，收集已有标题、来源指纹和摘要片段。"""
    ctx = VaultContext(vault_path=str(vault_dir) if vault_dir else "")
    if not vault_dir or not vault_dir.exists() or not vault_dir.is_dir():
        return ctx

    seen_titles: set[str] = set()
    for md_path in sorted(vault_dir.rglob("*.md")):
        rel_parts = md_path.relative_to(vault_dir).parts
        if any(part.lower() in IGNORED_DIRS_LOWER for part in rel_parts):
            continue
        if md_path.name in EXCLUDED_VAULT_FILENAMES:
            continue
        # 忽略原始只读区里的文件作为知识库标题
        if rel_parts and rel_parts[0].lower() == "raw":
            continue
        try:
            content = md_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        meta, sources, body = _parse_frontmatter(content)
        stem_title = md_path.stem.strip()
        yaml_title = meta.get("title", "").strip()
        for t in (stem_title, yaml_title):
            if t and t not in seen_titles:
                seen_titles.add(t)
                ctx.existing_titles.append(t)
                ctx.title_snippets[t] = body[:240]

        sha = meta.get("source_sha256", "").strip()
        if sha:
            ctx.existing_hashes.add(sha)

        for src in sources:
            src_name = Path(src).name.strip().lower()
            if src_name:
                ctx.existing_source_names.add(src_name)

    return ctx


def _evaluate_single_item(
    *,
    source_path: str,
    filename: str,
    relative_name: str,
    data: bytes | None,
    file_size_bytes: int,
    vault_ctx: VaultContext,
    seen_hashes: dict[str, str],
    min_chars: int,
    keep_raw_bytes: bool,
) -> ScannedFile:
    ext = Path(filename).suffix.lower()

    # 1) 高危敏感文件名直接拦截，绝不读取正文送入模型
    if is_sensitive_filename(relative_name):
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_BLOCKED_SENSITIVE,
            reason="文件名命中高危隐私黑名单（如密钥/密码/证件/token），已拦截且不读取正文。",
            default_selected=False,
        )

    # 2) 不支持的格式透明跳过
    if ext not in SUPPORTED_EXTENSIONS:
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_SKIPPED_UNSUPPORTED,
            reason=describe_unsupported(ext),
            default_selected=False,
        )

    if data is None:
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_SKIPPED_UNSUPPORTED,
            reason="无法读取文件内容，已安全跳过。",
            default_selected=False,
        )

    # 3) 纯文本提取
    ok, extracted = extract_text_from_bytes(filename, data)
    if not ok:
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_SKIPPED_UNSUPPORTED,
            reason=extracted,
            default_selected=False,
        )

    effective_chars = len("".join(extracted.split()))
    if effective_chars < min_chars:
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_LOW_DENSITY,
            reason=f"有效字符仅 {effective_chars} 字（低于阈值 {min_chars} 字），疑似空草稿或碎片。",
            default_selected=False,
            raw_char_count=effective_chars,
        )

    # 4) 正文隐私脱敏 + SHA-256 指纹去重
    cleaned_text, redaction = redact_text(extracted)
    sha256 = compute_sha256(extracted)
    est_tokens = estimate_tokens(cleaned_text)
    est_cost = estimate_cost_cny(est_tokens)

    # 库内查重
    if sha256 in vault_ctx.existing_hashes or filename.lower() in vault_ctx.existing_source_names:
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_ALREADY_IN_VAULT,
            reason="目标知识库已收录相同来源或指纹，跳过以避免重复造页。",
            default_selected=False,
            raw_char_count=effective_chars,
            cleaned_text=cleaned_text,
            content_sha256=sha256,
            redaction=redaction,
            estimated_tokens=est_tokens,
            estimated_cost_cny=est_cost,
        )

    # 批内查重
    if sha256 in seen_hashes:
        return ScannedFile(
            source_path=source_path,
            filename=filename,
            relative_name=relative_name,
            extension=ext,
            file_size_bytes=file_size_bytes,
            status=STATUS_DUPLICATE_BATCH,
            reason=f"与本批「{seen_hashes[sha256]}」正文完全重复，自动去重。",
            default_selected=False,
            raw_char_count=effective_chars,
            cleaned_text=cleaned_text,
            content_sha256=sha256,
            redaction=redaction,
            estimated_tokens=est_tokens,
            estimated_cost_cny=est_cost,
        )

    seen_hashes[sha256] = relative_name
    reason = "通过体检，可参与蒸馏。"
    if redaction.total > 0:
        reason = f"通过体检；已自动脱敏 {redaction.total} 处（{redaction.format_brief()}）。"

    return ScannedFile(
        source_path=source_path,
        filename=filename,
        relative_name=relative_name,
        extension=ext,
        file_size_bytes=file_size_bytes,
        status=STATUS_READY,
        reason=reason,
        default_selected=True,
        raw_char_count=effective_chars,
        cleaned_text=cleaned_text,
        content_sha256=sha256,
        redaction=redaction,
        estimated_tokens=est_tokens,
        estimated_cost_cny=est_cost,
        raw_bytes=data if keep_raw_bytes else None,
    )


def scan_directories(
    dirs: list[Path],
    vault_ctx: VaultContext | None = None,
    min_chars: int = 40,
    max_file_mb: float = 20.0,
    max_files: int = 300,
    progress_callback: Callable[[str, int, int, str], None] | None = None,
    stats_out: dict | None = None,
) -> list[ScannedFile]:
    """严格只读扫描一个或多个本地目录（含两阶段进度回调、黑洞目录剪枝与上限保护）。"""
    ctx = vault_ctx or VaultContext()
    seen_hashes: dict[str, str] = {}
    results: list[ScannedFile] = []
    max_bytes = int(max_file_mb * 1024 * 1024)

    # 阶段 1：os.walk 原地剪枝清点候选“文档”（静默忽略图片/音视频/代码等非文档噪音）
    candidates: list[tuple[Path, Path]] = []
    hit_limit = False
    skipped_dirs_count = 0
    ignored_non_doc_count = 0
    total_visited = 0

    for root in dirs:
        if not root.exists() or not root.is_dir():
            continue
        if hit_limit:
            break
        for dirpath, dirnames, filenames in os.walk(root, topdown=True):
            original_len = len(dirnames)
            dirnames[:] = sorted(d for d in dirnames if d.lower() not in IGNORED_DIRS_LOWER)
            skipped_dirs_count += original_len - len(dirnames)

            filenames.sort()
            for fname in filenames:
                total_visited += 1
                ext = Path(fname).suffix.lower()
                is_env_sensitive = fname.lower().startswith(".env")
                if ext not in RELEVANT_DOC_EXTENSIONS and not is_env_sensitive:
                    ignored_non_doc_count += 1
                    if progress_callback and total_visited % 80 == 0:
                        progress_callback(
                            "discover",
                            len(candidates),
                            max_files,
                            f"已浏览 {total_visited} 个文件，挑出 {len(candidates)} 份文档（自动滤掉 {ignored_non_doc_count} 个非文档素材）",
                        )
                    continue

                candidates.append((root, Path(dirpath) / fname))
                if progress_callback and (len(candidates) % 15 == 0 or total_visited % 80 == 0):
                    progress_callback(
                        "discover",
                        len(candidates),
                        max_files,
                        f"已浏览 {total_visited} 个文件，挑出 {len(candidates)} 份文档（自动滤掉 {ignored_non_doc_count} 个非文档素材）",
                    )
                if max_files > 0 and len(candidates) >= max_files:
                    hit_limit = True
                    break
            if hit_limit:
                break

    if progress_callback:
        progress_callback(
            "discover",
            len(candidates),
            max_files,
            f"已浏览 {total_visited} 个文件，共挑出 {len(candidates)} 份文档（自动滤掉 {ignored_non_doc_count} 个非文档素材）",
        )

    if stats_out is not None:
        stats_out["hit_limit"] = hit_limit
        stats_out["total_discovered"] = len(candidates)
        stats_out["skipped_dirs_count"] = skipped_dirs_count
        stats_out["ignored_non_doc_count"] = ignored_non_doc_count
        stats_out["total_visited"] = total_visited

    # 阶段 2：逐个安全检查、提取文本、脱敏与查重
    total = len(candidates)
    for idx, (root, file_path) in enumerate(candidates, start=1):
        rel = file_path.relative_to(root)
        rel_str = str(rel).replace("\\", "/")
        if progress_callback:
            progress_callback("check", idx, total, rel_str)

        try:
            size_bytes = file_path.stat().st_size
        except OSError as exc:
            results.append(
                ScannedFile(
                    source_path=str(file_path),
                    filename=file_path.name,
                    relative_name=rel_str,
                    extension=file_path.suffix.lower(),
                    file_size_bytes=0,
                    status=STATUS_SKIPPED_UNSUPPORTED,
                    reason=f"无法读取文件信息（{exc.__class__.__name__}），已跳过。",
                    default_selected=False,
                )
            )
            continue

        ext = file_path.suffix.lower()

        # 敏感文件或不支持格式不读大文件内容，省 I/O 也保安全
        if is_sensitive_filename(rel_str):
            results.append(
                _evaluate_single_item(
                    source_path=str(file_path),
                    filename=file_path.name,
                    relative_name=rel_str,
                    data=None,
                    file_size_bytes=size_bytes,
                    vault_ctx=ctx,
                    seen_hashes=seen_hashes,
                    min_chars=min_chars,
                    keep_raw_bytes=False,
                )
            )
            continue

        if ext not in SUPPORTED_EXTENSIONS:
            results.append(
                _evaluate_single_item(
                    source_path=str(file_path),
                    filename=file_path.name,
                    relative_name=rel_str,
                    data=None,
                    file_size_bytes=size_bytes,
                    vault_ctx=ctx,
                    seen_hashes=seen_hashes,
                    min_chars=min_chars,
                    keep_raw_bytes=False,
                )
            )
            continue

        if size_bytes > max_bytes:
            results.append(
                ScannedFile(
                    source_path=str(file_path),
                    filename=file_path.name,
                    relative_name=rel_str,
                    extension=ext,
                    file_size_bytes=size_bytes,
                    status=STATUS_SKIPPED_UNSUPPORTED,
                    reason=f"文件超过 {max_file_mb:.0f} MB 保护上限，已跳过。",
                    default_selected=False,
                )
            )
            continue

        try:
            data = file_path.read_bytes()
        except OSError as exc:
            results.append(
                ScannedFile(
                    source_path=str(file_path),
                    filename=file_path.name,
                    relative_name=rel_str,
                    extension=ext,
                    file_size_bytes=size_bytes,
                    status=STATUS_SKIPPED_UNSUPPORTED,
                    reason=f"读取文件失败（{exc.__class__.__name__}），已跳过。",
                    default_selected=False,
                )
            )
            continue

        results.append(
            _evaluate_single_item(
                source_path=str(file_path),
                filename=file_path.name,
                relative_name=rel_str,
                data=data,
                file_size_bytes=size_bytes,
                vault_ctx=ctx,
                seen_hashes=seen_hashes,
                min_chars=min_chars,
                keep_raw_bytes=False,
            )
        )

    return results


def scan_uploaded_files(
    items: list[tuple[str, bytes]],
    vault_ctx: VaultContext | None = None,
    min_chars: int = 40,
    progress_callback: Callable[[str, int, int, str], None] | None = None,
) -> list[ScannedFile]:
    """扫描浏览器拖拽上传的文件字节列表（支持实时进度回调）。"""
    ctx = vault_ctx or VaultContext()
    seen_hashes: dict[str, str] = {}
    results: list[ScannedFile] = []
    total = len(items)

    for idx, (filename, data) in enumerate(items, start=1):
        if progress_callback:
            progress_callback("check", idx, total, filename)
        results.append(
            _evaluate_single_item(
                source_path=f"upload://{filename}",
                filename=filename,
                relative_name=filename,
                data=data,
                file_size_bytes=len(data),
                vault_ctx=ctx,
                seen_hashes=seen_hashes,
                min_chars=min_chars,
                keep_raw_bytes=True,
            )
        )
    return results
