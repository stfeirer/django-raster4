===========
Time series
===========
django-raster keeps one raster file per ``RasterLayer``. A time series is a
set of layers of one variable over time. The package provides the model
fields, signal handling and database lookups for such a series; endpoints,
rendering, caching and analysis (trends, anomalies, hot spots) belong to the
project or to a package built on top, such as ``django-raster-timeseries``.

The model
---------
``raster.models.TimeSeriesRasterLayerMixin`` is an abstract model with four
fields. ``RasterLayer`` itself gets no new fields: subclass it::

    from raster.models import RasterLayer, TimeSeriesRasterLayerMixin

    class MyLayer(TimeSeriesRasterLayerMixin, RasterLayer):
        pass

==========  ==============================================  ===========================================
Field       Definition                                      Meaning
==========  ==============================================  ===========================================
date        ``DateField(null=True, blank=True)``            Date of the layer (issue date for forecasts)
datavar     ``CharField(max_length=255, null, blank)``      Variable name
dataarea    ``CharField(max_length=255, null, blank)``      Area the layer covers
fc_day      ``PositiveSmallIntegerField(null, blank)``      Forecast lead day; empty for observed data
==========  ==============================================  ===========================================

``valid_date`` is ``date + fc_day`` days (just ``date`` when ``fc_day`` is
empty). The default ``Meta`` adds an index on ``(datavar, date, fc_day)``
with a name Django derives from the table. A subclass with its own ``class
Meta`` does not inherit that index; list one yourself if you need it.

The fields (including ``help_text``) match django-nginx's
``RasterApp.CustomRasterLayer``. That model can be rebased onto the mixin
without a migration, provided it keeps its own ``Meta``::

    class CustomRasterLayer(TimeSeriesRasterLayerMixin, RasterLayer):
        class Meta:
            db_table = 'rastersapp_customrasterlayer'
            indexes = [
                models.Index(fields=['datavar', 'date', 'fc_day'], name='customraster_var_date_fcday'),
            ]

Then name the model in the settings::

    RASTER_TIMESERIES_MODEL = 'myapp.MyLayer'

Parsing subclasses
------------------
Saving any ``RasterLayer`` subclass (multi-table or proxy) now creates its
metadata and parse status and parses it, as for ``RasterLayer`` itself. Set
``RASTER_SUBCLASS_SIGNALS = False`` for the old behaviour (subclasses are not
parsed on save).

Projects that connected their own copies of the receivers for a subclass can
keep them while they switch: raster's receivers run first and the copies then
have nothing left to do, provided they check the parse status before parsing
(django-nginx's and django-raster-timeseries' copies do). A synchronous parse
leaves the status FINISHED or FAILED, so a copy does not parse again; with
celery, a layer with a parse queued since its last reset, started or not, is
not queued a second time (logged at INFO, or as a WARNING once the parse was
queued more than ``raster.tasks.QUEUED_WARN_AFTER``, 10 minutes, ago; use the
admin action "Reparse" or ``raster.tasks.parse(id, force=True)`` for a lost
task); a reset deletes the stored reprojected copy in a way a second delete
does not fail on. Remove the copies afterwards.

With celery, ``parse()`` sends its tasks when the transaction commits
(``transaction.on_commit``). In a ``TestCase``, which never commits, wrap the
save in ``self.captureOnCommitCallbacks(execute=True)`` to send them. If
sending fails (broker down), the layer is marked FAILED with the error in its
parse log and ``save()`` does not raise.

Known limitation: two data changes of one layer inside one transaction send
two parse tasks (the queued line of the first is reset by the second); save
a layer once per transaction.

The receivers for ``RasterLayer`` itself are connected with
``sender=RasterLayer`` as in earlier versions, so
``post_save.disconnect(parse_raster_layer_if_status_is_unparsed,
sender=RasterLayer)`` still switches off parsing on save for
``RasterLayer``. Subclasses are handled by separate receivers; switch those
off with ``post_save.disconnect(dispatch_uid=raster.models.SUBCLASS_POST_SAVE_UID)``
(and ``pre_save`` / ``SUBCLASS_PRE_SAVE_UID``), or with the setting.

