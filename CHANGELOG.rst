django-raster change log
========================

unreleased
----------
* Band histograms are now binned over the band's actual min/max instead of
  being snapped outward to whole numbers. Bands whose values sit inside a
  single integer interval -- fractions, ratios, indices, probabilities --
  previously had their histogram flattened into a handful of buckets, or into
  a single bucket for narrow ranges. Affects newly parsed layers only;
  re-parse existing ones to rebuild their histograms.
* Added ``raster.apps.RasterConfig`` pinning ``default_auto_field`` to
  ``AutoField``. Without it a project set to ``BigAutoField`` (the
  ``startproject`` default since Django 3.2) makes ``makemigrations`` try to
  write ``AlterField`` migrations for eight django-raster models into the
  installed package. No schema change: ``AutoField`` is what the existing
  migrations already create.

0.1.0.dev0 (branch ``timeseries``)
----------------------------------
Packaging and compatibility; no new features.

* MIGRATION: new ``raster.0040_alter_legend_id_alter_legendentry_id_and_more``
  turns the ``id`` of Legend, LegendEntry, LegendSemantics, RasterLayer,
  RasterLayerBandMetadata, RasterLayerMetadata, RasterLayerParseStatus and
  RasterLayerReprojected (and the foreign keys to them) into ``bigint``, and
  ``RasterConfig.default_auto_field`` is now ``BigAutoField``. The file is a
  verbatim copy of the 0040 that ``makemigrations`` generated inside
  site-packages for projects using ``BigAutoField`` with earlier versions, so
  databases that already applied it see nothing to migrate; others get the
  column change on ``migrate``. ``RasterTile.rid`` is unchanged.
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
