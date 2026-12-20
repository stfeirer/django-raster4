===========
Time series
===========
django-raster keeps one raster file per ``RasterLayer``. A time series is a
set of layers of one variable over time. The package provides the model
fields, signal handling and database lookups for such a series, and basic
endpoints: tiles of a statistic over a date range, colour images of three
bands of a multi-band series, the dates of a series and the values of a
series at a point (see `Endpoints`_). Classification breaks,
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

``series_band_distribution(datavar, start_date=None, end_date=None, *, band=0, area=None, fc_day=None, model=None)``
    The band's distribution over the same layers, pooled from their stored
    100-bin histograms with the same area weights
    (``raster.stretch.BandDistribution``: ``quantile(q)`` and ``cdf(values)``),
    or None when no layer has a histogram with pixels. Used by the colour
    endpoint's ``percentile`` and ``histeq`` stretches.

``band`` is 0-based in these helpers (band 1 of a file is ``band=0``), as
in ``RasterLayerBandMetadata.band``; the url parameter ``bands`` of the
colour endpoint is 1-based.

``fc_day=None`` means "any lead day" (observed layers have none).

``raster.tiles.lookup.get_raster_tiles(layer_ids, tilez, tilex, tiley)``
returns ``{layer_id: GDALRaster}`` for many layers at one tile in one query,
falling back per layer to the nearest lower zoom level like
``get_raster_tile``. When a layer has several tiles at one index it uses the
lowest ``rid`` (``get_raster_tile`` takes whichever comes first). Zoom levels
above 31 raise ValueError in both.

