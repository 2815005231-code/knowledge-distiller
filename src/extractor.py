"""纯文本提取层：稳定处理常见办公与笔记文档（.md/.txt/.docx/.doc/文字版.pdf/.html/.xlsx/.csv/.srt/.vtt）。"""

from __future__ import annotations

import csv
from html.parser import HTMLParser
import io
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile

from docx import Document
import openpyxl
from pypdf import PdfReader

# 彻底静音 pypdf 对损坏/异常 PDF 的终端刷屏警告
logging.getLogger("pypdf").setLevel(logging.CRITICAL)

SUPPORTED_EXTENSIONS = {
    ".md",
    ".txt",
    ".docx",
    ".doc",
    ".pdf",
    ".html",
    ".htm",
    ".xlsx",
    ".csv",
    ".srt",
    ".vtt",
}

# 虽属文档但暂不直接解析的格式（会在清单里温和提示，不与程序噪音混在一起）
DOCUMENT_ALERT_EXTENSIONS = {
    ".wps",
    ".xls",
    ".ppt",
    ".pptx",
    ".epub",
    ".rtf",
    ".odt",
    ".ods",
    ".odp",
}

RELEVANT_DOC_EXTENSIONS = SUPPORTED_EXTENSIONS | DOCUMENT_ALERT_EXTENSIONS

MAX_PDF_PAGES = 80
MAX_SHEET_COUNT = 10
MAX_TABLE_ROWS = 200
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SRT_TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")

UNSUPPORTED_HINTS: dict[str, str] = {
    ".wps": "WPS 私有文档格式，建议另存为 .docx 或文字版 .pdf 后再导入。",
    ".xls": "老旧 Excel 表格格式，建议另存为 .xlsx 后再导入。",
    ".ppt": "演示文稿，建议导出为文字版 .pdf 或 Markdown 讲稿。",
    ".pptx": "演示文稿，建议导出为文字版 .pdf 或 Markdown 讲稿。",
    ".epub": "电子书格式，建议先转换为 .txt 或 .md 后再按章节导入。",
    ".rtf": "富文本格式，建议用 Word/WPS 另存为 .docx。",
    ".odt": "OpenDocument 文档，建议另存为 .docx。",
    ".ods": "OpenDocument 表格，建议另存为 .xlsx。",
    ".odp": "OpenDocument 演示文稿，建议导出为文字版 .pdf。",
    ".png": "图片文件，本工具不做 OCR 识字，避免噪音混入笔记。",
    ".jpg": "图片文件，本工具不做 OCR 识字，避免噪音混入笔记。",
    ".jpeg": "图片文件，本工具不做 OCR 识字，避免噪音混入笔记。",
    ".webp": "图片文件，本工具不做 OCR 识字，避免噪音混入笔记。",
    ".mp4": "视频文件，如果有对应的 .srt/.vtt 字幕文件可以直接整理。",
    ".mp3": "音频文件，建议先转写为 .txt/.md/.srt 文稿后再整理。",
    ".wav": "音频文件，建议先转写为 .txt/.md/.srt 文稿后再整理。",
    ".zip": "压缩包，请先解压后再扫描目录。",
    ".rar": "压缩包，请先解压后再扫描目录。",
    ".7z": "压缩包，请先解压后再扫描目录。",
}


