"""电脑乱资料自动整理助手（Knowledge Distiller MVP）— 极简通俗版 Streamlit 界面。

设计重点：
- 普通人 3 秒看懂：① 选择资料 → ② 确认清单 → ③ 拿走笔记（全程大白话状态提示）。
- 实时进度条：扫描体检（清点总数 + 逐文件进度）与整理提炼全程可见，绝不让人以为卡死。
- 隐私与安全：默认只读扫描、坏 PDF 秒跳过、单次默认最多 300 份防误选硬盘卡死。
- 技术/面试指标与 Obsidian 增量并入收进底部折叠区：前台清爽，面试点开全都有。
"""

from __future__ import annotations

from html import escape
import os
from pathlib import Path
import subprocess
import sys

import pandas as pd
import streamlit as st

from src.distiller import distill_batch
from src.exporter import PRESETS, build_zip_bytes, safe_merge_into_vault, write_staging_bundle
from src.models import (
    STATUS_ALREADY_IN_VAULT,
    STATUS_BLOCKED_SENSITIVE,
    STATUS_DUPLICATE_BATCH,
    STATUS_LOW_DENSITY,
    STATUS_READY,
    STATUS_SKIPPED_UNSUPPORTED,
    AIConfig,
    DistilledCard,
    ScannedFile,
    VaultContext,
)
from src.scanner import inspect_target_vault, scan_directories, scan_uploaded_files

PROJECT_ROOT = Path(__file__).resolve().parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
OUTPUT_ROOT = PROJECT_ROOT / "output"

FRIENDLY_STATUS: dict[str, str] = {
    STATUS_READY: "✅ 可以整理",
    STATUS_DUPLICATE_BATCH: "♻️ 重复已跳过",
    STATUS_ALREADY_IN_VAULT: "📚 知识库已有",
    STATUS_BLOCKED_SENSITIVE: "🔒 隐私已保护",
    STATUS_LOW_DENSITY: "📝 内容太短",
    STATUS_SKIPPED_UNSUPPORTED: "⏭️ 暂不支持",
}

st.set_page_config(
    page_title="电脑乱资料自动整理助手",
    page_icon="🗂️",
    layout="wide",
    initial_sidebar_state="auto",
)

st.markdown(
    """
    <style>
      .block-container {
        padding-top: 3.1rem;
        padding-bottom: 2.8rem;
        max-width: 1180px;
      }
      .app-title {
        font-size: 1.7rem;
        font-weight: 700;
        color: #1D1D1F;
        letter-spacing: -0.02em;
        margin-bottom: 0.25rem;
      }
      .app-subtitle {
        font-size: 0.94rem;
        color: #6E6E73;
        margin-bottom: 1.1rem;
      }
      .stepper {
        display: grid;
        grid-template-columns: repeat(3, minmax(0, 1fr));
        gap: 0.7rem;
        margin: 0.4rem 0 1.4rem 0;
      }
      .step-pill {
        background: #FFFFFF;
        border: 1px solid #E5E5EA;
        border-radius: 12px;
        padding: 0.7rem 0.9rem;
        display: flex;
        align-items: center;
        gap: 0.55rem;
        font-size: 0.88rem;
        color: #6E6E73;
        font-weight: 500;
      }
      .step-pill.active {
        border-color: #0071E3;
        background: #F0F7FF;
        color: #0058B0;
        font-weight: 600;
      }
      .step-pill.done {
        border-color: #B7E4C7;
        background: #F3FBF6;
        color: #1B6B3A;
        font-weight: 600;
      }
      .step-num {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 24px;
        height: 24px;
        border-radius: 999px;
        background: #E5E5EA;
        color: #1D1D1F;
        font-size: 0.8rem;
        font-weight: 700;
        flex-shrink: 0;
      }
      .step-pill.active .step-num {
        background: #0071E3;
        color: #FFFFFF;
      }
      .step-pill.done .step-num {
        background: #1B9E4B;
        color: #FFFFFF;
      }
      .kpi-grid {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 0.85rem;
        margin: 0.65rem 0 1.15rem 0;
      }
      .kpi-card {
        background: #FFFFFF;
        border: 1px solid #E5E5EA;
        border-radius: 14px;
        padding: 0.95rem 1.05rem;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
      }
      .kpi-card.ok {
        border-color: #B7E4C7;
        background: #F4FBF6;
      }
      .kpi-card.risk {
        border-color: #FFCCC7;
        background: #FFFBFA;
      }
      .kpi-label {
        font-size: 0.84rem;
        color: #515154;
        margin-bottom: 0.3rem;
      }
      .kpi-value {
        font-size: 1.4rem;
        font-weight: 700;
        color: #1D1D1F;
        line-height: 1.2;
        font-variant-numeric: tabular-nums;
      }
      .kpi-note {
        font-size: 0.78rem;
        color: #86868B;
        margin-top: 0.32rem;
      }
      .section-step {
        font-size: 1.1rem;
        font-weight: 700;
        color: #1D1D1F;
        margin: 1.2rem 0 0.45rem 0;
      }
      .note-card {
        background: #FFFFFF;
        border: 1px solid #E5E5EA;
        border-radius: 14px;
        padding: 1.2rem 1.4rem;
        box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04);
      }
      @media (max-width: 768px) {
        .stepper {
          grid-template-columns: 1fr;
        }
        .kpi-grid {
          grid-template-columns: repeat(2, minmax(0, 1fr));
        }
      }
    </style>
    """,
    unsafe_allow_html=True,
)


