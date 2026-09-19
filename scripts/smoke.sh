#!/usr/bin/env bash
set -euo pipefail

curl -s http://localhost:8001/health
printf '\n'
curl -s http://localhost:8000/health
printf '\n'

curl -s -X POST http://localhost:8000/api/v1/convert \
  -H 'Content-Type: application/json' \
  -d '{"message":"Convierte este texto a HTML","text":"# Hola MCP\n\nDocumento de prueba.","format":"html","filename":"hola-mcp"}'
printf '\n'
