"""Тестовая база создаётся миграциями, а data-миграция 0004 справочника кладёт фото кузовов в MEDIA_ROOT.

Пакет импортируется раньше, чем создаётся тестовая база, поэтому подменяем MEDIA_ROOT здесь: иначе каждый
прогон тестов оставлял бы копии фото в настоящей папке media/.
"""
import atexit
import shutil
import tempfile

from django.conf import settings

settings.MEDIA_ROOT = tempfile.mkdtemp(prefix="apex-test-media-")
atexit.register(shutil.rmtree, settings.MEDIA_ROOT, ignore_errors=True)
