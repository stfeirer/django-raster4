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

Forecast variable suffix
------------------------
A ``datavar`` ending in this suffix is a forecast: the time-series tile and
point endpoints require ``fc_day`` for it and refuse ``fc_day`` for any
other ``datavar``, as django-nginx does. None or ``''`` turns the rule off.
Defaults to ``'fc'``. (django-raster-timeseries reads the same setting for
its filename convention, with default None.)
::

    RASTER_TIMESERIES_FORECAST_SUFFIX = 'fc'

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
