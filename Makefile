UV = uv run --locked --project kindle-brief --group checks

.PHONY: check lint e2e pr
check: lint e2e

lint:
	sh -n setup
	sh -n run
	$(UV) ruff check app.py kindle-brief/brief tests scripts

# Run the same browser, conversion and delivery path here and on GitHub.
e2e:
	./setup
	$(UV) python -m unittest discover -s tests -v

pr:
	python3 scripts/submit.py
