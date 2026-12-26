UV = uv run --locked --project kindle-brief --group checks

.PHONY: check lint e2e
check: lint e2e

lint:
	sh -n setup
	sh -n run
	$(UV) ruff check app.py glossary kindle-brief/brief tests scripts
	cd ops && go vet ./...

e2e:
	@if [ -z "$$EBOOK_CONVERT" ]; then ./setup; fi
	$(UV) python -m unittest discover -s tests -v
	cd ops && go test -race -v ./...
