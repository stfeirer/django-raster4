"""
raster's RasterLayer save receivers act for subclasses too (multi-table and
proxy), and a project that still connects its own copies of them
(tests.nginxapp.CopiesLayer, verbatim from django-nginx) gets each parse and
each reset once, not twice.

These tests use only tests.nginxapp, whose models also load with older
versions of the package.
"""
import datetime
import importlib.util
import os
import shutil
import tempfile
from unittest import mock, skipUnless

from django.core.files import File
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import override_settings
from raster import models as raster_models
from raster import tasks
from raster.exceptions import RasterException
from raster.models import RasterLayer, RasterLayerMetadata, RasterLayerParseStatus, RasterLayerReprojected, RasterTile
from raster.tiles.parser import RasterLayerParser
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

    def test_data_change_on_subclass_without_parse_status(self):
        # Review F5: a row saved while the receivers ignored it (setting off,
        # bulk_create, a crash before post_save) has no parse status; a later
        # data change must not fail in pre_save.
        with self.settings(RASTER_SUBCLASS_SIGNALS=False):
            layer = self.create(PlainSubclassLayer)
        layer = PlainSubclassLayer.objects.get(pk=layer.pk)
        layer.nodata = 200
        with self.settings(MEDIA_ROOT=self.media_root):
            layer.save()
        self.assertParsedOnce(layer)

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
        # The test settings run celery eagerly; these tests stand for a
        # broker and a worker, where sending a task only publishes it.
        patcher = mock.patch.object(tasks, '_tasks_run_eagerly', return_value=False)
        patcher.start()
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

    @staticmethod
    def worker_starts(rasterlayer_id, zoom_range):
        # A worker picks the task up and logs its first step; the status
        # stays UNPARSED until it reprojects or tiles.
        RasterLayerParser(rasterlayer_id).log('Clearing all existing tiles.')

    def test_a_started_worker_is_not_queued_again(self):
        # Review F3: a save (or a project's copy of the receiver) while a
        # worker runs must not queue a second parse of the layer.
        self.delay.side_effect = self.worker_starts
        self.create(CopiesLayer)
        copies = self.delay.call_count
        layer = self.create(PlainSubclassLayer)
        with self.settings(MEDIA_ROOT=self.media_root):
            PlainSubclassLayer.objects.get(pk=layer.pk).save()
        resave = self.delay.call_count - copies
        tasks.parse(layer.pk)
        lost = self.delay.call_count - copies - resave
        self.assertEqual((copies, resave, lost), (1, 1, 0))
        tasks.parse(layer.pk, force=True)
        self.assertEqual(self.delay.call_count, 3)

    def test_skipped_requeue_is_logged_with_the_way_out(self):
        # Review F4: a re-save of a layer whose queued parse never ran does
        # not queue it again; the log says how to. (Review R2-4: the warning
        # is for a parse queued longer than QUEUED_WARN_AFTER ago.)
        layer = self.create(RasterLayer)
        with mock.patch.object(tasks, 'QUEUED_WARN_AFTER', datetime.timedelta(0)), \
                self.assertLogs('raster.tasks', level='WARNING') as logs:
            with self.settings(MEDIA_ROOT=self.media_root):
                RasterLayer.objects.get(pk=layer.pk).save()
        resave = self.delay.call_count
        layer = RasterLayer.objects.get(pk=layer.pk)
        layer.parsestatus.reset()
        with self.settings(MEDIA_ROOT=self.media_root):
            layer.save()
        self.assertEqual((resave, self.delay.call_count), (1, 2))
        self.assertIn('Reparse', logs.output[0])
        self.assertIn('force=True', logs.output[0])

    def test_tasks_are_sent_after_commit(self):
        # Review F4: queued inside a transaction (an admin save), the task
        # must not reach a worker before the layer row is committed.
        with transaction.atomic():
            layer = self.create(PlainSubclassLayer)
            self.assertEqual(self.delay.call_count, 0)
        self.assertEqual(self.delay.call_count, 1)
        self.assertIn(tasks.QUEUED_SINGLE_TASK_MESSAGE, self.status(layer).log)

    def test_no_task_after_rollback(self):
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.create(PlainSubclassLayer)
                raise RuntimeError('rolled back')
        self.assertEqual(self.delay.call_count, 0)

    def test_fresh_queue_is_skipped_without_a_warning(self):
        # Review R2-4: a project's copy of the post_save receiver asks for
        # the parse raster's receiver has just queued; that is not a lost task.
        with self.assertLogs('raster.tasks', level='INFO') as logs:
            self.create(CopiesLayer)
        self.assertEqual(self.delay.call_count, 1)
        self.assertEqual([record.levelname for record in logs.records], ['INFO'])
        self.assertIn('not queueing another', logs.output[0])

    def test_send_failure_at_commit_marks_the_layer_failed(self):
        # Review R2-1: a broker error when the tasks are sent after commit
        # must not leave the layer queued for ever (the queued line blocks a
        # re-queue), nor stop the tasks of other layers in the same commit.
        self.delay.side_effect = [OSError('broker down'), None]
        error = None
        try:
            with transaction.atomic():
                first = self.create(PlainSubclassLayer)
                second = self.create(PlainSubclassLayer)
        except OSError as exc:
            error = str(exc)
        with self.settings(MEDIA_ROOT=self.media_root):
            PlainSubclassLayer.objects.get(pk=second.pk).save()
        status_first, status_second = self.status(first), self.status(second)
        self.assertEqual(
            (error, self.delay.call_count, status_first.get_status_display(), status_second.get_status_display(),
             tasks.parse_is_queued(status_first), tasks.parse_is_queued(status_second)),
            (None, 2, 'Failed parsing', 'Layer not yet parsed', False, True),
        )
        self.assertIn('Could not send the parse task', status_first.log)
        self.assertIn('broker down', status_first.log)


