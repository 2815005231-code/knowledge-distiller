"""第 2 层：双模式知识蒸馏引擎（默认零 Key 离线规则兜底 + 在线 Gemini/OpenAI 严格 JSON）。"""

from __future__ import annotations

import json
from pathlib import Path
import re
import time
from typing import Callable

import requests

from src.models import (
    STATUS_ALREADY_IN_VAULT,
    STATUS_BLOCKED_SENSITIVE,
    STATUS_DUPLICATE_BATCH,
    STATUS_LOW_DENSITY,
    STATUS_SKIPPED_UNSUPPORTED,
    AIConfig,
    DistillBatchResult,
    DistilledCard,
    DistillMetrics,
    ScannedFile,
    VaultContext,
)
from src.scanner import estimate_cost_cny, estimate_tokens

VALID_DOC_TYPES = {"source", "concept", "entity", "synthesis"}

_ACTION_RE = re.compile(
    r"(必须|建议|步骤|检查|避免|切忌|原则|红线|应该|需要|务必|止损|防呆|先.+再|todo|checklist|always|never|should|must)",
    re.IGNORECASE,
)
_CONFLICT_RE = re.compile(
    r"(冲突|推翻|修正|新版|不再|旧版|取代|相反|推翻旧|覆盖|矛盾|调整为|改为|deprecated|revised|replace)",
    re.IGNORECASE,
)
_KEYWORD_TAGS: list[tuple[str, str]] = [
    ("工作流", "工作流"),
    ("workflow", "工作流"),
    ("agent", "AI应用"),
    ("提示词", "提示词工程"),
    ("prompt", "提示词工程"),
    ("fde", "FDE"),
    ("客户", "客户沟通"),
    ("复盘", "复盘"),
    ("面试", "求职"),
    ("求职", "求职"),
    ("执行", "执行系统"),
    ("习惯", "习惯系统"),
    ("脱敏", "数据安全"),
    ("安全", "数据安全"),
    ("成本", "成本控制"),
    ("token", "成本控制"),
    ("论文", "毕业论文"),
    ("财务", "财务"),
]


def _clean_filename_title(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"^\d+[_.\-\s]+", "", stem)
    stem = stem.replace("_", " ").replace("-", " ").strip()
    return stem or Path(filename).stem


def prepare_text_for_llm(text: str, max_chars: int = 12000) -> tuple[str, bool]:
    """超长文档压缩保护：保留头 55%、尾 25% 和中段标题/要点行。"""
    if len(text) <= max_chars:
        return text, False

    head_len = int(max_chars * 0.55)
    tail_len = int(max_chars * 0.25)
    head = text[:head_len].rstrip()
    tail = text[-tail_len:].lstrip()
    middle_raw = text[head_len : len(text) - tail_len]

    mid_lines: list[str] = []
    budget = max(400, max_chars - head_len - tail_len - 120)
    used = 0
    for line in middle_raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("#", "-", "*", "•", "1.", "2.", "3.")) or _ACTION_RE.search(s):
            if used + len(s) + 1 > budget:
                break
            mid_lines.append(s)
            used += len(s) + 1

    mid_block = "\n".join(mid_lines) if mid_lines else "（中段常规细节已压缩）"
    compressed = (
        f"{head}\n\n"
        f"[...中间长段落已自动压缩，以下为中段关键标题与要点...]\n"
        f"{mid_block}\n"
        f"[...以下为原文结尾部分...]\n\n"
        f"{tail}"
    )
    return compressed, True


def _split_sentences(text: str) -> list[str]:
    lines = [re.sub(r"^[\s>#*\-•]+", "", ln).strip() for ln in text.splitlines()]
    raw_items: list[str] = []
    for line in lines:
        if not line or line.startswith("```"):
            continue
        parts = re.split(r"(?<=[。！？；!?])", line)
        for p in parts:
            s = p.strip()
            if len(s) >= 8:
                raw_items.append(s)
    return raw_items


