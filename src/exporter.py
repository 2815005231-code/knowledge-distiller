"""第 3 层：Markdown 渲染、隔离输出包、ZIP 打包与安全增量并入目标知识库。"""

from __future__ import annotations

from datetime import datetime
import io
from pathlib import Path
import re
import shutil
import zipfile

from src.models import (
    DistillBatchResult,
    DistilledCard,
    SyncResult,
    VaultPreset,
)

PRESETS: dict[str, VaultPreset] = {
    "generic": VaultPreset(
        preset_id="generic",
        display_name="通用 Obsidian 模板",
        type_dirs={
            "source": "01-资料摘要",
            "concept": "02-核心概念",
            "entity": "03-实体与项目",
            "synthesis": "04-综合洞察",
        },
        index_rel_path="目录索引.md",
        log_rel_path="更新日志.md",
        raw_sources_rel_dir="raw/sources",
        report_rel_path="蒸馏体检报告.md",
    ),
    "yin_compatible": VaultPreset(
        preset_id="yin_compatible",
        display_name="Obsidian 长期沉淀规范（02-长期沉淀/）",
        type_dirs={
            "source": "02-长期沉淀/资料摘要",
            "concept": "02-长期沉淀/核心概念",
            "entity": "02-长期沉淀/实体与人物",
            "synthesis": "02-长期沉淀/综合洞察",
        },
        index_rel_path="02-长期沉淀/目录索引.md",
        log_rel_path="02-长期沉淀/更新日志.md",
        raw_sources_rel_dir="raw/sources",
        report_rel_path="02-长期沉淀/蒸馏体检报告.md",
    ),
}

_PROTECTED_TOP_DIRS = {"01-项目", "03-日常与记录", "04-归档", "raw"}


