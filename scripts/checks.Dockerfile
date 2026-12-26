FROM ghcr.io/astral-sh/uv:0.12.19-python3.12-trixie-slim@sha256:10b94fe3550b7a96e3982860bb82cdefba6300264a7a40bb9334acf21a450974
COPY --from=golang:1.24.5-bookworm@sha256:ef8c5c733079ac219c77edab604c425d748c740d8699530ea6aced9de79aea40 /usr/local/go /usr/local/go
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential calibre chromium fonts-liberation openssh-client git \
    && rm -rf /var/lib/apt/lists/*
ENV PATH="/usr/local/go/bin:${PATH}" GOPROXY=off EBOOK_CONVERT=/usr/bin/ebook-convert CHROME_PATH=/usr/bin/chromium QT_QPA_PLATFORM=offscreen SUITE_ISOLATED=1
WORKDIR /suite
COPY kindle-brief/pyproject.toml kindle-brief/uv.lock kindle-brief/
RUN mkdir kindle-brief/brief && touch kindle-brief/brief/__init__.py && \
    uv sync --locked --project kindle-brief --group checks && \
    rm -rf kindle-brief/brief
ENV UV_OFFLINE=1
CMD ["sh", "-ec", "tar -xf - && make check"]
