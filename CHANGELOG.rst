django-raster change log
========================

1.0.0 (not yet released)
------------------------
* NEW: ``timeseries/rgb/<datavar>/<z>/<x>/<y>.<png|jpg|tif>``, three bands of
  a multi-band series on one date as a colour image: ``bands=R,G,B``
  (1-based), ``stretch`` (``linear``, ``percentile`` (default), ``stddev``,
  ``histeq``), ``clip`` (default 2,98), ``n_std`` (default 2), ``gamma``,
  and ``stats`` (``series`` (default: every finished layer of the datavar,
  so a value has the same colour on every date), ``date``, or ``explicit``
  with ``min``/``max``). The statistics come from the stored band metadata
  and histograms, not from the pixels (``raster.stretch``,
  ``raster.timeseries.series_band_distribution``). ``.tif`` returns the
  three bands unstretched. See ``docs/timeseries.rst``.
* NEW: ``timeseries/pixel/...?bands=all`` returns every band's value per
  date (``values``) or per statistic (``values``, ``counts``); without it
  the output is unchanged. At most ``RASTER_TIMESERIES_MAX_POINT_BANDS``
  bands (default 16, provisional; more is a 400).
  ``get_raster_pixel_values(..., band=0)`` (any integer, numpy included).
* NEW: the dates endpoint reports ``numbands``.
* BEHAVIOUR (access): the views in ``raster.urls`` refuse every request with
  ``403 {"detail": "Authentication credentials were not provided."}`` unless
  the project sets the permission setting of the view's capability:
  ``RASTER_TILE_PERMISSION_CLASSES`` (PNG/JPEG tiles),
  ``RASTER_EXPORT_PERMISSION_CLASSES`` (``export`` and every ``.tif``),
  ``RASTER_JSON_DATA_PERMISSION_CLASSES`` (point values),
  ``RASTER_DISCOVERY_PERMISSION_CLASSES`` (``timeseries/dates``) and
  ``RASTER_LEGEND_PERMISSION_CLASSES`` (lists of permission classes with
  ``has_permission(request, view)``; ``raster.permissions.AllowAny`` makes a
  capability public; an empty list refuses). Same design as
  django-raster-timeseries. Before, they had no access control. A project
  that mounts ``raster.urls`` must add the settings when it upgrades, or
  every raster url answers 403. System checks: ``raster.W001`` (Warning)
  lists unset settings, only when the project serves raster's views
  (``raster.urls`` under any prefix or namespace, or one of its views on its
  own), so a project that installs ``raster`` without mounting its urls does
  not get it. ``raster.E001`` (Error) reports, whether or not the urls are
  mounted, a setting that is a string, names a class that cannot be
  imported, or holds an entry that is not callable (such as ``True`` or an
  instance, which were a TypeError on every request); a callable that is not
  a class (DRF's ``IsAuthenticated | IsAdminUser``) is accepted. The url walk
  visits each urlconf once (a urlconf that included itself looped forever).
  The tiles capability lets a client choose
  a colormap that recovers integer pixel values from the PNG: grant it only
  where the data may be seen (``docs/settings.rst``).
* BEHAVIOUR (parser): a raster whose bands have different data types fails
  to parse with "The raster has bands of mixed data types ..." (status
  FAILED). Before, every band was stored in band 1's type, so a Float32
  band after a Byte band was silently truncated.
* BEHAVIOUR: ``tiles/<file name>/...`` and ``legend?layer=<file name>``
  match the stored file name exactly (``rasters/<name>`` or
  ``rasters/<name>.zip``). Before, any file name starting with the text
  matched, which let names be guessed one character at a time.
* Fixed: the algebra view's RGB ``scale=min,max`` divided by ``max`` instead
  of ``max - min``; ``scale=max`` wrapped around above 255 for 8-bit bands;
  a fractional minimum was truncated in integer bands; a scale that is not
  one or two finite numbers with min < max is now a 400 (was a 500 or a
  wrong image). RGB tiles with a ``RASTER_TILESIZE`` other than 256 were a
  500, as was an RGB band index that the layer does not have (now 400).
* Fixed: ``tiles/<file name>/...`` raised ValueError (500) looking up the
  layer's default legend and range by name; it now renders as the layer id
  does. A name matching several layers is a 400 (was a 500), an unknown
  one a 404. ``legend/<id>`` with an id that is not a number (or too large)
  is a 404 (was a 500). A layer name or ``legend`` title containing a NUL
  character is a 404 (psycopg refused it: a 500).
* Fixed: ``export`` with a malformed ``bbox`` raised "String input
  unrecognized as WKT" (500); it now needs four finite numbers
  ``xmin,ymin,xmax,ymax`` within -180..180 / -90..90 with min <= max (else
  400); latitudes beyond the Web Mercator limit are clamped to it.
* Fixed: ``export`` counted its tile range one tile short in each direction,
  so a strip one tile wide passed ``RASTER_EXPORT_MAX_PIXELS`` as 0 pixels.
* Fixed: the url written to an export's README.txt no longer carries
  credential parameters (``api_key``, ``apikey``, ``key``, ``token``,
  ``access_token``, any case).
* BEHAVIOUR: every 400 the original views (tiles, algebra, pixel, export)
  give for bad request input is a plain ``text/plain`` response holding the
  message, not Django's "Bad Request (400)" HTML page: the new ones (RGB
  scale and band index, export bbox, ambiguous layer name) and the older
  ones (``colormap``, ``enhance_*``, ``layers``, missing formula, a formula
  that fails, export ``zoom`` and size), with their messages unchanged. They
  are raised as ``raster.exceptions.RasterRequestError``, not as
  ``RasterException``/``RasterAlgebraException`` (SuspiciousOperation),
  which Django logs at ERROR on ``django.security`` with the request (and
  mails to ADMINS, query string and any api_key included). Parser and
  ingest errors still raise ``RasterException``; ``raster.utils.hex_to_rgba``
  too (the views turn it into a 400 for a ``colormap`` parameter).
