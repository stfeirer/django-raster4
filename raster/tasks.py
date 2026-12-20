import datetime
import logging
import shutil
import traceback

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import router, transaction
from raster.models import RasterLayerParseStatus
from raster.tiles.const import GLOBAL_MAX_ZOOM_LEVEL, MIN_ZOOMLEVEL_TASK_PARALLEL
from raster.tiles.parser import RasterLayerParser

try:
    from celery import group, shared_task
except ImportError:
    # Celery is optional (the ``celery`` extra). Without it the functions
    # below are plain functions, which is all synchronous parsing needs;
    # parse() refuses RASTER_USE_CELERY = True with a clear error.
    group = None

    def shared_task(func):
        return func

logger = logging.getLogger(__name__)

CELERY_MISSING_MESSAGE = (
    'RASTER_USE_CELERY is True, but celery is not installed. Install it with '
    '`pip install "django-raster4[celery]"`, or set RASTER_USE_CELERY = False '
    'to parse rasters synchronously.'
)

# Parse-log lines written when parse() hands the work to celery.
QUEUED_MESSAGE = 'Parse task queued, waiting for worker availability.'
QUEUED_SINGLE_TASK_MESSAGE = 'Parse task queued in all-in-one mode, waiting for worker availability.'

# A parse queued longer ago than this and not ended may have been lost: a
# request to queue it again is logged as a WARNING. Younger ones (e.g. a
# project's own copy of the post_save receiver asking right after raster's
# receiver queued it) are logged at INFO.
QUEUED_WARN_AFTER = datetime.timedelta(minutes=10)


@shared_task
def create_tiles(rasterlayer_id, zoom, extract_metadata=False):
    """
    Create all tiles for a raster layer at the input zoom level.
    """
    try:
        parser = RasterLayerParser(rasterlayer_id)

        # Open raster file and extract metadata if requested.
        if extract_metadata:
            parser.open_raster_file()
            parser.extract_metadata()

        # Check if zoom level should be built.
        if zoom is None:
            zoom = parser.max_zoom
        elif isinstance(zoom, (int, float)):
            if zoom > parser.max_zoom:
                return
        else:
            zoom = [zl for zl in zoom if zl <= parser.max_zoom]
            if not len(zoom):
                return
        # Open raster file if not open already.
        if not extract_metadata:
            parser.open_raster_file()

        parser.reproject_rasterfile()
        parser.create_tiles(zoom)
    except:
        parser.log(
            traceback.format_exc(),
            status=parser.rasterlayer.parsestatus.FAILED
        )
        raise
    finally:
        if hasattr(parser, 'tmpdir'):
            tmpdir = parser.tmpdir
            parser.dataset = None
            parser = None
            shutil.rmtree(tmpdir)


@shared_task
def clear_tiles(rasterlayer_id):
    """
    Drop all tiles of a rasterlayer.
    """
    parser = RasterLayerParser(rasterlayer_id)
    parser.drop_all_tiles()


@shared_task
def send_success_signal(rasterlayer_id):
    """
    Drop empty tiles of a raster layer and send parse succes signal.
    """
    parser = RasterLayerParser(rasterlayer_id)
    parser.send_success_signal()


@shared_task
def all_in_one(rasterlayer_id, zoom_range):
    """
    Parses raster in a single task.
    """
    clear_tiles(rasterlayer_id)
    create_tiles(rasterlayer_id, zoom_range, True)
    send_success_signal(rasterlayer_id)


def parse_is_queued(parsestatus):
    """
    True if a celery parse of the layer was queued and has not ended.

    That is: the status is still UNPARSED and the parse log has a "queued"
    line parse() wrote. The status stays UNPARSED while a worker clears the
    old tiles, copies the file and extracts metadata, so any queued line
    counts, not only the last one. ``RasterLayerParseStatus.reset()`` empties
    the log; a finished or failed parse changes the status.
    """
    if parsestatus.status != parsestatus.UNPARSED or not parsestatus.log:
        return False
    return any(line.endswith((QUEUED_MESSAGE, QUEUED_SINGLE_TASK_MESSAGE))
               for line in parsestatus.log.split('\n'))


