"""
celery and boto3 are optional (extras ``celery`` and ``s3``).

These tests hide each package (``sys.modules[name] = None`` makes ``import``
raise ImportError) so they also run where the package is installed. The
core-only cell of docker-compose.test.yml additionally runs the whole suite
with neither package installed.
"""
import importlib
import os
import sys
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.core.files import File
from django.test.utils import override_settings
from raster import tasks
from raster.models import RasterLayer
from tests.raster_testcase import RasterTestCase


@override_settings(RASTER_TILESIZE=100, RASTER_USE_CELERY=False)
class WithoutCeleryTests(RasterTestCase):

    def setUp(self):
        super().setUp()
        with mock.patch.dict(sys.modules, {'celery': None}):
            importlib.reload(tasks)
        # Put the real module back (with celery, where installed).
        self.addCleanup(importlib.reload, tasks)

    def new_layer(self):
        rasterfile = File(open(os.path.join(self.pwd, 'raster.tif.zip'), 'rb'), name='raster.tif.zip')
        self.addCleanup(rasterfile.close)
        with self.settings(MEDIA_ROOT=self.media_root):
            return RasterLayer.objects.create(name='No celery', datatype='ca', rasterfile=rasterfile)

    def test_tasks_module_imports_without_celery(self):
        self.assertIsNone(tasks.group)
        self.assertTrue(callable(tasks.parse))

    def test_synchronous_parse_without_celery(self):
        layer = self.new_layer()
        layer.parsestatus.refresh_from_db()
        self.assertEqual(layer.parsestatus.status, layer.parsestatus.FINISHED)
        self.assertEqual(layer.rastertile_set.count(), 9 + 4 + 6 * 1)
        self.assertEqual(layer.rastertile_set.filter(tilez=12).count(), 9)

    def test_celery_setting_without_celery_raises_clear_error(self):
        layer = RasterLayer.objects.get(id=self.rasterlayer.id)
        with self.settings(RASTER_USE_CELERY=True):
            with self.assertRaisesMessage(ImproperlyConfigured, 'pip install "django-raster4[celery]"'):
                tasks.parse(layer.id)


@override_settings(RASTER_TILESIZE=100, RASTER_USE_CELERY=False)
class WithoutBoto3Tests(RasterTestCase):

    def test_s3_source_url_without_boto3_raises_clear_error(self):
        layer = RasterLayer.objects.get(id=self.rasterlayer.id)
        layer.source_url = 's3://rasterbucket/rasters/raster.tif.zip'
        with mock.patch.dict(sys.modules, {'boto3': None}):
            with self.assertRaisesMessage(ImproperlyConfigured, 'pip install "django-raster4[s3]"'):
                layer.save()
        layer.parsestatus.refresh_from_db()
        self.assertEqual(layer.parsestatus.status, layer.parsestatus.FAILED)
        self.assertIn('django-raster4[s3]', layer.parsestatus.log)

    def test_http_and_file_sources_do_not_need_boto3(self):
        layer = RasterLayer.objects.get(id=self.rasterlayer.id)
        layer.rastertile_set.all().delete()
        layer.source_url = 'file://' + os.path.join(self.pwd, 'raster.tif.zip')
        with mock.patch.dict(sys.modules, {'boto3': None}):
            with self.settings(MEDIA_ROOT=self.media_root):
                layer.save()
        self.assertEqual(layer.rastertile_set.count(), 9 + 4 + 6 * 1)