def _match_existing_links(
    text: str, title: str, existing_titles: list[str], limit: int = 5
) -> list[str]:
    """仅从目标知识库真实已有标题中匹配关联双链，绝不凭空编造假链。"""
    if not existing_titles:
        return []
    combined_lower = f"{title}\n{text}".lower()
    # 提取中文二字/多字词片段和英文词做轻量重合度打分
    scored: list[tuple[int, str]] = []
    for cand in existing_titles:
        cand_clean = cand.strip()
        if not cand_clean or cand_clean == title:
            continue
        cand_lower = cand_clean.lower()
        score = 0
        if cand_lower in combined_lower:
            score += 5
        else:
            tokens = [t for t in re.split(r"[\s\-_/（）()]+", cand_lower) if len(t) >= 2]
            for tok in tokens:
                if tok in combined_lower:
                    score += 2
        if score >= 2:
            scored.append((score, cand_clean))
    scored.sort(key=lambda item: (-item[0], len(item[1])))
    return [name for _, name in scored[:limit]]


def _detect_conflicts(
    text: str, title: str, related_links: list[str], vault_ctx: VaultContext
) -> list[str]:
    notes: list[str] = []
    if _CONFLICT_RE.search(text):
        hit_lines = [
            ln.strip(" -#*\t")
            for ln in text.splitlines()
            if _CONFLICT_RE.search(ln) and len(ln.strip()) >= 8
        ]
        sample = hit_lines[0][:100] if hit_lines else "正文含“修正/新版/取代/冲突”等表述"
        notes.append(f"检测到观点演进或修订信号：{sample}。建议与旧笔记并列核对，勿直接覆盖。")

    # 若与库内已有标题存在明显重合，提示人工评估是否合并或标注张力
    title_norm = re.sub(r"[\s_新版修正旧版v\d-]+", "", title.lower())
    for existing in vault_ctx.existing_titles:
        ex_norm = re.sub(r"[\s_新版修正旧版v\d-]+", "", existing.lower())
        if len(title_norm) >= 4 and len(ex_norm) >= 4 and (title_norm in ex_norm or ex_norm in title_norm):
            notes.append(f"与知识库已有页面 [[{existing}]] 主题高度相近，建议保留两者并注明更新差异。")
            break

    return notes[:3]


def _infer_doc_type(filename: str, text: str) -> str:
    combined = f"{filename}\n{text[:400]}".lower()
    if any(k in combined for k in ("原则", "模型", "协议", "方法论", "指南", "playbook", "system")):
        return "concept"
    if any(k in combined for k in ("客户", "项目", "人物", "纪要", "复盘")):
        return "source"
    if any(k in combined for k in ("修正", "对比", "综合", "洞察", "趋势")):
        return "synthesis"
    return "source"


def _infer_tags(text: str, filename: str) -> list[str]:
    combined = f"{filename}\n{text}".lower()
    tags: list[str] = []
    for kw, tag in _KEYWORD_TAGS:
        if kw in combined and tag not in tags:
            tags.append(tag)
        if len(tags) >= 4:
            break
    if not tags:
        tags.append("知识蒸馏")
    return tags


