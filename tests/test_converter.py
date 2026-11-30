import json
from pathlib import Path

import pytest

from shared.converter import convert_document, safe_basename


def test_safe_basename_removes_unsafe_chars():
    assert safe_basename("../../hello world!") == "hello-world"


def test_convert_markdown(tmp_path: Path):
    result = convert_document("Hello\n\nWorld", "markdown", tmp_path, "demo")
    assert result["filename"].startswith("demo-") and result["filename"].endswith(".md")
    assert Path(result["path"]).exists()
    assert "Hello" in Path(result["path"]).read_text(encoding="utf-8")


def test_convert_html(tmp_path: Path):
    result = convert_document("# Title", "html", tmp_path, "demo")
    assert result["filename"].startswith("demo-") and result["filename"].endswith(".html")
    html = Path(result["path"]).read_text(encoding="utf-8")
    assert "<h1>Title</h1>" in html


def test_convert_pdf(tmp_path: Path):
    result = convert_document("Hello PDF", "pdf", tmp_path, "demo")
    assert result["filename"].startswith("demo-") and result["filename"].endswith(".pdf")
    assert Path(result["path"]).stat().st_size > 0


def _pdf_text_bytes(pdf: bytes) -> bytes:
    """Bytes de los operadores de texto (Tj) de los content streams del PDF."""
    import re
    import zlib

    texto = b""
    for stream in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf, re.DOTALL):
        try:
            texto += zlib.decompress(stream)
        except zlib.error:
            texto += stream
    return b"".join(re.findall(rb"\((.*?)\) Tj", texto, re.DOTALL))


def test_pdf_keeps_cp1252_characters(tmp_path: Path):
    # Las fuentes base de fpdf2 usan WinAnsiEncoding (cp1252): el euro, la raya, las
    # comillas tipograficas y los puntos suspensivos caben. Con latin-1 salian como "?".
    result = convert_document("Precio: 25 € — “oferta” … ñ", "pdf", tmp_path, "cp1252")
    pdf = Path(result["path"]).read_bytes()
    assert b"/WinAnsiEncoding" in pdf
    texto = _pdf_text_bytes(pdf)
    assert texto == "Precio: 25 € — “oferta” … ñ".encode("cp1252")
    assert b"?" not in texto
    # Lo que ni cp1252 tiene se sigue sustituyendo en vez de fallar.
    otro = convert_document("Kanji 漢 y flecha →", "pdf", tmp_path, "fuera")
    assert _pdf_text_bytes(Path(otro["path"]).read_bytes()) == b"Kanji ? y flecha ?"


def test_convert_pdf_with_multiple_lines(tmp_path: Path):
    result = convert_document("Primera linea\n\nSegunda linea", "pdf", tmp_path, "multiline")
    assert Path(result["path"]).read_bytes().startswith(b"%PDF-")


def test_convert_pdf_with_page_breaks(tmp_path: Path):
    result = convert_document("\n".join(f"Linea {i}" for i in range(100)), "pdf", tmp_path)
    assert Path(result["path"]).stat().st_size > 0


def test_convert_pdf_keeps_fpdf_layout(tmp_path: Path):
    # La ruta de PDF es solo fpdf2 (la dependencia declarada): PR #7 habia dejado un
    # fallback a reportlab, que no esta en pyproject y cambiaba la maquetacion.
    import shared.converter as conv

    assert conv.FPDF.__module__.startswith("fpdf")
    result = convert_document("Hola PDF", "pdf", tmp_path, "layout")
    pdf = Path(result["path"]).read_bytes()
    assert pdf.startswith(b"%PDF-") and b"Helvetica" in pdf


def test_same_filename_does_not_overwrite(tmp_path: Path):
    first = convert_document("primero", "markdown", tmp_path, "README")
    second = convert_document("segundo", "markdown", tmp_path, "README")
    assert first["filename"] != second["filename"]
    assert "primero" in Path(first["path"]).read_text(encoding="utf-8")
    assert "segundo" in Path(second["path"]).read_text(encoding="utf-8")


