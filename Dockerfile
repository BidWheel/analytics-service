FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /code

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN useradd --create-home appuser && chown -R appuser /code
USER appuser

EXPOSE 8000
# Migrations are NOT run here: apply them as a separate deploy step (`alembic upgrade head`),
# see the `migrate` service in docker-compose.yml and the README.
# Gunicorn settings (workers, timeout, ...) live in gunicorn.conf.py and can be set via env vars.
# Liveness only (no database): a database outage must not get healthy API containers restarted.
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health/live', timeout=2)" || exit 1
CMD ["gunicorn", "wsgi:app"]
