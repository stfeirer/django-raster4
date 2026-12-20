=======
Testing
=======
The test suite runs in Docker, against the installed package and not against
the source folder. ``docker-compose.test.yml`` defines one PostGIS server
(``postgis/postgis:16-3.4``, the version production uses) and six test "cells".
Each cell is a Python / Django / GDAL combination.

==========  ==========  ============  ======================================
Cell        Python      Django        Notes
==========  ==========  ============  ======================================
prodlike    3.12.8      5.2 LTS       GDAL 3.6.2, numpy 2.3.3: the
                                      production stack
current     3.14        5.2 LTS       GDAL 3.10
dj6         3.14        6.0           GDAL 3.10
dj61        3.14        6.1           GDAL 3.10
floor       3.11        5.2.20        GDAL 3.6.2; exactly the lowest
                                      versions declared in
                                      ``pyproject.toml``, extras included
core        3.14        5.2 LTS       as ``current`` but without the
                                      ``celery`` and ``s3`` extras
==========  ==========  ============  ======================================

The cells are listed in the header of ``docker-compose.test.yml``, which is
the source for this table.

Running a cell
--------------
Build the cell's image once (and again after a change to ``Dockerfile.test``
or to the cell's file in ``docker/test/requirements/``)::

    docker compose -f docker-compose.test.yml build current

Then run it::

    docker compose -f docker-compose.test.yml run --rm current

The cells share one database server, but each uses its own database name
(``raster_<cell>``), so they can run one after another.

What a run does
---------------
``docker/test/run-tests.sh`` runs these steps in the container:

1. Builds a wheel from the tree mounted at ``/src`` and installs it. The
   image holds only the interpreter, the system GDAL/GEOS/PROJ libraries and
   the cell's pinned Python dependencies, not the package.
2. Runs ``pip check``.
3. Prints the environment (``docker/test/env_report.py``).
4. Runs the test suite from a copy of ``tests/``, so ``raster`` can only be
   imported from site-packages.
5. Runs ``makemigrations raster --check --dry-run``, which fails if the models
   and the migrations disagree.
6. Runs the test suite a second time with ``DeprecationWarning`` and
   ``FutureWarning`` turned into errors.

The last line of the output is a one-line summary that starts with
``HARNESS SUMMARY cell=<cell>`` and lists the result of each step. The
container's exit status is non-zero if any step failed. If the wheel cannot be
built or installed, the summary is ``HARNESS SUMMARY cell=<cell>
wheel=FAILED`` or ``install=FAILED``.

Options
-------
* ``STRICT``: ``STRICT=0`` skips the second, warnings-as-errors run.
  Default ``1``.
* ``RASTER_SRC``: folder to test instead of this repository. It is mounted
  read-only at ``/src``. Default: the current folder.

The ``core`` cell also sets ``RASTER_USE_CELERY=0`` and ``EXPECT_NO_EXTRAS=1``
in its environment, so the suite runs with synchronous parsing and checks that
celery and boto3 are absent.

The database needs the ``postgis_raster`` extension. The test server adds it
to ``template1`` (``docker/test/initdb/20_postgis_raster.sql``), so the test
databases Django creates have it. A project's own database needs
``CREATE EXTENSION postgis_raster;`` as well.
