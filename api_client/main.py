from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from agent.document_agent import DocumentConversionAgent
from shared.schemas import ConvertRequest, ConvertResponse, OutputFormat

OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/app/outputs"))
MAX_UPLOAD_MB = max(1, int(os.getenv("MAX_UPLOAD_MB", "5")))

app = FastAPI(
    title="Document Converter Agent API",
    version="0.1.0",
    description="REST API where users submit text/files; an agent calls an MCP server tool to convert documents.",
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "agent-api"}


@app.post("/api/v1/convert", response_model=ConvertResponse)
async def convert(payload: ConvertRequest) -> ConvertResponse:
    agent = DocumentConversionAgent()
    try:
        result = await agent.convert(
            message=payload.message,
            text=payload.text,
            target_format=payload.format.value,
            filename=payload.filename,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Agent/MCP conversion failed: {exc}") from exc

    return ConvertResponse(
        format=OutputFormat(result.format),
        filename=result.filename,
        download_url=f"/api/v1/download/{result.filename}",
        preview=result.preview,
        agent_trace=result.trace,
    )


@app.post("/api/v1/convert-file", response_model=ConvertResponse)
async def convert_file(
    file: UploadFile = File(...),
    message: str = Form("Convert this document"),
    format: OutputFormat = Form(...),
    filename: str | None = Form(None),
) -> ConvertResponse:
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    raw = await file.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise HTTPException(
            status_code=413, detail=f"File exceeds {MAX_UPLOAD_MB} MB limit"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="Only UTF-8 plain text/markdown files are supported in this MVP") from exc

    return await convert(ConvertRequest(message=message, text=text, format=format, filename=filename or Path(file.filename or "document").stem))


@app.get("/api/v1/download/{filename}")
def download(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    path = OUTPUT_DIR / safe_name
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=path, filename=safe_name)