def test_convert_html_strips_xss_payloads(tmp_path: Path):
    payload = (
        "# Informe\n\n"
        "<script>alert('xss')</script>\n"
        "<scr<script></script>ipt>alert('nested')</script>\n"
        '<img src="x" onerror="alert(1)" />\n'
        "[click](javascript:alert(2))\n\n"
        "Texto literal con `onload=alert(1)` que debe conservarse.\n"
    )
    result = convert_document(payload, "html", tmp_path, "xss")
    html = Path(result["path"]).read_text(encoding="utf-8")
    assert "<script" not in html.lower()
    assert "onerror=" not in html.lower()
    assert "javascript:" not in html.lower()
    assert "onload=alert(1)" in html
    assert "<h1>Informe</h1>" in html


def test_fastmcp_server_converts_document(tmp_path: Path, monkeypatch):
    import asyncio

    import mcp_server.main as srv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    tools = asyncio.run(srv.mcp.list_tools())
    assert any(t.name == "convert_document" for t in tools)
    content, _ = asyncio.run(
        srv.mcp.call_tool(
            "convert_document",
            {"text": "# Hola MCP\n\nContenido seguro", "format": "html", "filename": "mcp-test"},
        )
    )
    assert content
    assert "mcp-test-" in content[0].text


def test_sanitizer_blocks_data_html_and_svg_vectors():
    from shared.converter import sanitize_html_fragment

    payloads = [
        '<a href="data:text/html,<script>alert(1)</script>">x</a>',
        '<a href="data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==">x</a>',
        '<a href="&#106;avascript:alert(1)">x</a>',
        '<svg><a><animate attributeName="href" values="javascript:alert(1)" /><text>x</text></a></svg>',
        '<math><mi xlink:href="javascript:alert(1)">x</mi></math>',
    ]
    for payload in payloads:
        out = sanitize_html_fragment(payload).lower()
        assert "data:text/html" not in out
        assert "javascript:" not in out
        assert "<svg" not in out and "<math" not in out


def test_sanitizer_drops_embed_without_losing_the_rest_of_the_document(tmp_path: Path):
    # <embed> es un elemento vacio: sin "/>" contaba como apertura sin cierre y el
    # saneador descartaba todo lo que venia despues (y dejaba un <p> sin cerrar).
    from shared.converter import sanitize_html_fragment

    out = sanitize_html_fragment('<p>antes</p><embed src="v.mp4"><p>despues</p><object><embed src=x></object><p>fin</p>')
    assert out == "<p>antes</p><p>despues</p><p>fin</p>"

    # Un </embed> tampoco cierra nada: no puede sacar del descarte lo que queda del
    # <object> o del <svg> que lo contiene.
    nested = '<object><embed src=x></embed>dentro</object><svg><embed></embed><a xlink:href="javascript:x">y</a></svg><p>fin</p>'
    assert sanitize_html_fragment(nested) == "<p>fin</p>"

    text = 'Texto\n\n<embed src="video.mp4">\n\n## Seccion\n\nResto del documento.'
    html = Path(convert_document(text, "html", tmp_path, "embed")["path"]).read_text(encoding="utf-8")
    assert "<embed" not in html
    assert "<h2>Seccion</h2>" in html and "Resto del documento." in html


def test_sanitizer_keeps_raster_data_images():
    from shared.converter import sanitize_html_fragment

    out = sanitize_html_fragment('<img src="data:image/png;base64,iVBORw0KGgo=" alt="x">')
    assert 'src="data:image/png;base64,iVBORw0KGgo="' in out


def test_oversized_text_is_rejected(tmp_path: Path, monkeypatch):
    import pytest

    import shared.converter as conv

    monkeypatch.setattr(conv, "MAX_TEXT_CHARS", 10)
    with pytest.raises(ValueError):
        conv.convert_document("x" * 11, "markdown", tmp_path, "big")
    assert not list(tmp_path.iterdir())


