# MCP Document Converter Agent

Repositorio MVP para probar un flujo completo:

1. Un usuario llama a una **API REST**.
2. La API delega en un **agente**.
3. El agente descubre y usa una **tool expuesta por un servidor MCP-style**.
4. El servidor convierte texto plano o Markdown a **Markdown**, **HTML** o **PDF**.
5. La API devuelve una URL de descarga del documento generado.

El proyecto está pensado para ejecutarse en local con **Docker + WSL2 Ubuntu**.

---

## Arquitectura

```text
Usuario / curl / Postman
        |
        v
FastAPI REST API :8000
        |
        v
DocumentConversionAgent
        |
        |  GET  /mcp/tools
        |  POST /mcp/tools/call
        v
MCP Document Converter Server :8001
        |
        v
outputs/*.pdf | outputs/*.html | outputs/*.md
```

Servicios Docker:

| Servicio | Puerto | Responsabilidad |
|---|---:|---|
| `api` | `8000` | API REST pública para el usuario |
| `mcp-server` | `8001` | Servidor MCP-style con tools de conversión |

---

## Estructura

```text
mcp-doc-converter/
├── agent/
│   └── document_agent.py
├── api_client/
│   └── main.py
├── mcp_server/
│   └── main.py
├── shared/
│   ├── converter.py
│   └── schemas.py
├── tests/
│   └── test_converter.py
├── scripts/
│   └── smoke.sh
├── outputs/
├── docker-compose.yml
├── Dockerfile
├── Makefile
├── pyproject.toml
└── README.md
```

---

## Requisitos

En Windows:

- WSL2 habilitado.
- Ubuntu en WSL2.
- Docker Desktop con integración WSL2 activa.
- `make`, `curl` y opcionalmente `jq` dentro de Ubuntu.

Instalación rápida de utilidades en Ubuntu:

```bash
sudo apt update
sudo apt install -y make curl jq unzip
```

---

## Puesta en marcha local

Desde WSL2:

```bash
cd ~/projects
unzip mcp-doc-converter.zip
cd mcp-doc-converter
make up
```

Comprobar servicios:

```bash
make health
```

También puedes abrir:

- API REST: `http://localhost:8000/docs`
- Servidor MCP-style: `http://localhost:8001/docs`

---

## Uso por API REST

### Convertir texto a PDF

```bash
curl -s -X POST http://localhost:8000/api/v1/convert \
  -H 'Content-Type: application/json' \
  -d '{
    "message": "Convierte este texto a PDF",
    "text": "# Demo MCP\n\nEste documento se ha convertido usando un agente que llama a un servidor MCP.",
    "format": "pdf",
    "filename": "demo-mcp"
  }' | jq .
```

Respuesta esperada:

```json
{
  "status": "ok",
  "format": "pdf",
  "filename": "demo-mcp-3f9c2a7b1d4e.pdf",
  "download_url": "/api/v1/download/demo-mcp-3f9c2a7b1d4e.pdf",
  "preview": null,
  "agent_trace": [
    {"step": "tools/list", "available_tools": ["convert_document"]},
    {"step": "plan", "tool": "convert_document", "arguments": {"format": "pdf", "filename": "demo-mcp"}},
    {"step": "tools/call", "tool": "convert_document", "result_filename": "demo-mcp-3f9c2a7b1d4e.pdf"}
  ]
}
```

Descargar el PDF (usa el `download_url` de la respuesta: el nombre pedido es un prefijo al que se añade un identificador único para no sobrescribir otras conversiones):

```bash
DOWNLOAD_URL='/api/v1/download/demo-mcp-3f9c2a7b1d4e.pdf'  # pega aquí el download_url de tu respuesta
curl -L "http://localhost:8000${DOWNLOAD_URL}" -o demo-mcp.pdf
```

### Convertir texto a HTML

```bash
curl -s -X POST http://localhost:8000/api/v1/convert \
  -H 'Content-Type: application/json' \
  -d '{
    "message": "Convierte este texto a HTML",
    "text": "# Título\n\nContenido en **Markdown**.",
    "format": "html",
    "filename": "demo-html"
  }' | jq .
```

