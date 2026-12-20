===========
Time series
===========
django-raster keeps one raster file per ``RasterLayer``. A time series is a
set of layers of one variable over time. The package provides the model
fields, signal handling and database lookups for such a series, and basic
endpoints: tiles of a statistic over a date range, the dates of a series and
the values of a series at a point (see `Endpoints`_). Classification breaks,
legends beyond the TMS view's colormap handling, export, caching and
analysis (trends, anomalies, hot spots) belong to the project or to a
package built on top, such as ``django-raster-timeseries``.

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

``raster.tiles.lookup.get_raster_pixel_values(layer_ids, xcoord, ycoord, tilez)``
returns ``{layer_id: value}`` for many layers at one Web Mercator point in
one query: the band 0 value of the pixel holding the point, in the tile
``get_raster_tiles`` would use for the tile (``tilez``, x, y) holding the
point. PostGIS reads the value (``ST_Value``), so no tile is decoded in
Python. ``value`` is None where the pixel is nodata, NaN or infinite; layers
without a tile there are left out. Values of 32-bit float bands are returned
as the shortest decimal of the float32 (``0.3``, not
``0.30000001192092896``). A point within a few float ulps of a tile boundary
can be placed in one tile by ``tile_index_range`` and in the neighbouring one
by PostGIS (seen at zoom levels 12 to 31); for such points a second query
reads the neighbouring tiles across the edges within 1/100 pixel of the
point (one tile at an edge, three at a corner), so the value is the pixel's
on one side of the boundary or the other. A point in the outer half of a
pixel on the world's edge is read at that pixel's centre: PostGIS placed
points exactly on the world's east and south edges outside the raster at
zoom levels 20 and 31 (inside at zoom level 1), depending on float rounding.

Endpoints
---------
``raster.urls`` has three time-series endpoints for the model named in
``RASTER_TIMESERIES_MODEL``. As for the other raster urls, they have no
access control of their own; add it in the project's url configuration if
the data is not public. Shown under the ``/raster/`` prefix used in
:doc:`installation`. While ``RASTER_TIMESERIES_MODEL`` is unset or empty they
answer 404 (``{"error": "Time-series endpoints are not configured."}``).

Common rules:

* Only layers whose parse status is FINISHED are used (as in
  ``series_band_statistics``): a layer still being parsed has only part of
  its tiles and would give coarse or missing values for a while, a failed
  one has none. Layers without a parse status are left out too. The dates
  endpoint follows the same rule, so it lists only dates that can be
  drawn.
* Several layers on one date (areas that overlap, for instance) are first
  averaged per pixel, ignoring nodata and NaN: where one layer has a value
  it is used, where none has, the pixel stays empty.
* The statistic (``stat``) is then taken over the dates, again ignoring
  nodata and NaN. ``stat`` is one of ``mean`` (default for tiles),
  ``median``, ``min``, ``max``, ``sum``, ``std`` and ``var`` (case is
  ignored); ``std`` and ``var`` are the population versions (ddof=0);
  ``sum`` is empty where no date has a value. Statistics are accumulated in
  float64; tiles are returned as float32.
* An infinite pixel value (``inf``, ``-inf``) is not nodata. In a tile it
  takes part in the statistic like any value, and where the result is
  infinite (for instance a mean or sum over it) the pixel is drawn empty
  (NaN in ``.tif``). The point endpoint treats it as no value (null) and
  leaves it out of the date's mean and of ``stat``, so the two can differ
  at such pixels.
* A request for one date (``date=``, or ``start`` equal to ``end``) ignores
  ``stat``, as django-nginx does: the tile shows that date's (averaged)
  values, and the point endpoint returns that date's value with ``count`` 1
  (or null with ``count`` 0). ``stat`` is still checked. A range that
  happens to hold one date with layers is a range (``std`` is 0 there).
* ``area`` limits the series to layers with that ``dataarea``; ``fc_day``
  to layers with that forecast lead day.
