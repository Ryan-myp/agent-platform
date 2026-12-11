PYTHON ?= .venv/bin/python
PYTEST := $(PYTHON) -m pytest
BROWSER_TESTS := tests/test_browser_e2e.py tests/test_browser_production_canvas.py tests/test_browser_storyboard_canvas.py

.PHONY: all check test e2e js-check lint serve serve-now test-watchdog

# 带自愈守护的开发服务：探活失败自动重启，干净环境规避沙箱能力过期。
serve:
	set -a && source .env && set +a && env -u PYTHONPATH $(PYTHON) tools/watchdog.py

# 直接前台启动（不带守护），用于调试。
serve-now:
	set -a && source .env && set +a && env -u PYTHONPATH $(PYTHON) -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

test-watchdog:
	$(PYTEST) -q tests/test_watchdog.py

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
