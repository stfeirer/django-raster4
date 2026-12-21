========
Settings
========
A list of available settings to customize django-raster's behavior.

Asynchronous raster parsing
---------------------------
Determines whether to use celery tasks for parsing raster layers. It is highly
recommended to configure celery, as raster parsing can take quite a while and
the parsing through normal web requests will often timed out, even for medium
sized raster.
::

    RASTER_USE_CELERY = False

Parser working directory
------------------------
Use this to specify a custom working directory used by the django-raster
package when parsing raster files. This is where intermediate files are stored.
Defaults to the normal temporary directory of the machine.
::

    RASTER_WORKDIR = None


All in one parse task
---------------------
For some applications where the size of the rasters is small, the distributed
raster parsing might have more overhead than gain. The distributed parsing can
be disactivated with the following setting. If it is set to ``True``, rasters
are parsed in single celery tasks.
::

    RASTER_PARSE_SINGLE_TASK = True

Parse Batch Size
----------------
During parsing of a raster, tiles are written to the database in batches, using
the ``bulk_create`` method. The size of each batch in the loop can be controlled
by using the setting below. Defaults to 500 tiles.
::

    RASTER_BATCH_STEP_SIZE = 500

Tile size
---------
The width and height in pixels of the stored tiles. The parser cuts layers
into tiles of this size, and the tile lookup, the tile scale and the
time-series views read the same setting, so change it only before layers are
parsed: a layer parsed with another size is resampled to the current one when
the time-series tile view serves it (see :doc:`timeseries`). Defaults to 256.
The companion package django-raster-timeseries never reads this setting and
assumes 256 x 256 tiles, so leave it at 256 in a project that uses it.
::

    RASTER_TILESIZE = 256

Export size limit
-----------------
The most pixels the ``export`` endpoint (``ExportView``, an algebra result
for a tile range) will build. A request whose tile range covers more is
refused with 400 ("Export raster too large."). The check counts 256 x 256
pixels per tile. Defaults to 100,000,000 (10,000 x 10,000).
::

    RASTER_EXPORT_MAX_PIXELS = 100000000

Time-series model
-----------------
The ``RasterLayer`` subclass the ``raster.timeseries`` helpers use, as
``"app_label.ModelName"``. It must have ``date`` and ``datavar`` fields
(``raster.models.TimeSeriesRasterLayerMixin`` provides them). Unset by
default; the helpers then raise ``ImproperlyConfigured`` unless they are
given ``model=``. See :doc:`timeseries`.
::

    RASTER_TIMESERIES_MODEL = 'myapp.MyRasterLayer'

Layers per time-series tile
---------------------------
The most layers one request to the time-series tile endpoint may select;
more are refused with 400. Every selected layer's tile is read and decoded,
so this caps the work of one tile request. A positive integer; defaults to
120. See :doc:`timeseries`.
::

    RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST = 120

Layers per time-series point request
------------------------------------
The most layers one request to the time-series point endpoint may select;
more are refused with 400. The default is provisional (not measured). A
positive integer; defaults to 1000.
::

    RASTER_TIMESERIES_MAX_POINT_LAYERS = 1000

Bands per time-series point request
-----------------------------------
The most bands the time-series point endpoint reads with ``bands=all``
(one database query per band); layers with more bands are refused with
400. A positive integer; defaults to 16 (provisional).
::

    RASTER_TIMESERIES_MAX_POINT_BANDS = 16

Forecast variable suffix
------------------------
A ``datavar`` ending in this suffix is a forecast: the time-series tile and
point endpoints require ``fc_day`` for it and refuse ``fc_day`` for any
other ``datavar``, as django-nginx does. None or ``''`` turns the rule off.
Defaults to ``'fc'``. (django-raster-timeseries reads the same setting for
its filename convention, and its default is also ``'fc'``.)
::

    RASTER_TIMESERIES_FORECAST_SUFFIX = 'fc'

