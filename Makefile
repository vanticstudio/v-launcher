VENV ?= .venv
PY ?= python3

.PHONY: dev lint test venv clean

venv:
	$(PY) -m venv $(VENV)
	$(VENV)/bin/pip install --upgrade pip
	$(VENV)/bin/pip install -r requirements.txt
	$(VENV)/bin/pip install ruff pytest

dev:
	VLAUNCH_DEV=1 $(VENV)/bin/uvicorn app.web:app --reload --host 0.0.0.0 --port 7777

lint:
	$(VENV)/bin/ruff check app tests
	shellcheck install.sh uninstall.sh bin/*.sh

test:
	VLAUNCH_DEV=1 $(VENV)/bin/pytest

clean:
	rm -rf .pytest_cache .ruff_cache .run
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