def _render_stepper(current_step: int) -> None:
    items = [
        (1, "选择要整理的资料"),
        (2, "确认待整理清单"),
        (3, "查看并拿走笔记"),
    ]
    parts = ['<div class="stepper">']
    for num, label in items:
        if num < current_step:
            cls = "step-pill done"
            badge = "✓"
        elif num == current_step:
            cls = "step-pill active"
            badge = str(num)
        else:
            cls = "step-pill"
            badge = str(num)
        parts.append(
            f'<div class="{cls}">'
            f'<span class="step-num">{badge}</span>'
            f"<span>{escape(label)}</span>"
            f"</div>"
        )
    parts.append("</div>")
    st.markdown("".join(parts), unsafe_allow_html=True)


def _render_kpi_grid(cards: list[tuple[str, str, str, str]]) -> None:
    parts = ['<div class="kpi-grid">']
    for label, value, note, variant in cards:
        cls = "kpi-card"
        if variant in {"ok", "risk"}:
            cls += f" {variant}"
        parts.append(
            f'<div class="{cls}">'
            f'<div class="kpi-label">{escape(label)}</div>'
            f'<div class="kpi-value">{escape(value)}</div>'
            f'<div class="kpi-note">{escape(note)}</div>'
            f"</div>"
        )
    parts.append("</div>")
    st.markdown("".join(parts), unsafe_allow_html=True)


def _pick_folder_dialog() -> str:
    """用独立短命子进程弹出置顶 Windows 选择文件夹窗口，避免 Streamlit 非主线程 Tk 崩溃。"""
    script = (
        "import tkinter as tk; "
        "from tkinter import filedialog; "
        "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True); "
        "p = filedialog.askdirectory(title='请选择要整理的文件夹'); "
        "print(p or ''); root.destroy()"
    )
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            env=env,
        )
        return proc.stdout.strip()
    except Exception:
        return ""


def _render_readable_card(card: DistilledCard) -> None:
    """把蒸馏卡片渲染为普通人一眼能读懂的中文笔记卡片（剥离生硬 YAML）。"""
    mode_tag = {
        "offline": "免费本地整理",
        "online": "AI 深度精炼",
        "offline_fallback": "AI 异常已自动转免费本地整理",
    }.get(card.distill_mode, card.distill_mode)

    lines = [
        f"### {card.title}",
        f"> **{card.one_line_summary}**",
        "",
        "**核心要点**",
    ]
    for pt in card.key_points:
        lines.append(f"- {pt}")

    lines.append("")
    lines.append("**可以马上照做的行动**")
    for act in card.action_items:
        lines.append(f"- [ ] {act}")

    if card.conflict_notes:
        lines.append("")
        lines.append("**新旧观点提醒（请人工看一眼）**")
        for note in card.conflict_notes:
            lines.append(f"- ⚠️ {note}")

    if card.related_links:
        lines.append("")
        lines.append("**关联到的已有笔记**：" + " · ".join(f"`{lk}`" for lk in card.related_links))

    lines.append("")
    lines.append(
        f"---\n"
        f"来源文件：`{card.source_filename}` ｜ 整理方式：{mode_tag} ｜ 隐私打码：{card.redaction_brief}"
    )
    if card.fallback_reason:
        lines.append(f"\n说明：{card.fallback_reason}")
    st.markdown("\n".join(lines))