def sanitize_filename(name: str) -> str:
    """移除 Windows 非法文件名字符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', " ", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned or "未命名笔记")[:72]


def _yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def render_card_markdown(card: DistilledCard, date_str: str | None = None) -> str:
    """渲染符合通用 Obsidian 与长期沉淀规范的标准 Markdown 卡片。"""
    today = date_str or datetime.now().strftime("%Y-%m-%d")
    tags_yaml = "\n".join(f"  - {t}" for t in card.tags) if card.tags else "  - 知识蒸馏"
    source_entry = card.source_filename if card.source_path.startswith("upload://") else card.source_path

    mode_label_map = {
        "offline": "离线规则提取",
        "online": "在线大模型蒸馏",
        "offline_fallback": "在线失败降级离线",
    }
    mode_label = mode_label_map.get(card.distill_mode, card.distill_mode)

    lines: list[str] = [
        "---",
        f"type: {card.doc_type}",
        f"title: {_yaml_quote(card.title)}",
        f"created: {today}",
        f"updated: {today}",
        "tags:",
        tags_yaml,
        "sources:",
        f"  - {_yaml_quote(source_entry)}",
        f"source_sha256: {card.source_sha256}",
        f"distill_mode: {card.distill_mode}",
        "---",
        "",
        f"# {card.title}",
        "",
        f"> {card.one_line_summary}",
        "",
        "## 核心要点",
    ]
    for pt in card.key_points:
        lines.append(f"- {pt}")

    lines.append("")
    lines.append("## 可复用行动项 / 避坑点")
    for act in card.action_items:
        lines.append(f"- [ ] {act}")

    if card.conflict_notes:
        lines.append("")
        lines.append("## 观点张力 / 待合并建议")
        for note in card.conflict_notes:
            lines.append(f"- ⚠️ {note}")

    lines.append("")
    lines.append("## 关联页面")
    if card.related_links:
        lines.append(" · ".join(f"[[{lk}]]" for lk in card.related_links))
    else:
        lines.append("- （暂无匹配的目标库已有页面）")

    lines.append("")
    lines.append("## 来源与处理记录")
    lines.append(f"- 原始文件：`{card.source_filename}`")
    lines.append(f"- 内容指纹：`{card.source_sha256[:16]}...`")
    lines.append(f"- 蒸馏模式：{mode_label}（耗时 {card.duration_seconds:.2f}s）")
    lines.append(f"- 隐私脱敏：{card.redaction_brief}")
    if card.truncated_for_llm:
        lines.append("- 长度保护：原文超过单次输入上限，已启用头尾+要点压缩。")
    if card.fallback_reason:
        lines.append(f"- 降级原因：{card.fallback_reason}")

    return "\n".join(lines).rstrip() + "\n"


def _render_index_markdown(cards: list[DistilledCard], date_str: str) -> str:
    lines = [
        "# 目录索引",
        "",
        f"> 最近蒸馏更新：{date_str}（本批新增 {len(cards)} 张知识卡片）",
        "",
        "## 新增知识卡片",
    ]
    for c in cards:
        lines.append(f"- [[{Path(c.suggested_filename).stem}]] — {c.one_line_summary}")
    return "\n".join(lines).rstrip() + "\n"


def _render_log_markdown(batch: DistillBatchResult, date_str: str) -> str:
    m = batch.metrics
    card_links = "、".join(f"[[{Path(c.suggested_filename).stem}]]" for c in batch.cards) or "无"
    lines = [
        f"## [{date_str}] ingest | 自动蒸馏批处理（{m.distilled_count} 篇）",
        f"- 新增：{card_links}",
        f"- 统计：扫描 {m.total_scanned} 份 / 去重 {m.duplicate_in_batch_count + m.already_in_vault_count} 份 / 敏感拦截 {m.blocked_sensitive_count} 份 / 正文打码 {m.total_redactions} 处 / 降级 {m.fallback_count} 次",
        f"- 耗时与成本：{m.total_duration_seconds:.2f}s / 预估 ¥{m.total_estimated_cost_cny:.4f}",
        "",
    ]
    return "\n".join(lines)


def _render_report_markdown(batch: DistillBatchResult, date_str: str) -> str:
    m = batch.metrics
    lines = [
        "---",
        "type: synthesis",
        f'title: "蒸馏体检报告 {date_str}"',
        f"created: {date_str}",
        f"updated: {date_str}",
        "tags:",
        "  - 蒸馏报告",
        "sources:",
        '  - "knowledge-distiller"',
        "---",
        "",
        f"# 蒸馏体检报告（{date_str}）",
        "",
        "## 一、量化指标汇总",
        f"- 扫描文件总数：{m.total_scanned}",
        f"- 实际蒸馏产出：{m.distilled_count}",
        f"- 去重跳过（批内 / 库内）：{m.duplicate_in_batch_count} / {m.already_in_vault_count}（去重节省率 {m.dedup_saving_rate:.1%}，省流约 {m.saved_tokens_by_dedup} Tokens）",
        f"- 隐私拦截文件数：{m.blocked_sensitive_count}",
        f"- 正文脱敏打码处数：{m.total_redactions}",
        f"- 格式跳过 / 信息过少：{m.skipped_unsupported_count} / {m.low_density_count}",
        f"- 在线调用 / JSON 一次合规率：{m.online_attempts} 次 / {m.json_compliance_rate:.1%}",
        f"- 自动降级兜底次数：{m.fallback_count}",
        f"- 总耗时 / 预估总成本：{m.total_duration_seconds:.2f}s / ¥{m.total_estimated_cost_cny:.4f}",
        "",
        "## 二、逐文件处置明细",
        "| 文件 | 状态 | 字符数 | 脱敏处数 | 说明与建议 |",
        "| :--- | :--- | ---: | ---: | :--- |",
    ]
    for sf in batch.scanned_files:
        safe_reason = sf.reason.replace("|", "｜")
        lines.append(
            f"| {sf.relative_name} | {sf.status_label} | {sf.raw_char_count} | {sf.redaction.total} | {safe_reason} |"
        )
    return "\n".join(lines).rstrip() + "\n"


def write_staging_bundle(
    batch: DistillBatchResult,
    preset: VaultPreset,
    output_root: Path,
    copy_raw_sources: bool = False,
) -> Path:
    """将整批蒸馏结果写入隔离预览目录，绝不直接触碰源目录或正式库。"""
    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    run_dir = output_root / f"run_{now.strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)

    used_names: dict[str, int] = {}
    scanned_map = {sf.source_path: sf for sf in batch.scanned_files}

    for card in batch.cards:
        base_name = sanitize_filename(card.title)
        sub_dir = preset.type_dirs.get(card.doc_type, preset.type_dirs["source"])
        key = f"{sub_dir}/{base_name}"
        count = used_names.get(key, 0) + 1
        used_names[key] = count
        final_stem = base_name if count == 1 else f"{base_name}_{count}"
        card.suggested_filename = f"{final_stem}.md"
        card.markdown_content = render_card_markdown(card, date_str=date_str)

        target_path = run_dir / sub_dir / card.suggested_filename
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(card.markdown_content, encoding="utf-8")

        if copy_raw_sources:
            sf = scanned_map.get(card.source_path)
            if sf and sf.status == "ready":
                raw_dir = run_dir / preset.raw_sources_rel_dir
                raw_dir.mkdir(parents=True, exist_ok=True)
                dest_raw = raw_dir / sf.filename
                if not dest_raw.exists():
                    if sf.raw_bytes is not None:
                        dest_raw.write_bytes(sf.raw_bytes)
                    else:
                        src_p = Path(sf.source_path)
                        if src_p.exists() and src_p.is_file():
                            shutil.copy2(src_p, dest_raw)

    idx_path = run_dir / preset.index_rel_path
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(_render_index_markdown(batch.cards, date_str), encoding="utf-8")

    log_path = run_dir / preset.log_rel_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(_render_log_markdown(batch, date_str), encoding="utf-8")

    report_path = run_dir / preset.report_rel_path
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(_render_report_markdown(batch, date_str), encoding="utf-8")

    return run_dir


def build_zip_bytes(staging_dir: Path) -> bytes:
    """将隔离目录打成可直接解压进 Obsidian 的 ZIP 字节流。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(staging_dir.rglob("*")):
            if file_path.is_file():
                arcname = file_path.relative_to(staging_dir).as_posix()
                zf.write(file_path, arcname=arcname)
    return buf.getvalue()


