FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# APP_MODULE = "<module>:<FastAPI app>". One worker only: contexts live in memory.
ENV APP_MODULE=server:app
CMD uvicorn $APP_MODULE --host 0.0.0.0 --port ${PORT:-8080} --workers 1
