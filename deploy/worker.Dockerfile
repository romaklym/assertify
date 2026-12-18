# Assertify disposable cloud browser: one machine per session, started by the relay through the
# Fly Machines API and destroyed when `assertify worker` exits. No ports, no volume.
FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable && rm -rf /root/.cache
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    ASSERTIFY_BROWSER=chromium ASSERTIFY_NO_AUTO_INSTALL=1
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/* /root/.cache
RUN useradd -r -m -u 10001 assertify
USER assertify
CMD ["assertify", "worker"]
