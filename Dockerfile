FROM python:3.14-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml .
COPY src src
RUN pip install --no-cache-dir --no-deps .
# The base image omits bytecode for the standard library, so Python would compile it at every start.
RUN python -m compileall -qq /usr/local/lib/python3.14 || true
# List the files startup needs, so it can read them in parallel. See startup.py.
RUN python -m mcp_google_health.startup record
USER nobody
CMD ["python", "-m", "mcp_google_health.startup"]
