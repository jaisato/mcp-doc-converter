from __future__ import annotations

import html
import os
import re
import subprocess
import sys
import threading
import uuid
from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal

from fpdf import FPDF  # noqa: F401  # reexportado; el render corre en _PDF_WORKER

OutputFormat = Literal["html", "markdown", "pdf"]

# Tope de tamano del texto, comun a la API REST, al endpoint JSON-RPC y a la tool
# FastMCP. /convert-file ya limitaba la subida (MAX_UPLOAD_MB), pero /api/v1/convert
# y las llamadas directas al servidor MCP aceptaban cualquier tamano.
MAX_TEXT_CHARS = max(1, int(os.getenv("MAX_TEXT_CHARS") or str(5 * 1024 * 1024)))
# Tope del cuerpo de las peticiones JSON (/api/v1/convert y los endpoints del servidor MCP). MAX_TEXT_CHARS
# solo se comprueba con el JSON ya leido y parseado, y FastAPI no acota el cuerpo: 200 MiB eran 400 MB mas de
# memoria por peticion, y unos GB tumbaban el proceso. Cabe el texto mas largo admitido escrito en el peor caso
# (cada caracter como "😀", 12 bytes, que es como json.dumps escapa un emoji) y un margen para el
# resto de campos.
MAX_JSON_BODY_BYTES = 12 * MAX_TEXT_CHARS + 64 * 1024

# python-markdown es cuadratico con algunas entradas: por cada "[" sin cerrar
# recorre el bloque hasta el final buscando su "]". 20 000 "[" (20 KB) tardan
# ~50 s de CPU y los 5 MB que admite MAX_TEXT_CHARS, horas, con un hilo del
# servidor (o el bucle de la tool MCP) ocupado todo ese tiempo. Un hilo no se
# puede matar, asi que la conversion va a un subproceso con plazo.
MARKDOWN_TIMEOUT_SECONDS = max(0.1, float(os.getenv("MARKDOWN_TIMEOUT_SECONDS") or "10"))
# Plazo de la generacion de PDF en subproceso: con los 5 MiB que admite MAX_TEXT_CHARS,
# multi_cell de fpdf2 llega a tardar >100 s de CPU en un hilo que no se puede matar.
PDF_TIMEOUT_SECONDS = max(0.1, float(os.getenv("PDF_TIMEOUT_SECONDS") or "10"))
# Subprocesos de conversion a la vez (comun a Markdown y PDF); el resto espera turno.
MARKDOWN_MAX_WORKERS = max(1, int(os.getenv("MARKDOWN_MAX_WORKERS") or str(os.cpu_count() or 2)))
_MARKDOWN_SLOTS = threading.BoundedSemaphore(MARKDOWN_MAX_WORKERS)
# Tope del HTML convertido. python-markdown repite entera cada definicion alli donde
# se usa: con `*[q]: <titulo largo>` (abreviaturas de `extra`) o con `[q]: <url larga>`
# (enlaces por referencia, del propio Markdown), 58 KB de entrada eran 205 MB de HTML
# y 645 MB de memoria en este proceso. Por defecto, el doble del texto maximo: un
# documento normal ocupa en HTML poco mas que en Markdown.
MARKDOWN_MAX_HTML_CHARS = max(1, int(os.getenv("MARKDOWN_MAX_HTML_CHARS") or str(2 * MAX_TEXT_CHARS)))
_MARKDOWN_TOO_LARGE = 3  # codigo de salida del subproceso cuando el HTML pasa del tope
# Codigo de salida cuando python-markdown agota la pila de Python. Su parser de bloques
# es recursivo: una lista anidada unos cientos de niveles (python-markdown 3.11.3 solo
# acota la recursion de las citas) lanzaba RecursionError en el subproceso, que salia
# con error, y la peticion acababa en un 500 "Internal error" por algo de la entrada.
_MARKDOWN_TOO_DEEP = 4

