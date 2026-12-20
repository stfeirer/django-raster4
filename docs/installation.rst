============
Installation
============
Django-raster requires ``Django >= 1.9`` configured with a `PostGIS`__ backend
and the `GDAL`__ library. The use of `Celery`_ is highly recommended (see
below).

__ https://docs.djangoproject.com/en/1.9/ref/contrib/gis/install/postgis/
__ https://docs.djangoproject.com/en/1.9/ref/contrib/gis/install/geolibs/#gdal

The package is available on PyPI, you can install it with::

    pip install django-raster

To integrate the package into Django, add ``raster`` to your
``INSTALLED_APPS`` setting like this::

    INSTALLED_APPS = (
        ...
        'raster',
    )

Django-raster has its own url structure (to serve raster data through a
``TMS`` endpoint for instance). To activate those urls, add the raster
urls to your main urlconf::

    urlpatterns = [
        ...
        url(r'^raster/', include('raster.urls')),
    ]

Finally, migrate your database to create the tables required by django-raster::

    python manage.py migrate


Distributed Task Management
----------------------------
Django-raster works best with `Celery`_, a distributed task queue manager.
Parsing raster files is a process that will time out most of the time if done
through regular http requests. If `Celery`_ is installed, several long running
tasks will be executed asynchronously in django-raster.

If you have `Celery`_ configured for your project, add the following
to your project's settings to tell django-raster to use it::

    RASTER_USE_CELERY = True

.. _Celery: http://celeryproject.org


Upgrading to migration 0040
---------------------------
Migration ``raster.0040_alter_legend_id_alter_legendentry_id_and_more``
turns the ids of eight django-raster tables, and the foreign keys to them,
into ``bigint``. It is a copy of the migration ``makemigrations`` generated
inside site-packages for projects with ``DEFAULT_AUTO_FIELD =
BigAutoField`` and earlier versions of the package. Check which case your
database is in before running ``migrate``::

    SELECT name FROM django_migrations WHERE app = 'raster' AND name LIKE '0040%';

* **0040_alter_legend_id_alter_legendentry_id_and_more is listed.** Nothing
  to do: ``migrate`` sees it as applied.
* **Another 0040 is listed** (one ``makemigrations`` generated inside
  site-packages under a different name). pip removes only the files it
  installed, so that generated file can survive an upgrade next to this
  package's 0040, and ``migrate`` then stops with "Conflicting migrations
  detected". Compare the two files; if they make the same change, delete
  the leftover file from ``site-packages/raster/migrations/``, record this
  package's migration as applied with
  ``manage.py migrate raster 0040_alter_legend_id_alter_legendentry_id_and_more --fake``,
  and point your own migrations that depend on the old name at the new one.
* **No 0040 is listed** (the database was built with a version that stopped
  at 0039). Choose one of:

  - **Run it.** The migration rewrites ``raster_rastertile`` -- including the
    raster data stored out of line (TOAST) -- and the smaller tables under an
    ACCESS EXCLUSIVE lock, in one transaction. Tiles can be neither read nor
    written until it ends, and the database needs free disk space of at least
    the table's size while it runs::

        SELECT pg_size_pretty(pg_total_relation_size('raster_rastertile'));

    The SQL (``manage.py sqlmigrate raster 0040`` on a database at 0039)
    includes, for the tile table::

        SET CONSTRAINTS "raster_rastertile_rasterlayer_id_5adf9f02_fk_raster_ra" IMMEDIATE; ALTER TABLE "raster_rastertile" DROP CONSTRAINT "raster_rastertile_rasterlayer_id_5adf9f02_fk_raster_ra";
        ALTER TABLE "raster_rasterlayer" ALTER COLUMN "id" TYPE bigint USING "id"::bigint;
        ALTER TABLE "raster_rastertile" ALTER COLUMN "rasterlayer_id" TYPE bigint USING "rasterlayer_id"::bigint;
        ALTER TABLE "raster_rastertile" ADD CONSTRAINT "raster_rastertile_rasterlayer_id_5adf9f02_fk" FOREIGN KEY ("rasterlayer_id") REFERENCES "raster_rasterlayer" ("id") DEFERRABLE INITIALLY DEFERRED;

    (the constraint name hashes depend on the database).
  - **Fake it**: ``manage.py migrate raster 0040 --fake``. The columns stay
    32-bit integers while Django's model state says ``bigint``. That works
    as long as ids stay below 2**31 (2,147,483,647); run the migration
    properly before then, in a maintenance window.