def test_rest_call_hides_internal_errors(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    import mcp_server.main as srv

    def boom(**_kwargs):
        raise PermissionError("[Errno 13] Permission denied: '/app/outputs/secret'")

    monkeypatch.setattr(srv, "convert_document", boom)
    client = TestClient(srv.app)
    r = client.post("/mcp/tools/call", json={"name": "convert_document", "arguments": {"text": "a", "format": "html"}})
    assert r.status_code == 500
    assert "/app/outputs" not in r.text

    def bad_input(**_kwargs):
        raise ValueError("Text exceeds the 10-character limit")

    monkeypatch.setattr(srv, "convert_document", bad_input)
    r = client.post("/mcp/tools/call", json={"name": "convert_document", "arguments": {"text": "a", "format": "html"}})
    assert r.status_code == 422 and "limit" in r.text


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        "texto",
        {"format": "html"},
        {"text": "a"},
        {"text": 123, "format": "html"},
        {"text": None, "format": "html"},
        {"text": "a", "format": "html", "filename": ["x"]},
    ],
)
def test_rest_call_rejects_malformed_arguments_with_422(tmp_path: Path, monkeypatch, arguments):
    from fastapi.testclient import TestClient

    import mcp_server.main as srv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    client = TestClient(srv.app, raise_server_exceptions=False)
    r = client.post("/mcp/tools/call", json={"name": "convert_document", "arguments": arguments})
    assert r.status_code == 422, r.text
    assert not list(tmp_path.iterdir())

    rpc = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "convert_document", "arguments": arguments}},
    )
    assert rpc.status_code == 200
    assert rpc.json()["error"]["code"] == 422


