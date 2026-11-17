FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend/
COPY static/ ./static/
COPY api/ ./api/

RUN mkdir -p /app/data

EXPOSE 8091

CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8091"]