class _CleanHTMLTextParser(HTMLParser):
    """使用标准库抽取 HTML 可读正文，剥离 script/style/noscript 噪音。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self._block_tags = {
            "p",
            "div",
            "br",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "tr",
            "section",
            "article",
            "blockquote",
        }

    def handle_starttag(self, tag: str, attrs) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
            return
        if lower == "title":
            self._in_title = True
        if self._skip_depth == 0 and lower in self._block_tags:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "noscript", "svg"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if lower == "title":
            self._in_title = False
        if self._skip_depth == 0 and lower in self._block_tags:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.text_parts.append(data)


def describe_unsupported(ext: str) -> str:
    """为不支持的扩展名返回清晰中文原因与建议。"""
    lower = ext.lower()
    if lower in UNSUPPORTED_HINTS:
        return UNSUPPORTED_HINTS[lower]
    if not lower:
        return "无扩展名文件，已自动跳过。"
    return f"暂不支持 {lower} 格式，已自动跳过。"


def _decode_text_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_docx(data: bytes) -> str:
    doc = Document(io.BytesIO(data))
    chunks: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            chunks.append(text)
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if any(cells):
                chunks.append(" | ".join(cells))
    return "\n".join(chunks)


def _extract_legacy_doc(data: bytes) -> tuple[bool, str]:
    """智能读取 .doc：先识别“改了后缀的 .docx”(PK ZIP头)，再用 OLE2 魔数头预检并经本机 WPS/Word 只读提取。"""
    # 常见情况：实际上是 .docx 改名为 .doc（ZIP 魔数头 PK\x03\x04），直接走 python-docx 秒解
    if data[:4] == b"PK\x03\x04":
        try:
            text = _extract_docx(data).strip()
            if text:
                return True, text
        except Exception:
            pass

    if len(data) < 8 or data[:8] != _OLE2_MAGIC:
        return False, "非标准或已损坏的老旧 .doc 文件，已安全跳过（建议在 WPS/Word 中另存为 .docx）。"

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".doc", delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name

        ps_path = tmp_path.replace("'", "''")
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$ErrorActionPreference = 'Stop'; "
            "$app = $null; $doc = $null; "
            "try { "
            "  try { $app = New-Object -ComObject Kwps.Application } "
            "  catch { $app = New-Object -ComObject Word.Application }; "
            "  $app.Visible = $false; "
            "  $app.DisplayAlerts = 0; "
            f"  $doc = $app.Documents.Open('{ps_path}', $false, $true); "
            "  $txt = $doc.Content.Text; "
            "  Write-Output $txt; "
            "} finally { "
            "  if ($doc -ne $null) { try { $doc.Close($false) } catch {} }; "
            "  if ($app -ne $null) { try { $app.Quit() } catch {} }; "
            "}"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode != 0:
            return False, "老旧 .doc 读取失败（WPS/Word 接口未响应），建议在 WPS/Word 中另存为 .docx。"

        text = (proc.stdout or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x07", " ").strip()
        if len("".join(text.split())) < 5:
            return False, "老旧 .doc 未提取到有效正文，建议另存为 .docx 后再导入。"
        return True, text
    except subprocess.TimeoutExpired:
        return False, "老旧 .doc 读取超时（15 秒），已跳过；建议在 WPS/Word 中另存为 .docx。"
    except Exception as exc:
        return False, f"老旧 .doc 读取异常（{exc.__class__.__name__}），建议另存为 .docx。"
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _extract_pdf(data: bytes) -> tuple[bool, str]:
    # 预检标准 PDF 文件头魔数，秒跳损坏/加密/占位文件，绝不交给 pypdf 硬解刷屏
    if b"%PDF-" not in data[:1024]:
        return False, "非标准或已损坏的 PDF（可能是加密或云端占位文件），已安全跳过。"

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        return False, f"PDF 解析失败（{exc.__class__.__name__}），建议另存为文字版 PDF 或文本。"

    if reader.is_encrypted:
        return False, "疑似扫描件或加密 PDF，无法稳定提取纯文本，建议先解密或导出为文字版。"

    pages_text: list[str] = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        try:
            txt = page.extract_text() or ""
        except Exception:
            txt = ""
        if txt.strip():
            pages_text.append(txt.strip())

    combined = "\n\n".join(pages_text).strip()
    effective_len = len("".join(combined.split()))
    if effective_len < 15:
        return False, "疑似扫描件或加密 PDF，无法稳定提取纯文本，建议先用 OCR 或导出为文字版。"
    return True, combined


def _extract_html(data: bytes) -> str:
    raw = _decode_text_bytes(data)
    parser = _CleanHTMLTextParser()
    parser.feed(raw)
    title = " ".join("".join(parser.title_parts).split()).strip()
    body = "".join(parser.text_parts)
    lines = [line.strip() for line in body.splitlines()]
    compact = "\n".join(line for line in lines if line)
    if title and title not in compact[:120]:
        return f"# {title}\n\n{compact}" if compact else f"# {title}"
    return compact


def _extract_xlsx(data: bytes) -> str:
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sections: list[str] = []
        for sheet_name in wb.sheetnames[:MAX_SHEET_COUNT]:
            ws = wb[sheet_name]
            rows_out: list[str] = []
            for row_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if row_idx >= MAX_TABLE_ROWS:
                    break
                cells = [str(v).strip().replace("\n", " ") for v in row if v is not None and str(v).strip()]
                if cells:
                    rows_out.append(" | ".join(cells))
            if rows_out:
                sections.append(f"## 工作表：{sheet_name}\n" + "\n".join(rows_out))
        return "\n\n".join(sections).strip()
    finally:
        wb.close()


def _extract_csv(data: bytes) -> str:
    raw = _decode_text_bytes(data)
    reader = csv.reader(io.StringIO(raw))
    rows_out: list[str] = []
    for row_idx, row in enumerate(reader):
        if row_idx >= MAX_TABLE_ROWS:
            break
        cells = [c.strip().replace("\n", " ") for c in row if c and c.strip()]
        if cells:
            rows_out.append(" | ".join(cells))
    return "\n".join(rows_out).strip()


def _extract_subtitle(data: bytes) -> str:
    raw = _decode_text_bytes(data)
    lines_out: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.upper() == "WEBVTT" or s.isdigit():
            continue
        if _SRT_TIME_RE.match(s) or "-->" in s:
            continue
        lines_out.append(s)
    return "\n".join(lines_out).strip()


def extract_text_from_bytes(filename: str, data: bytes) -> tuple[bool, str]:
    """从文件字节流中提取纯文本。

    返回: (是否成功, 提取后的文本或失败原因说明)
    """
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return False, describe_unsupported(ext)

    try:
        if ext in {".md", ".txt"}:
            return True, _decode_text_bytes(data).strip()
        if ext == ".docx":
            return True, _extract_docx(data).strip()
        if ext == ".doc":
            return _extract_legacy_doc(data)
        if ext == ".pdf":
            return _extract_pdf(data)
        if ext in {".html", ".htm"}:
            return True, _extract_html(data).strip()
        if ext == ".xlsx":
            return True, _extract_xlsx(data)
        if ext == ".csv":
            return True, _extract_csv(data)
        if ext in {".srt", ".vtt"}:
            return True, _extract_subtitle(data)
    except Exception as exc:
        return False, f"文件解析异常（{exc.__class__.__name__}: {exc}），已安全跳过。"

    return False, describe_unsupported(ext)