def test_pathological_markdown_is_cut_off_by_the_timeout(tmp_path: Path, monkeypatch):
    # python-markdown recorre el bloque hasta el final por cada "[" sin cerrar:
    # 20 000 de ellos eran ~50 s de CPU en el hilo de la peticion.
    import time

    import shared.converter as conv

    monkeypatch.setattr(conv, "MARKDOWN_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    with pytest.raises(conv.MarkdownTimeoutError, match="limit"):
        conv.convert_document("[" * 20_000, "html", tmp_path, "slow")
    assert time.monotonic() - started < 5
    assert not list(tmp_path.iterdir())


def test_markdown_recursion_error_is_an_input_error(tmp_path: Path, monkeypatch):
    # El parser de bloques de python-markdown es recursivo: si agota la pila, el
    # subproceso salia con error y la peticion daba 500. Es un fallo de la entrada: 422.
    import shared.converter as conv

    # Pila corta justo antes de convertir: la lista de 30 niveles la agota igual que una
    # de cientos con la pila normal, sin tardar lo que tardan esas.
    llamada = "    html = converter.convert(text)\n"
    assert llamada in conv._MARKDOWN_WORKER
    worker = conv._MARKDOWN_WORKER.replace(llamada, "    sys.setrecursionlimit(60)\n" + llamada)
    monkeypatch.setattr(conv, "_MARKDOWN_WORKER", worker)
    nested = "\n".join("    " * i + "- x" for i in range(30))
    with pytest.raises(ValueError, match="nesting is too deep"):
        conv.convert_document(nested, "html", tmp_path, "anidado")
    assert not list(tmp_path.iterdir())

    from fastapi.testclient import TestClient

    import mcp_server.main as srv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    r = TestClient(srv.app).post(
        "/mcp/tools/call", json={"name": "convert_document", "arguments": {"text": nested, "format": "html"}}
    )
    assert r.status_code == 422
    assert "nesting is too deep" in r.json()["detail"]


def test_deeply_nested_list_never_becomes_a_500(tmp_path: Path, monkeypatch):
    # 400 niveles de lista: python-markdown 3.11.3 lanza RecursionError (antes, 500).
    # Una version que acote la recursion de las listas la convierte: las dos valen.
    from fastapi.testclient import TestClient

    import mcp_server.main as srv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    nested = "\n".join("    " * i + "- x" for i in range(400))
    r = TestClient(srv.app, raise_server_exceptions=False).post(
        "/mcp/tools/call", json={"name": "convert_document", "arguments": {"text": nested, "format": "html"}}
    )
    assert r.status_code in (200, 422), r.text
    if r.status_code == 422:
        assert "nesting is too deep" in r.json()["detail"]


def test_render_markdown_matches_python_markdown():
    import markdown

    from shared.converter import render_markdown

    text = "# Título\n\n- uno\n- *dos* ñ\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    assert render_markdown(text, ["extra", "sane_lists"]) == markdown.markdown(text, extensions=["extra", "sane_lists"])


def test_render_markdown_reports_busy_when_no_worker_frees_up(monkeypatch):
    import threading

    import shared.converter as conv

    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(conv, "_MARKDOWN_SLOTS", slots)
    with pytest.raises(conv.ConverterBusyError):
        conv.render_markdown("# x", [], timeout=0.1)


def test_rest_call_maps_markdown_timeout_to_422_and_busy_to_503(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    import mcp_server.main as srv
    from shared.converter import ConverterBusyError, MarkdownTimeoutError

    client = TestClient(srv.app)
    body = {"name": "convert_document", "arguments": {"text": "a", "format": "html"}}

    def too_slow(**_kwargs):
        raise MarkdownTimeoutError("Markdown rendering exceeded the 10 s limit; simplify the document")

    monkeypatch.setattr(srv, "convert_document", too_slow)
    r = client.post("/mcp/tools/call", json=body)
    assert r.status_code == 422 and "limit" in r.text

    def busy(**_kwargs):
        raise ConverterBusyError("All Markdown converters are busy; retry later")

    monkeypatch.setattr(srv, "convert_document", busy)
    r = client.post("/mcp/tools/call", json=body)
    assert r.status_code == 503


def test_fastmcp_tool_hides_internal_errors(monkeypatch):
    import asyncio

    from mcp.server.fastmcp.exceptions import ToolError

    import mcp_server.main as srv

    def boom(**_kwargs):
        raise PermissionError("[Errno 13] Permission denied: '/app/outputs/secret.md'")

    monkeypatch.setattr(srv, "convert_document", boom)
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(srv.mcp.call_tool("convert_document", {"text": "a", "format": "markdown"}))
    assert "/app/outputs" not in str(excinfo.value)
    assert "Internal error" in str(excinfo.value)


# python-markdown repite entera cada definicion alli donde se usa. Con abreviaturas (extension `extra`) o con
# enlaces por referencia (Markdown basico, sin extensiones), unos KB de entrada son decenas de MB de HTML.
AMPLIFIERS = {
    "abreviaturas": "*[q]: " + "T" * 6_000 + "\n\n" + "q " * 2_000,
    "enlaces por referencia": "[q]: http://example.com/" + "T" * 6_000 + "\n\n" + "[q], " * 2_000,
}


@pytest.mark.parametrize("vector", sorted(AMPLIFIERS))
def test_small_markdown_cannot_be_amplified_into_a_huge_html(tmp_path: Path, vector):
    # 58 KB de abreviaturas eran 205 MB de HTML y 645 MB de memoria en este servicio. El tope va sobre el
    # tamano de la salida, no sobre una lista de casos, y se aplica antes de construirla.
    import time

    text = AMPLIFIERS[vector]
    assert len(text) < 20_000  # produciria 12 MB
    started = time.monotonic()
    with pytest.raises(ValueError, match=r"Converted HTML exceeds the \d+-character limit"):
        convert_document(text, "html", tmp_path, "amplificado")
    assert time.monotonic() - started < 5
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("text", ["# x", "*[q]: TTTT\n\nq q q", "[q]: http://example.com/TTTT\n\n[q] [q] [q]"])
def test_html_limit_is_exact(monkeypatch, text):
    import markdown

    import shared.converter as conv

    extensions = ["extra", "sane_lists"]
    html = markdown.markdown(text, extensions=extensions)
    monkeypatch.setattr(conv, "MARKDOWN_MAX_HTML_CHARS", len(html), raising=False)
    assert conv.render_markdown(text, extensions) == html  # justo el maximo se acepta
    monkeypatch.setattr(conv, "MARKDOWN_MAX_HTML_CHARS", len(html) - 1, raising=False)
    with pytest.raises(ValueError, match=f"exceeds the {len(html) - 1}-character limit"):
        conv.render_markdown(text, extensions)


def test_html_limit_also_applies_after_sanitizing(tmp_path: Path, monkeypatch):
    # El saneador reescribe los atributos y un apostrofo pasa a ocupar 6 caracteres: el HTML que sale de
    # python-markdown cabia en el tope y el que se iba a guardar, no.
    import shared.converter as conv

    text = "*[q]: " + "'" * 50 + "\n\nq"
    rendered = conv.render_markdown(text, ["extra", "sane_lists"])
    assert len(rendered) < 100 < len(conv.sanitize_html_fragment(rendered))
    monkeypatch.setattr(conv, "MARKDOWN_MAX_HTML_CHARS", 100, raising=False)
    with pytest.raises(ValueError, match="exceeds the 100-character limit"):
        conv.convert_document(text, "html", tmp_path, "apostrofos")
    assert not list(tmp_path.iterdir())


def test_oversized_html_is_422_on_every_entry_point(tmp_path: Path, monkeypatch):
    import asyncio

    from fastapi.testclient import TestClient
    from mcp.server.fastmcp.exceptions import ToolError

    import mcp_server.main as srv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    client = TestClient(srv.app)
    arguments = {"text": AMPLIFIERS["abreviaturas"], "format": "html"}

    r = client.post("/mcp/tools/call", json={"name": "convert_document", "arguments": arguments})
    assert r.status_code == 422 and "character limit" in r.json()["detail"]

    rpc = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "convert_document", "arguments": arguments}})
    assert rpc.json()["error"]["code"] == 422

    with pytest.raises(ToolError, match="character limit"):
        asyncio.run(srv.mcp.call_tool("convert_document", arguments))
    assert not list(tmp_path.iterdir())