def _init_state() -> None:
    defaults = {
        "scanned_files": [],
        "vault_ctx": VaultContext(),
        "batch_result": None,
        "staging_dir": None,
        "zip_bytes": None,
        "sync_result": None,
        "selected_dirs_text": "",
        "scan_limit_notice": "",
        "ignored_non_doc_count": 0,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


_init_state()

# ---- 侧边栏：极简默认选择 + 专业设置收进折叠区 ----
with st.sidebar:
    st.markdown("### 整理方式")
    engine_choice = st.radio(
        "选择提炼方式",
        options=["offline", "online"],
        format_func=lambda x: (
            "免费本地极速整理（推荐默认）" if x == "offline" else "AI 深度精炼（需填 API Key）"
        ),
        label_visibility="collapsed",
    )

    ai_enabled = engine_choice == "online"
    provider = "gemini"
    api_key = ""
    base_url = "https://api.deepseek.com/v1"
    model = "gemini-2.5-flash"

    if ai_enabled:
        provider = st.radio(
            "接口类型",
            options=["gemini", "openai"],
            format_func=lambda p: "Gemini" if p == "gemini" else "DeepSeek / OpenAI 兼容",
            horizontal=True,
        )
        if provider == "gemini":
            model = st.text_input("模型名称", value="gemini-2.5-flash")
        else:
            base_url = st.text_input("接口地址（Base URL）", value="https://api.deepseek.com/v1")
            model = st.text_input("模型名称", value="deepseek-chat")
        api_key = st.text_input("API Key（只在内存里用，不保存）", type="password")
        if not api_key.strip():
            st.caption("没填 Key 也没关系，会自动切回免费本地整理。")
    else:
        st.caption("不联网、不花钱、不用填任何账号密码，随时可整理。")

    st.divider()
    with st.expander("⚙️ 进阶与知识库设置（Obsidian / 扫描上限）"):
        preset_key = st.selectbox(
            "导出笔记结构",
            options=list(PRESETS.keys()),
            format_func=lambda k: PRESETS[k].display_name,
        )
        preset = PRESETS[preset_key]

        target_vault_str = st.text_input(
            "已有知识库路径（可选 · 只读查重与关联）",
            value="",
            placeholder=r"例如：D:\MyObsidianVault",
        )
        max_files = st.slider(
            "单次最多扫描文件数（防误选大硬盘卡死）",
            min_value=50,
            max_value=2000,
            value=300,
            step=50,
        )
        min_chars = st.slider("太短不算笔记的字数门槛", 10, 200, 40, step=10)
        max_input_chars = st.slider("单篇发给 AI 的最大字数", 2000, 24000, 12000, step=1000)
        copy_raw_sources = st.checkbox("打包时顺带备份一份非敏感原文件", value=False)

    ai_config = AIConfig(
        enabled=ai_enabled,
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        max_input_chars=max_input_chars,
    )

# ---- 顶部标题与 3 步状态灯 ----
scanned_files: list[ScannedFile] = st.session_state["scanned_files"]
batch_result = st.session_state["batch_result"]
current_step = 3 if batch_result else (2 if scanned_files else 1)

st.markdown('<div class="app-title">电脑乱资料自动整理助手</div>', unsafe_allow_html=True)
st.markdown(
    '<div class="app-subtitle">'
    "支持 Word（.docx / .doc）、文字版 PDF、笔记（.md / .txt）、表格（.xlsx / .csv）、网页（.html）与字幕（.srt / .vtt）"
    " · 只读检查，绝不删改你的原文件"
    "</div>",
    unsafe_allow_html=True,
)
_render_stepper(current_step)

# ---- 第 1 步：选资料 + 原生弹窗选文件夹 + 实时进度条 ----
st.markdown('<div class="section-step">① 选择要整理的资料</div>', unsafe_allow_html=True)

source_mode = st.radio(
    "资料来源",
    options=["sample", "local", "upload"],
    format_func=lambda x: {
        "sample": "先用 9 份示例资料体验（推荐新手 / 演示）",
        "local": "整理电脑里的文件夹（点按钮选，不用抄路径）",
        "upload": "直接拖几个文件进来",
    }[x],
    horizontal=True,
    label_visibility="collapsed",
)

uploaded_items = None
if source_mode == "local":
    btn_col1, btn_col2, _ = st.columns([1.4, 1, 2.6])
    with btn_col1:
        if st.button("📁 选择电脑文件夹", use_container_width=True):
            picked = _pick_folder_dialog()
            if picked:
                existing = [
                    ln.strip()
                    for ln in st.session_state["selected_dirs_text"].splitlines()
                    if ln.strip()
                ]
                if picked not in existing:
                    existing.append(picked)
                    st.session_state["selected_dirs_text"] = "\n".join(existing)
                st.rerun()
            else:
                st.info("未选择文件夹（如果弹窗被挡住，请看任务栏闪烁的窗口）。")
    with btn_col2:
        if st.button("清空已选", use_container_width=True):
            st.session_state["selected_dirs_text"] = ""
            st.rerun()

    st.session_state["selected_dirs_text"] = st.text_area(
        "已选择的文件夹（每行一个，只读扫描，会自动避开微信/游戏/软件缓存目录）",
        value=st.session_state["selected_dirs_text"],
        height=76,
        placeholder=r"点击上方「选择电脑文件夹」，或粘贴路径如 C:\Users\...\Desktop\01_学习与论文",
    )
elif source_mode == "upload":
    uploaded_items = st.file_uploader(
        "把文件拖到这里（支持 Word .docx/.doc、PDF、笔记 .md/.txt、表格 .xlsx/.csv、网页 .html、字幕 .srt/.vtt）",
        accept_multiple_files=True,
    )
else:
    st.caption(
        "示例包里放好了 9 份虚构资料：正常笔记、重复副本、带假手机号/身份证/密码的 Word 文档、"
        "英文 PDF、网页、太短草稿、敏感黑名单文件和老旧 .doc，方便你 10 秒看清整个整理效果。"
    )

if st.button("🔍 开始检查资料（免费，不改原文件）", type="primary"):
    progress_bar = st.progress(0.0, text="正在准备检查...")
    status_line = st.empty()
    status_line.caption("提示：正在只读检查，损坏的 PDF 和重复文件会自动跳过。")

    vault_path = Path(target_vault_str.strip()) if target_vault_str.strip() else None
    if vault_path and not vault_path.exists():
        st.warning(f"你填的知识库路径不存在，本次暂不做库内查重：{vault_path}")
        vault_path = None
    vault_ctx = inspect_target_vault(vault_path)

    scan_stats: dict = {}

    def _on_scan_progress(stage: str, cur: int, total: int, detail: str) -> None:
        if stage == "discover":
            ratio = min(0.28, (cur / max(total, 1)) * 0.28) if total > 0 else 0.15
            progress_bar.progress(ratio, text=f"第 1/2 步：正在清点文件夹里的文档（已找到 {cur} 份）")
            status_line.caption(detail)
        else:
            ratio = 0.28 + (cur / max(total, 1)) * 0.72 if total > 0 else 1.0
            progress_bar.progress(min(ratio, 1.0), text=f"第 2/2 步：正在检查并保护隐私（{cur} / {total}）")
            status_line.caption(f"正在检查：{detail}")

    scanned: list[ScannedFile] = []
    if source_mode == "sample":
        if not SAMPLE_DIR.exists():
            progress_bar.empty()
            status_line.empty()
            st.error(f"未找到示例资料目录：{SAMPLE_DIR}")
        else:
            scanned = scan_directories(
                [SAMPLE_DIR],
                vault_ctx=vault_ctx,
                min_chars=min_chars,
                max_files=max_files,
                progress_callback=_on_scan_progress,
                stats_out=scan_stats,
            )
    elif source_mode == "local":
        dir_paths = [
            Path(ln.strip().strip('"'))
            for ln in st.session_state["selected_dirs_text"].splitlines()
            if ln.strip()
        ]
        valid_dirs = [p for p in dir_paths if p.exists() and p.is_dir()]
        if not valid_dirs:
            progress_bar.empty()
            status_line.empty()
            st.warning("请先点「选择电脑文件夹」选一个有效文件夹。")
        else:
            scanned = scan_directories(
                valid_dirs,
                vault_ctx=vault_ctx,
                min_chars=min_chars,
                max_files=max_files,
                progress_callback=_on_scan_progress,
                stats_out=scan_stats,
            )
    else:
        if not uploaded_items:
            progress_bar.empty()
            status_line.empty()
            st.warning("请先拖入至少 1 个文件。")
        else:
            payload = [(f.name, f.getvalue()) for f in uploaded_items]
            scanned = scan_uploaded_files(
                payload,
                vault_ctx=vault_ctx,
                min_chars=min_chars,
                progress_callback=_on_scan_progress,
            )

    progress_bar.empty()
    status_line.empty()

    if scanned:
        notice = ""
        if scan_stats.get("hit_limit"):
            notice = (
                f"为了防止误选大硬盘卡死，本次先检查了前 {len(scanned)} 份文件。"
                "如果你确实要扫更多，请在左侧「进阶与知识库设置」里调高上限。"
            )
        st.session_state["vault_ctx"] = vault_ctx
        st.session_state["scanned_files"] = scanned
        st.session_state["scan_limit_notice"] = notice
        st.session_state["ignored_non_doc_count"] = int(scan_stats.get("ignored_non_doc_count", 0))
        st.session_state["batch_result"] = None
        st.session_state["staging_dir"] = None
        st.session_state["zip_bytes"] = None
        st.session_state["sync_result"] = None
        st.rerun()

# ---- 第 2 步：体检结论与勾选确认清单 ----
scanned_files = st.session_state["scanned_files"]
vault_ctx: VaultContext = st.session_state["vault_ctx"]

if scanned_files:
    ready_cnt = sum(1 for s in scanned_files if s.status == STATUS_READY)
    dup_cnt = sum(
        1 for s in scanned_files if s.status in {STATUS_DUPLICATE_BATCH, STATUS_ALREADY_IN_VAULT}
    )
    blocked_cnt = sum(1 for s in scanned_files if s.status == STATUS_BLOCKED_SENSITIVE)
    redact_cnt = sum(s.redaction.total for s in scanned_files)
    skip_cnt = sum(
        1 for s in scanned_files if s.status in {STATUS_SKIPPED_UNSUPPORTED, STATUS_LOW_DENSITY}
    )

    st.markdown('<div class="section-step">② 确认待整理清单</div>', unsafe_allow_html=True)
    if st.session_state["ignored_non_doc_count"] > 0:
        st.info(
            f"🧹 已在后台自动跳过 **{st.session_state['ignored_non_doc_count']}** 个非文档文件"
            f"（图片、音视频、代码与程序配置），不占 {max_files} 份名额也不打扰你。"
        )
    if st.session_state["scan_limit_notice"]:
        st.warning(st.session_state["scan_limit_notice"])
    if vault_ctx.existing_titles:
        st.caption(f"已只读参考你原有知识库里的 {len(vault_ctx.existing_titles)} 篇笔记标题，会自动避开重复并帮你关联。")

    _render_kpi_grid(
        [
            ("✅ 可以整理", f"{ready_cnt} 份", f"共检查了 {len(scanned_files)} 份文件", "ok"),
            ("♻️ 自动省去重复", f"{dup_cnt} 份", "内容一模一样，不重复整理", ""),
            (
                "🔒 隐私已保护",
                f"{blocked_cnt} 拦截 / {redact_cnt} 打码",
                "密码证件不读取，手机号自动打码",
                "risk" if (blocked_cnt or redact_cnt) else "",
            ),
            ("⏭️ 自动跳过", f"{skip_cnt} 份", "坏文件、不支持格式或内容太短", ""),
        ]
    )

    rows = [
        {
            "序号": idx,
            "整理": bool(sf.default_selected),
            "文件名": sf.relative_name,
            "处理状态": FRIENDLY_STATUS.get(sf.status, sf.status_label),
            "隐私处理": "无" if sf.redaction.total == 0 else f"已打码 {sf.redaction.total} 处",
            "说明": sf.reason,
        }
        for idx, sf in enumerate(scanned_files)
    ]
    edited_df = st.data_editor(
        pd.DataFrame(rows),
        hide_index=True,
        use_container_width=True,
        column_config={
            "序号": None,
            "整理": st.column_config.CheckboxColumn("整理", width="small"),
            "文件名": st.column_config.TextColumn("文件名", width="medium"),
            "处理状态": st.column_config.TextColumn("处理状态", width="small"),
            "隐私处理": st.column_config.TextColumn("隐私处理", width="small"),
            "说明": st.column_config.TextColumn("说明", width="large"),
        },
        disabled=["文件名", "处理状态", "隐私处理", "说明"],
        key="approval_table",
    )

    skipped_or_blocked = [
        sf
        for sf in scanned_files
        if sf.status in {STATUS_BLOCKED_SENSITIVE, STATUS_SKIPPED_UNSUPPORTED, STATUS_LOW_DENSITY}
    ]
    if skipped_or_blocked:
        with st.expander(f"查看为什么跳过了这 {len(skipped_or_blocked)} 份文件"):
            for sf in skipped_or_blocked:
                st.markdown(
                    f"- **{FRIENDLY_STATUS.get(sf.status, sf.status_label)}** `{sf.relative_name}` — {sf.reason}"
                )

    selected_indices = [
        int(row["序号"])
        for _, row in edited_df.iterrows()
        if bool(row["整理"]) and scanned_files[int(row["序号"])].cleaned_text
    ]

    if st.button(
        f"✨ 开始整理勾中的 {len(selected_indices)} 份资料",
        type="primary",
        disabled=(len(selected_indices) == 0),
    ):
        selected_items = [scanned_files[i] for i in selected_indices]
        progress_bar = st.progress(0.0, text="正在准备整理...")
        detail_line = st.empty()

        def _on_distill_progress(cur: int, total: int, name: str) -> None:
            progress_bar.progress(cur / max(total, 1), text=f"正在整理第 {cur} / {total} 份资料")
            detail_line.caption(f"正在提炼：{name}")

        batch = distill_batch(
            selected_files=selected_items,
            all_scanned_files=scanned_files,
            vault_ctx=vault_ctx,
            ai_config=ai_config,
            progress_callback=_on_distill_progress,
        )
        staging_dir = write_staging_bundle(
            batch=batch,
            preset=preset,
            output_root=OUTPUT_ROOT,
            copy_raw_sources=copy_raw_sources,
        )
        zip_bytes = build_zip_bytes(staging_dir)
        progress_bar.empty()
        detail_line.empty()

        st.session_state["batch_result"] = batch
        st.session_state["staging_dir"] = str(staging_dir)
        st.session_state["zip_bytes"] = zip_bytes
        st.session_state["sync_result"] = None
        st.rerun()

# ---- 第 3 步：普通人一眼看懂的中文笔记预览 + 折叠技术/面试区 ----
batch_result = st.session_state["batch_result"]
if batch_result:
    m = batch_result.metrics
    staging_dir = Path(st.session_state["staging_dir"])
    zip_bytes: bytes = st.session_state["zip_bytes"]

    st.markdown('<div class="section-step">③ 查看并拿走整理好的笔记</div>', unsafe_allow_html=True)
    st.success(
        f"🎉 整理完成！已帮你生成 **{m.distilled_count} 篇**清爽好查的笔记，"
        f"省去重复 **{m.duplicate_in_batch_count + m.already_in_vault_count} 份**，"
        f"保护隐私 **{m.blocked_sensitive_count} 份拦截 / {m.total_redactions} 处打码**。"
    )

    dl_col, open_col, _ = st.columns([1.4, 1.3, 1.3])
    with dl_col:
        st.download_button(
            label="⬇️ 一键下载整理好的笔记包（ZIP）",
            data=zip_bytes,
            file_name=f"{staging_dir.name}.zip",
            mime="application/zip",
            type="primary",
            use_container_width=True,
        )
    with open_col:
        if st.button("📂 在电脑里打开结果文件夹", use_container_width=True):
            try:
                os.startfile(str(staging_dir))
            except Exception as exc:
                st.warning(f"未能自动打开文件夹：{exc}，你可以手动打开：{staging_dir}")

    st.caption(f"结果已安全保存在独立临时目录：`{staging_dir}`（绝未改动你的任何原文件）")

    tab_notes, tab_index, tab_log = st.tabs(["📄 笔记预览", "🗂️ 总目录", "🕒 整理记录"])
    with tab_notes:
        if batch_result.cards:
            card_idx = st.selectbox(
                "选一篇看看整理效果",
                options=list(range(len(batch_result.cards))),
                format_func=lambda i: f"{batch_result.cards[i].title}（来自 {batch_result.cards[i].source_filename}）",
            )
            show_raw = st.checkbox("查看原始 Markdown 代码（给进阶用户 / Obsidian 看）", value=False)
            selected_card = batch_result.cards[card_idx]
            if show_raw:
                st.code(selected_card.markdown_content, language="markdown")
            else:
                with st.container(border=True):
                    _render_readable_card(selected_card)
    with tab_index:
        idx_file = staging_dir / preset.index_rel_path
        st.markdown(idx_file.read_text(encoding="utf-8") if idx_file.exists() else "暂无目录")
    with tab_log:
        log_file = staging_dir / preset.log_rel_path
        st.markdown(log_file.read_text(encoding="utf-8") if log_file.exists() else "暂无记录")

    # 专业评测指标与 Obsidian 增量并入全部优雅收进折叠区
    with st.expander("📊 展开：技术细节、面试评测看板与 Obsidian 增量并入"):
        _render_kpi_grid(
            [
                ("去重节省率", f"{m.dedup_saving_rate:.1%}", f"省流约 {m.saved_tokens_by_dedup} Tokens", "ok"),
                ("隐私拦截 / 打码", f"{m.blocked_sensitive_count} 拦 / {m.total_redactions} 码", "原文件全程只读未改动", ""),
                (
                    "JSON 一次合规率",
                    f"{m.json_compliance_rate:.1%}" if m.online_attempts else "离线规则模式",
                    f"在线调用 {m.online_attempts} 次 · 自动降级 {m.fallback_count} 次",
                    "risk" if m.fallback_count else "",
                ),
                ("耗时与预估成本", f"{m.total_duration_seconds:.2f}s", f"预估 ¥{m.total_estimated_cost_cny:.4f}", ""),
            ]
        )

        rep_file = staging_dir / preset.report_rel_path
        if rep_file.exists():
            with st.expander("查看完整体检报告源码"):
                st.code(rep_file.read_text(encoding="utf-8"), language="markdown")

        st.markdown("#### 安全增量并入正式 Obsidian 知识库（零覆写）")
        st.caption(
            "安全承诺：遇到重名笔记自动改存为 `*_补充_时间戳.md`，绝不覆盖旧正文；"
            "目录索引与更新日志仅在末尾追加；拒绝写入 `01-项目/`、`03-日常与记录/`、`04-归档/`。"
        )
        merge_target = st.text_input(
            "要并入的知识库目录",
            value=target_vault_str,
            key="merge_target_input",
            placeholder=r"例如：D:\MyObsidianVault",
        )
        confirm_merge = st.checkbox(
            "我已预览笔记，确认仅做安全增量追加（不覆盖已有文件）",
            value=False,
        )
        if st.button("执行安全增量并入", disabled=not (confirm_merge and merge_target.strip())):
            dest = Path(merge_target.strip())
            if not dest.exists() or not dest.is_dir():
                st.error(f"目标目录不存在：{dest}")
            else:
                sync_res = safe_merge_into_vault(staging_dir, dest, preset)
                st.session_state["sync_result"] = sync_res
                st.rerun()

        sync_res = st.session_state["sync_result"]
        if sync_res:
            st.success(
                f"增量并入完成：新增 {len(sync_res.added_files)} 份、"
                f"重名避让 {len(sync_res.conflict_renamed)} 份、"
                f"raw 复制 {len(sync_res.raw_copied)} 份、"
                f"索引已更新={sync_res.index_updated}、日志已追加={sync_res.log_updated}"
            )
            if sync_res.conflict_renamed:
                st.write("重名避让文件（原文件未改动）：", sync_res.conflict_renamed)
