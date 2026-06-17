FROM python:3.13.2-slim

# Set working directory
WORKDIR /app

# Set non-sensitive environment variables
ARG APP_ENV=production
ARG POSTGRES_URL

ENV PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=on \
    PIP_DEFAULT_TIMEOUT=100 \
    UVICORN_WORKERS=4

# Install system dependencies

# Install system dependencies for psycopg/Postgres
RUN apt-get update && apt-get install -y \
    build-essential \
    binutils \
    curl \
    gdal-bin \
    libgdal-dev \
    libproj-dev \
    libexpat1 \
    proj-data \
    proj-bin \
    libgeos-dev \
    libpq-dev gcc \
    libspatialindex-dev \
    python3-rtree \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --upgrade pip \
    && pip install uv \
    && rm -rf /var/lib/apt/lists/*
# Install Python dependencies

# Copy only pyproject.toml and regenerate lockfile for Python 3.13
COPY pyproject.toml ./
RUN uv lock && uv sync

# Pre-bake DuckDB extensions so runtime never needs outbound installs.
RUN .venv/bin/python -c "\
import duckdb, os; \
ext_dir = '/opt/duckdb_extensions'; \
os.makedirs(ext_dir, exist_ok=True); \
con = duckdb.connect(':memory:'); \
con.execute(f\"SET extension_directory = '{ext_dir}';\"); \
con.execute('INSTALL spatial;'); \
con.execute('INSTALL cache_httpfs FROM community;'); \
con.close(); \
print('DuckDB extensions baked OK') \
"

# Copy the application
COPY . .

# Ensure entrypoint script is executable
RUN chmod +x /app/scripts/bootstrap/entrypoint.sh

# Create log directory

# Default port
EXPOSE 8000

# Command to run the application
# CMD ["tail", "-f", "/dev/null"]
ENTRYPOINT ["/bin/sh", "/app/scripts/bootstrap/entrypoint.sh"]
CMD ["/bin/sh", "-c", "/app/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${UVICORN_WORKERS:-4}"]