def distill_offline(
    scanned: ScannedFile,
    vault_ctx: VaultContext,
    fallback_reason: str = "",
) -> DistilledCard:
    """零 Key 离线规则蒸馏：稳定提取标题、摘要、要点、行动项、双链与冲突提示。"""
    t0 = time.perf_counter()
    text = scanned.cleaned_text.strip()

    # 提取标题：优先首个 Markdown 一级标题
    title = ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# ") and len(s[2:].strip()) >= 2:
            title = s[2:].strip()
            break
    if not title:
        title = _clean_filename_title(scanned.filename)

    sentences = _split_sentences(text)
    if sentences:
        one_line = sentences[0]
        if len(one_line) < 28 and len(sentences) > 1:
            one_line = f"{one_line} {sentences[1]}"
        one_line = one_line[:140]
    else:
        one_line = text[:120].replace("\n", " ")

    # 核心要点：优先提取列表项与二级标题，再用高信息句补足 3~5 条
    key_points: list[str] = []
    seen_pts: set[str] = set()
    for line in text.splitlines():
        s = line.strip()
        if re.match(r"^([-*•]|\d+[.)、])\s+", s):
            cleaned = re.sub(r"^([-*•]|\d+[.)、])\s+", "", s).strip()
            if 8 <= len(cleaned) <= 140 and cleaned not in seen_pts:
                key_points.append(cleaned)
                seen_pts.add(cleaned)
        elif s.startswith("## "):
            h = s[3:].strip()
            if 4 <= len(h) <= 80 and h not in seen_pts:
                key_points.append(h)
                seen_pts.add(h)
        if len(key_points) >= 5:
            break

    if len(key_points) < 3:
        for sent in sentences:
            if sent == one_line or sent in seen_pts:
                continue
            if 10 <= len(sent) <= 140:
                key_points.append(sent)
                seen_pts.add(sent)
            if len(key_points) >= 4:
                break

    if not key_points:
        key_points = [one_line]

    # 可复用行动项/避坑点
    action_items: list[str] = []
    for sent in sentences:
        if _ACTION_RE.search(sent) and sent not in action_items:
            action_items.append(sent[:140])
        if len(action_items) >= 4:
            break
    if not action_items:
        action_items = ["将本条笔记与当前阶段目标对照，补充一条可验证的下一步动作。"]

    doc_type = _infer_doc_type(scanned.filename, text)
    tags = _infer_tags(text, scanned.filename)
    related_links = _match_existing_links(text, title, vault_ctx.existing_titles)
    conflict_notes = _detect_conflicts(text, title, related_links, vault_ctx)

    duration = round(time.perf_counter() - t0, 4)
    mode = "offline_fallback" if fallback_reason else "offline"

    return DistilledCard(
        source_path=scanned.source_path,
        source_filename=scanned.filename,
        source_sha256=scanned.content_sha256,
        title=title[:80],
        doc_type=doc_type,
        one_line_summary=one_line,
        key_points=key_points,
        action_items=action_items,
        tags=tags,
        related_links=related_links,
        conflict_notes=conflict_notes,
        distill_mode=mode,
        fallback_reason=fallback_reason,
        duration_seconds=duration,
        input_tokens=scanned.estimated_tokens,
        output_tokens=0,
        estimated_cost_cny=0.0,
        redaction_brief=scanned.redaction.format_brief(),
    )


def _strip_json_fences(raw: str) -> str:
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _validate_llm_payload(payload: object) -> tuple[bool, str, dict]:
    if not isinstance(payload, dict):
        return False, "返回值不是 JSON 对象", {}
    title = str(payload.get("title", "")).strip()
    summary = str(payload.get("one_line_summary", "")).strip()
    key_points = payload.get("key_points")
    action_items = payload.get("action_items", [])
    tags = payload.get("tags", [])
    related_links = payload.get("related_links", [])
    conflict_notes = payload.get("conflict_notes", [])
    doc_type = str(payload.get("doc_type", "source")).strip().lower()

    if not title or not summary:
        return False, "缺少必填字段 title 或 one_line_summary", {}
    if not isinstance(key_points, list) or not [str(x).strip() for x in key_points if str(x).strip()]:
        return False, "key_points 必须为非空字符串数组", {}
    if not isinstance(action_items, list):
        return False, "action_items 必须为数组", {}
    if not isinstance(tags, list):
        return False, "tags 必须为数组", {}
    if not isinstance(related_links, list):
        return False, "related_links 必须为数组", {}
    if not isinstance(conflict_notes, list):
        return False, "conflict_notes 必须为数组", {}
    if doc_type not in VALID_DOC_TYPES:
        doc_type = "source"

    normalized = {
        "title": title[:80],
        "doc_type": doc_type,
        "one_line_summary": summary[:180],
        "key_points": [str(x).strip() for x in key_points if str(x).strip()][:6],
        "action_items": [str(x).strip() for x in action_items if str(x).strip()][:5],
        "tags": [str(x).strip().lstrip("#") for x in tags if str(x).strip()][:5] or ["知识蒸馏"],
        "related_links": [str(x).strip() for x in related_links if str(x).strip()][:5],
        "conflict_notes": [str(x).strip() for x in conflict_notes if str(x).strip()][:3],
    }
    return True, "", normalized


