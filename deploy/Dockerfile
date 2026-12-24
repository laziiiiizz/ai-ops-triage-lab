FROM python:3.13-alpine@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e
RUN pip install --no-cache-dir uv==0.10.7
WORKDIR /app
COPY pyproject.toml uv.lock README.md .python-version ./
COPY src src
COPY data data
RUN uv sync --locked --no-dev --python-preference only-system \
  && adduser -D -u 10001 triage \
  && install -d -o triage /state
USER triage
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "triage.web", "--db", "/state/web.db", "--model", "stub"]