# Lo que ejecuta el subproceso. `-P` deja el directorio de trabajo fuera de
# sys.path (un markdown.py suelto no puede suplantar a la libreria) pero conserva
# PYTHONPATH y el site de usuario: el hijo ve las mismas dependencias que este
# proceso, se instalen como se instalen. stdin/stdout van en binario para no
# depender del locale, y surrogatepass conserva cualquier str de Python ida y vuelta.
#
# El tope se comprueba dos veces. Con el arbol ya completo y antes de serializarlo,
# OutputGuard suma sus textos y atributos, que es menos de lo que ocupara el HTML
# (faltan las etiquetas y el escapado; lo que lleva un marcador \x02 aun se va a
# sustituir y no se cuenta): si ya pasa, no se llega a construir una salida de cientos
# de MB. Y con el HTML ya hecho, su longitud exacta.
_MARKDOWN_WORKER = """\
import sys, markdown
from markdown.treeprocessors import Treeprocessor

limit = int(sys.argv[1])
marker = chr(2)

class OutputGuard(Treeprocessor):
    def run(self, root):
        size = 0
        for element in root.iter():
            parts = (element.text, element.tail, *element.attrib.values())
            size += sum(len(part) for part in parts if part and marker not in part)
            if size > limit:
                sys.exit(3)

text = sys.stdin.buffer.read().decode('utf-8', 'surrogatepass')
converter = markdown.Markdown(extensions=sys.argv[2:])
converter.treeprocessors.register(OutputGuard(converter), 'output_guard', -1)
try:
    html = converter.convert(text)
except RecursionError:
    sys.exit(4)
if len(html) > limit:
    sys.exit(3)
sys.stdout.buffer.write(html.encode('utf-8', 'surrogatepass'))
"""


class MarkdownTimeoutError(ValueError):
    """El Markdown no se pudo convertir dentro de MARKDOWN_TIMEOUT_SECONDS.

    Es ValueError porque depende de la entrada: la API y el endpoint JSON-RPC lo
    responden como 422, igual que un texto demasiado largo.
    """


class PdfTimeoutError(ValueError):
    """El PDF no se pudo generar dentro de PDF_TIMEOUT_SECONDS (422 en REST/JSON-RPC)."""


_PDF_WORKER = """\
import sys
from fpdf import FPDF

# Las fuentes base de fpdf no cubren todo unicode: se sustituyen los glifos
# no representables en lugar de fallar. Su juego es WinAnsiEncoding (cp1252, que
# es lo que fpdf2 declara en el PDF), no latin-1: con latin-1, el euro, las
# comillas tipograficas, la raya o los puntos suspensivos salian como '?'.
text = sys.stdin.buffer.read().decode('utf-8', 'surrogatepass')
normalized = text.encode('cp1252', errors='replace').decode('cp1252')
pdf = FPDF()
pdf.core_fonts_encoding = 'windows-1252'
pdf.set_auto_page_break(auto=True, margin=15)
pdf.add_page()
pdf.set_font('Helvetica', size=12)
for line in normalized.splitlines() or ['']:
    pdf.multi_cell(0, 8, line, new_x='LMARGIN', new_y='NEXT')
pdf.output(sys.argv[1])
"""


class ConverterBusyError(RuntimeError):
    """Todos los subprocesos de conversion estaban ocupados durante el plazo."""


def _html_too_large(max_chars: int) -> ValueError:
    # ValueError, como el texto demasiado largo: la API y el endpoint JSON-RPC responden 422.
    return ValueError(f"Converted HTML exceeds the {max_chars}-character limit")


def render_markdown(text: str, extensions: Sequence[str], *, timeout: float | None = None) -> str:
    """``markdown.markdown(text, extensions=...)`` en un subproceso que muere al agotar el plazo.

    ValueError si el HTML pasaria de MARKDOWN_MAX_HTML_CHARS o si el anidamiento agota la pila.
    """
    limit = MARKDOWN_TIMEOUT_SECONDS if timeout is None else timeout
    max_chars = MARKDOWN_MAX_HTML_CHARS
    if not _MARKDOWN_SLOTS.acquire(timeout=limit):
        raise ConverterBusyError("All Markdown converters are busy; retry later")
    try:
        # Programa fijo y sin shell; el texto del usuario solo viaja por stdin.
        completed = subprocess.run(
            [sys.executable, "-P", "-c", _MARKDOWN_WORKER, str(max_chars), *extensions],
            input=text.encode("utf-8", "surrogatepass"),
            capture_output=True,
            timeout=limit,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # subprocess.run ya ha matado y recogido el proceso.
        raise MarkdownTimeoutError(
            f"Markdown rendering exceeded the {limit:g} s limit; simplify the document"
        ) from None
    finally:
        _MARKDOWN_SLOTS.release()
    if completed.returncode == _MARKDOWN_TOO_LARGE:
        raise _html_too_large(max_chars)
    if completed.returncode == _MARKDOWN_TOO_DEEP:
        # ValueError: depende de la entrada (422 en REST/JSON-RPC, mensaje en la tool MCP).
        raise ValueError("Markdown nesting is too deep to convert; flatten the lists or quotes")
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"Markdown worker failed: {detail[-1] if detail else completed.returncode}")
    return completed.stdout.decode("utf-8", "surrogatepass")


