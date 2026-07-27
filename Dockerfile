FROM python:3.11-slim AS builder

WORKDIR /app
# Only pyproject.toml is present at this point, so setuptools builds an empty
# package and the layer ends up holding just the resolved dependencies. The
# layer is then reused until pyproject.toml itself changes.
COPY pyproject.toml .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

FROM python:3.11-slim AS runtime

WORKDIR /app
COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY . .
RUN chmod +x /app/entrypoint.sh

EXPOSE 8000
# The entrypoint runs `alembic upgrade head`, then execs the CMD below.
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]

# --- test image -------------------------------------------------------------
# Same trick as the builder stage, but pulling in the [dev] extra so pytest and
# respx are available. Kept out of the runtime image so production carries no
# test tooling.
FROM python:3.11-slim AS dev-builder

WORKDIR /app
COPY pyproject.toml .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir ".[dev]"

FROM python:3.11-slim AS dev

WORKDIR /app
COPY --from=dev-builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=dev-builder /usr/local/bin /usr/local/bin
COPY . .