* Fixed: a ``colormap`` or ``legend`` from the request that the renderer
  cannot apply (an expression key that does not parse or evaluate, a colour
  of the wrong length, nesting too deep) was a ``django.security`` log or a
  500 in the original views; it is now a plain 400 "The colormap cannot be
  applied to this tile." with a WARNING on ``raster.views``, as in the
  time-series tile view. The layer's own legend failing is still an error.
  The WARNING (in both views) names the exception and its first 200
  characters; a RecursionError (a deeply nested colormap key) is logged
  without its traceback, which was about 225 KB per request.
* Fixed: ``pixel/<x>/<y>`` with a coordinate that is infinite or outside the
  Web Mercator world is a 400 "The point is outside the Web Mercator world."
  (was a 500); a point without a tile, or a layer that does not exist, gives
  ``{"x": .., "y": .., "value": null}`` (was a 500). ``export`` naming a
  layer that does not exist is a 404 (was a 500).
* Fixed: ``pixel/<x>/<y>`` inside a tile answered the result's nodata value
  as a value (255.0 on an 8-bit layer) at a nodata input pixel or where the
  algebra masks the result (log of a negative number, division by zero), and
  NaN or infinite results as ``NaN``/``Infinity`` (not JSON). All of these
  are now ``"value": null``, and the response is strict JSON.
* Fixed (colour endpoint statistics): one layer with a far outlier no longer
  makes every other layer's histogram be pooled as a single bin; the
  widening threshold is taken from the central 98% of the pooled pixel mass.
  A layer with unflagged extreme values still distorts ``stats=series``;
  set its nodata value.