Lookups
-------
``raster.timeseries`` (the model defaults to ``RASTER_TIMESERIES_MODEL``;
every helper also takes ``model=``):

``timeseries_layers(datavar, start_date=None, end_date=None, *, area=None, fc_day=None, model=None)``
    QuerySet of the layers with a date in the inclusive range, ordered by
    date, fc_day, id. Layers without a date are left out.

``available_dates(datavar, *, area=None, fc_day=None, model=None, descending=True)``
    Distinct dates.

``available_fc_days(datavar, *, area=None, model=None, descending=True)``
    ``{issue date: [lead days]}`` of the forecast layers.

``latest_date(datavar, *, area=None, fc_day=None, model=None)``
    Newest date, or None.

``series_band_statistics(datavar, start_date=None, end_date=None, *, band=0, area=None, fc_day=None, model=None)``
    Over the layers whose parse finished: min/max of the stored per-layer
    values (finite values only; min and max are not checked for -9999),
    and mean and std pooled from the stored per-layer values. For mean/std,
    -9999 placeholders, NaN and missing values are skipped and counted, and
    each layer is weighted by its area (histogram pixel count normalised
    for the parser's max zoom of the layer). The weights are Web Mercator
    area, which overweights layers nearer the poles by 1/cos(latitude)**2.
    See ``SeriesBandStatistics``.

``fc_day=None`` means "any lead day" (observed layers have none).

``raster.tiles.lookup.get_raster_tiles(layer_ids, tilez, tilex, tiley)``
returns ``{layer_id: GDALRaster}`` for many layers at one tile in one query,
falling back per layer to the nearest lower zoom level like
``get_raster_tile``. When a layer has several tiles at one index it uses the
lowest ``rid`` (``get_raster_tile`` takes whichever comes first). Zoom levels
above 31 raise ValueError in both.

Band statistics
---------------
Band min/max/mean/std are now computed from the pixels at parse time. Before,
statistics stored in the file were used as they were, and GeoTIFFs written by
ArcGIS Pro store ``STATISTICS_MEAN = STATISTICS_STDDEV = -9999`` when only
min and max were computed. Layers parsed earlier keep their stored values
until they are parsed again. For a band without valid pixels GDAL cannot
compute statistics; the parser then keeps what the file stores, as before,
and the layer parses with no tiles.

Tile index for large tables
---------------------------
``RasterTile`` has single-column indexes on ``rasterlayer``, ``tilez``,
``tilex`` and ``tiley``. Series lookups (many layers at one z/x/y) may
benefit from a combined index. The package does not add one, because
building it on a large tile table is a deployment decision. If measurements
on your data show a gain, add it from a migration in your own app, without
blocking tile writes. Index operations such as ``AddIndexConcurrently`` act
on the migration's own app, so use SQL::

    from django.db import migrations

    class Migration(migrations.Migration):
        atomic = False  # CREATE INDEX CONCURRENTLY cannot run in a transaction

        dependencies = [('raster', '0040_alter_legend_id_alter_legendentry_id_and_more')]

        operations = [
            migrations.RunSQL(
                sql='CREATE INDEX CONCURRENTLY IF NOT EXISTS rastertile_layer_zxy_idx '
                    'ON raster_rastertile (rasterlayer_id, tilez, tilex, tiley);',
                reverse_sql='DROP INDEX CONCURRENTLY IF EXISTS rastertile_layer_zxy_idx;',
            ),
        ]

The index covers four integer columns of the table's main storage; the
raster data itself is stored out of line (TOAST), which the build does not
need to read. A concurrent build that is interrupted leaves an INVALID index:
drop it and run the migration again.