Access to the raster views
--------------------------
The views in ``raster.urls`` check permission classes before anything
else, one setting per capability, in the same design as
django-raster-timeseries' ``RASTER_TIMESERIES_*_PERMISSION_CLASSES`` (same
capability names). A setting that is missing, None or an empty list
refuses every request with ``403 {"detail": "Authentication credentials
were not provided."}`` (JSON, on every view: django-nginx's body), and a
WARNING is logged once per process naming the setting. This is the
default: nothing is served until the project decides who may see it. The
system check ``raster.W001`` (a Warning) lists the unset settings, and
``raster.E001`` (an Error) a setting that is a string or names a class that
cannot be imported. Both are reported only when the project serves one of
raster's views (``raster.urls`` under any prefix or namespace, or one of its
views mounted on its own): a project that installs ``raster`` without
mounting its urls gets neither.

==========================================  =============================================================
Setting                                     Views
==========================================  =============================================================
``RASTER_TILE_PERMISSION_CLASSES``          ``tiles/``, ``algebra/``, ``timeseries/tiles/``,
                                            ``timeseries/rgb/`` as ``.png`` or ``.jpg``
``RASTER_EXPORT_PERMISSION_CLASSES``        ``export``, and ``.tif`` (raw data) of ``tiles/``,
                                            ``algebra/``, ``timeseries/tiles/`` and ``timeseries/rgb/``
``RASTER_JSON_DATA_PERMISSION_CLASSES``     ``pixel/``, ``timeseries/pixel/``
``RASTER_DISCOVERY_PERMISSION_CLASSES``     ``timeseries/dates/``
``RASTER_LEGEND_PERMISSION_CLASSES``        ``legend``, ``legend/<id>``
==========================================  =============================================================

Each is a list of classes, as dotted paths (or classes). A class needs a
``has_permission(self, request, view)`` method returning True or False, as
in Django REST Framework. ``request`` is Django's ``HttpRequest``, not
DRF's ``Request``: a DRF permission class works here only if it reads what
an ``HttpRequest`` has (``request.user``, ``request.META``,
``request.method``), not ``request.auth`` or ``request.query_params``.
Every listed class must allow the request. The package has ``AllowAny``,
``IsAuthenticated`` and ``IsAdminUser`` (staff) in ``raster.permissions``.
Unlike DRF, an empty list refuses. A string instead of a list, or a path
that cannot be imported, raises ``ImproperlyConfigured`` (a 500) on every
request until the setting is fixed.
::

    RASTER_TILE_PERMISSION_CLASSES = ['raster.permissions.AllowAny']
    RASTER_EXPORT_PERMISSION_CLASSES = ['myproject.permissions.CanExport']
    RASTER_JSON_DATA_PERMISSION_CLASSES = ['raster.permissions.IsAuthenticated']
    RASTER_DISCOVERY_PERMISSION_CLASSES = ['raster.permissions.AllowAny']
    RASTER_LEGEND_PERMISSION_CLASSES = ['raster.permissions.AllowAny']

What the tiles capability gives away: a client allowed to fetch PNG tiles
chooses the ``colormap`` and its ``range``. A continuous colormap from black
to white over ``"range": [-0.5, 254.5]`` (or a discrete colormap with one
colour per value) draws each integer pixel value as its own colour, so the
PNG carries the values exactly (checked: 13,207 of 13,207 pixels of an
8-bit layer recovered from the red channel); other ranges recover other
value windows. ``RASTER_TILE_PERMISSION_CLASSES`` therefore grants read
access to the data values themselves, not only to pictures of them: grant it
only where the data itself may be seen. Refusing request colormaps would be
the only way to prevent this, and the package does not do that.

Parse subclasses on save
------------------------
Whether saving an instance of a ``RasterLayer`` subclass (multi-table or
proxy) resets and parses it like a ``RasterLayer``. Defaults to ``True``;
``False`` restores the behaviour of earlier versions, where only
``RasterLayer`` itself was handled.
::

    RASTER_SUBCLASS_SIGNALS = True

S3 Endpoint URL
----------------
Set the S3 compatible endpoint used when retrieving raster tile sources from S3.
::

    RASTER_S3_ENDPOINT_URL = "http://localhost:4572"
