"""Knowledge Distiller MVP 端到端自动化验证脚本（纯 Python 断言）。"""

from __future__ import annotations

from contextlib import redirect_stderr
from collections import Counter
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch
import zipfile

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.distiller import distill_batch  # noqa: E402
from src.extractor import extract_text_from_bytes  # noqa: E402
from src.exporter import (  # noqa: E402
    PRESETS,
    build_zip_bytes,
    safe_merge_into_vault,
    write_staging_bundle,
)
from src.models import (  # noqa: E402
    STATUS_BLOCKED_SENSITIVE,
    STATUS_DUPLICATE_BATCH,
    STATUS_LOW_DENSITY,
    STATUS_READY,
    STATUS_SKIPPED_UNSUPPORTED,
    AIConfig,
)
from src.scanner import inspect_target_vault, scan_directories  # noqa: E402

SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def _seed_mock_vault(vault_dir: Path) -> None:
    """构造一个完全脱敏的模拟 Obsidian 知识库用于跨机自包含测试。"""
    notes = {
        "02-长期沉淀/核心概念/AI 工作流防呆原则.md": "---\ntype: concept\ntitle: AI 工作流防呆原则\nupdated: 2026-12-01\nsources:\n  - demo.md\n---\n\n# AI 工作流防呆原则\n规则层先行。\n",
        "02-长期沉淀/核心概念/个人执行系统.md": "---\ntype: concept\ntitle: 个人执行系统\nupdated: 2026-12-01\nsources:\n  - demo2.md\n---\n\n# 个人执行系统\n控制并行线。\n",
        "02-长期沉淀/实体与人物/FDE 前沿部署工程师.md": "---\ntype: entity\ntitle: FDE 前沿部署工程师\nupdated: 2026-12-01\nsources:\n  - demo3.md\n---\n\n# FDE 前沿部署工程师\n桥接需求与交付。\n",
        "02-长期沉淀/资料摘要/提示词工程实践.md": "---\ntype: source\ntitle: 提示词工程实践\nupdated: 2026-12-01\nsources:\n  - demo4.md\n---\n\n# 提示词工程实践\n回归集检查。\n",
        "02-长期沉淀/综合洞察/成本控制与降级策略.md": "---\ntype: synthesis\ntitle: 成本控制与降级策略\nupdated: 2026-12-01\nsources:\n  - demo5.md\n---\n\n# 成本控制与降级策略\n先本地再在线。\n",
    }
    for rel, content in notes.items():
        p = vault_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _snapshot_dir(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return snap


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_full_pipeline() -> None:
    assert SAMPLE_DIR.exists(), f"缺少 sample_data 目录: {SAMPLE_DIR}"
    sample_hashes_before = {p.name: _file_sha256(p) for p in sorted(SAMPLE_DIR.iterdir()) if p.is_file()}

    # 1) 验证已有 Obsidian 知识库的只读索引扫描（默认使用临时模拟库，也可通过环境变量 TEST_LOCAL_VAULT_DIR 指定本机库）
    with tempfile.TemporaryDirectory() as tmp_vault_str:
        env_vault = os.environ.get("TEST_LOCAL_VAULT_DIR", "").strip()
        if env_vault and Path(env_vault).is_dir():
            vault_to_scan = Path(env_vault)
            vault_label = f"环境变量知识库({vault_to_scan})"
        else:
            vault_to_scan = Path(tmp_vault_str) / "mock_vault"
            _seed_mock_vault(vault_to_scan)
            vault_label = "临时模拟 Obsidian 知识库"

        vault_snap_before = _snapshot_dir(vault_to_scan)
        yin_ctx = inspect_target_vault(vault_to_scan)
        vault_snap_after = _snapshot_dir(vault_to_scan)
        assert vault_snap_before == vault_snap_after, "只读扫描知识库意外改动了文件！"
        assert len(yin_ctx.existing_titles) >= 5, f"知识库标题读取过少: {len(yin_ctx.existing_titles)}"
        print(f"[PASS] 只读扫描 {vault_label} 完成，提取已有标题 {len(yin_ctx.existing_titles)} 条且零改动")

    # 2) 全场景扫描 sample_data
    scanned = scan_directories([SAMPLE_DIR], vault_ctx=yin_ctx, min_chars=40)
    counts = Counter(sf.status for sf in scanned)
    assert len(scanned) == 9, f"预期 9 份文件，实际 {len(scanned)}"
    assert counts[STATUS_READY] == 5, f"ready 数量不对: {counts}"
    assert counts[STATUS_DUPLICATE_BATCH] == 1, f"duplicate_in_batch 数量不对: {counts}"
    assert counts[STATUS_LOW_DENSITY] == 1, f"low_density 数量不对: {counts}"
    assert counts[STATUS_BLOCKED_SENSITIVE] == 1, f"blocked_sensitive 数量不对: {counts}"
    assert counts[STATUS_SKIPPED_UNSUPPORTED] == 1, f"skipped_unsupported 数量不对: {counts}"
    print(f"[PASS] 9 份演示文件分类精确: {dict(counts)}")

    by_name = {sf.filename: sf for sf in scanned}

    # 3) 验证 .docx 正文 4 类假隐私 100% 脱敏
    docx_sf = by_name["03_客户需求沟通纪要.docx"]
    assert docx_sf.redaction.phone >= 1
    assert docx_sf.redaction.email >= 1
    assert docx_sf.redaction.id_card >= 1
    assert docx_sf.redaction.api_key >= 1
    for secret in ("13800138000", "demo_client@example.com", "110105199001011234", "sk-demo1234567890abcdef123456"):
        assert secret not in docx_sf.cleaned_text, f"脱敏遗漏: {secret}"
    print(f"[PASS] Word 正文脱敏校验通过: {docx_sf.redaction.format_brief()}")

    # 4) 验证 .pdf 和 .html 正确提取
    pdf_sf = by_name["04_FDE_Delivery_Playbook.pdf"]
    assert "Forward Deployed Engineers" in pdf_sf.cleaned_text
    html_sf = by_name["05_提示词工程网页剪藏.html"]
    assert "NOISE_SCRIPT_SHOULD_BE_STRIPPED" not in html_sf.cleaned_text
    assert "Bad Case" in html_sf.cleaned_text
    print("[PASS] PDF 与 HTML 净化提取校验通过")

    # 5) 离线批量蒸馏 + YAML Frontmatter 校验
    ready_files = [sf for sf in scanned if sf.status == STATUS_READY]
    offline_batch = distill_batch(ready_files, scanned, vault_ctx=yin_ctx, ai_config=AIConfig(enabled=False))
    assert offline_batch.metrics.distilled_count == 5
    assert offline_batch.metrics.fallback_count == 0
    assert offline_batch.metrics.total_redactions >= 4
    print(f"[PASS] 离线批量蒸馏通过，产出 {len(offline_batch.cards)} 张卡片，耗时 {offline_batch.metrics.total_duration_seconds:.3f}s")

    # 6) 验证隔离输出 + ZIP 打包 + Frontmatter 符合 D:\yin 规范
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_root = Path(tmp_str)
        staging_dir = write_staging_bundle(
            offline_batch,
            PRESETS["yin_compatible"],
            tmp_root / "staging",
            copy_raw_sources=True,
        )
        # 逐文件检查 YAML Frontmatter
        md_cards = [
            p
            for p in (staging_dir / "02-长期沉淀").rglob("*.md")
            if p.name not in {"目录索引.md", "更新日志.md"}
        ]
        assert len(md_cards) >= 5
        for p in md_cards:
            txt = p.read_text(encoding="utf-8")
            assert txt.startswith("---\n"), f"缺少 YAML 开头: {p}"
            assert "\ntype:" in txt and "\ntitle:" in txt and "\nupdated:" in txt and "\nsources:" in txt

        zip_bytes = build_zip_bytes(staging_dir)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = zf.namelist()
            assert any(n.endswith("目录索引.md") for n in names)
            assert any(n.endswith("更新日志.md") for n in names)
        print(f"[PASS] 隔离输出与 ZIP 打包校验通过（ZIP 内含 {len(names)} 个文件）")

        # 7) 在临时目录模拟正式知识库，验证零覆写增量并入
        mock_vault = tmp_root / "mock_yin_vault"
        first_card = offline_batch.cards[0]
        first_sub = PRESETS["yin_compatible"].type_dirs.get(first_card.doc_type, "02-长期沉淀/资料摘要")
        existing_card_path = mock_vault / first_sub / first_card.suggested_filename
        existing_card_path.parent.mkdir(parents=True, exist_ok=True)
        existing_card_path.write_text("OLD_CONTENT_MUST_NOT_BE_OVERWRITTEN\n", encoding="utf-8")

        mock_idx = mock_vault / "02-长期沉淀" / "目录索引.md"
        mock_idx.write_text("# 已有索引\n- [[旧页面]]\n", encoding="utf-8")
        mock_log = mock_vault / "02-长期沉淀" / "更新日志.md"
        mock_log.write_text("## [2026-12-25] init | 旧日志\n", encoding="utf-8")

        sync_res = safe_merge_into_vault(staging_dir, mock_vault, PRESETS["yin_compatible"])
        assert existing_card_path.read_text(encoding="utf-8") == "OLD_CONTENT_MUST_NOT_BE_OVERWRITTEN\n"
        assert len(sync_res.conflict_renamed) == 1, f"应重名避让 1 份，实际: {sync_res.conflict_renamed}"
        assert sync_res.index_updated and sync_res.log_updated
        assert "OLD_CONTENT" not in mock_idx.read_text(encoding="utf-8")
        assert "旧页面" in mock_idx.read_text(encoding="utf-8")
        assert "旧日志" in mock_log.read_text(encoding="utf-8")
        print(f"[PASS] 零覆写安全增量并入校验通过（重名避让: {sync_res.conflict_renamed[0]}）")

    # 8) 验证在线模式损坏 JSON 与超时异常自动降级离线（绝不崩溃）
    class _BadResp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"candidates": [{"content": {"parts": [{"text": "NOT_VALID_JSON{{{"}]}}]}

    online_cfg = AIConfig(enabled=True, provider="gemini", api_key="fake-key-for-test")
    with patch("src.distiller.requests.post", return_value=_BadResp()):
        bad_json_batch = distill_batch([ready_files[0]], scanned, vault_ctx=yin_ctx, ai_config=online_cfg)
    assert bad_json_batch.metrics.online_attempts == 1
    assert bad_json_batch.metrics.fallback_count == 1
    assert bad_json_batch.cards[0].distill_mode == "offline_fallback"

    with patch("src.distiller.requests.post", side_effect=requests.Timeout("mock timeout")):
        timeout_batch = distill_batch([ready_files[0]], scanned, vault_ctx=yin_ctx, ai_config=online_cfg)
    assert timeout_batch.metrics.fallback_count == 1
    assert timeout_batch.cards[0].distill_mode == "offline_fallback"
    print("[PASS] 在线 JSON 损坏与超时自动降级离线校验通过")

    # 9) 验证坏 PDF 魔数头秒跳 & 零终端刷屏
    err_buf = io.StringIO()
    t0 = time.perf_counter()
    with redirect_stderr(err_buf):
        ok_bad_pdf, msg_bad_pdf = extract_text_from_bytes("broken.pdf", b"\x02\x00\x00\x00\x00broken_data")
    elapsed_bad_pdf = time.perf_counter() - t0
    err_text = err_buf.getvalue()
    assert not ok_bad_pdf, "损坏 PDF 不应提取成功"
    assert elapsed_bad_pdf < 0.05, f"坏 PDF 跳过过慢: {elapsed_bad_pdf:.4f}s"
    assert "invalid pdf header" not in err_text and "EOF marker not found" not in err_text, f"终端仍有刷屏: {err_text}"
    print(f"[PASS] 坏 PDF 秒跳且零刷屏校验通过（耗时 {elapsed_bad_pdf*1000:.2f}ms，提示：{msg_bad_pdf}）")

    # 10) 验证两阶段进度回调 + 目录剪枝 + max_files 上限保护
    with tempfile.TemporaryDirectory() as tmp_scan_str:
        tmp_scan = Path(tmp_scan_str)
        for i in range(6):
            (tmp_scan / f"note_{i}.md").write_text(
                f"# 测试笔记 {i}\n这是一段用于验证扫描上限和进度回调的足够长度中文正文内容。",
                encoding="utf-8",
            )
        ignored_sub = tmp_scan / "node_modules"
        ignored_sub.mkdir()
        (ignored_sub / "bad.md").write_text("# 不应被扫描的依赖文件\n" + "内容" * 40, encoding="utf-8")

        events: list[tuple[str, int, int, str]] = []
        scan_stats: dict = {}
        limited = scan_directories(
            [tmp_scan],
            max_files=3,
            progress_callback=lambda stage, cur, total, detail: events.append((stage, cur, total, detail)),
            stats_out=scan_stats,
        )
        assert len(limited) == 3, f"预期上限截断为 3，实际 {len(limited)}"
        assert scan_stats.get("hit_limit") is True, f"未标记 hit_limit: {scan_stats}"
        assert all("node_modules" not in s.relative_name for s in limited), "未能剪枝忽略 node_modules"
        stages_seen = {e[0] for e in events}
        assert "discover" in stages_seen and "check" in stages_seen, f"缺少进度阶段回调: {stages_seen}"
        print(f"[PASS] 两阶段进度回调、目录剪枝与上限保护校验通过（回调 {len(events)} 次）")

    # 11) 验证非文档噪音静默滤除、不占 max_files 名额
    with tempfile.TemporaryDirectory() as tmp_filter_str:
        tmp_filter = Path(tmp_filter_str)
        noise_exts = [".png", ".wav", ".json", ".ts", ".py"]
        for i in range(50):
            ext = noise_exts[i % len(noise_exts)]
            (tmp_filter / f"noise_{i}{ext}").write_bytes(b"NOISE_DATA")
        for i in range(4):
            (tmp_filter / f"real_note_{i}.md").write_text(
                f"# 有效文档 {i}\n这是一段用于验证静默滤除噪音文件且不挤占扫描名额的测试正文。",
                encoding="utf-8",
            )
        f_stats: dict = {}
        f_res = scan_directories([tmp_filter], max_files=4, stats_out=f_stats)
        assert len(f_res) == 4, f"预期 4 份有效文档全部命中，实际 {len(f_res)}"
        assert all(sf.extension == ".md" for sf in f_res), "噪音文件不应进入结果清单"
        assert f_stats.get("ignored_non_doc_count") == 50, f"噪音计数不对: {f_stats}"
        assert f_stats.get("hit_limit") is True, f"未正确标记上限: {f_stats}"
        print(f"[PASS] 非文档噪音静默滤除校验通过（自动过滤 {f_stats['ignored_non_doc_count']} 个噪音，4 份文档全部命中）")

    # 12) 验证新格式提取：.xlsx / .csv / .srt / .doc（魔数拦截 + 本机真实 .doc 只读实测）
    import openpyxl  # noqa: E402

    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "复盘记录"
    ws1.append(["日期", "核心收获"])
    ws1.append(["2026-12-27", "规则层先行可以极大降低大模型成本"])
    ws2 = wb.create_sheet("行动项")
    ws2.append(["任务", "状态"])
    ws2.append(["补齐表格解析测试", "进行中"])
    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    ok_xlsx, txt_xlsx = extract_text_from_bytes("demo.xlsx", xlsx_buf.getvalue())
    assert ok_xlsx and "规则层先行" in txt_xlsx and "工作表：行动项" in txt_xlsx, f"xlsx 提取失败: {txt_xlsx}"

    csv_bytes = "姓名,岗位,城市\n示例A,AI产品实习,深圳\n".encode("utf-8")
    ok_csv, txt_csv = extract_text_from_bytes("demo.csv", csv_bytes)
    assert ok_csv and "AI产品实习" in txt_csv and "深圳" in txt_csv, f"csv 提取失败: {txt_csv}"

    srt_bytes = (
        "1\n00:00:01,000 --> 00:00:03,500\n大家好，欢迎来到演示。\n\n"
        "2\n00:00:04,000 --> 00:00:06,200\n今天演示自动蒸馏工具。\n"
    ).encode("utf-8")
    ok_srt, txt_srt = extract_text_from_bytes("demo.srt", srt_bytes)
    assert ok_srt and "自动蒸馏工具" in txt_srt and "-->" not in txt_srt, f"srt 提取失败: {txt_srt}"

    t_doc = time.perf_counter()
    ok_fake_doc, msg_fake_doc = extract_text_from_bytes("fake.doc", b"LEGACY_DOC_PLACEHOLDER_BYTES")
    assert not ok_fake_doc and (time.perf_counter() - t_doc) < 0.05, f"假 .doc 未快速跳过: {msg_fake_doc}"

    # 实测 1：内存构造改名 .docx（PK 头存为 .doc）；实测 2：可选通过 TEST_LOCAL_OLE_DOC 测试真实老旧 OLE2 .doc
    from docx import Document  # noqa: E402

    pk_doc = Document()
    pk_doc.add_paragraph("这是一份实际为 docx 格式但扩展名被改为 .doc 的模拟文档，用于跨机自包含测试。")
    pk_buf = io.BytesIO()
    pk_doc.save(pk_buf)
    ok_pk, txt_pk = extract_text_from_bytes("renamed_docx.doc", pk_buf.getvalue())
    assert ok_pk and "扩展名被改为 .doc" in txt_pk, f"PK 头 .doc 提取失败: {txt_pk}"
    print(f"[PASS] 改名 .docx(.doc) 秒解校验通过（提取 {len(txt_pk)} 字）")

    env_ole_doc = os.environ.get("TEST_LOCAL_OLE_DOC", "").strip()
    if env_ole_doc and Path(env_ole_doc).is_file():
        ole_p = Path(env_ole_doc)
        ok_ole, txt_ole = extract_text_from_bytes(ole_p.name, ole_p.read_bytes())
        assert ok_ole and len(txt_ole.strip()) >= 10, f"真实 OLE2 .doc 提取失败: {txt_ole}"
        print(f"[PASS] 真实老旧 OLE2 .doc 只读提取校验通过：{ole_p.name}（提取 {len(txt_ole)} 字）")
    else:
        print("[PASS] 假 .doc 魔数头秒跳校验通过（可选设置 TEST_LOCAL_OLE_DOC 实测本机 OLE2 .doc）")

    # 13) 验证 sample_data 原文件哈希前后 100% 一致
    sample_hashes_after = {p.name: _file_sha256(p) for p in sorted(SAMPLE_DIR.iterdir()) if p.is_file()}
    assert sample_hashes_before == sample_hashes_after, "sample_data 原文件被意外修改！"
    print("[PASS] 源目录严格只读（SHA-256 前后一致）校验通过")
    print("\nALL CHECKS PASSED.")


if __name__ == "__main__":
    test_full_pipeline()
