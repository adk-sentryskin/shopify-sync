# make verify      ruff -> invariants (via ratchet) -> unit tests -> DB tests if TEST_DB_DSN is set
# make verify-db   DB integration tests only (requires TEST_DB_DSN; throwaway Postgres+pgvector)

PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
LINT_DIR := .lint

.PHONY: verify ruff invariants ratchet test verify-db baseline

verify: ratchet test
	@if [ -n "$$TEST_DB_DSN" ]; then $(MAKE) --no-print-directory verify-db; \
	else echo "verify: TEST_DB_DSN not set - DB integration tests skipped"; fi

ruff:
	@mkdir -p $(LINT_DIR)
	$(PY) -m ruff check --output-format json --exit-zero app scripts tests > $(LINT_DIR)/ruff.json

invariants:
	@mkdir -p $(LINT_DIR)
	$(PY) scripts/lint_invariants.py --format json --exit-zero app scripts tests > $(LINT_DIR)/invariants.json

# Gates on ruff + invariants together: fails only if a (file, rule) count rose.
ratchet: ruff invariants
	$(PY) scripts/lint_ratchet.py --ruff-json $(LINT_DIR)/ruff.json --invariants-json $(LINT_DIR)/invariants.json

test:
	$(PY) -m pytest -m "not db" -q

verify-db:
	@test -n "$$TEST_DB_DSN" || { echo "verify-db: set TEST_DB_DSN to a throwaway Postgres+pgvector DSN"; exit 2; }
	$(PY) -m pytest -m db -q

# Tighten the baseline after paying down debt (counts may only go down).
baseline: ruff invariants
	$(PY) scripts/lint_ratchet.py --update --ruff-json $(LINT_DIR)/ruff.json --invariants-json $(LINT_DIR)/invariants.json
