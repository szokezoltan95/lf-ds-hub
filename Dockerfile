FROM node:22-alpine AS frontend
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-trixie
WORKDIR /app
COPY requirements.txt .
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-17 age fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 hub \
    && install -d -o hub -g hub -m 0700 /var/lib/hub-archive
COPY app.py archive_service.py push_service.py permissions.py schema.sql equipment_schema.sql permissions_schema.sql default_drills.json ./
COPY --from=frontend /build/dist ./dist
USER hub
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