def test_real_documents_render_exactly_as_python_markdown():
    # El tope no cambia nada de un documento normal: el README de este repositorio sale identico.
    import markdown

    from shared.converter import render_markdown

    text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert len(text) > 5_000
    assert render_markdown(text, ["extra", "sane_lists"]) == markdown.markdown(text, extensions=["extra", "sane_lists"])


def test_large_pdf_is_cut_off_by_the_timeout_and_cleans_partial_file(tmp_path: Path, monkeypatch):
    # Con 5 MiB admitidos por MAX_TEXT_CHARS, multi_cell de fpdf2 tardaba >100 s en el hilo
    # de la peticion. Ahora corre en subproceso con PDF_TIMEOUT_SECONDS y borra salidas a medias.
    import time

    import shared.converter as conv

    slow_worker = (
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_bytes(b'%PDF-partial')\n"
        "time.sleep(10)\n"
    )
    monkeypatch.setattr(conv, "_PDF_WORKER", slow_worker)
    monkeypatch.setattr(conv, "PDF_TIMEOUT_SECONDS", 0.2)
    started = time.monotonic()
    with pytest.raises(conv.PdfTimeoutError, match="limit"):
        conv.convert_document("Hola PDF", "pdf", tmp_path, "slow-pdf")
    assert time.monotonic() - started < 5
    assert not list(tmp_path.iterdir())


def test_pdf_worker_failure_unlinks_partial_output(tmp_path: Path, monkeypatch):
    import shared.converter as conv

    failing_worker = (
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_bytes(b'%PDF-corrupt')\n"
        "sys.stderr.write('boom\\n')\n"
        "sys.exit(2)\n"
    )
    monkeypatch.setattr(conv, "_PDF_WORKER", failing_worker)
    with pytest.raises(RuntimeError, match="PDF worker failed: boom"):
        conv.convert_document("Hola PDF", "pdf", tmp_path, "broken-pdf")
    assert not list(tmp_path.iterdir())


def test_pdf_conversion_shares_worker_slots_and_maps_timeout_to_422(tmp_path: Path, monkeypatch):
    import threading

    from fastapi.testclient import TestClient

    import mcp_server.main as srv
    import shared.converter as conv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(conv, "_MARKDOWN_SLOTS", slots)
    with pytest.raises(conv.ConverterBusyError):
        conv.text_to_pdf("Hola", tmp_path / "busy.pdf", timeout=0.1)
    assert not list(tmp_path.iterdir())

    client = TestClient(srv.app)
    # Con el cupo ocupado y PDF_TIMEOUT_SECONDS bajo, el endpoint responde 503.
    monkeypatch.setattr(conv, "PDF_TIMEOUT_SECONDS", 0.1)
    r = client.post("/mcp/tools/call", json={"name": "convert_document", "arguments": {"text": "a", "format": "pdf"}})
    assert r.status_code == 503

    slots.release()
    monkeypatch.setattr(conv, "_PDF_WORKER", "import time; time.sleep(10)\n")
    r_timeout = client.post(
        "/mcp/tools/call", json={"name": "convert_document", "arguments": {"text": "a", "format": "pdf"}}
    )
    assert r_timeout.status_code == 422 and "limit" in r_timeout.json()["detail"]
    assert not list(tmp_path.iterdir())


