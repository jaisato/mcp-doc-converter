from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Literal

import markdown as md

OutputFormat = Literal["html", "markdown", "pdf"]


def safe_basename(value: str | None) -> str:
    if not value:
        return f"document-{uuid.uuid4().hex[:10]}"
    value = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip()).strip("-._")
    return value[:80] or f"document-{uuid.uuid4().hex[:10]}"


def output_basename(value: str | None) -> str:
    """Nombre de salida unico: el nombre pedido es solo un prefijo legible.

    Usar el nombre tal cual hacia que dos conversiones con el mismo nombre
    (dos subidas de "README.md" via /convert-file, que usa el nombre del
    fichero por defecto) se sobrescribieran, y quien descargaba la primera
    recibia el documento de otro usuario.
    """
    if not value:
        return safe_basename(None)
    return f"{safe_basename(value)[:67]}-{uuid.uuid4().hex[:12]}"


def text_to_markdown(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("#") or "\n- " in stripped or "```" in stripped:
        return stripped + "\n"
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", stripped) if p.strip()]
    return "\n\n".join(paragraphs) + "\n"


_DANGEROUS_TAG_RE = re.compile(
    r"<\s*(script|iframe|object|embed|style|link|meta)\b[^>]*>.*?<\s*/\s*\1\s*>|"
    r"<\s*(script|iframe|object|embed|style|link|meta)\b[^>]*/?\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_EVENT_HANDLER_RE = re.compile(
    r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
    flags=re.IGNORECASE,
)
_DANGEROUS_URI_RE = re.compile(
    r"""((?:href|src)\s*=\s*["']?)\s*(?:javascript|vbscript|data\s*:\s*text/html)\s*:""",
    flags=re.IGNORECASE,
)


def sanitize_html_fragment(raw_html: str) -> str:
    cleaned = _DANGEROUS_TAG_RE.sub("", raw_html)
    cleaned = _EVENT_HANDLER_RE.sub("", cleaned)
    cleaned = _DANGEROUS_URI_RE.sub(r"\1#", cleaned)
    return cleaned


def markdown_to_html(markdown_text: str) -> str:
    body = sanitize_html_fragment(
        md.markdown(markdown_text, extensions=["extra", "sane_lists"])
    )
    return """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <title>Converted document</title>
  <style>
    body { font-family: system-ui, -apple-system, Segoe UI, sans-serif; max-width: 860px; margin: 40px auto; line-height: 1.6; padding: 0 24px; }
    pre, code { background: #f4f4f5; padding: 2px 4px; border-radius: 4px; }
    pre { padding: 16px; overflow: auto; }
  </style>
</head>
<body>
%s
</body>
</html>
""" % body  # noqa: UP031  # el CSS lleva llaves literales: con %s no hay que duplicarlas


def text_to_pdf(text: str, output_path: Path) -> None:
    normalized = text.encode("latin-1", errors="replace").decode("latin-1")
    try:
        from fpdf import FPDF

        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        pdf.set_font("Helvetica", size=12)
        for line in normalized.splitlines() or [""]:
            pdf.multi_cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")
        pdf.output(str(output_path))
    except ImportError:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas

        c = canvas.Canvas(str(output_path), pagesize=A4)
        y = 800
        for line in normalized.splitlines() or [""]:
            if y < 40:
                c.showPage()
                y = 800
            c.drawString(40, y, line[:110])
            y -= 14
        c.save()


def convert_document(text: str, target_format: OutputFormat, output_dir: Path, filename: str | None = None) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    base = output_basename(filename)

    markdown_text = text_to_markdown(text)
    if target_format == "markdown":
        path = output_dir / f"{base}.md"
        path.write_text(markdown_text, encoding="utf-8")
        preview = markdown_text[:800]
    elif target_format == "html":
        html_text = markdown_to_html(markdown_text)
        path = output_dir / f"{base}.html"
        path.write_text(html_text, encoding="utf-8")
        preview = html_text[:800]
    elif target_format == "pdf":
        path = output_dir / f"{base}.pdf"
        text_to_pdf(text, path)
        preview = None
    else:
        raise ValueError(f"Unsupported target format: {target_format}")

    return {
        "filename": path.name,
        "path": str(path),
        "format": target_format,
        "preview": preview,
    }
