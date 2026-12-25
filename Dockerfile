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
CMD ["gunicorn", "-b", "0.0.0.0:8000", "wsgi:app"]