* Band histograms are now binned over the band's actual min/max instead of
  being snapped outward to whole numbers. Bands whose values sit inside a
  single integer interval -- fractions, ratios, indices, probabilities --
  previously had their histogram flattened into a handful of buckets, or into
  a single bucket for narrow ranges. Affects newly parsed layers only;
  re-parse existing ones to rebuild their histograms.
* Added ``raster.apps.RasterConfig`` pinning ``default_auto_field``, so a
  project's ``DEFAULT_AUTO_FIELD`` no longer makes ``makemigrations`` write
  ``AlterField`` migrations for eight django-raster models into the installed
  package. Master (8ecac08) pinned ``AutoField``, with no schema change; the
  ``timeseries`` branch pins ``BigAutoField`` and adds migration 0040 (see
  below).

0.1.0.dev0 (branch ``timeseries``)
----------------------------------
Time-series core (see ``docs/timeseries.rst``):

* NEW: ``raster.models.TimeSeriesRasterLayerMixin``, an abstract model with
  ``date``, ``datavar``, ``dataarea``, ``fc_day`` (forecast lead day),
  ``valid_date`` and an index on ``(datavar, date, fc_day)``.
  ``RasterLayer`` gets no new fields and there is no new migration. The
  fields match django-nginx's ``CustomRasterLayer``, which can be rebased onto
  the mixin without a migration if it keeps its own ``Meta``.
* NEW: setting ``RASTER_TIMESERIES_MODEL`` and ``raster.timeseries``:
  ``get_timeseries_model()``, ``timeseries_layers()``, ``available_dates()``,
  ``available_fc_days()``, ``latest_date()`` and
  ``series_band_statistics()`` (min/max and pooled mean/std of a band over
  the series' finished layers, weighted by Web Mercator area -- pixel count
  at the parser's max zoom, normalised for that zoom; -9999 placeholders and
  missing values are skipped for mean/std).
* NEW: ``raster.tiles.lookup.get_raster_tiles()``: the tiles of many layers
  at one z/x/y in one query, with the same lower-zoom fallback as
  ``get_raster_tile()``.
* BEHAVIOUR: ``get_raster_tile()`` and ``get_raster_tiles()`` refuse zoom
  levels above 31 (ValueError). The TMS/algebra/pixel views answer such
  requests with an empty tile (before, a lower-zoom tile was warped up where
  data existed), and the export view answers a zoom outside 0-31, or one
  that is not an integer, with 400 (before: a 500, or an export).
* BEHAVIOUR: saving a ``RasterLayer`` subclass (multi-table or proxy) now
  parses it, and a data change resets it, as for ``RasterLayer``; before,
  the receivers fired for ``RasterLayer`` only and subclasses had to connect
  copies. Projects whose copies check the parse status first (as
  django-nginx's and django-raster-timeseries' do) get one parse per save,
  not two. Set ``RASTER_SUBCLASS_SIGNALS = False`` for the old behaviour.
  The ``RasterLayer`` receivers are connected as before (``sender=RasterLayer``),
  so ``post_save.disconnect(parse_raster_layer_if_status_is_unparsed,
  sender=RasterLayer)`` still works; subclasses have their own receivers
  (dispatch_uid ``raster.models.SUBCLASS_PRE_SAVE_UID`` /
  ``SUBCLASS_POST_SAVE_UID``). The fields that trigger a reset are exported
  as ``raster.models.RESET_ON_FIELDS``. A subclass row without a parse
  status (saved while the receivers ignored it) is reset and parsed on its
  next data change instead of failing.
