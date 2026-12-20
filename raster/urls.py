from django.urls import re_path as url
from raster.timeseries_views import TimeSeriesDatesView, TimeSeriesPixelView, TimeSeriesRgbView, TimeSeriesTileView
from raster.views import AlgebraView, ExportView, LegendView

urlpatterns = [

    # Normal raster tiles endpoint
    url(
        r'^tiles/(?P<layer>[^/]+)/(?P<z>[0-9]+)/(?P<x>[0-9]+)/(?P<y>[0-9]+).(?P<frmt>png|jpg|tif)$',
        AlgebraView.as_view(),
        name='tms',
    ),

    # Raster algebra endpoint
    url(
        r'^algebra/(?P<z>[0-9]+)/(?P<x>[0-9]+)/(?P<y>[0-9]+).(?P<frmt>jpg|png|tif)$',
        AlgebraView.as_view(),
        name='algebra',
    ),

    # Pixel value endpoint
    url(
        r'^pixel/(?P<xcoord>-?\d+(?:\.\d+)?)/(?P<ycoord>-?\d+(?:\.\d+)?)$',
        AlgebraView.as_view(),
        name='pixel',
    ),

    # Raster legend endpoints.
    url(
        r'^legend$',
        LegendView.as_view(),
        name='legend',
    ),
    url(
        r'^legend/(?P<legend_id>[^/]+)$',
        LegendView.as_view(),
        name='legend-detail',
    ),

    # Exporter endpoint
    url(
        r'^export$',
        ExportView.as_view(),
        name='export',
    ),

    # Time-series endpoints (RASTER_TIMESERIES_MODEL, see docs/timeseries.rst)
    url(
        r'^timeseries/tiles/(?P<datavar>[^/]+)/(?P<z>[0-9]+)/(?P<x>[0-9]+)/(?P<y>[0-9]+)\.(?P<frmt>png|jpg|tif)$',
        TimeSeriesTileView.as_view(),
        name='timeseries-tiles',
    ),
    url(
        r'^timeseries/rgb/(?P<datavar>[^/]+)/(?P<z>[0-9]+)/(?P<x>[0-9]+)/(?P<y>[0-9]+)\.(?P<frmt>png|jpg|tif)$',
        TimeSeriesRgbView.as_view(),
        name='timeseries-rgb',
    ),
    url(
        r'^timeseries/dates/(?P<datavar>[^/]+)/?$',
        TimeSeriesDatesView.as_view(),
        name='timeseries-dates',
    ),
    url(
        r'^timeseries/pixel/(?P<datavar>[^/]+)/(?P<xcoord>-?\d+(?:\.\d+)?)/(?P<ycoord>-?\d+(?:\.\d+)?)/?$',
        TimeSeriesPixelView.as_view(),
        name='timeseries-pixel',
    ),
]
