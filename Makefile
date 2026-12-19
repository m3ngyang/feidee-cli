.PHONY: install test format lint build clean

install:
	pip install -e ".[dev]"

test:
	pytest tests/ -v

format:
	black .

lint:
	black --check .

build:
	rm -rf dist/
	python -m build
	twine check --strict dist/*

clean:
	find . -type d -name "__pycache__" -prune -exec rm -rf {} +
	find . -type d -name ".pytest_cache" -prune -exec rm -rf {} +
	rm -rf dist/ build/ src/*.egg-info
