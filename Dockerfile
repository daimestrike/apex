FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    APEX_STATIC_ROOT=/app/staticfiles APEX_MEDIA_ROOT=/app/media
WORKDIR /app

COPY requirements.txt requirements-prod.txt ./
RUN pip install -r requirements-prod.txt

COPY . .
# Статику собираем при сборке образа; секреты для этого не нужны.
RUN APEX_ENV=build python manage.py collectstatic --noinput \
 && useradd --system --home /app apex && mkdir -p /app/media && chown -R apex /app/media /app/staticfiles
USER apex

EXPOSE 8000
CMD ["gunicorn", "apex.wsgi:application", "--config", "deploy/gunicorn.conf.py"]
