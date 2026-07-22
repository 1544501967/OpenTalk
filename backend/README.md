# OpenTalk backend

FastAPI + asyncio backend for OpenTalk.

## Install

```bash
cd backend
pip install -e ".[dev]"
```

## Run

```bash
cp .env.example .env   # then fill OPENAI_API_KEY
uvicorn app.main:app --reload
```

Health check: <http://localhost:8000/health>

## Test

```bash
pytest tests/
```
