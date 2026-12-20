"""
raster's RasterLayer save receivers act for subclasses too (multi-table and
proxy), and a project that still connects its own copies of them
(tests.nginxapp.CopiesLayer, verbatim from django-nginx) gets each parse and
each reset once, not twice.

These tests use only tests.nginxapp, whose models also load with older
versions of the package.
"""
import importlib.util
import os
import shutil
import tempfile
from unittest import mock, skipUnless

from django.core.files import File
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import override_settings
from raster import tasks
from raster.models import RasterLayer, RasterLayerMetadata, RasterLayerParseStatus, RasterLayerReprojected, RasterTile
from tests.nginxapp.models import CopiesLayer, PlainSubclassLayer, ProxyLayer

HAS_CELERY = importlib.util.find_spec('celery') is not None
ALL_TILES = 9 + 4 + 6 * 1
STARTED = 'Started parsing raster.'


@override_settings(RASTER_TILESIZE=100)
class SubclassSignalTestCase(TransactionTestCase):

    def setUp(self):
        self.pwd = os.path.dirname(os.path.abspath(__file__))
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root)

    def create(self, model, **kwargs):
        rasterfile = File(open(os.path.join(self.pwd, 'raster.tif.zip'), 'rb'), name='raster.tif.zip')
        self.addCleanup(rasterfile.close)
        with self.settings(MEDIA_ROOT=self.media_root):
            return model.objects.create(name='Subclass', datatype='ca', rasterfile=rasterfile, **kwargs)

    def status(self, layer):
        return RasterLayerParseStatus.objects.get(rasterlayer_id=layer.pk)

    def assertParsedOnce(self, layer):
        status = self.status(layer)
        self.assertEqual(status.status, status.FINISHED, status.log)
        self.assertEqual(status.log.count(STARTED), 1, status.log)
        self.assertEqual(RasterTile.objects.filter(rasterlayer_id=layer.pk).count(), ALL_TILES)


class SubclassWithoutOwnReceiversTests(SubclassSignalTestCase):

    def test_multi_table_subclass_is_parsed_once(self):
        self.assertParsedOnce(self.create(PlainSubclassLayer))

    def test_proxy_subclass_is_parsed_once(self):
        self.assertParsedOnce(self.create(ProxyLayer))

    def test_data_change_on_subclass_reparses(self):
        layer = self.create(PlainSubclassLayer)
        layer = PlainSubclassLayer.objects.get(pk=layer.pk)
        layer.nodata = 200
        with self.settings(MEDIA_ROOT=self.media_root):
            layer.save()
        self.assertParsedOnce(layer)  # the reset emptied the log
        tile = RasterTile.objects.filter(rasterlayer_id=layer.pk).first()
        self.assertEqual(tile.rast.bands[0].nodata_value, 200)

    def test_setting_off_restores_the_old_behaviour(self):
        with self.settings(RASTER_SUBCLASS_SIGNALS=False):
            layer = self.create(PlainSubclassLayer)
            base_layer = self.create(RasterLayer)
        self.assertFalse(RasterLayerParseStatus.objects.filter(rasterlayer_id=layer.pk).exists())
        self.assertFalse(RasterTile.objects.filter(rasterlayer_id=layer.pk).exists())
        # RasterLayer itself is always parsed.
        self.assertParsedOnce(base_layer)