# Entradas que el servicio admite (MAX_TEXT_CHARS son 5 MiB) y que a fpdf2 le cuestan muchos segundos, porque
# hace una llamada a multi_cell por linea: 5 MiB de lineas de un caracter eran 113 s y un PDF de 40 MiB.
SLOW_PDFS = {
    "250 KB de lineas de un caracter": "a\n" * 125_000,
    "500 KB de lineas vacias": "\n" * 500_000,
}
ENTRY_POINTS = ["rest", "json-rpc", "fastmcp"]


def _record_processes(monkeypatch) -> list:
    """Los procesos que lance ``subprocess`` durante el test, para comprobar como acabaron."""
    import subprocess

    spawned = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            spawned.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return spawned


def _error_via(entry: str, arguments: dict) -> tuple[int | None, str]:
    """(codigo, mensaje) con que responde convert_document por esa entrada del servidor MCP; (200, "") si convierte."""
    import asyncio

    from fastapi.testclient import TestClient
    from mcp.server.fastmcp.exceptions import ToolError

    import mcp_server.main as srv

    if entry == "fastmcp":  # la tool no lleva codigo: su error es el texto
        try:
            asyncio.run(srv.mcp.call_tool("convert_document", arguments))
        except ToolError as exc:
            return None, str(exc)
        return 200, ""
    client = TestClient(srv.app)
    call = {"name": "convert_document", "arguments": arguments}
    if entry == "rest":
        r = client.post("/mcp/tools/call", json=call)
        return r.status_code, str(r.json().get("detail", ""))
    error = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}).json().get("error")
    return (error["code"], error["message"]) if error else (200, "")


@pytest.mark.parametrize("case", sorted(SLOW_PDFS))
def test_slow_pdf_generation_is_cut_off_by_the_timeout(tmp_path: Path, monkeypatch, case):
    # Sin plazo, cada una de estas ocupaba unos 6 s un hilo del servidor, que no se puede matar.
    import os
    import signal
    import time

    import shared.converter as conv

    # raising=False: asi el test tambien corre (y tarda) contra el codigo sin plazo.
    monkeypatch.setattr(conv, "PDF_TIMEOUT_SECONDS", 0.5, raising=False)
    spawned = _record_processes(monkeypatch)
    started = time.monotonic()
    with pytest.raises(ValueError, match="PDF generation exceeded the 0.5 s limit"):
        conv.convert_document(SLOW_PDFS[case], "pdf", tmp_path, "slow")
    assert time.monotonic() - started < 5
    # El plazo mato al proceso (SIGKILL) y ya esta recogido: no queda ningun hijo vivo ni PDF a medias.
    assert spawned[-1].returncode == -signal.SIGKILL
    assert all(process.returncode is not None for process in spawned)
    with pytest.raises(ProcessLookupError):
        os.kill(spawned[-1].pid, 0)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_slow_pdf_answers_422_on_every_entry_point(tmp_path: Path, monkeypatch, entry):
    # El mismo codigo que el Markdown que agota su plazo, y con el caso real: 250 KB que antes eran 5 s.
    import mcp_server.main as srv
    import shared.converter as conv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(conv, "PDF_TIMEOUT_SECONDS", 0.5, raising=False)
    code, message = _error_via(entry, {"text": SLOW_PDFS["250 KB de lineas de un caracter"], "format": "pdf"})
    assert code == (None if entry == "fastmcp" else 422)
    assert "PDF generation exceeded the 0.5 s limit" in message
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_pdf_without_a_free_worker_answers_503_on_every_entry_point(tmp_path: Path, monkeypatch, entry):
    # El PDF espera turno en el mismo cupo que el Markdown y, si no lo hay durante su plazo, responde igual.
    import threading

    import mcp_server.main as srv
    import shared.converter as conv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(conv, "_MARKDOWN_SLOTS", slots)
    monkeypatch.setattr(conv, "PDF_TIMEOUT_SECONDS", 0.1, raising=False)
    code, message = _error_via(entry, {"text": "a", "format": "pdf"})
    assert code == (None if entry == "fastmcp" else 503)
    assert "busy" in message
    assert not list(tmp_path.iterdir())


