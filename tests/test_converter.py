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