``raster.tiles.lookup.get_raster_pixel_values(layer_ids, xcoord, ycoord, tilez, *, band=0)``
returns ``{layer_id: value}`` for many layers at one Web Mercator point in
one query: the value of band ``band`` (0-based) of the pixel holding the
point (a layer without that band gets None), in the tile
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
``raster.urls`` has four time-series endpoints for the model named in
``RASTER_TIMESERIES_MODEL``: tiles of a statistic, colour images of three
bands, dates, and values at a point. Like the other raster urls they refuse
every request (``403 {"detail": "Authentication credentials were not
provided."}``) until the project sets the permission settings
(:doc:`settings`, "Access to the raster views"): tiles and colour images as
PNG or JPEG need ``RASTER_TILE_PERMISSION_CLASSES``, their ``.tif`` (raw
data) ``RASTER_EXPORT_PERMISSION_CLASSES``, points
``RASTER_JSON_DATA_PERMISSION_CLASSES`` and dates
``RASTER_DISCOVERY_PERMISSION_CLASSES``. The check comes before anything
else. Shown under the ``/raster/`` prefix used in
:doc:`installation`. While ``RASTER_TIMESERIES_MODEL`` is unset or empty they
answer 404 (``{"error": "Time-series endpoints are not configured."}``).

Bands: the tile endpoint and the statistics use band 1 (index 0) of every
layer. Only the colour endpoint and the point endpoint's ``bands=all`` read
the other bands of a multi-band layer.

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
  with 404 and the same JSON shape. The older raster views answer a bad
  parameter with a plain ``text/plain`` 400 holding the message, and an
  unknown object with Django's "Not Found" page. A renderer error with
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
Response: ``{"dates": ["2026-01-04", "2026-01-02", ...], "numbands": 3}``,
dates newest first, plus ``"fc_days": {"2026-01-02": [0, 1, 2], ...}`` (lead
days per issue date) when the series has forecast layers (any layer with a
lead day). ``numbands`` is the number of bands of the listed layers
(``RasterLayerMetadata.numbands``; the smallest if they differ, so every
listed date has that many), null when nothing is listed.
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

The value is band 1's. ``bands=all`` returns every band's value instead,
band 1 first, with the same rules per band (the layers of a date averaged,
nodata skipped); ``values`` replaces ``value``::

    [{"date": "2026-01-01", "fc_day": null, "values": [12.0, 340.0, null]}, ...]

and with ``stat`` the response is ``{"stat": "mean", "values": [...],
"counts": [...]}``, one statistic and one count of dates per band. A date's
list is as long as its layers' band count (``RasterLayerMetadata.numbands``,
1 if unknown). Each band costs one more database query, so layers with more
bands than ``RASTER_TIMESERIES_MAX_POINT_BANDS`` (default 16, provisional)
are refused with 400. Any other value of ``bands`` is a 400; without it the
output is unchanged.

Colour images of three bands
^^^^^^^^^^^^^^^^^^^^^^^^^^^^
::

    /raster/timeseries/rgb/<datavar>/<z>/<x>/<y>.<png|jpg|tif>?date=2026-01-01&bands=4,3,2
    /raster/timeseries/rgb/<datavar>/<z>/<x>/<y>.png?date=2026-01-01&bands=4,3,2&stretch=stddev&n_std=2.5
    /raster/timeseries/rgb/<datavar>/<z>/<x>/<y>.png?date=2026-01-01&bands=5,4,3&stats=explicit&min=0&max=3000

Three bands of the layers of one date, each stretched to 0-255 and drawn as
red, green and blue. The tile rules above apply (FINISHED layers only, the
layers of the date averaged per band ignoring nodata and NaN, the
forecast rule, ``area``, strict dates, the layer cap, the empty tile for a
tile or date without data, JSON errors, 404 when no model is configured,
the ``enhance_*`` factors).

=================  ===========================================  ================================
Parameter          Meaning                                      Default
=================  ===========================================  ================================
``date``           the date, ``YYYY-MM-DD``; ``start``/``end``  required
                   are refused
``fc_day``         lead day; required for a forecast            --
                   ``datavar``, refused for any other
``area``           only layers with this ``dataarea``           all
``bands``          ``R,G,B``, three band numbers counted from   ``1,1,1`` for layers with 1 or 2
                   1, as in GDAL and QGIS (``4,3,2`` is bands   bands; required for 3 or more
                   4, 3, 2); a band may repeat (``2,2,2`` is
                   band 2 in grey)
``stretch``        ``linear``, ``percentile``, ``stddev`` or    ``percentile``
                   ``histeq`` (case is ignored)
``clip``           ``lo,hi`` percentiles for ``percentile``,    ``2,98`` (provisional)
                   0 <= lo < hi <= 100
``n_std``          standard deviations for ``stddev``, > 0      ``2`` (provisional)
``gamma``          one value, or three (R,G,B), > 0             ``1``
``stats``          where the stretch statistics come from:      ``series``
                   ``series``, ``date`` or ``explicit``
``min``, ``max``   for ``stats=explicit``: one value, or three  --
                   (R,G,B); each min below its max
=================  ===========================================  ================================

The stretches map a value ``v`` of a band to ``s`` in [0, 1]:

* ``linear``: ``s = (v - lo) / (hi - lo)``, clipped, with ``lo``/``hi`` the
  band's minimum and maximum.
* ``percentile``: linear, with ``lo``/``hi`` the ``clip`` percentiles of the
  band's distribution.
* ``stddev``: linear, with ``lo, hi = mean -/+ n_std * std``.
* ``histeq``: ``s = F(v)``, the band's cumulative distribution (histogram
  equalisation).

Then ``s ** (1 / gamma)`` (gamma above 1 brightens the middle tones), and
the byte ``floor(255 * s + 0.5)``. Where ``lo == hi`` (a band with one
value), that value is drawn at ``s = 0.5``. These formulas are this
package's own; other programs' stretches of the same name can differ in
detail (for instance in how they round or clip).

``stats`` chooses what the band's minimum, maximum, mean, standard
deviation and distribution are taken from. None of them reads pixels: they
come from the statistics the parser stores per layer and band
(``RasterLayerBandMetadata``):

