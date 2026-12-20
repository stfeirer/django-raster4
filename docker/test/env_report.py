"""
Print the cell's versions and check that `raster` is the installed wheel.

Exit status 1 if `raster` is imported from anywhere but site-packages, or if
EXPECT_NO_EXTRAS=1 and celery or boto3 is importable.
"""
import importlib.metadata as md
import importlib.util
import os
import platform
import sys

import django

django.setup()

import raster  # noqa: E402
from django.contrib.gis.gdal import gdal_full_version  # noqa: E402
from django.contrib.gis.geos import geos_version  # noqa: E402

ok = True


def version(dist):
    try:
        return md.version(dist)
    except md.PackageNotFoundError:
        return '-'


print('python', platform.python_version())
for dist in ('Django', 'numpy', 'Pillow', 'pyparsing', 'django-colorful', 'celery',
             'kombu', 'boto3', 'psycopg2-binary', 'django-raster4'):
    print(dist, version(dist))
print('GDAL', gdal_full_version().decode())
print('GEOS', geos_version().decode())

where = os.path.dirname(raster.__file__)
print('raster imported from', where)
if 'site-packages' not in where:
    print('ERROR: raster is not imported from site-packages')
    ok = False

if os.environ.get('EXPECT_NO_EXTRAS') == '1':
    for mod in ('celery', 'boto3'):
        if importlib.util.find_spec(mod) is not None:
            print('ERROR: %s is installed in the core-only cell' % mod)
            ok = False
    print('core-only cell: celery and boto3 absent' if ok else '')

sys.exit(0 if ok else 1)