def _queued_age(parsestatus):
    """
    Time since the last "queued" log line, or None if there is none or its
    time stamp cannot be read. Log time stamps are local time without a time
    zone (RasterLayerParser.log uses datetime.now()).
    """
    for line in reversed(parsestatus.log.split('\n')):
        if line.endswith((QUEUED_MESSAGE, QUEUED_SINGLE_TASK_MESSAGE)):
            try:
                return datetime.datetime.now() - datetime.datetime.strptime(line[1:20], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                return None
    return None


def _send_after_commit(rasterlayer_id, send):
    """
    Call ``send`` (which hands the parse to celery) when the transaction
    commits, or at once outside a transaction.

    A send failure (broker down) marks the layer FAILED with the traceback in
    its parse log, so the queued line does not block a re-queue for ever, and
    does not stop the other on-commit callbacks of the same commit
    (``robust=True``: Django logs the exception and goes on). So save() no
    longer raises for a broker error, even outside a transaction.

    The callback is registered on the database the parse status is written
    to, which is the one whose commit makes the queued log line visible.

    When celery runs tasks eagerly (``task_always_eager``, tests and
    development), sending a task runs the parse in this process: its errors
    are the parse's own (the task has already logged them and marked the
    layer FAILED), so they propagate as before instead of being recorded as
    a send failure.
    """
    using = router.db_for_write(RasterLayerParseStatus)
    if _tasks_run_eagerly():
        transaction.on_commit(send, using=using)
        return

    def send_or_fail():
        try:
            send()
        except Exception:
            parser = RasterLayerParser(rasterlayer_id)
            parser.log('Could not send the parse task:\n' + traceback.format_exc(),
                       status=parser.rasterlayer.parsestatus.FAILED)
            raise

    transaction.on_commit(send_or_fail, using=using, robust=True)


def _tasks_run_eagerly():
    """True when celery runs tasks in the calling process (task_always_eager)."""
    from celery import current_app
    return bool(current_app.conf.task_always_eager)


def parse(rasterlayer_id, force=False):
    """
    Parse raster layer to extract metadata and create tiles.

    With celery (``RASTER_USE_CELERY``):

    * The tasks are sent when the current database transaction commits
      (``transaction.on_commit``; at once outside a transaction), so a worker
      never starts on a layer, or a new file, it cannot see yet.
    * A layer with a parse queued since its last reset, started or not, is
      not queued again unless ``force`` is True. Two parses of one layer
      would run at the same time and the second would delete the first's
      tiles. This also keeps a project that still connects its own copy of
      the post_save receiver for a RasterLayer subclass (which raster's
      receiver now handles too) from queueing a second parse of one save.
      A queued task that was lost (worker crash, purged broker) is re-queued
      with the admin action "Reparse" (``reparse_rasters``, which resets the
      layer) or ``parse(id, force=True)``. The skip is logged at INFO while
      the parse was queued less than ``QUEUED_WARN_AFTER`` ago, else as a
      WARNING naming those two ways out.
    * If sending the tasks fails (broker down), the layer is marked FAILED
      and save() does not raise; see ``_send_after_commit``.
    """
    parse_async = getattr(settings, 'RASTER_USE_CELERY', False)
    if parse_async and group is None:
        raise ImproperlyConfigured(CELERY_MISSING_MESSAGE)

    parser = RasterLayerParser(rasterlayer_id)
    parsestatus = parser.rasterlayer.parsestatus
    if parse_async and not force and parse_is_queued(parsestatus):
        age = _queued_age(parsestatus)
        if age is not None and age < QUEUED_WARN_AFTER:
            logger.info('Raster layer %s: a parse was queued %s ago; not queueing another.',
                        rasterlayer_id, age)
        else:
            logger.warning(
                'Raster layer %s: a parse was queued and has not ended; not queueing another. '
                'If the task was lost, use the admin action "Reparse" or raster.tasks.parse(%s, force=True).',
                rasterlayer_id, rasterlayer_id,
            )
        return
    parser.log('Started parsing raster.')

    # Create array of all allowed zoom levels
    if parser.rasterlayer.build_pyramid:
        zoom_range = list(range(GLOBAL_MAX_ZOOM_LEVEL + 1))
    else:
        if parser.rasterlayer.max_zoom is not None:
            zoom_range = (parser.rasterlayer.max_zoom, )
        else:
            zoom_range = None

    # Check if parsing should happen asynchronously
    parse_single_task = getattr(settings, 'RASTER_PARSE_SINGLE_TASK', False)
    if parse_async and not parse_single_task:
        if zoom_range is not None:
            # Bundle the first five raster layers to one task. For low zoom
            # levels, downloading is more costly than parsing.
            create_tiles_chain = create_tiles.si(rasterlayer_id, zoom_range[:MIN_ZOOMLEVEL_TASK_PARALLEL], True)

            # Run the higher level zooms in parallel tasks through a task group.
            if len(zoom_range) > MIN_ZOOMLEVEL_TASK_PARALLEL:
                high_zoom_level_group = group(
                    create_tiles.si(rasterlayer_id, zoom) for zoom in zoom_range[MIN_ZOOMLEVEL_TASK_PARALLEL:]
                )
                # Combine bundle and middle levels to priority group.
                create_tiles_chain = (create_tiles_chain | high_zoom_level_group)

        else:
            create_tiles_chain = create_tiles.si(rasterlayer_id, None, True)

        # Setup the parser logic as parsing chain
        parsing_task_chain = (
            clear_tiles.si(rasterlayer_id)
            | create_tiles_chain
            | send_success_signal.si(rasterlayer_id)
        )

        # Apply the parsing chain once the layer is committed. The log line
        # is written now, in the same transaction, so a rollback removes it
        # together with the task.
        parser.log(QUEUED_MESSAGE)
        _send_after_commit(rasterlayer_id, parsing_task_chain.apply_async)
    elif parse_async and parse_single_task:
        parser.log(QUEUED_SINGLE_TASK_MESSAGE)
        _send_after_commit(rasterlayer_id, lambda: all_in_one.delay(rasterlayer_id, zoom_range))
    else:
        all_in_one(rasterlayer_id, zoom_range)
