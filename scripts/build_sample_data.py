"""生成 9 份完全脱敏、覆盖全部边界场景的内置演示资料包（sample_data/）。"""

from __future__ import annotations

from pathlib import Path

from docx import Document

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def _build_minimal_text_pdf(lines: list[str]) -> bytes:
    """用纯 Python 构造 100% 合法、可被 pypdf 准确提取的文字型英文 PDF。"""
    escaped = [
        line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        for line in lines
    ]
    stream_lines = ["BT", "/F1 12 Tf", "50 760 Td", "18 TL"]
    for idx, line in enumerate(escaped):
        if idx == 0:
            stream_lines.append(f"({line}) Tj")
        else:
            stream_lines.append(f"T* ({line}) Tj")
    stream_lines.append("ET")
    stream_data = "\n".join(stream_lines).encode("latin-1")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream\nendobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


def build_all() -> None:
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)

    # 1. 高质量 Markdown 复盘笔记
    doc1 = """# AI 工作流架构复盘与防呆原则

把日常重复任务拆成「确定性规则层 + 可选 AI 增强层 + 人工验收兜底」后，整体交付稳定性显著提升。

## 核心结论
- 绝不让大模型直接承担可由规则代码 100% 确定完成的计算、查重和正则脱敏。
- AI 只处理高价值非结构化提炼，并且必须使用严格 JSON Schema 校验输出。
- 遇到单条任务超时或格式异常时，应该自动重试 1 次并降级到离线规则，切忌让整批流水线崩溃。

## 成本控制动作
- 先在本地做哈希去重与信息密度初筛，避免给重复副本烧 Token。
- 超长文档必须做头尾加要点压缩，防止上下文噪音稀释注意力。
"""
    (SAMPLE_DIR / "01_AI工作流架构复盘.md").write_text(doc1, encoding="utf-8")

    # 2. 完全一致的重复副本（验证批内去重）
    (SAMPLE_DIR / "02_AI工作流架构复盘_副本.md").write_text(doc1, encoding="utf-8")

    # 3. 含假敏感信息的 .docx 客户沟通纪要（验证 Word 提取 + 正文 4 类打码）
    docx = Document()
    docx.add_heading("模拟客户需求沟通纪要", level=1)
    docx.add_paragraph(
        "本次演示客户为虚构公司「星河示例科技」，希望整理内部散乱的项目文档与复盘笔记。"
    )
    docx.add_paragraph(
        "联系人电话：13800138000，联系邮箱：demo_client@example.com，"
        "虚构核验编号（身份证格式示例）：110105199001011234。"
    )
    docx.add_paragraph(
        "演示用假密钥字段：sk-demo1234567890abcdef123456（系统必须在送入大模型前自动打码）。"
    )
    docx.add_paragraph(
        "建议步骤：先做只读扫描体检，确认无敏感文件泄露后再批量生成 Markdown 卡片。"
    )
    docx.save(SAMPLE_DIR / "03_客户需求沟通纪要.docx")

    # 4. 合法文字型英文 PDF（验证 pypdf 提取与英文资料蒸馏）
    pdf_bytes = _build_minimal_text_pdf(
        [
            "FDE Delivery Playbook (Synthetic Demo)",
            "Forward Deployed Engineers bridge product ambiguity and real operations.",
            "1. Start with a strict read-only audit before touching any production data.",
            "2. Separate deterministic validation from probabilistic LLM generation.",
            "3. Always ship a rollback or offline fallback path for critical workflows.",
            "4. Measure deduplication ratio, JSON compliance rate, and cost per batch.",
            "5. Avoid over-engineering infrastructure before delivering one clean win.",
        ]
    )
    (SAMPLE_DIR / "04_FDE_Delivery_Playbook.pdf").write_bytes(pdf_bytes)

    # 5. 含噪音标签的 HTML 网页剪藏（验证脚本/样式净化）
    html_content = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <title>提示词工程与评估 checklist</title>
  <style>body { color: #333; font-family: sans-serif; }</style>
  <script>console.log("NOISE_SCRIPT_SHOULD_BE_STRIPPED");</script>
</head>
<body>
  <article>
    <h1>提示词工程与评估 checklist</h1>
    <p>在真实企业落地场景中，稳定提示词的核心不是华丽辞藻，而是清晰边界和可量化评估指标。</p>
    <ul>
      <li>明确输入输出契约，强制要求模型按 JSON 结构化字段返回结果。</li>
      <li>每次调整提示词后，必须用固定的 5 到 10 条测试样例做回归检查。</li>
      <li>记录典型 Bad Case 的归因（指令歧义、上下文噪音、模型能力上限），而不是凭感觉改词。</li>
    </ul>
  </article>
</body>
</html>
"""
    (SAMPLE_DIR / "05_提示词工程网页剪藏.html").write_text(html_content, encoding="utf-8")

    # 6. 超短临时草稿（验证信息密度过滤）
    (SAMPLE_DIR / "06_临时草稿.txt").write_text("明天记得买牛奶", encoding="utf-8")

    # 7. 文件名命中敏感黑名单（验证高危文件拦截）
    (SAMPLE_DIR / "07_测试账号与密钥备忘.txt").write_text(
        "虚构演示占位文件：本文件因文件名包含“密钥”将被扫描层直接拦截，不会读取发送给模型。\n",
        encoding="utf-8",
    )

    # 8. 老旧 .doc 格式占位（验证透明跳过并给转格式建议）
    (SAMPLE_DIR / "08_历史旧版会议纪要.doc").write_bytes(b"LEGACY_DOC_PLACEHOLDER_BYTES")

    # 9. 含观点演进/冲突信号的新版笔记（验证张力标注）
    doc9 = """# 个人执行系统 新版修正

新版修正说明：不再追求同时推进十条项目线，旧版“广撒网并行开发”的策略已被取代，改为每个周期最多收口 3 个高杠杆作品。

- 必须先定义可对外演示的硬截止日，再用最小可行范围倒排任务。
- 避免把时间消耗在非核心动效、反复折腾本地工具链上。
- 与旧观点冲突时，必须保留旧记录并明确标注修正日期与实证依据。
"""
    (SAMPLE_DIR / "09_个人执行系统_新版修正.md").write_text(doc9, encoding="utf-8")

    print(f"Generated 9 synthetic sample files in: {SAMPLE_DIR}")


if __name__ == "__main__":
    build_all()