_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def contains_surrogate(text: str) -> bool:
    """True si ``text`` lleva un surrogate suelto (p. ej. de un escape JSON ``\\ud800``
    sin pareja): no es Unicode valido y no se puede codificar en UTF-8."""
    return _SURROGATE_RE.search(text) is not None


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
            # <embed> es vacio: nunca llega su </embed>, y escrito sin "/>" (la forma
            # normal en HTML) dejaba _drop_depth en 1 y se descartaba todo lo que venia
            # detras, el resto del documento incluido. Se quita la etiqueta y nada mas.
            if lower not in _VOID_TAGS:
                self._drop_depth += 1
            return
        if self._drop_depth > 0 or lower in _DROP_TAGS:
            return
        self._chunks.append(f"<{tag}{self._clean_attrs(attrs)}>")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _DROP_CONTENT_TAGS:
            # </embed> no cierra nada (su apertura no cuenta): si restara, sacaba del
            # descarte lo que queda del <object> o del <svg> que lo contiene.
            if self._drop_depth > 0 and lower not in _VOID_TAGS:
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
    body = sanitize_html_fragment(render_markdown(markdown_text, ["extra", "sane_lists"]))
    if len(body) > MARKDOWN_MAX_HTML_CHARS:
        # El saneador reescribe los atributos (un apostrofo pasa a ser `&#x27;`).
        raise _html_too_large(MARKDOWN_MAX_HTML_CHARS)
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


def text_to_pdf(text: str, output_path: Path, *, timeout: float | None = None) -> None:
    """Genera el PDF con ``fpdf2`` en un subproceso que muere al agotar ``PDF_TIMEOUT_SECONDS``.

    Comparte el cupo ``_MARKDOWN_SLOTS`` y borra el fichero si el subproceso muere o
    falla a medio escribir.
    """
    limit = PDF_TIMEOUT_SECONDS if timeout is None else timeout
    if not _MARKDOWN_SLOTS.acquire(timeout=limit):
        raise ConverterBusyError("All document converters are busy; retry later")
    try:
        try:
            completed = subprocess.run(
                [sys.executable, "-P", "-c", _PDF_WORKER, str(output_path)],
                input=text.encode("utf-8", "surrogatepass"),
                capture_output=True,
                timeout=limit,
                check=False,
            )
            if completed.returncode != 0:
                detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
                raise RuntimeError(f"PDF worker failed: {detail[-1] if detail else completed.returncode}")
        except subprocess.TimeoutExpired:
            output_path.unlink(missing_ok=True)
            raise PdfTimeoutError(
                f"PDF generation exceeded the {limit:g} s limit; simplify or shorten the document"
            ) from None
        except BaseException:
            output_path.unlink(missing_ok=True)
            raise
    finally:
        _MARKDOWN_SLOTS.release()


def convert_document(text: str, target_format: OutputFormat, output_dir: Path, filename: str | None = None) -> dict:
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"Text exceeds the {MAX_TEXT_CHARS}-character limit")
    if contains_surrogate(text):
        # Un surrogate suelto no se puede escribir en UTF-8: write_text fallaba con el
        # fichero ya abierto y quedaba un .md/.html vacio en OUTPUT_DIR. Se rechaza antes.
        raise ValueError("Text contains an unpaired surrogate and is not valid Unicode")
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