def _call_llm_json(
    prompt_system: str,
    prompt_user: str,
    ai_config: AIConfig,
) -> tuple[str, int, int]:
    """调用 Gemini 或 OpenAI 兼容接口，返回 (文本内容, 输入 token, 输出 token)。"""
    provider = ai_config.provider.lower().strip()
    if provider == "gemini":
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{ai_config.model.strip()}:generateContent?key={ai_config.api_key.strip()}"
        )
        body = {
            "systemInstruction": {"parts": [{"text": prompt_system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt_user}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        resp = requests.post(url, json=body, timeout=ai_config.timeout_seconds)
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        text = parts[0].get("text", "") if parts else ""
        usage = data.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount") or estimate_tokens(prompt_user))
        out_tok = int(usage.get("candidatesTokenCount") or estimate_tokens(text))
        return text, in_tok, out_tok

    # OpenAI 兼容接口（DeepSeek / 硅基流动 / OpenAI 等）
    url = f"{ai_config.base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {ai_config.api_key.strip()}",
        "Content-Type": "application/json",
    }
    body = {
        "model": ai_config.model.strip(),
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": prompt_system},
            {"role": "user", "content": prompt_user},
        ],
    }
    resp = requests.post(url, headers=headers, json=body, timeout=ai_config.timeout_seconds)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    text = ((choices[0].get("message") or {}).get("content", "")) if choices else ""
    usage = data.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or estimate_tokens(prompt_user))
    out_tok = int(usage.get("completion_tokens") or estimate_tokens(text))
    return text, in_tok, out_tok


def distill_online(
    scanned: ScannedFile,
    vault_ctx: VaultContext,
    ai_config: AIConfig,
) -> tuple[DistilledCard, bool]:
    """在线 LLM 蒸馏：严格 JSON 校验 + 自动重试 1 次 + 失败无缝降级离线。

    返回: (DistilledCard, 是否一次通过 JSON 校验)
    """
    t0 = time.perf_counter()
    prepared_text, truncated = prepare_text_for_llm(
        scanned.cleaned_text, max_chars=ai_config.max_input_chars
    )
    existing_subset = vault_ctx.existing_titles[:80]
    existing_set = set(existing_subset)

    system_prompt = (
        "你是严谨的知识库蒸馏助手。请把用户提供的脱敏文本提炼为简体中文结构化知识卡片，"
        "即使原文是英文也输出简体中文。严禁编造原文不存在的事实或双链。"
        "你必须只输出一个合法 JSON 对象，字段如下：\n"
        "{\n"
        '  "title": "简洁中文标题（不超过40字）",\n'
        '  "doc_type": "source | concept | entity | synthesis",\n'
        '  "one_line_summary": "一句话核心结论",\n'
        '  "key_points": ["3-5条高信息密度要点"],\n'
        '  "action_items": ["1-4条可执行行动项或避坑规则"],\n'
        '  "tags": ["2-4个中文标签，不带#"],\n'
        '  "related_links": ["仅从提供的现有知识库标题列表中挑选真实相关标题，无则空数组"],\n'
        '  "conflict_notes": ["若原文与常见/旧观点有修订冲突或与现有标题高度重合，简述待核对点；无则空数组"]\n'
        "}"
    )

    user_prompt = (
        f"来源文件名：{scanned.filename}\n"
        f"目标知识库已有标题（仅可从中选择 related_links）：{json.dumps(existing_subset, ensure_ascii=False)}\n\n"
        f"待蒸馏正文（已脱敏）：\n{prepared_text}"
    )

    last_err = ""
    first_pass_ok = False
    for attempt in range(2):
        prompt = user_prompt
        if attempt == 1 and last_err:
            prompt += f"\n\n[上次输出未通过校验：{last_err}。请严格修复并只返回合法 JSON。]"
        try:
            raw_text, in_tok, out_tok = _call_llm_json(system_prompt, prompt, ai_config)
            parsed = json.loads(_strip_json_fences(raw_text))
            valid, err, clean = _validate_llm_payload(parsed)
            if not valid:
                last_err = err
                continue
            first_pass_ok = attempt == 0
            # 强校验双链：只保留真实存在于目标库的标题，杜绝幻觉断链
            verified_links = [lk for lk in clean["related_links"] if lk in existing_set]
            if not verified_links and existing_subset:
                verified_links = _match_existing_links(
                    scanned.cleaned_text, clean["title"], existing_subset
                )
            duration = round(time.perf_counter() - t0, 4)
            card = DistilledCard(
                source_path=scanned.source_path,
                source_filename=scanned.filename,
                source_sha256=scanned.content_sha256,
                title=clean["title"],
                doc_type=clean["doc_type"],
                one_line_summary=clean["one_line_summary"],
                key_points=clean["key_points"],
                action_items=clean["action_items"] or ["补充一条可验证的下一步行动。"],
                tags=clean["tags"],
                related_links=verified_links,
                conflict_notes=clean["conflict_notes"],
                distill_mode="online",
                duration_seconds=duration,
                input_tokens=in_tok,
                output_tokens=out_tok,
                estimated_cost_cny=estimate_cost_cny(in_tok, out_tok),
                redaction_brief=scanned.redaction.format_brief(),
                truncated_for_llm=truncated,
            )
            return card, first_pass_ok
        except Exception as exc:
            last_err = f"{exc.__class__.__name__}: {exc}"
            # 网络/鉴权错误直接降级，不重复无意义重试
            if isinstance(exc, requests.RequestException):
                break

    fallback = distill_offline(
        scanned,
        vault_ctx,
        fallback_reason=f"在线调用失败已自动降级离线（{last_err[:120]}）",
    )
    fallback.truncated_for_llm = truncated
    return fallback, False


