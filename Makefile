PYTHON ?= .venv/bin/python
PYTEST := $(PYTHON) -m pytest
BROWSER_TESTS := tests/test_browser_e2e.py tests/test_browser_production_canvas.py tests/test_browser_storyboard_canvas.py

.PHONY: all check test e2e js-check lint

all: check e2e

check: test lint js-check

test:
	$(PYTEST) -q --ignore=tests/test_browser_e2e.py --ignore=tests/test_browser_production_canvas.py --ignore=tests/test_browser_storyboard_canvas.py

e2e:
	$(PYTEST) -q $(BROWSER_TESTS)

js-check:
	node --check app/static/app.js

lint:
	ruff check app tests --select F821