class SubclassWithCopiedReceiversTests(SubclassSignalTestCase):

    def test_parsed_once(self):
        self.assertParsedOnce(self.create(CopiesLayer))

    def test_data_change_resets_and_reparses_once(self):
        layer = self.create(CopiesLayer)
        reprojected = RasterLayerReprojected.objects.get(rasterlayer_id=layer.pk)
        self.assertIn('rasters/reprojected/', reprojected.rasterfile.name)

        layer = CopiesLayer.objects.get(pk=layer.pk)
        # Load the cached relation, as an admin form or the receivers' own
        # hasattr() does: a second instance.reprojected.delete() on it fails.
        self.assertEqual(layer.reprojected.pk, reprojected.pk)
        layer.nodata = 200
        with self.settings(MEDIA_ROOT=self.media_root):
            layer.save()

        self.assertParsedOnce(layer)
        tile = RasterTile.objects.filter(rasterlayer_id=layer.pk).first()
        self.assertEqual(tile.rast.bands[0].nodata_value, 200)
        # The old copy is gone; the re-parse stored a new one.
        new = RasterLayerReprojected.objects.get(rasterlayer_id=layer.pk)
        self.assertNotEqual(new.pk, reprojected.pk)

    def test_delete(self):
        layer = self.create(CopiesLayer)
        pk = layer.pk
        layer.delete()
        self.assertFalse(RasterLayer.objects.filter(pk=pk).exists())
        self.assertFalse(RasterLayerMetadata.objects.filter(rasterlayer_id=pk).exists())
        self.assertFalse(RasterLayerParseStatus.objects.filter(rasterlayer_id=pk).exists())
        self.assertFalse(RasterTile.objects.filter(rasterlayer_id=pk).exists())


@skipUnless(HAS_CELERY, 'celery (the "celery" extra) is not installed')
@override_settings(RASTER_USE_CELERY=True, RASTER_PARSE_SINGLE_TASK=True)
class QueuedParseTests(SubclassSignalTestCase):
    """With a real (non-eager) worker the queued parse has not run yet."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(tasks.all_in_one, 'delay')
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def test_subclass_with_copied_receivers_is_queued_once(self):
        layer = self.create(CopiesLayer)
        self.assertEqual(self.delay.call_count, 1)
        status = self.status(layer)
        self.assertEqual(status.status, status.UNPARSED)
        self.assertEqual(status.log.count(tasks.QUEUED_SINGLE_TASK_MESSAGE), 1)

    def test_subclass_without_own_receivers_is_queued_once(self):
        self.create(PlainSubclassLayer)
        self.assertEqual(self.delay.call_count, 1)

    def test_direct_parse_of_a_queued_layer_needs_force(self):
        layer = self.create(PlainSubclassLayer)
        tasks.parse(layer.pk)
        self.assertEqual(self.delay.call_count, 1)
        tasks.parse(layer.pk, force=True)
        self.assertEqual(self.delay.call_count, 2)

    def test_a_reset_layer_is_queued_again(self):
        layer = self.create(PlainSubclassLayer)
        layer = PlainSubclassLayer.objects.get(pk=layer.pk)
        layer.nodata = 200
        with self.settings(MEDIA_ROOT=self.media_root):
            layer.save()
        self.assertEqual(self.delay.call_count, 2)


class ParseIsQueuedTests(SimpleTestCase):

    def status(self, status, log):
        return RasterLayerParseStatus(status=status, log=log)

    def test_parse_is_queued(self):
        unparsed = RasterLayerParseStatus.UNPARSED
        for message in (tasks.QUEUED_MESSAGE, tasks.QUEUED_SINGLE_TASK_MESSAGE):
            queued = '[2026-12-19 10:00:00] Started parsing raster.\n[2026-12-19 10:00:00] ' + message
            self.assertTrue(tasks.parse_is_queued(self.status(unparsed, queued)))
            # A worker started (it logged a line), or the parse ended.
            self.assertFalse(tasks.parse_is_queued(
                self.status(unparsed, queued + '\n[2026-12-19 10:00:01] Clearing all existing tiles.')))
            self.assertFalse(tasks.parse_is_queued(self.status(RasterLayerParseStatus.FINISHED, queued)))
        self.assertFalse(tasks.parse_is_queued(self.status(unparsed, '')))
        self.assertFalse(tasks.parse_is_queued(self.status(unparsed, '[2026-12-19 10:00:00] Started parsing raster.')))