* BEHAVIOUR: with ``RASTER_USE_CELERY``, ``raster.tasks.parse()`` sends its
  tasks when the current transaction commits (``transaction.on_commit``), so
  a worker never starts on a layer it cannot see yet; ``TestCase`` tests
  that need the tasks to run use ``captureOnCommitCallbacks(execute=True)``.
  It also does not queue a layer that has a parse queued since its last
  reset and not ended (status UNPARSED and a "Parse task queued..." line in
  the log), whether or not a worker started it. The skip is logged at INFO
  while the parse was queued less than ``raster.tasks.QUEUED_WARN_AFTER``
  (10 minutes) ago -- a project's own copy of the post_save receiver asks
  for every queued save --, after that as a WARNING. A lost task is
  re-queued with the admin action "Reparse" or ``parse(id, force=True)``.
  Before, a re-save re-queued it. If sending the tasks fails (broker down),
  the layer is marked FAILED with the error in its parse log, the other
  layers of the same commit still get their tasks, and ``save()`` does not
  raise (before, the error rolled the save back, or raised from ``save()``
  outside a transaction).
* Fixed: band mean and std were read from statistics stored in the source
  file. GeoTIFFs written by ArcGIS Pro store ``STATISTICS_MEAN =
  STATISTICS_STDDEV = -9999`` ("not computed"), and those placeholders were
  saved as the layer's statistics (6,355 of 6,368 band rows on one
  production database). The parser now computes min/max/mean/std from the
  pixels; for a band without valid pixels, where GDAL cannot, it keeps the
  statistics the file stores, as before (the layer parses with no tiles).
  Re-parse layers to replace stored placeholders.

Time-series endpoints (see ``docs/timeseries.rst``, "Endpoints"):

* NEW: ``timeseries/tiles/<datavar>/<z>/<x>/<y>.<png|jpg|tif>`` (url name
  ``timeseries-tiles``): a statistic (``stat=`` mean, median, min, max,
  sum, std, var) of the series over ``start=``/``end=`` (django-nginx's
  ``start_date=``/``end_date=`` are accepted as aliases), or the values of
  one ``date=`` (``stat`` is ignored for one date, as in django-nginx),
  optionally limited by ``area=`` and ``fc_day=``, rendered with the TMS
  view's ``colormap``/``legend``/``store``/``entries`` handling (``.tif``:
  float32 GeoTIFF of the statistic). Layers of one date are averaged per
  pixel first, ignoring nodata and NaN, as django-nginx does. A request
  selecting more than ``RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST`` layers
  (new setting, default 120) is refused with 400.
* NEW: ``timeseries/dates/<datavar>`` (``timeseries-dates``): the dates,
  newest first, and the forecast lead days per date.
* NEW: ``timeseries/pixel/<datavar>/<x>/<y>`` (``timeseries-pixel``): the
  series' values at a Web Mercator point (strict JSON, null for nodata and
  NaN), for ``date=`` or ``start=``/``end=`` (aliases as above, all
  optional), or one statistic over them with ``stat=``. A request selecting more
  than ``RASTER_TIMESERIES_MAX_POINT_LAYERS`` layers (new setting, default
  1000, not yet measured) is refused with 400. The dates and point urls
  accept an optional trailing slash.
* NEW: forecasts are known by name, as in django-nginx: with the new
  setting ``RASTER_TIMESERIES_FORECAST_SUFFIX`` (default ``'fc'``; None or
  ``''`` turns the rule off), the tile and point endpoints require
  ``fc_day`` for a ``datavar`` ending in the suffix and refuse it for any
  other (400). The dates endpoint takes an optional ``fc_day`` for a
  forecast variable and refuses it for others. (django-raster-timeseries
  reads the same setting for its filename convention, but defaults it to
  None.)
* NEW: ``raster.tiles.lookup.get_raster_pixel_values()``: the band 0 values
  of many layers at one point in one query (PostGIS ``ST_Value``), with the
  same per-layer tile choice as ``get_raster_tiles()``; a point within a
  few float ulps of a tile boundary, which Python and PostGIS can place in
  different tiles, gets a second query for the neighbouring tiles across
  the near edges. A point in the outer half of an edge pixel of the world
  is read at that pixel's centre (PostGIS placed points on the world's east
  and south edges outside the raster at some zoom levels).