Descarga:

```bash
DOWNLOAD_URL='/api/v1/download/demo-html-<id>.html'  # sustituye por el download_url de tu respuesta
curl -L "http://localhost:8000${DOWNLOAD_URL}" -o demo-html.html
```

### Convertir texto a Markdown

```bash
curl -s -X POST http://localhost:8000/api/v1/convert \
  -H 'Content-Type: application/json' \
  -d '{
    "message": "Convierte este texto a Markdown",
    "text": "Documento simple\n\nSegundo párrafo.",
    "format": "markdown",
    "filename": "demo-md"
  }' | jq .
```

---

## Subir un fichero `.txt` o `.md`

```bash
cat > ejemplo.md <<'TXT'
# Documento subido

Este texto viene de un fichero local.
TXT

curl -s -X POST http://localhost:8000/api/v1/convert-file \
  -F "file=@ejemplo.md" \
  -F "message=Convierte este documento a PDF" \
  -F "format=pdf" \
  -F "filename=ejemplo-convertido" | jq .
```

Límites: la subida no puede superar `MAX_UPLOAD_MB` (5 MB por defecto); una petición
mayor recibe `413` antes de que la API lea el cuerpo. Un fichero vacío recibe `422`, y
el texto (también en `/api/v1/convert`) no puede pasar de `MAX_TEXT_CHARS` caracteres
(5 MiB por defecto): la API lo valida con `422` sin llegar a llamar al servidor MCP.
El cuerpo JSON de `/api/v1/convert` y de los endpoints del servidor MCP-style tiene además
un tope de 12 bytes por carácter de `MAX_TEXT_CHARS` más 64 KiB (lo que ocupa el texto más
largo admitido con todos sus caracteres escapados): por encima, `413` sin leerlo entero.
Un cuerpo JSON con `NaN`/`Infinity` o con un escape `\uD800`–`\uDFFF` sin su pareja
(texto que no es Unicode válido) también recibe `422` (`json_invalid`), en la API y en el
servidor MCP-style, sin llegar a crear ningún fichero.

La conversión de Markdown a HTML y la generación de PDF se ejecutan en subprocesos con
plazo, `MARKDOWN_TIMEOUT_SECONDS` y `PDF_TIMEOUT_SECONDS` (10 s por defecto cada uno):
python-markdown es cuadrático con algunas entradas (miles de `[` sin cerrar tardan minutos
u horas), `fpdf2` supera el minuto de CPU con varios MiB de texto y un hilo no se puede
interrumpir. Si se agota el plazo la respuesta es `422` (y cualquier PDF a medio escribir
se borra); si los `MARKDOWN_MAX_WORKERS` subprocesos compartidos (uno por CPU por defecto)
siguen ocupados durante ese mismo plazo, `503` para reintentar más tarde.

Con el plazo por defecto caben en PDF, con margen, documentos de hasta 1 MiB de texto
corrido: `fpdf2` tarda unos 6 s por MiB, y bastante más si casi todo son líneas muy
cortas. Los mayores, que antes tardaban de 10 a 30 s, reciben `422` salvo que se suba
`PDF_TIMEOUT_SECONDS`. La API espera 30 s al servidor MCP: con un plazo de más de 15 s,
la espera de turno más la generación pueden pasar de ahí y la respuesta sería `502`.

El HTML convertido tampoco puede pasar de `MARKDOWN_MAX_HTML_CHARS` caracteres (por
defecto, el doble de `MAX_TEXT_CHARS`): Markdown repite entera cada definición allí donde
se usa (abreviaturas `*[x]: …`, enlaces por referencia `[x]: …`) y unos KB de entrada
llegaban a ser cientos de MB de salida. Se comprueba antes de construirla y la respuesta
es `422`, como con un texto demasiado largo.

Todos estos límites y plazos son variables de entorno, documentadas en `.env.example`. Con
Docker Compose llegan a los contenedores cuando están definidas en el entorno o en `.env`;
sin definir (o vacías) valen los valores por defecto.

