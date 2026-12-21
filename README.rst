django-raster4
==============

django-raster4 provides raster data integration for Django projects with a
PostGIS database backend: ingest of raster files into PostGIS tiles, a Tile
Map Service (TMS) endpoint, raster algebra, legends and export.

This is a fork of django-raster4 by Alexandre Serra, which is itself a Django
4 port of `django-raster <https://github.com/geodesign/django-raster>`_ by
Daniel Wiesmann and Mike Flaxman. The fork point is commit ``777cb66`` of the
amserra/django-raster4 repository. The original authors are credited in
``pyproject.toml`` and in the licence file, ``LICENSE`` (BSD 3-clause,
copyright Daniel Wiesmann and Mike Flaxman), which is kept as it was.

The ``timeseries`` branch of this fork adds:

* support for current Django, Python and numpy releases (see
  "Requirements" below);
* a time-series layer model (``TimeSeriesRasterLayerMixin``) and lookup
  helpers (``raster.timeseries``);
* time-series endpoints: tiles of a statistic over dates, colour images of
  three bands with stretches (``timeseries/rgb``), dates and point values;
* access control for ``raster.urls``: every view refuses requests (403)
  until the ``RASTER_*_PERMISSION_CLASSES`` settings are set;
* automatic parsing of ``RasterLayer`` subclasses on save;
* band statistics computed from the pixels at parse time;
* a Docker test harness.

The details are in ``docs/timeseries.rst`` and ``CHANGELOG.rst``. The
documentation sources are in ``docs/`` (Sphinx, start at ``docs/index.rst``).

Requirements
------------

* Python 3.11 or newer
* Django 5.2.20 or newer, below 6.2 (5.2 LTS, 6.0 and 6.1 are tested)
* PostgreSQL with the PostGIS and ``postgis_raster`` extensions, and the GDAL
  library
* numpy 1.24 or newer, Pillow 13.0 or newer, pyparsing 3.0.9 or newer,
  django-colorful 1.3 or newer (installed by pip)

The version is ``1.0.0`` (``pyproject.toml``); 1.0.0 is a major version because of the breaking changes listed in ``CHANGELOG.rst``.

Installation
------------

This version is not on PyPI. Install it from git; the command works only
once the ``timeseries`` branch has been pushed to
https://github.com/stfeirer/django-raster4::

    pip install "django-raster4 @ git+https://github.com/stfeirer/django-raster4@timeseries"

Two optional extras add packages that are not installed by default:

* ``celery`` adds ``celery>=5.3``. It is needed for
  ``RASTER_USE_CELERY = True`` (asynchronous parsing).
* ``s3`` adds ``boto3>=1.34.63``. It is needed for ``s3://`` source URLs on
  ``RasterLayer.source_url``.

For example, with both extras::

    pip install "django-raster4[celery,s3] @ git+https://github.com/stfeirer/django-raster4@timeseries"

Using either feature without its extra raises ``ImproperlyConfigured`` with
the matching ``pip install`` command. Without the celery extra, raster layers
are parsed synchronously.

Then add ``raster`` to ``INSTALLED_APPS``, add ``raster.urls`` to the urlconf
and run ``python manage.py migrate``. ``docs/installation.rst`` has the
steps.

Upgrading an existing database
------------------------------

Migration ``0040`` turns the ids of eight django-raster tables into
``bigint``. On a database that has not applied it yet, ``migrate`` rewrites
the tile table under an exclusive lock. Read the section "Upgrading to
migration 0040" in ``docs/installation.rst`` before running ``migrate`` on an
existing database.

Tests
-----

The tests run in Docker against the installed wheel, in six cells
(``prodlike``, ``current``, ``dj6``, ``dj61``, ``floor`` and ``core``). To
build and run one cell, run these two commands in turn::

    docker compose -f docker-compose.test.yml build current

::

    docker compose -f docker-compose.test.yml run --rm current

The last line of the output starts with ``HARNESS SUMMARY``. The cells, build
step and options are described in ``docs/testing.rst``.