* NEW: ``RasterView.get_default_colormap()`` and ``get_default_range()``:
  the TMS view's fallbacks (the layer's legend; its stored min/max for a
  continuous colormap without ``range``) are now methods a subclass can
  override. The TMS view's output is unchanged.
* The tile, point and dates endpoints use only layers whose parse status
  is FINISHED (as ``series_band_statistics``): a layer still being parsed
  has only part of its tiles, a failed one none. A layer without a parse
  status is left out too. The dates endpoint so lists only dates that can
  be drawn.
* Dates are strict ``YYYY-MM-DD``: unpadded dates such as ``2026-1-2`` are
  refused with 400 (django-nginx accepts them).
* The endpoints answer 404 (JSON) while ``RASTER_TIMESERIES_MODEL`` is unset
  or empty, 400 (JSON) for a colormap or legend expression requested by
  the client that the renderer cannot apply (logged as a warning on
  ``raster.timeseries_views``), and 404 (JSON) for an unknown legend. A
  renderer error with the default legend or grayscale is a server error
  (500).
* Known behaviour of the time-series tiles: a continuous colormap without
  ``range``, and the grayscale default, get the range the statistic can
  take (the series' stored min/max, widened for sum and narrowed for
  std/var), which can look washed out; the empty tile is the TMS view's (a
  256 px transparent image in the requested format, also for ``.tif`` and
  whatever ``RASTER_TILESIZE`` is); errors are JSON ``{"error": ...}``,
  where the older views answer with Django's plain "Bad Request" page.

Existing views (TMS, algebra, pixel, export):

* BEHAVIOUR: with a continuous colormap, pixels exactly at the range's
  minimum or maximum are now drawn in every tile. Before, they were
  transparent in tiles without any nodata pixel (and drawn in tiles with
  one), so PNG output of fully covered tiles changes at those values. A
  range whose minimum equals its maximum is the extreme case: fully covered
  tiles go from entirely transparent to entirely drawn (values equal to it
  in the ``to`` colour, all others in ``from``), as tiles with nodata
  already were.

* BEHAVIOUR: a ``colormap`` parameter that is not a JSON object, or whose
  colours or ``range`` cannot be read (or whose range is not finite), and
  an ``enhance_*`` factor that is not a finite number, are answered with
  400; before, most of these were a 500. A ``legend`` title that matches no
  legend is a 404, as an unknown legend id already was (before: a 500).
* Fixed: ``.jpg`` tiles failed with a 500 (Pillow refuses to write RGBA as
  JPEG); they are now drawn over black, so nodata is black as the docs
  describe.

Packaging and compatibility:

* MIGRATION: new ``raster.0040_alter_legend_id_alter_legendentry_id_and_more``
  turns the ``id`` of Legend, LegendEntry, LegendSemantics, RasterLayer,
  RasterLayerBandMetadata, RasterLayerMetadata, RasterLayerParseStatus and
  RasterLayerReprojected (and the foreign keys to them) into ``bigint``, and
  ``RasterConfig.default_auto_field`` is now ``BigAutoField``. The file is a
  verbatim copy of the 0040 that ``makemigrations`` generated inside
  site-packages for projects using ``BigAutoField`` with earlier versions, so
  databases that already applied it see nothing to migrate; others get the
  column change on ``migrate``. ``RasterTile.rid`` is unchanged.
  On a database that has not applied it, the migration rewrites
  ``raster_rastertile`` (its ``rasterlayer_id`` column becomes ``bigint``),
  including the out-of-line raster data, under an ACCESS EXCLUSIVE lock in
  one transaction: plan downtime and free disk space at least the table's
  size. The alternative is ``migrate raster 0040 --fake``, which keeps the
  32-bit columns (fine while ids stay below 2**31). See
  ``docs/installation.rst`` ("Upgrading to migration 0040") for how to tell
  which case applies, including the "Conflicting migrations" case.
