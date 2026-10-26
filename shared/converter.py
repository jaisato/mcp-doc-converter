from __future__ import annotations

import html
import os
import re
import uuid
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal

import markdown as md

OutputFormat = Literal["html", "markdown", "pdf"]

# Tope de tamano del texto, comun a la API REST, al endpoint JSON-RPC y a la tool
# FastMCP. /convert-file ya limitaba la subida (MAX_UPLOAD_MB), pero /api/v1/convert
# y las llamadas directas al servidor MCP aceptaban cualquier tamano.
MAX_TEXT_CHARS = max(1, int(os.getenv("MAX_TEXT_CHARS", str(5 * 1024 * 1024))))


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


# svg/math se eliminan enteros: admiten vectores que no pasan por atributos de URL
# conocidos (p. ej. <animate attributeName="href" values="javascript:...">) y el
# Markdown nunca los genera.
_DROP_CONTENT_TAGS = {"script", "iframe", "object", "embed", "style", "svg", "math"}
_DROP_TAGS = _DROP_CONTENT_TAGS | {"link", "meta", "base", "form"}
_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_URL_ATTRS = {"href", "src", "action", "formaction", "xlink:href"}
# Se aplica al valor sin espacios ni caracteres de control. Antes el patron exigia
# "data:text/html:" (dos puntos al final) y dejaba pasar "data:text/html,<script>".
# Solo se admiten data: de imagen raster; el resto de data: se neutraliza.
_DANGEROUS_SCHEME_RE = re.compile(
    r"^(?:javascript:|vbscript:|data:(?!image/(?:png|gif|jpe?g|webp)[;,]))",
    flags=re.IGNORECASE,
)


class _SafeHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._drop_depth = 0

    def _clean_attrs(self, attrs: list[tuple[str, str | None]]) -> str:
        rendered: list[str] = []
        for name, value in attrs:
            lower = name.lower()
            if lower.startswith("on") or lower == "srcdoc":
                continue
            if value is None:
                rendered.append(f" {name}")
                continue
            cleaned_val = value
            normalized = re.sub(r"[\x00-\x20]+", "", value)
            if lower in _URL_ATTRS and _DANGEROUS_SCHEME_RE.match(normalized):
                cleaned_val = "#"
            rendered.append(f' {name}="{html.escape(cleaned_val, quote=True)}"')
        return "".join(rendered)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0 or lower in _DROP_TAGS:
            return
        self._chunks.append(f"<{tag}{self._clean_attrs(attrs)}>")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0 or lower in _DROP_TAGS or lower in _VOID_TAGS:
            return
        self._chunks.append(f"</{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._drop_depth > 0 or lower in _DROP_TAGS:
            return
        self._chunks.append(f"<{tag}{self._clean_attrs(attrs)} />")

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0:
            self._chunks.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth == 0:
            self._chunks.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._drop_depth == 0:
            self._chunks.append(f"&#{name};")


def sanitize_html_fragment(raw_html: str) -> str:
    parser = _SafeHTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    return "".join(parser._chunks)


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
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"Text exceeds the {MAX_TEXT_CHARS}-character limit")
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