Descarga:

```bash
DOWNLOAD_URL='/api/v1/download/ejemplo-convertido-<id>.pdf'  # sustituye por el download_url de tu respuesta
curl -L "http://localhost:8000${DOWNLOAD_URL}" -o ejemplo-convertido.pdf
```

---

## Probar directamente el servidor MCP-style

Listar tools:

```bash
curl -s http://localhost:8001/mcp/tools | jq .
```

Llamar a la tool:

```bash
curl -s -X POST http://localhost:8001/mcp/tools/call \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "convert_document",
    "arguments": {
      "text": "# Direct MCP Call\n\nContenido convertido directamente.",
      "format": "html",
      "filename": "direct-mcp"
    }
  }' | jq .
```

Endpoint JSON-RPC-like:

```bash
curl -s -X POST http://localhost:8001/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | jq .
```

### Servidor MCP oficial por stdio

`mcp_server/main.py` expone además la misma tool `convert_document` con el SDK oficial
(`FastMCP`) por stdio, para clientes MCP estándar (MCP Inspector, clientes de escritorio...).
El cliente lo arranca como subproceso desde la raíz del repositorio, con las dependencias
instaladas:

```bash
OUTPUT_DIR=./outputs python -m mcp_server.main
```

`OUTPUT_DIR` hace falta fuera de Docker: por defecto es `/app/outputs`, que solo existe en
el contenedor, y sin permisos para crearlo la tool responde con un error interno genérico.

---

## Tests

```bash
make test
```

O dentro del contenedor:

```bash
docker compose run --rm api pytest -q
```

---

## Cómo funciona el agente

El agente está en `agent/document_agent.py`.

Flujo interno:

1. Recibe `message`, `text`, `format` y `filename` desde la API.
2. Llama a `GET /mcp/tools` para descubrir tools disponibles.
3. Decide qué tool usar. En este MVP siempre selecciona `convert_document`.
4. Llama a `POST /mcp/tools/call` con argumentos estructurados.
5. Devuelve a la API el nombre del fichero generado, el formato, una previsualización si aplica y una traza simple.

Este MVP no depende de un LLM para mantener la ejecución reproducible en local. El punto de extensión natural es sustituir `decide_format()` por un planner con Hugging Face, llama.cpp, Ollama, LangGraph o cualquier runtime local.

---

## Limitaciones del MVP

- El endpoint de subida acepta únicamente texto UTF-8 (`.txt`, `.md`), con o sin BOM.
- La generación PDF usa fuentes core de FPDF, con el juego WinAnsi (cp1252): caben los acentos, la ñ, el euro, las comillas tipográficas, la raya o los puntos suspensivos; el resto de Unicode (CJK, emoji, flechas...) se reemplaza por `?` de forma segura.
- El servidor HTTP implementa un contrato MCP-style mínimo (JSON-RPC-like), suficiente para practicar discovery y tool calling; para clientes MCP oficiales está el transporte stdio (ver «Servidor MCP oficial por stdio»). SSE o Streamable HTTP se pueden añadir encima de la misma capa `shared/converter.py`.

---

## Comandos útiles

```bash
make up       # levantar todo
make down     # parar servicios
make logs     # ver logs
make sample   # conversión de ejemplo
make test     # tests
make clean    # limpiar outputs locales
```

---

## Siguiente evolución recomendada

- Añadir un cliente MCP oficial con `mcp` Python SDK.
- Añadir streaming MCP con SSE o Streamable HTTP.
- Añadir autenticación por API key.
- Añadir observabilidad con OpenTelemetry, Prometheus y Grafana.
- Añadir un planner LLM local para decidir formato y tool a partir de lenguaje natural sin campo `format` obligatorio.

### Conversión PDF de varias líneas

El conversor restablece el margen izquierdo después de cada línea o párrafo,
de modo que admite saltos de línea y documentos de varias páginas sin agotar
el ancho disponible. Se comprueba con `python -m pytest tests/test_converter.py`.

## Licencia

[MIT](LICENSE).
