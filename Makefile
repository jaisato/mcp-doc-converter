.PHONY: build up down logs test health sample clean

build:
	docker compose build

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f

health:
	curl -s http://localhost:8001/health | jq . || true
	curl -s http://localhost:8000/health | jq . || true

test:
	docker compose run --rm api pytest -q

sample:
	curl -s -X POST http://localhost:8000/api/v1/convert \
	  -H 'Content-Type: application/json' \
	  -d '{"message":"Convierte este texto a PDF","text":"# Demo MCP\n\nEste documento se ha convertido usando un agente que llama a un servidor MCP.","format":"pdf"}' | jq .

clean:
	rm -rf outputs/* .pytest_cache **/__pycache__