@skipUnless(HAS_CELERY, 'celery (the "celery" extra) is not installed')
@override_settings(RASTER_USE_CELERY=True)
class EagerParseErrorTests(SubclassSignalTestCase):
    """The test settings run celery eagerly: sending a task runs the parse."""

    def test_parse_error_propagates_and_is_not_a_send_failure(self):
        self.assertTrue(tasks._tasks_run_eagerly())
        with self.assertRaisesMessage(RasterException, 'Failed to compute max zoom'):
            self.create(PlainSubclassLayer, srid=4326)
        status = RasterLayerParseStatus.objects.get(rasterlayer__name='Subclass')
        self.assertEqual(status.status, status.FAILED)
        self.assertNotIn('Could not send the parse task', status.log)


@skipUnless(HAS_CELERY, 'celery (the "celery" extra) is not installed')
@override_settings(RASTER_USE_CELERY=True, RASTER_PARSE_SINGLE_TASK=False)
class QueuedChainParseTests(SubclassSignalTestCase):

    def test_chain_is_sent_after_commit_and_once(self):
        # The chain is clear_tiles.si(...) | ... | send_success_signal.si(...);
        # a mock that returns itself from `|` stands in for the whole chain.
        chain = mock.MagicMock()
        chain.__or__.return_value = chain
        with mock.patch.object(tasks.clear_tiles, 'si', return_value=chain):
            with transaction.atomic():
                layer = self.create(CopiesLayer)
                self.assertEqual(chain.apply_async.call_count, 0)
            self.assertEqual(chain.apply_async.call_count, 1)
            with self.settings(MEDIA_ROOT=self.media_root):
                CopiesLayer.objects.get(pk=layer.pk).save()
            self.assertEqual(chain.apply_async.call_count, 1)
        self.assertEqual(self.status(layer).log.count(tasks.QUEUED_MESSAGE), 1)


@skipUnless(HAS_CELERY, 'celery (the "celery" extra) is not installed')
@override_settings(RASTER_USE_CELERY=True, RASTER_PARSE_SINGLE_TASK=True, RASTER_TILESIZE=100)
class QueuedParseInTestCaseTests(TestCase):
    """A TestCase never commits: run the queued tasks with captureOnCommitCallbacks."""

    def test_capture_on_commit_callbacks(self):
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root)
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'raster.tif.zip')
        with mock.patch.object(tasks.all_in_one, 'delay') as delay:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                with open(path, 'rb') as source, self.settings(MEDIA_ROOT=media_root):
                    RasterLayer.objects.create(name='queued', rasterfile=File(source, name='raster.tif.zip'))
                self.assertEqual(delay.call_count, 0)
        self.assertEqual((len(callbacks), delay.call_count), (1, 1))


