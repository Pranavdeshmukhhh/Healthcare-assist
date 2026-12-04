# Family Clinic Memory Assistant — developer Makefile
#
# Usage:
#   make setup    install all dependencies
#   make run      start the dev server with outbox worker enabled (API keys required)
#   make demo     start in DEMO_MODE with outbox worker enabled (zero API keys needed)
#   make worker   run standalone outbox worker loop
#   make seed     seed 3 realistic demo patient histories into Hindsight
#   make test     run the full pytest suite (always uses DEMO_MODE)
#   make lint     ruff + mypy + bandit
#   make bench    run clinical safety & memory benchmark suite
#   make clean    remove __pycache__ and .pyc files

.PHONY: setup migrate run demo worker seed test lint verify-audit bench clean

setup:
	pip install -r requirements.txt
	pip install pytest pytest-asyncio pytest-cov ruff mypy bandit

migrate:
	alembic upgrade head

run:
	alembic upgrade head
	OUTBOX_WORKER_ENABLED=true uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

demo:
	DEMO_MODE=true alembic upgrade head
	DEMO_MODE=true OUTBOX_WORKER_ENABLED=true uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

worker:
	python -c "import asyncio; from app.workers.outbox_worker import OutboxWorker; asyncio.run(OutboxWorker().run_forever())"

seed:
	python scripts/seed_demo.py

test:
	DEMO_MODE=true pytest tests/ -v --tb=short

lint:
	ruff check app tests benchmarks migrations scripts
	mypy app --ignore-missing-imports
	bandit -r app -ll

verify-audit:
	python scripts/verify_audit.py

bench:
	DEMO_MODE=true python benchmarks/eval_clinical.py --verify

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -name "*.pyc" -delete 2>/dev/null || true