def distill_batch(
    selected_files: list[ScannedFile],
    all_scanned_files: list[ScannedFile],
    vault_ctx: VaultContext | None = None,
    ai_config: AIConfig | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> DistillBatchResult:
    """批量蒸馏用户勾中的文件，并汇总全链路量化评测指标。"""
    ctx = vault_ctx or VaultContext()
    cfg = ai_config or AIConfig()
    use_online = bool(cfg.enabled and cfg.api_key.strip())

    metrics = DistillMetrics(total_scanned=len(all_scanned_files))
    for item in all_scanned_files:
        metrics.total_redactions += item.redaction.total
        if item.status == STATUS_DUPLICATE_BATCH:
            metrics.duplicate_in_batch_count += 1
            metrics.saved_tokens_by_dedup += item.estimated_tokens
        elif item.status == STATUS_ALREADY_IN_VAULT:
            metrics.already_in_vault_count += 1
            metrics.saved_tokens_by_dedup += item.estimated_tokens
        elif item.status == STATUS_BLOCKED_SENSITIVE:
            metrics.blocked_sensitive_count += 1
        elif item.status == STATUS_LOW_DENSITY:
            metrics.low_density_count += 1
        elif item.status == STATUS_SKIPPED_UNSUPPORTED:
            metrics.skipped_unsupported_count += 1

    cards: list[DistilledCard] = []
    batch_start = time.perf_counter()
    total = len(selected_files)

    for idx, sf in enumerate(selected_files, start=1):
        if progress_callback:
            progress_callback(idx, total, sf.filename)
        if use_online:
            metrics.online_attempts += 1
            card, first_ok = distill_online(sf, ctx, cfg)
            if first_ok:
                metrics.json_first_pass_ok += 1
            if card.distill_mode == "offline_fallback":
                metrics.fallback_count += 1
        else:
            card = distill_offline(sf, ctx)

        cards.append(card)
        metrics.total_input_tokens += card.input_tokens
        metrics.total_output_tokens += card.output_tokens
        metrics.total_estimated_cost_cny = round(
            metrics.total_estimated_cost_cny + card.estimated_cost_cny, 6
        )

    metrics.distilled_count = len(cards)
    metrics.total_duration_seconds = round(time.perf_counter() - batch_start, 3)

    return DistillBatchResult(
        cards=cards,
        metrics=metrics,
        scanned_files=all_scanned_files,
    )