class DisconnectTests(SubclassSignalTestCase):
    """Review F8: the documented ways to switch the receivers off."""

    def setUp(self):
        super().setUp()
        # Restore the receiver lists as they were (review R2-5): connecting
        # the receivers again would append them after the project copies in
        # tests.nginxapp, so later tests would run the copies first.
        for signal in (pre_save, post_save):
            self.addCleanup(self.restore_receivers, signal, list(signal.receivers))

    @staticmethod
    def restore_receivers(signal, receivers):
        with signal.lock:
            signal.receivers = receivers
            signal.sender_receivers_cache.clear()

    def disconnect(self, signal, receiver, **kwargs):
        self.assertTrue(signal.disconnect(receiver, **kwargs))

    def test_old_style_disconnect_for_raster_layer(self):
        self.disconnect(post_save, raster_models.parse_raster_layer_if_status_is_unparsed, sender=RasterLayer)
        self.disconnect(pre_save, raster_models.reset_parse_log_if_data_changed, sender=RasterLayer)
        layer = self.create(RasterLayer)
        self.assertFalse(RasterLayerParseStatus.objects.filter(rasterlayer_id=layer.pk).exists())
        # Subclasses have their own receivers and are still parsed once.
        self.assertParsedOnce(self.create(PlainSubclassLayer))

    def test_disconnect_subclass_receivers_by_dispatch_uid(self):
        for signal, uid in ((pre_save, raster_models.SUBCLASS_PRE_SAVE_UID),
                            (post_save, raster_models.SUBCLASS_POST_SAVE_UID)):
            self.disconnect(signal, None, dispatch_uid=uid)
        layer = self.create(PlainSubclassLayer)
        self.assertFalse(RasterLayerParseStatus.objects.filter(rasterlayer_id=layer.pk).exists())
        self.assertParsedOnce(self.create(RasterLayer))

    def test_raster_layer_is_parsed_once(self):
        self.assertParsedOnce(self.create(RasterLayer))


class ZzReceiverOrderTests(SimpleTestCase):
    """
    Review R2-5: raster's receivers run before a project's copies.

    Named to sort after DisconnectTests (same runner group, same module), so a
    test that reconnects receivers at the end of the list makes this fail.
    """

    def test_raster_receivers_run_before_the_copies(self):
        for signal, ours, copy in ((post_save, 'parse_subclass_layer_if_status_is_unparsed',
                                    'custom_rasterlayer_postsave'),
                                   (pre_save, 'reset_parse_log_if_subclass_data_changed',
                                    'custom_rasterlayer_presave')):
            live = signal._live_receivers(CopiesLayer)
            if isinstance(live, tuple) and len(live) == 2:  # Django >= 5.0: (sync, async)
                live = list(live[0]) + list(live[1])
            names = [receiver.__name__ for receiver in live]
            self.assertLess(names.index(ours), names.index(copy), names)


class ParseIsQueuedTests(SimpleTestCase):

    def status(self, status, log):
        return RasterLayerParseStatus(status=status, log=log)

    def test_parse_is_queued(self):
        unparsed = RasterLayerParseStatus.UNPARSED
        for message in (tasks.QUEUED_MESSAGE, tasks.QUEUED_SINGLE_TASK_MESSAGE):
            queued = '[2026-12-19 10:00:00] Started parsing raster.\n[2026-12-19 10:00:00] ' + message
            self.assertTrue(tasks.parse_is_queued(self.status(unparsed, queued)))
            # A worker started (it logged a line): still queued (review F3).
            self.assertTrue(tasks.parse_is_queued(
                self.status(unparsed, queued + '\n[2026-12-19 10:00:01] Clearing all existing tiles.')))
            # The parse ended.
            self.assertFalse(tasks.parse_is_queued(self.status(RasterLayerParseStatus.FINISHED, queued)))
        self.assertFalse(tasks.parse_is_queued(self.status(unparsed, '')))
        self.assertFalse(tasks.parse_is_queued(self.status(unparsed, '[2026-12-19 10:00:00] Started parsing raster.')))