* ``series`` (default): every FINISHED layer of ``datavar``, whatever the
  request's ``area`` or ``fc_day``, so a value has the same colour on every
  date, in every area and at every lead day. Minimum and maximum are the
  extremes of the layers' stored ones, mean and standard deviation are
  pooled as in ``series_band_statistics`` (weighted by Web Mercator area).
  This assumes band k means the same thing in every layer of the
  ``datavar`` (the same sensor band, scale and offset): if layers of one
  ``datavar`` come from sensors with a different band order or scaling,
  the pooled statistics mix unlike values; use ``stats=date`` or a
  ``datavar`` per sensor.
* ``date``: the layers drawn (this date, ``area`` and ``fc_day``), pooled
  the same way; colours then differ between dates.
* ``explicit``: ``min`` and ``max`` per channel, with ``stretch=linear``
  (the default then; any other stretch is a 400).

The distribution used by ``percentile`` and ``histeq`` is pooled from the
layers' stored 100-bin histograms, each bin's pixels taken as spread evenly
over the bin, each layer weighted by area (``raster.stretch``). A
percentile is therefore exact for that model and within one bin (1/100 of
the layer's value range) of the percentile of the pixels themselves. The
parser's histogram counts the pixels in the band's [min, max] range at the
layer's highest zoom level, so a nodata value inside that range counts as a
value. A layer without a stored statistic the stretch needs is left out;
when no layer has one the request is a 400 that names the band (for
instance layers parsed before mean and std were computed from the pixels
may store -9999 there, see `Band statistics`_; use ``stretch=linear`` or
``percentile``, or ``stats=explicit``). Stretch limits that are not finite
numbers (``mean + n_std * std`` beyond the float range) are a 400 too;
without ``n_std`` in the request that can only come from a bad stored
std, so it is also logged as a WARNING on ``raster.timeseries_views``.

A histogram narrower than 1e-9 of the pooled value range (a near-constant
band) is pooled as one bin of that width around its centre, which keeps the
sum numerically stable. The range used here is that of the central 98% of
the pooled pixel mass (from the 1% to the 99% weighted quantile of the
layers' lowest and highest values), so one layer with a far outlier does not
set it. Percentiles within 1e-12 of 0 or 1 are taken as 0 or 1.

A layer with unflagged extreme values (a fill value such as -1e30 or 65535
that is not its nodata value) breaks ``stats=series`` for every stretch: it
widens the min/max of the whole series, pulls its mean and std, and stretches
its histogram, so every date of the ``datavar`` is drawn with the wrong
limits. Set the nodata value of such layers before they are parsed.

Pixels where any of the three bands is nodata (or NaN or infinite, after
the layers of the date are averaged) are transparent in PNG and black in
JPEG. PNG and JPEG responses have a ``stretch`` header, the JSON
``{"bands": [4, 3, 2], "stretch": "percentile", "stats": "series", "gamma":
[1, 1, 1], "lo": [...], "hi": [...]}`` (``lo``/``hi`` per channel, not for
``histeq``), so a client can show the limits used.

``.tif`` returns the three selected bands as they are, not stretched (the
layers of the date averaged), as a georeferenced 3-band GeoTIFF with NaN as
nodata: float32 when every source band is Byte, Int8, UInt16, Int16 or
Float32 (which float32 holds exactly), else float64. The stretch
parameters are still checked but do not change it. A pixel is nodata (NaN)
only in the bands that have none there, so the ``.tif`` has data wherever
any of the three bands has; without any, it is the empty tile. ``.tif``
needs ``RASTER_EXPORT_PERMISSION_CLASSES``, not the tile setting.

Unknown ``datavar``, a date without layers, or a tile outside the data:
the transparent empty tile (200), as for the statistic tiles.

The ``stats=series`` statistics are read per request (one or two queries
per distinct band over the series' band metadata); nothing is cached.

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
