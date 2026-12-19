.PHONY: install web lint test test-web demo experiments bench iac serve docker clean

PY ?= python3

install:            ## Python package with dev extras
	$(PY) -m pip install -e ".[dev]"

web:                ## rebuild the dashboard into src/medianimbus/static
	cd web && npm ci && npm run build

lint:
	ruff check src tests scripts
	cd web && npm run typecheck

test:
	pytest -q

test-web:
	cd web && npm test

demo:
	medianimbus demo --dir demo-run

experiments:
	medianimbus experiments --out demo-run/experiments

bench:              ## timings and charts into docs/ (needs the bench extra)
	$(PY) scripts/bench.py --out docs

iac:                ## static checks on the Terraform and the state machine (no AWS calls)
	$(PY) scripts/check_iac.py

serve:
	medianimbus serve

docker:
	docker compose up --build

clean:
	rm -rf demo-run bench-run .pytest_cache .ruff_cache
