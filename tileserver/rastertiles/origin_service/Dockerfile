ARG TITILER_BASE_IMAGE=ghcr.io/developmentseed/titiler:latest
FROM ${TITILER_BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PORT=8080 \
    WEB_CONCURRENCY=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8080
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port 8080 --workers ${WEB_CONCURRENCY:-1}"]