def safe_merge_into_vault(
    staging_dir: Path,
    target_vault_dir: Path,
    preset: VaultPreset,
) -> SyncResult:
    """安全增量并入目标知识库：零覆写、重名自动避让、索引与日志仅追加。"""
    result = SyncResult()
    if not target_vault_dir.exists() or not target_vault_dir.is_dir():
        raise FileNotFoundError(f"目标知识库目录不存在：{target_vault_dir}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    index_rel = Path(preset.index_rel_path).as_posix()
    log_rel = Path(preset.log_rel_path).as_posix()
    raw_prefix = Path(preset.raw_sources_rel_dir).as_posix().rstrip("/") + "/"

    for src_file in sorted(staging_dir.rglob("*")):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(staging_dir)
        rel_posix = rel.as_posix()

        # 1) 索引：已存在则仅增量追加新条目，绝不覆盖旧索引
        if rel_posix == index_rel:
            dest_idx = target_vault_dir / rel
            new_content = src_file.read_text(encoding="utf-8")
            bullet_lines = [ln for ln in new_content.splitlines() if ln.startswith("- [[")]
            if dest_idx.exists():
                existing_txt = dest_idx.read_text(encoding="utf-8")
                to_add = [ln for ln in bullet_lines if ln not in existing_txt]
                if to_add:
                    append_block = (
                        f"\n\n## 自动蒸馏新增（{datetime.now().strftime('%Y-%m-%d')}）\n"
                        + "\n".join(to_add)
                        + "\n"
                    )
                    dest_idx.write_text(existing_txt.rstrip() + append_block, encoding="utf-8")
                    result.index_updated = True
            else:
                dest_idx.parent.mkdir(parents=True, exist_ok=True)
                dest_idx.write_text(new_content, encoding="utf-8")
                result.index_updated = True
            continue

        # 2) 日志：已存在则仅在末尾追加本次 ingest 记录
        if rel_posix == log_rel:
            dest_log = target_vault_dir / rel
            new_log = src_file.read_text(encoding="utf-8").strip()
            if dest_log.exists():
                existing_log = dest_log.read_text(encoding="utf-8").rstrip()
                dest_log.write_text(f"{existing_log}\n\n{new_log}\n", encoding="utf-8")
            else:
                dest_log.parent.mkdir(parents=True, exist_ok=True)
                dest_log.write_text(f"# 更新日志\n\n{new_log}\n", encoding="utf-8")
            result.log_updated = True
            continue

        # 3) raw/sources/ 原件：仅在不存在同名文件时复制，严禁覆写原件
        if rel_posix.startswith(raw_prefix):
            dest_raw = target_vault_dir / rel
            if dest_raw.exists():
                result.skipped_items.append(f"raw 原件已存在，跳过未覆盖：{rel_posix}")
            else:
                dest_raw.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_raw)
                result.raw_copied.append(rel_posix)
            continue

        # 4) 拒绝写入受保护用户目录
        if rel.parts and rel.parts[0] in _PROTECTED_TOP_DIRS:
            result.skipped_items.append(f"受保护目录跳过：{rel_posix}")
            continue

        # 5) 知识卡片与报告：遇到同名文件绝不覆盖，自动改存为 _补充_时间戳
        dest_file = target_vault_dir / rel
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        if dest_file.exists():
            renamed = dest_file.with_name(f"{dest_file.stem}_补充_{stamp}{dest_file.suffix}")
            shutil.copy2(src_file, renamed)
            result.conflict_renamed.append(renamed.relative_to(target_vault_dir).as_posix())
        else:
            shutil.copy2(src_file, dest_file)
            result.added_files.append(rel_posix)

    return result