def test_pdf_from_the_worker_is_the_same_as_fpdf_in_process(tmp_path: Path):
    # Generarlo en otro proceso no cambia el PDF: mismos bytes que fpdf2 en este, salvo la fecha y el ID que sale de ella.
    import re

    from fpdf import FPDF

    text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8") + "\nñandú — \U0001f600\tfin\r\n"
    isolated = Path(convert_document(text, "pdf", tmp_path, "paridad")["path"]).read_bytes()

    pdf = FPDF()
    pdf.core_fonts_encoding = "windows-1252"
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for line in text.encode("cp1252", errors="replace").decode("cp1252").splitlines() or [""]:
        pdf.multi_cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")
    local = bytes(pdf.output())

    def stable(data: bytes) -> bytes:
        data = re.sub(rb"/CreationDate \(D:[^)]*\)", b"/CreationDate (D:X)", data)
        return re.sub(rb"/ID \[<[0-9A-F]+><[0-9A-F]+>\]", b"/ID [X]", data)

    assert isolated.count(b"/Type /Page\n") > 5
    assert stable(isolated) == stable(local)


@pytest.mark.parametrize("fmt", ["markdown", "html", "pdf"])
def test_unpaired_surrogate_is_rejected_before_creating_files(tmp_path: Path, fmt):
    # write_text fallaba con el fichero ya abierto: quedaba un .md/.html vacio en outputs.
    with pytest.raises(ValueError, match="unpaired surrogate"):
        convert_document("hola \ud800 mundo", fmt, tmp_path, "s")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/mcp/tools/call", '{"name": "convert_document", "arguments": {"text": "a\\ud800", "format": "markdown"}}'),
        ("/mcp/tools/call", '{"name": "convert_document", "arguments": {"text": NaN, "format": "markdown"}}'),
        ("/mcp", '{"jsonrpc": "2.0", "id": NaN, "method": "tools/list"}'),
        # 1e999 no es una constante: json.loads lo convierte en inf sin avisar.
        ("/mcp", '{"jsonrpc": "2.0", "id": 1e999, "method": "tools/list"}'),
        # El id se devuelve en la respuesta: con un surrogate suelto, 500 al codificarla.
        ("/mcp", '{"jsonrpc": "2.0", "id": "\\ud800", "method": "tools/list"}'),
    ],
)
def test_mcp_server_answers_422_to_json_it_cannot_echo(tmp_path: Path, monkeypatch, path, body):
    from fastapi.testclient import TestClient

    import mcp_server.main as srv

    monkeypatch.setattr(srv, "OUTPUT_DIR", tmp_path)
    r = TestClient(srv.app, raise_server_exceptions=False).post(
        path, content=body, headers={"content-type": "application/json"}
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "json_invalid"
    assert not list(tmp_path.iterdir())


def test_strict_json_still_parses_what_json_loads_parses():
    from shared.strict_json import strict_loads

    body = '{"a": [1, 2.5, -0.0, 1e300, true, null, "\\u00f1\\ud83d\\ude00"], "b": {"c": "d"}}'
    assert strict_loads(body.encode("utf-16")) == json.loads(body)
    with pytest.raises(json.JSONDecodeError, match="-Infinity is not valid JSON"):
        strict_loads(b'{"a": -Infinity}')
    with pytest.raises(json.JSONDecodeError, match="surrogate"):
        strict_loads(b'{"\\udfff": 1}')
    with pytest.raises(json.JSONDecodeError, match="-1e999 is out of range"):
        strict_loads(b'{"a": [{"b": -1e999}]}')
