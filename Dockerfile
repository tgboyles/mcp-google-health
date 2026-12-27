FROM python:3.14-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml .
COPY src src
RUN pip install --no-cache-dir --no-deps .
USER nobody
CMD ["mcp-google-health"]
