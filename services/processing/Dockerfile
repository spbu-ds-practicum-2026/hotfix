FROM python:3.12-slim

WORKDIR /app

COPY services/processing/requirements.txt /app/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --default-timeout=300 --retries=10 -r /app/requirements.txt

COPY services/processing/src /app/services/processing/src
COPY services/processing/examples /app/services/processing/examples
COPY services/storage/src /app/services/storage/src
COPY services/domain/src /app/services/domain/src

ENV PYTHONPATH=/app/services/processing/src:/app/services/storage/src:/app/services/domain/src

CMD ["python", "/app/services/processing/src/main.py"]