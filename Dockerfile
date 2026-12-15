FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY core/ ./core/
COPY server/ ./server/
COPY scripts/ ./scripts/

ENV DATA_DIR=/app/data \
    PYTHONUNBUFFERED=1

EXPOSE 8012

CMD ["uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "8012", "--proxy-headers"]