* Forecasts are known by name, as in django-nginx. A ``datavar`` ending in
  ``RASTER_TIMESERIES_FORECAST_SUFFIX`` (default ``'fc'``) is a forecast:
  the tile and point endpoints refuse it without ``fc_day`` (400 "'fc_day'
  is required for forecast variable '<datavar>'."), so the lead days of one
  run are never averaged together. ``fc_day`` with any other ``datavar`` is
  refused too ("'fc_day' only applies to forecast variables (names ending
  in 'fc')."). The dates endpoint takes ``fc_day`` as an optional filter for
  a forecast variable. Set the suffix to None or ``''`` to turn the rule
  off; ``fc_day`` is then an optional filter everywhere and nothing stops a
  request from averaging lead days. The rule goes by name only: forecast
  layers of a variable not named with the suffix are treated as observed
  ones (layers of one date averaged, whatever their lead days). The default
  suffix ``'fc'`` also matches names that end in "fc" for other reasons
  (``Tsfc``, ``tmp_sfc`` for "surface"); the match is case-sensitive, and a
  ``datavar`` that is just ``fc`` counts as a forecast (as in django-nginx).
  Set another suffix, or None, if your variable names need it.
* Dates are strict ``YYYY-MM-DD``; date ranges are inclusive. Unpadded
  dates such as ``2026-1-2`` are refused with 400 ("'start' must be a date
  as YYYY-MM-DD."), unlike django-nginx, which accepts them. ``date=``
  selects one date; ``start=`` and ``end=`` a range. django-nginx's
  ``start_date=`` and ``end_date=`` are accepted as aliases; giving both
  spellings of one bound (``start`` and ``start_date``) is a 400, as is
  ``date`` with a bound. Error messages name the spelling the request used
  (e.g. "'start_date' must not be after 'end'.").
* A bad parameter (date, ``stat``, ``fc_day``, a NUL character, a zoom
  level above 31, a colormap that is not a JSON object, or a colormap or
  legend expression from the request that the renderer cannot apply) is
  answered with 400 and ``{"error": "<message>"}``, an unknown ``legend``
  with 404 and the same JSON shape. The older raster views answer with
  Django's plain "Bad Request" and "Not Found" pages. A renderer error with
  the default legend or grayscale is not the client's fault: it is a 500,
  logged by Django; a renderer error with the request's own colormap or
  legend is also logged as a warning on ``raster.timeseries_views``.

Tiles
^^^^^
::

    /raster/timeseries/tiles/<datavar>/<z>/<x>/<y>.<png|jpg|tif>?date=2026-01-01
    /raster/timeseries/tiles/<datavar>/<z>/<x>/<y>.png?start=2026-01-01&end=2026-01-31&stat=max

Query parameters: ``date``, or ``start`` and ``end`` (aliases
``start_date`` and ``end_date``; one of the two forms is required);
``stat``; ``area``; ``fc_day``; and the TMS view's rendering parameters
(``colormap``, ``legend``, ``store``, ``entries`` and the ``enhance_*``
factors, see :doc:`tms`).

* Without ``colormap`` or ``legend``, the legend of the first selected layer
  (in date order) is used, else grayscale, as the TMS view uses the layer's
  legend.
* A continuous colormap without a ``range``, and the grayscale default, get
  the range the statistic can
  take, from the stored band minimum and maximum of the selected layers
  (``series_band_statistics``): ``[min, max]`` for mean, median, min and max;
  ``[min(min, n*min), max(max, n*max)]`` for sum over ``n`` dates;
  ``[0, (max-min)/2]`` for std and its square for var. These bounds hold
  every value, but can look washed out (most values use a small part of
  the range); pass a ``range`` for better contrast. Without stored
  statistics each tile's own range is used, as in the TMS view.
* Nodata is transparent in PNG and black in JPEG.
* ``.tif`` returns the statistic as a georeferenced float32 GeoTIFF with NaN
  as nodata.
* A request whose dates select no layers, or whose layers have no data in
  the tile, gets the TMS view's empty tile: a 256 px transparent image in
  the requested format, whatever ``RASTER_TILESIZE`` is, and for ``.tif`` a
  transparent RGBA TIFF rather than a float GeoTIFF.
* A request selecting more layers than ``RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST``
  (default 120) is refused with 400; every selected layer's tile is decoded,
  so this caps the work of one tile request.
* ``x`` and ``y`` must be below ``2 ** z``; zoom levels above 31 are refused.
  Each layer's tile is its stored tile at ``z``, or the covering tile of its
  highest lower zoom level, resampled (nearest neighbour), as in the TMS
  view. A layer parsed with another ``RASTER_TILESIZE`` is resampled to the
  current tile size.

Dates
^^^^^
::

    /raster/timeseries/dates/<datavar>?area=west

The trailing slash is optional (``dates/<datavar>/`` works too).
Response: ``{"dates": ["2026-01-04", "2026-01-02", ...]}``, newest first,
plus ``"fc_days": {"2026-01-02": [0, 1, 2], ...}`` (lead days per issue
date) when the series has forecast layers (any layer with a lead day).
Query parameters: ``area``, ``fc_day`` (forecast variables only: only
dates with that lead day; ``fc_days`` then lists only it).

Values at a point
^^^^^^^^^^^^^^^^^
::

    /raster/timeseries/pixel/<datavar>/<x>/<y>?start=2026-01-01&end=2026-01-31
    /raster/timeseries/pixel/<datavar>/<x>/<y>/?stat=mean

The trailing slash is optional.

``x`` and ``y`` are Web Mercator (EPSG:3857) metres, as for the ``pixel``
endpoint; a point outside the Web Mercator world is refused with 400.
Query parameters: ``date`` (one date), or ``start`` and ``end`` (aliases
``start_date`` and ``end_date``; both optional, open ends select the whole
series), ``area``, ``fc_day``, ``stat``.

Without ``stat`` the response is a list, one entry per date and lead day in
series order (with the forecast rule on, a request has one lead day)::

    [{"date": "2026-01-01", "fc_day": null, "value": 4.5},
     {"date": "2026-01-02", "fc_day": null, "value": null}]

``value`` is the mean of that date's layers at the point, ignoring nodata
and NaN, or null where none has a value (or no layer has a tile there). The
value is read at the highest zoom level any selected layer is tiled at,
from each layer's highest tile covering the point
(``get_raster_pixel_values``).

With ``stat`` the response is ``{"stat": "mean", "value": 3.2, "count": 2}``:
the statistic over the dates' values (each date's layers averaged first,
as for tiles), ``count`` the number of dates with a value; ``value`` is
null when ``count`` is 0. Responses are strict JSON: never ``NaN`` or
``Infinity``.

A request selecting more layers than ``RASTER_TIMESERIES_MAX_POINT_LAYERS``
(default 1000, a provisional value that has not been measured) is refused
with 400. PostGIS reads one pixel per layer, but it still reads each
selected layer's tile from disk.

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
