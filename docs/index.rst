=============
Django Raster
=============
Django-raster provides raster data functionality for Django projects with a
PostGIS database backend. It is based on the Django internal raster data type
`RasterField`__ and GDAL bindings through `GDALRaster`__.

This documentation covers django-raster4, a fork of `django-raster`__ that
runs on current Django (5.2 LTS to 6.1) and Python (3.11 and newer). The fork
is `hosted on GitHub`__; its ``timeseries`` branch adds time-series layers,
see :doc:`timeseries`. To install it, see :doc:`installation`; to run its
tests, see :doc:`testing`.

__ https://docs.djangoproject.com/en/dev/ref/contrib/gis/model-api/#rasterfield
__ https://docs.djangoproject.com/en/dev/ref/contrib/gis/gdal/#raster-data-objects
__ https://github.com/geodesign/django-raster
__ https://github.com/stfeirer/django-raster4

Contents
--------

.. toctree::
    :maxdepth: 1

    installation
    introduction
    parser
    tms
    algebra
    timeseries
    settings
    testing
    ref/index

Indices and tables
------------------

* :ref:`genindex`
* :ref:`modindex`