* Packaging moved from ``setup.py`` to ``pyproject.toml``. Requires Python
  >= 3.11 and Django >= 5.2.20, < 6.2 (5.2 LTS, 6.0, 6.1); Django 4.2 and 5.1
  (both past end of support) and Python 3.10 (past end of life, and dropped
  by Pillow 13) are no longer supported. Minimum versions are the lowest
  releases without known security advisories (pip-audit, 2026-12-19):
  Django 5.2.20, Pillow 13.0, and boto3 1.34.63 for the ``s3`` extra (the
  first whose botocore accepts urllib3 2.x). celery and boto3 are no longer
  required: install the ``celery`` extra for ``RASTER_USE_CELERY = True``
  and the ``s3`` extra for ``s3://`` source urls. Using either feature
  without its package raises ``ImproperlyConfigured`` naming the extra;
  synchronous parsing works without celery.
* Fixed: the stored reprojected copy of a raster (``store_reprojected``) was
  written before GDAL had flushed its pixels and held only nodata, so every
  parse that reused it -- the per-zoom celery tasks and any re-parse without
  a data change -- produced no tiles from zoom level 10 up (celery) or none
  at all (re-parse). Seen with GDAL 3.6.2 and 3.10.3; copies stored by
  earlier versions with such GDAL builds are likely all-nodata too, so
  check or delete them (``RasterLayerReprojected``) before re-parsing.
* Fixed: ``raster.rasterize.rasterize()`` passed GDAL an options list without
  the terminating NULL, which could crash the process (segfault seen with
  GDAL 3.6 and 3.10 when ``all_touched`` and ``add`` were both set).
* Fixed: raster algebra ``NULL`` comparisons failed with numpy 1.24 - 1.26
  (``numpy.bool``).
* pyparsing: use the snake_case API (pyparsing 3.3 deprecates camelCase).
* BEHAVIOUR (numpy >= 2): continuous value-count keys are ``'(0.0, 10.0)'``
  again; with numpy 2 they had become ``'(np.float64(0.0), np.float64(10.0))'``.
* Tests run in Docker (``docker-compose.test.yml``) against the installed
  wheel on Python 3.11-3.14, Django 5.2-6.1, GDAL 3.6 and 3.10.

0.8
---
* Django 3.0 compatability.

0.7
---
* Fixed array field default.
* Fixed tms endpoint for tif format requests of empty tiles.

0.6
---
* BREAKING CHANGE: Dropped support for Python 2.

* Changed alpha channel handling on RGB endpoint. The alpha channel is now
  switched off by default. To activate it, add the ``alpha`` query parameter
  to the rgb request.

* Added enhancers from the ``PIL.ImageEnhance`` to the tiles endpoints. Tiles
  can now be enhanced dynamically.

* The RGB endpoint now supports the band accessor syntax similar to the
  regular algebra endpoint.

* Single pixel value lookups by coordinates from algebra expressions can now be
  requested.

* Added option to add direct s3 links that download data from s3 using boto3.
  This allows specifying private or requester-pays buckets as raster source.

* Made it possible to request TIFF tiles on the TMS, Algebra and RGB endpoints.

* Updated dependency versions to latest respective releases.

0.5
---
* Added ``memory_efficient`` flag to value count aggregator. The value counts
  are now computed after collecting the complete array of data for the value
  count area. This might require a lot of memory, a tile-by-tile based
  computation can be activated with this flag.

* Fixed bug when computing continuous histograms over multiple tiles. The
  histogram now has consistent breaks.

* A histogram breaks range can now be specified on the value count aggregation.

0.4
---

* Fixed bug for nodata None on the raster algebra parser.
  See https://github.com/geodesign/django-raster/issues/20.

* Changed raster legend related model structure. The new
  structure has direct foreign keys from the legend entry to the legend. This
  removes the need for an intermediate through table.

* Unified the TMS and the Algebra Views into one single view.

* Simplified the url structure, the format type keyword now does not
  include the "." anymore.

* Celery 4.0 is now a requirement.
