"""Gunicorn: число процессов по ядрам, таймауты под загрузку фото и импорт CSV в CRM."""
import multiprocessing
import os

bind = "0.0.0.0:8000"
workers = int(os.environ.get("APEX_WEB_WORKERS", multiprocessing.cpu_count() * 2 + 1))
threads = 2
timeout = 60
graceful_timeout = 30
max_requests = 1000  # перезапуск процесса после N запросов — защита от утечек памяти
max_requests_jitter = 100
accesslog = "-"
errorlog = "-"
forwarded_allow_ips = "*"  # заголовки X-Forwarded-* приходят только от Caddy внутри docker-сети
