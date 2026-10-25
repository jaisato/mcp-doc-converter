from pathlib import Path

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
