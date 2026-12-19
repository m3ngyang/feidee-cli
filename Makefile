.PHONY: install test format lint clean

install:
	pip install -e ".[dev]"

test:
	pytest tests/ -v

format:
	black .

lint:
	black --check .

clean:
	find . -type d -name "__pycache__" -prune -exec rm -rf {} +
	find . -type d -name ".pytest_cache" -prune -exec rm -rf {} +
