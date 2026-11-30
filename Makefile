PYTEST_XDIST_WORKERS ?= 4

.PHONY: mt tpg rebuild run test

mt:
	./build_libs.sh mt

tpg:
	./build_libs.sh tpg

rebuild: mt tpg

run:
	uv run main.py

test:
	uv run pytest -n $(PYTEST_XDIST_WORKERS)
