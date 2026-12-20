"""
Basic time-series endpoints: tiles of a statistic over a date range, the
dates of a series, and the values of a series at a point.

These read the series through ``raster.timeseries`` (the model named in
``RASTER_TIMESERIES_MODEL``) and the tiles through
``raster.tiles.lookup``. Classification breaks, legends beyond the colormap
handling of the TMS view, export, analysis and caching are not part of
django-raster; see ``docs/timeseries.rst``.

Rules shared by the endpoints (they follow django-nginx's live views, which
these replace for projects that only need the basics):

* Several layers on one date (e.g. areas that overlap) are first averaged
  per pixel, ignoring NaN and nodata, so a pixel covered by one of them gets
  that layer's value.
* The statistic is then taken over the dates, ignoring NaN and nodata.
  ``std`` and ``var`` are the population versions (ddof=0), ``sum`` is NaN
  (transparent / null) where no date has a value. A request for one date
  (``date=``, or ``start`` equal to ``end``) ignores ``stat`` and shows that
  date's values.
* Forecasts are known by name, as in django-nginx: a ``datavar`` ending in
  ``RASTER_TIMESERIES_FORECAST_SUFFIX`` (default ``'fc'``) needs ``fc_day``,
  so the lead days of one run are never averaged together, and ``fc_day``
  on any other ``datavar`` is refused (400 both).
"""
import datetime
import json
import logging
import math
import os
import re
import uuid

import numpy
from PIL import Image
from pyparsing import ParseBaseException

from django.conf import settings
from django.contrib.gis.gdal import GDALRaster
from django.contrib.gis.gdal.raster.const import VSI_MEM_FILESYSTEM_BASE_PATH
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Min
from django.http import Http404, HttpResponse, JsonResponse
from django.views.generic import View
from raster.const import IMG_FORMATS
from raster.exceptions import RasterAlgebraException, RasterException, RasterRequestError
from raster.models import Legend, RasterLayerParseStatus
from raster.permissions import RasterPermissionMixin
from raster.stretch import linear_stretch, stretched_to_bytes
from raster.tiles.const import WEB_MERCATOR_SRID, WEB_MERCATOR_TILESIZE
from raster.tiles.lookup import MAX_LOOKUP_ZOOM, _warp_to_tile, get_raster_pixel_values, get_raster_tiles
from raster.timeseries import (
    _has_field, get_timeseries_model, series_band_distribution, series_band_statistics, timeseries_layers
)
from raster.utils import band_data_to_image
from raster.views import RasterView

logger = logging.getLogger(__name__)

MAX_LAYERS_SETTING = 'RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST'
# django-nginx's limit (tile_fastpath.MAX_LAYERS_PER_REQUEST).
DEFAULT_MAX_LAYERS_PER_REQUEST = 120

MAX_POINT_LAYERS_SETTING = 'RASTER_TIMESERIES_MAX_POINT_LAYERS'
# Provisional: not measured. The point endpoint reads one pixel per layer in
# the database, which still reads each layer's tile from disk.
DEFAULT_MAX_POINT_LAYERS = 1000

MAX_POINT_BANDS_SETTING = 'RASTER_TIMESERIES_MAX_POINT_BANDS'
# Provisional (user decision, review 1 F8): bands=all reads one band per
# database query.
DEFAULT_MAX_POINT_BANDS = 16

FORECAST_SUFFIX_SETTING = 'RASTER_TIMESERIES_FORECAST_SUFFIX'
# django-nginx's FORECAST_SUFFIX (RasterApp/forecast.py). The
# django-raster-timeseries package reads the same setting name for its
# filename convention, but defaults it to None there.
DEFAULT_FORECAST_SUFFIX = 'fc'

STATISTICS = ('mean', 'median', 'min', 'max', 'sum', 'std', 'var')
DEFAULT_STATISTIC = 'mean'

# fc_day is a PositiveSmallIntegerField in TimeSeriesRasterLayerMixin.
MAX_FC_DAY = 32767

_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_FC_DAY = re.compile(r'[0-9]{1,5}')
_BAND = re.compile(r'[0-9]{1,6}')

GDAL_FLOAT32 = 6
GDAL_FLOAT64 = 7
# GDAL types whose every value float32 holds exactly (Byte, UInt16, Int16,
# Float32, Int8); the colour endpoint's .tif is float64 for any other type.
FLOAT32_EXACT_TYPES = {1, 2, 3, 6, 14}

# The colour endpoint (TimeSeriesRgbView).
STRETCHES = ('linear', 'percentile', 'stddev', 'histeq')
DEFAULT_STRETCH = 'percentile'
STATS_MODES = ('series', 'date', 'explicit')
DEFAULT_STATS = 'series'
# Provisional defaults, not tuned on real imagery.
DEFAULT_CLIP = (2.0, 98.0)
DEFAULT_N_STD = 2.0


class TimeSeriesParameterError(Exception):
    """A query parameter of a time-series request is invalid (answered with 400)."""


def _positive_int_setting(name, default):
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ImproperlyConfigured('{} must be a positive integer, got {!r}.'.format(name, value))
    return value


def max_layers_per_request():
    """The ``RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST`` setting (default 120)."""
    return _positive_int_setting(MAX_LAYERS_SETTING, DEFAULT_MAX_LAYERS_PER_REQUEST)


def max_point_layers():
    """The ``RASTER_TIMESERIES_MAX_POINT_LAYERS`` setting (default 1000)."""
    return _positive_int_setting(MAX_POINT_LAYERS_SETTING, DEFAULT_MAX_POINT_LAYERS)


def max_point_bands():
    """The ``RASTER_TIMESERIES_MAX_POINT_BANDS`` setting (default 16, provisional)."""
    return _positive_int_setting(MAX_POINT_BANDS_SETTING, DEFAULT_MAX_POINT_BANDS)


def forecast_suffix():
    """
    The ``RASTER_TIMESERIES_FORECAST_SUFFIX`` setting (default ``'fc'``), or
    None when it is set to None or '' (no variable is a forecast by name).
    """
    value = getattr(settings, FORECAST_SUFFIX_SETTING, DEFAULT_FORECAST_SUFFIX)
    if not value:
        return None
    if not isinstance(value, str):
        raise ImproperlyConfigured('{} must be a string, None or empty, got {!r}.'.format(
            FORECAST_SUFFIX_SETTING, value))
    return value


def is_forecast_datavar(datavar):
    """True if ``datavar`` names a forecast by the forecast suffix."""
    suffix = forecast_suffix()
    return bool(suffix and datavar and datavar.endswith(suffix))


def _check_fc_day(datavar, fc_day, *, required):
    """
    django-nginx's rule (RasterApp/forecast.fc_day_param), with its wording:
    a forecast variable needs ``fc_day`` (when ``required``), any other
    variable must not have one. Off when the suffix setting is None or ''.
    """
    suffix = forecast_suffix()
    if suffix is None:
        return
    if datavar.endswith(suffix):
        if fc_day is None and required:
            raise TimeSeriesParameterError("'fc_day' is required for forecast variable '{}'.".format(datavar))
    elif fc_day is not None:
        raise TimeSeriesParameterError(
            "'fc_day' only applies to forecast variables (names ending in '{}').".format(suffix))


# Statistics over the first axis (dates), skipping NaN; mean, sum, std and var
# accumulate in float64 (float32 lost ~1.6% on std with a 1e6 offset). They
# only see pixels with at least one value: time_statistic leaves all-NaN
# pixels out, so numpy has no all-NaN slice to warn about.
_REDUCERS = {
    'mean': lambda stack, axis=0: numpy.nanmean(stack, axis=axis, dtype=numpy.float64),
    'median': numpy.nanmedian,
    'min': numpy.nanmin,
    'max': numpy.nanmax,
    'sum': lambda stack, axis=0: numpy.nansum(stack, axis=axis, dtype=numpy.float64),
    'std': lambda stack, axis=0: numpy.nanstd(stack, axis=axis, dtype=numpy.float64),
    'var': lambda stack, axis=0: numpy.nanvar(stack, axis=axis, dtype=numpy.float64),
}


def time_statistic(stack, statistic):
    """
    ``statistic`` of ``stack`` over its first axis, ignoring NaN; NaN (sum
    included) where a pixel has no value at all. A 1-d ``stack`` must hold
    at least one value.
    """
    reducer = _REDUCERS[statistic]
    # inf and -inf on one pixel give NaN with an "invalid value" warning;
    # numpy.errstate is per thread, unlike warnings.catch_warnings.
    with numpy.errstate(invalid='ignore', over='ignore'):
        if numpy.ndim(stack) < 2:
            return reducer(stack, axis=0)
        has_value = ~numpy.isnan(stack).all(axis=0)
        if has_value.all():
            # No empty pixel: reduce the stack as it is, without a copy.
            return numpy.asarray(reducer(stack, axis=0), dtype=numpy.float64)
        result = numpy.full(stack.shape[1:], numpy.nan, dtype=numpy.float64)
        if has_value.any():
            result[has_value] = reducer(stack[:, has_value], axis=0)
        return result


def statistic_value_range(statistic, low, high, dates):
    """
    The range the statistic of values in [low, high] over up to ``dates``
    dates can take; the default range of a continuous colormap.
    """
    if statistic == 'sum':
        return (min(low, dates * low), max(high, dates * high))
    if statistic in ('std', 'var'):
        # The population std of values in [low, high] is at most half the range.
        half = (high - low) / 2.0
        return (0.0, half if statistic == 'std' else half * half)
    return (low, high)


def _bad_request(message):
    return JsonResponse({'error': str(message)}, status=400)


def _not_found(message):
    return JsonResponse({'error': str(message) or 'Not found.'}, status=404)


def _timeseries_model():
    """
    get_timeseries_model(); Http404 while ``RASTER_TIMESERIES_MODEL`` is
    unset or empty, so a project that does not use the time-series endpoints
    answers them with 404 rather than 500.
    """
    if not getattr(settings, 'RASTER_TIMESERIES_MODEL', None):
        raise Http404('Time-series endpoints are not configured.')
    return get_timeseries_model()


def _param(request, name):
    """A query parameter, stripped; None when absent or empty."""
    value = request.GET.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _parse_date(name, value):
    if value is None:
        return None
    if not _DATE.fullmatch(value):
        raise TimeSeriesParameterError("'{}' must be a date as YYYY-MM-DD.".format(name))
    try:
        return datetime.date(int(value[:4]), int(value[5:7]), int(value[8:]))
    except ValueError:
        raise TimeSeriesParameterError("'{}' is not a valid date.".format(name)) from None


def _bound(request, name, alias):
    """
    (date, spelling used) of a date bound given as ``name`` or its alias
    (django-nginx's ``start_date`` / ``end_date``); giving both spellings is
    an error.
    """
    value, aliased = _param(request, name), _param(request, alias)
    if value is not None and aliased is not None:
        raise TimeSeriesParameterError("Pass either '{}' or '{}', not both.".format(name, alias))
    if aliased is not None:
        return _parse_date(alias, aliased), alias
    return _parse_date(name, value), name


def _date_range(request, *, required):
    """
    (start, end) from ``date``, or from ``start`` and ``end`` (inclusive;
    ``start_date`` and ``end_date`` are aliases). With ``required`` a date or
    both bounds must be given; otherwise either bound may be left open (None).
    """
    date = _parse_date('date', _param(request, 'date'))
    start, start_name = _bound(request, 'start', 'start_date')
    end, end_name = _bound(request, 'end', 'end_date')
    if date is not None:
        if start is not None or end is not None:
            raise TimeSeriesParameterError("Pass either 'date' or 'start' and 'end', not both.")
        return date, date
    if required and (start is None or end is None):
        raise TimeSeriesParameterError("Pass 'date', or both 'start' and 'end'.")
    if start is not None and end is not None and start > end:
        raise TimeSeriesParameterError("'{}' must not be after '{}'.".format(start_name, end_name))
    return start, end


def _statistic(request, *, default):
    value = _param(request, 'stat')
    if value is None:
        return default
    value = value.lower()
    if value not in STATISTICS:
        raise TimeSeriesParameterError("'stat' must be one of {}.".format(', '.join(STATISTICS)))
    return value


def _fc_day(request):
    value = _param(request, 'fc_day')
    if value is None:
        return None
    if not _FC_DAY.fullmatch(value) or int(value) > MAX_FC_DAY:
        raise TimeSeriesParameterError("'fc_day' must be an integer from 0 to {}.".format(MAX_FC_DAY))
    return int(value)


def _series_rows(model, datavar, start, end, area, fc_day, fields, *, cap, setting, kind):
    """
    ``values_list(*fields)`` of the series' layers whose parse FINISHED (as
    raster.timeseries.series_band_statistics; a layer still being parsed has
    only part of its tiles), in series order (date, fc_day, id).

    At most ``cap + 1`` rows are read; more than ``cap`` raises
    TimeSeriesParameterError naming the ``setting``. Invalid lookups (NUL
    characters, ``area`` or ``fc_day`` on a model without that field) raise
    TimeSeriesParameterError too.
    """
    try:
        layers = timeseries_layers(datavar, start, end, area=area, fc_day=fc_day, model=model)
    except ValueError as exc:
        raise TimeSeriesParameterError(str(exc)) from None
    layers = layers.filter(parsestatus__status=RasterLayerParseStatus.FINISHED)
    rows = list(layers.values_list(*fields)[:cap + 1])
    if len(rows) > cap:
        raise TimeSeriesParameterError(
            'The request selects more than {0} layers; at most {0} are allowed per {1} request '
            '({2}). Request a shorter date range.'.format(cap, kind, setting))
    return rows


def _tile_indexes(z, x, y):
    """The url's tile indexes as ints; TimeSeriesParameterError (400) for an impossible tile."""
    if max(len(z), len(x), len(y)) > 12:
        raise TimeSeriesParameterError('Tile indexes are too large.')
    z, x, y = int(z), int(x), int(y)
    if z > MAX_LOOKUP_ZOOM:
        raise TimeSeriesParameterError('Zoom levels above {} are not supported.'.format(MAX_LOOKUP_ZOOM))
    if x >= 2 ** z or y >= 2 ** z:
        raise TimeSeriesParameterError('Tile indexes x and y must be below 2 ** z.')
    return z, x, y


def _finite_or_none(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _band_as_float32(band):
    """Band data as float32, NaN where the band holds its nodata value."""
    data = band.data()
    result = data.astype(numpy.float32)
    nodata = band.nodata_value
    if nodata is not None and not math.isnan(nodata):
        # Compared in the band's own type, as the tile views mask nodata.
        result[data == nodata] = numpy.nan
    return result


def _band_as_float64(band):
    """Band data as float64, NaN where the band holds its nodata value (compared in the band's type)."""
    data = band.data()
    result = data.astype(numpy.float64)
    nodata = band.nodata_value
    if nodata is not None and not math.isnan(nodata):
        result[data == nodata] = numpy.nan
    return result


class TimeSeriesTileView(RasterView):
    """
    ``timeseries/tiles/<datavar>/<z>/<x>/<y>.<png|jpg|tif>``: a statistic of
    the series over a date range, rendered like the TMS view's tiles.

    Query parameters: ``date`` or ``start`` and ``end`` (aliases
    ``start_date``, ``end_date``); ``stat`` (default mean; ignored for one
    date); ``area``; ``fc_day``; the TMS view's ``colormap``, ``legend``,
    ``store`` and ``entries``, and the image enhancements.
    """

    def get(self, request, datavar, z, x, y, frmt):
        try:
            return self.render(datavar, z, x, y)
        except (TimeSeriesParameterError, RasterException, RasterAlgebraException, RasterRequestError) as exc:
            return _bad_request(exc)
        except Http404 as exc:
            return _not_found(exc)

    def render(self, datavar, z, x, y):
        z, x, y = _tile_indexes(z, x, y)
        self.start, self.end = _date_range(self.request, required=True)
        self.statistic = _statistic(self.request, default=DEFAULT_STATISTIC)
        if self.start == self.end:
            # One date: stat is ignored (django-nginx); the mean over one
            # date is that date's values.
            self.statistic = 'mean'
        self.datavar = datavar
        self.area = _param(self.request, 'area')
        self.fc_day = _fc_day(self.request)
        _check_fc_day(datavar, self.fc_day, required=True)

        model = _timeseries_model()
        rows = _series_rows(model, datavar, self.start, self.end, self.area, self.fc_day, ['pk', 'date', 'legend'],
                            cap=max_layers_per_request(), setting=MAX_LAYERS_SETTING, kind='tile')
        self.rows = rows
        if not rows:
            return self.empty_tile()

        tiles = get_raster_tiles([row[0] for row in rows], z, x, y)
        tilesize = int(getattr(settings, 'RASTER_TILESIZE', WEB_MERCATOR_TILESIZE))
        arrays_by_date = {}
        reference = None
        for row in rows:
            # pop: each decoded tile is freed once its band is read.
            rast = tiles.pop(row[0], None)
            if rast is None:
                continue
            if (rast.width, rast.height) != (tilesize, tilesize):
                # A layer parsed with another RASTER_TILESIZE.
                rast = _warp_to_tile(rast, z, x, y)
            if reference is None:
                reference = rast
            arrays_by_date.setdefault(row[1], []).append(_band_as_float32(rast.bands[0]))
        if not arrays_by_date:
            return self.empty_tile()

        shape = (len(arrays_by_date), reference.height, reference.width)
        stack = numpy.empty(shape, dtype=numpy.float32)
        for index, arrays in enumerate(arrays_by_date.values()):
            stack[index] = arrays[0] if len(arrays) == 1 else time_statistic(numpy.stack(arrays), 'mean')
        result = time_statistic(stack, self.statistic).astype(numpy.float32, copy=False)
        valid = numpy.isfinite(result)
        result[~valid] = numpy.nan
        if not valid.any():
            return self.empty_tile()

        if self.kwargs.get('frmt') == 'tif':
            return self.tif_response(result, reference)

        data = numpy.ma.masked_array(numpy.where(valid, result, 0), mask=~valid)
        colormap = self.get_colormap()
        try:
            img, stats = band_data_to_image(data, colormap)
        except (ArithmeticError, IndexError, KeyError, TypeError, ValueError, RecursionError, ParseBaseException) as exc:
            if 'colormap' not in self.request.GET and 'legend' not in self.request.GET:
                raise  # the default legend or grayscale failed: a server error (500, logged)
            # No traceback for RecursionError: ~1000 frames (225 KB) per request (review 3 R4-b).
            logger.warning('A requested colormap could not be applied to a time-series tile: %s: %.200s',
                           type(exc).__name__, exc, exc_info=not isinstance(exc, RecursionError))
            raise RasterRequestError('The colormap cannot be applied to this tile.') from None
        return self.write_img_to_response(img, stats)

    def get_colormap(self, layer=None):
        """
        RasterView.get_colormap; the grayscale fallback (no colormap, no
        legend) also gets the statistic's default range, so neighbouring
        tiles share one stretch instead of each using its own min and max.
        """
        colormap = super().get_colormap(layer)
        if 'continuous' in colormap and 'range' not in colormap:
            value_range = self.get_default_range()
            if value_range:
                colormap['range'] = value_range
        return colormap

    def empty_tile(self):
        """The TMS view's answer for a tile without data: a transparent image."""
        img = Image.new("RGBA", (WEB_MERCATOR_TILESIZE, WEB_MERCATOR_TILESIZE), (0, 0, 0, 0))
        return self.write_img_to_response(img, {})

    def tif_response(self, result, reference):
        """The statistic as a georeferenced float32 GeoTIFF, NaN as nodata."""
        vsi_path = os.path.join(VSI_MEM_FILESYSTEM_BASE_PATH, str(uuid.uuid4()))
        rast = GDALRaster({
            'name': vsi_path,
            'driver': 'tif',
            'srid': WEB_MERCATOR_SRID,
            'datatype': GDAL_FLOAT32,
            'width': reference.width,
            'height': reference.height,
            'origin': reference.origin,
            'scale': reference.scale,
            'skew': reference.skew,
            'bands': [{'data': result, 'nodata_value': float('nan')}],
            'papsz_options': {'compress': 'deflate'},
        })
        return HttpResponse(rast.vsi_buffer, IMG_FORMATS['tif'][1])

    def get_default_colormap(self):
        """The legend of the series' first layer (in date order), if it has one."""
        legend_id = self.rows[0][2]
        if legend_id is None:
            return None
        legend = Legend.objects.filter(id=legend_id).first()
        if legend is None or not legend.json:
            return None
        return legend.colormap

    def get_default_range(self):
        """
        The range the statistic can take, from the stored min and max of the
        selected layers' band 0 (raster.timeseries.series_band_statistics);
        None when they have none, and band_data_to_image then uses the
        tile's own range. Computed once per request: RasterView.get_colormap
        and the grayscale fallback in get_colormap may both ask for it.
        """
        if not hasattr(self, '_default_range'):
            stats = series_band_statistics(self.datavar, self.start, self.end, area=self.area, fc_day=self.fc_day)
            if stats.min is None or stats.max is None:
                self._default_range = None
            else:
                dates = len({row[1] for row in self.rows})
                self._default_range = statistic_value_range(
                    self.statistic, float(stats.min), float(stats.max), dates)
        return self._default_range


def _choice(request, name, choices, default):
    value = _param(request, name)
    if value is None:
        return default
    value = value.lower()
    if value not in choices:
        raise TimeSeriesParameterError("'{}' must be one of {}.".format(name, ', '.join(choices)))
    return value


def _numbers(request, name, counts, what):
    """
    The parameter as a list of finite floats, ``len`` in ``counts``; None
    when absent. ``what`` describes the expected value in the error.
    """
    value = _param(request, name)
    if value is None:
        return None
    message = "'{}' must be {}.".format(name, what)
    try:
        numbers = [float(part) for part in value.split(',')]
    except ValueError:
        raise TimeSeriesParameterError(message) from None
    if len(numbers) not in counts or not all(math.isfinite(number) for number in numbers):
        raise TimeSeriesParameterError(message)
    return numbers


def _three(numbers):
    """One value per channel: a single value is used for all three."""
    return numbers * 3 if len(numbers) == 1 else numbers


def _rgb_bands(request):
    """``bands=R,G,B`` as three ints (1-based), or None when absent."""
    value = _param(request, 'bands')
    if value is None:
        return None
    parts = [part.strip() for part in value.split(',')]
    if len(parts) != 3 or not all(_BAND.fullmatch(part) for part in parts):
        raise TimeSeriesParameterError(
            "'bands' must be three band numbers R,G,B, counted from 1 as in GDAL (e.g. bands=4,3,2).")
    bands = [int(part) for part in parts]
    if min(bands) < 1:
        raise TimeSeriesParameterError("'bands' are counted from 1 (band 1 is the first band).")
    return bands


class RgbParameters:
    """The colour endpoint's query parameters, checked (TimeSeriesParameterError for 400)."""

    def __init__(self, request):
        for name in ('start', 'end', 'start_date', 'end_date'):
            if _param(request, name) is not None:
                raise TimeSeriesParameterError("The colour endpoint takes one 'date', not a range ('{}').".format(name))
        self.date = _parse_date('date', _param(request, 'date'))
        if self.date is None:
            raise TimeSeriesParameterError("'date' is required, as YYYY-MM-DD.")
        self.bands = _rgb_bands(request)
        self.stats = _choice(request, 'stats', STATS_MODES, DEFAULT_STATS)
        stretch = _choice(request, 'stretch', STRETCHES, None)
        if self.stats == 'explicit':
            if stretch not in (None, 'linear'):
                raise TimeSeriesParameterError('stats=explicit works with stretch=linear only.')
            stretch = 'linear'
        self.stretch = stretch or DEFAULT_STRETCH

        clip = _numbers(request, 'clip', (2,), 'two percentiles lo,hi with 0 <= lo < hi <= 100')
        if clip is not None:
            if self.stretch != 'percentile':
                raise TimeSeriesParameterError("'clip' applies only to stretch=percentile.")
            if not 0 <= clip[0] < clip[1] <= 100:
                raise TimeSeriesParameterError("'clip' must be two percentiles lo,hi with 0 <= lo < hi <= 100.")
        self.clip = tuple(clip) if clip is not None else DEFAULT_CLIP

        n_std = _numbers(request, 'n_std', (1,), 'a positive number')
        if n_std is not None:
            if self.stretch != 'stddev':
                raise TimeSeriesParameterError("'n_std' applies only to stretch=stddev.")
            if not n_std[0] > 0:
                raise TimeSeriesParameterError("'n_std' must be a positive number.")
        self.n_std = n_std[0] if n_std is not None else DEFAULT_N_STD
        self.n_std_given = n_std is not None

        gamma = _numbers(request, 'gamma', (1, 3), 'one positive number, or three (R,G,B)')
        if gamma is not None and not all(value > 0 for value in gamma):
            raise TimeSeriesParameterError("'gamma' must be one positive number, or three (R,G,B).")
        self.gamma = _three(gamma) if gamma is not None else [1.0, 1.0, 1.0]

        minimum = _numbers(request, 'min', (1, 3), 'one number, or three (R,G,B)')
        maximum = _numbers(request, 'max', (1, 3), 'one number, or three (R,G,B)')
        if self.stats == 'explicit':
            if minimum is None or maximum is None:
                raise TimeSeriesParameterError("stats=explicit needs 'min' and 'max' (one number, or three).")
            self.minimum, self.maximum = _three(minimum), _three(maximum)
            if not all(low < high for low, high in zip(self.minimum, self.maximum)):
                raise TimeSeriesParameterError("Each 'min' must be below its 'max'.")
        elif minimum is not None or maximum is not None:
            raise TimeSeriesParameterError("'min' and 'max' apply only to stats=explicit.")


class TimeSeriesRgbView(TimeSeriesTileView):
    """
    ``timeseries/rgb/<datavar>/<z>/<x>/<y>.<png|jpg|tif>``: three bands of
    the series' layers on one date as a colour image, each band stretched
    to 0-255.

    Query parameters (see docs/timeseries.rst): ``date`` (required);
    ``bands=R,G,B`` (1-based, required for layers with 3 or more bands,
    default 1,1,1); ``stretch`` (linear, percentile, stddev, histeq;
    default percentile); ``clip`` (percentile, default 2,98); ``n_std``
    (stddev, default 2); ``gamma`` (one or three, default 1); ``stats``
    (series, date, explicit; default series) and ``min``/``max`` for
    explicit; ``area``; ``fc_day``; the image enhancements. Stretch
    statistics come from the stored band metadata, never from the pixels:
    ``stats=series`` pools every finished layer of ``datavar`` (any area and
    lead day), so a value has the same colour on every date.
    """

    def render(self, datavar, z, x, y):
        z, x, y = _tile_indexes(z, x, y)
        params = RgbParameters(self.request)
        self.datavar = datavar
        self.area = _param(self.request, 'area')
        self.fc_day = _fc_day(self.request)
        _check_fc_day(datavar, self.fc_day, required=True)

        self.model = _timeseries_model()
        rows = _series_rows(self.model, datavar, params.date, params.date, self.area, self.fc_day,
                            ['pk', 'metadata__numbands'], cap=max_layers_per_request(), setting=MAX_LAYERS_SETTING,
                            kind='tile')
        if not rows:
            return self.empty_tile()
        bands = self.check_bands(params.bands, [row[1] for row in rows if row[1] is not None])

        tiles = get_raster_tiles([row[0] for row in rows], z, x, y)
        tilesize = int(getattr(settings, 'RASTER_TILESIZE', WEB_MERCATOR_TILESIZE))
        arrays, datatypes, reference = {}, set(), None
        for row in rows:
            rast = tiles.pop(row[0], None)
            if rast is None:
                continue
            if (rast.width, rast.height) != (tilesize, tilesize):
                rast = _warp_to_tile(rast, z, x, y)
            if reference is None:
                reference = rast
            for band in set(bands):
                if band > len(rast.bands):
                    raise TimeSeriesParameterError('Band {} is not in every layer of this date.'.format(band))
                arrays.setdefault(band, []).append(_band_as_float64(rast.bands[band - 1]))
                datatypes.add(rast.bands[band - 1].datatype())
        if reference is None:
            return self.empty_tile()

        # The layers of the date averaged per band, ignoring nodata and NaN.
        by_band = {band: found[0] if len(found) == 1 else time_statistic(numpy.stack(found), 'mean')
                   for band, found in arrays.items()}
        values = numpy.stack([by_band[band] for band in bands])
        finite = numpy.isfinite(values)

        if self.kwargs.get('frmt') == 'tif':
            # Raw bands: any value is data, even where another band has none
            # (review 1 F7: the empty tile unless a pixel had all three).
            if not finite.any():
                return self.empty_tile()
            return self.rgb_tif_response(values, reference, datatypes)

        valid = finite.all(axis=0)
        if not valid.any():
            return self.empty_tile()

        self.params, self.date_scope = params, (params.date, self.area, self.fc_day)
        self._statistics, self._distributions = {}, {}
        channels, low, high = [], [], []
        for channel, band in enumerate(bands):
            stretched, limits = self.stretch_channel(channel, band, values[channel])
            channels.append(stretched_to_bytes(stretched, params.gamma[channel]))
            if limits is not None:
                low.append(limits[0])
                high.append(limits[1])

        rgba = numpy.zeros(valid.shape + (4,), dtype=numpy.uint8)
        for channel in range(3):
            rgba[..., channel] = numpy.where(valid, channels[channel], 0)
        rgba[..., 3] = numpy.where(valid, 255, 0)
        response = self.write_img_to_response(Image.fromarray(rgba), {})
        description = {'bands': bands, 'stretch': params.stretch, 'stats': params.stats, 'gamma': params.gamma}
        if params.stretch != 'histeq':
            description.update(lo=low, hi=high)
        response['stretch'] = json.dumps(description, allow_nan=False)
        return response

    def check_bands(self, bands, numbands):
        """``bands`` checked against the band count of the date's layers (the smallest); default 1,1,1."""
        count = min(numbands) if numbands else None
        if bands is None:
            if count is not None and count >= 3:
                raise TimeSeriesParameterError(
                    "'bands' is required for layers with {} bands: three band numbers R,G,B counted from 1 "
                    "(e.g. bands=3,2,1).".format(count))
            return [1, 1, 1]
        if count is not None and max(bands) > count:
            raise TimeSeriesParameterError("'bands' must be between 1 and {} (the bands of every layer on this "
                                           "date).".format(count))
        return bands

    def stretch_channel(self, channel, band, values):
        """(values stretched to [0, 1], (lo, hi) or None for histeq) for one channel showing ``band``."""
        params = self.params
        if params.stats == 'explicit':
            limits = (params.minimum[channel], params.maximum[channel])
        elif params.stretch == 'linear':
            stats = self.band_statistics(band)
            if stats.min is None or stats.max is None:
                raise TimeSeriesParameterError(self.missing('minimum and maximum', band))
            limits = (float(stats.min), float(stats.max))
        elif params.stretch == 'stddev':
            stats = self.band_statistics(band)
            if stats.mean is None or stats.std is None:
                raise TimeSeriesParameterError(self.missing('mean and standard deviation', band))
            limits = (stats.mean - params.n_std * stats.std, stats.mean + params.n_std * stats.std)
        else:
            distribution = self.band_distribution(band)
            if distribution is None:
                raise TimeSeriesParameterError(self.missing('histogram', band))
            if params.stretch == 'histeq':
                return distribution.cdf(values), None
            limits = (distribution.quantile(params.clip[0] / 100.0), distribution.quantile(params.clip[1] / 100.0))
        if not all(math.isfinite(limit) for limit in limits):
            # e.g. mean + n_std * std beyond the float range.
            if params.stretch == 'stddev' and not params.n_std_given:
                # The client chose nothing that could cause this: the stored
                # std is bad, a data problem the server should hear about
                # (review 1 F11).
                logger.warning("Stretch limits for band %s of '%s' are not finite with the default n_std: the "
                               "stored mean/std are %r/%r.", band, self.datavar, stats.mean, stats.std)
            raise TimeSeriesParameterError('The stretch limits for band {} are not finite numbers.'.format(band))
        return linear_stretch(values, *limits), limits

    def missing(self, what, band):
        scope = 'the series' if self.params.stats == 'series' else 'this date'
        return ("No usable stored {} for band {} of '{}' over {}; choose another stretch, or stats=explicit "
                "with min and max.".format(what, band, self.datavar, scope))

    def scope(self):
        """series_band_* arguments for the request's stats: every layer of the datavar, or this date's."""
        if self.params.stats == 'series':
            return (self.datavar,), {'model': self.model}
        date, area, fc_day = self.date_scope
        return (self.datavar, date, date), {'area': area, 'fc_day': fc_day, 'model': self.model}

    def band_statistics(self, band):
        if band not in self._statistics:
            args, kwargs = self.scope()
            self._statistics[band] = series_band_statistics(*args, band=band - 1, **kwargs)
        return self._statistics[band]

    def band_distribution(self, band):
        if band not in self._distributions:
            args, kwargs = self.scope()
            self._distributions[band] = series_band_distribution(*args, band=band - 1, **kwargs)
        return self._distributions[band]

    def rgb_tif_response(self, values, reference, datatypes):
        """
        The three selected bands as a georeferenced GeoTIFF, unstretched
        (the date's layers averaged), NaN as nodata: float32 when every
        source band's type fits it exactly, else float64.
        """
        exact = datatypes <= FLOAT32_EXACT_TYPES
        vsi_path = os.path.join(VSI_MEM_FILESYSTEM_BASE_PATH, str(uuid.uuid4()))
        rast = GDALRaster({
            'name': vsi_path,
            'driver': 'tif',
            'srid': WEB_MERCATOR_SRID,
            'datatype': GDAL_FLOAT32 if exact else GDAL_FLOAT64,
            'width': reference.width,
            'height': reference.height,
            'origin': reference.origin,
            'scale': reference.scale,
            'skew': reference.skew,
            'bands': [{'data': band.astype(numpy.float32 if exact else numpy.float64), 'nodata_value': float('nan')}
                      for band in values],
            'papsz_options': {'compress': 'deflate'},
        })
        return HttpResponse(rast.vsi_buffer, IMG_FORMATS['tif'][1])


class TimeSeriesDatesView(RasterPermissionMixin, View):
    """
    ``timeseries/dates/<datavar>/``: the dates of a series, newest first, as
    ``{"dates": [...], "numbands": n}``, plus ``"fc_days": {date: [lead
    days]}`` when the series has forecast layers. ``numbands`` is the
    number of bands of the listed layers (the smallest, if they differ;
    null without layers). Only layers whose parse FINISHED count, as in the
    tile and point views, so every listed date can be drawn. Query
    parameters: ``area``, ``fc_day`` (optional for a forecast variable,
    refused for any other, as in django-nginx's get-dates).
    """

    capability = 'discovery'

    def get(self, request, datavar):
        try:
            area = _param(request, 'area')
            fc_day = _fc_day(request)
            _check_fc_day(datavar, fc_day, required=False)
            model = _timeseries_model()
            try:
                layers = timeseries_layers(datavar, area=area, model=model)
                # fc_day through timeseries_layers: it refuses fc_day on a
                # model without that field (400).
                selected = timeseries_layers(datavar, area=area, fc_day=fc_day, model=model)
            except ValueError as exc:
                raise TimeSeriesParameterError(str(exc)) from None
        except TimeSeriesParameterError as exc:
            return _bad_request(exc)
        except Http404 as exc:
            return _not_found(exc)

        finished = {'parsestatus__status': RasterLayerParseStatus.FINISHED}
        layers, selected = layers.filter(**finished), selected.filter(**finished)
        dates = selected.order_by('-date').values_list('date', flat=True).distinct()
        fc_days = {}
        if _has_field(model, 'fc_day'):
            pairs = layers.filter(fc_day__isnull=False).order_by('-date', 'fc_day').values_list('date', 'fc_day')
            for date, day in pairs.distinct():
                fc_days.setdefault(date, []).append(day)

        result = {
            'dates': [date.isoformat() for date in dates],
            'numbands': selected.order_by().aggregate(numbands=Min('metadata__numbands'))['numbands'],
        }
        if fc_day is not None:
            fc_days = {date: [fc_day] for date, days in fc_days.items() if fc_day in days}
        if fc_days:
            result['fc_days'] = {date.isoformat(): days for date, days in fc_days.items()}
        return JsonResponse(result)


class TimeSeriesPixelView(RasterPermissionMixin, View):
    """
    ``timeseries/pixel/<datavar>/<xcoord>/<ycoord>/``: the series' values at
    a point, given in Web Mercator (EPSG:3857) like the pixel view's.

    Query parameters: ``date``, or ``start`` and ``end`` (inclusive, both
    optional; aliases ``start_date``, ``end_date``), ``area``, ``fc_day``,
    ``stat``, ``bands``. Without ``stat``: a list of ``{"date", "fc_day",
    "value"}``, one entry per date and lead day, the layers of each averaged
    ignoring nodata and NaN; ``value`` is null where none of them has one.
    With ``stat``: ``{"stat", "value", "count"}``, the statistic over the
    dates' values (``count`` dates had one); for one requested date
    (``date``, or ``start`` equal to ``end``) the value is that date's.

    The value is band 1's. With ``bands=all`` every band's: ``"values"``
    (a list, band 1 first) instead of ``"value"`` in each entry, and
    ``{"stat", "values", "counts"}`` with ``stat``.
    """

    capability = 'json_data'

    def get(self, request, datavar, xcoord, ycoord):
        try:
            return self.series(request, datavar, float(xcoord), float(ycoord))
        except TimeSeriesParameterError as exc:
            return _bad_request(exc)
        except Http404 as exc:
            return _not_found(exc)

    def series(self, request, datavar, xcoord, ycoord):
        start, end = _date_range(request, required=False)
        statistic = _statistic(request, default=None)
        area = _param(request, 'area')
        fc_day = _fc_day(request)
        _check_fc_day(datavar, fc_day, required=True)
        all_bands = _all_bands(request)

        model = _timeseries_model()
        has_fc_day = _has_field(model, 'fc_day')
        fields = ['pk', 'date', 'max_zoom', 'metadata__max_zoom'] + (['fc_day'] if has_fc_day else [])
        if all_bands:
            fields.append('metadata__numbands')
        found_rows = _series_rows(model, datavar, start, end, area, fc_day, fields,
                                  cap=max_point_layers(), setting=MAX_POINT_LAYERS_SETTING, kind='point')
        rows = [(row[0], row[1], row[4] if has_fc_day else None, row[2], row[3]) for row in found_rows]

        # Read the pixel at the highest zoom level any of the layers is tiled
        # at; get_raster_pixel_values falls back to each layer's own highest
        # tile covering the point.
        zooms = [zoom for row in rows for zoom in row[3:] if zoom is not None]
        tilez = min(max(max(zooms), 0), MAX_LOOKUP_ZOOM) if zooms else MAX_LOOKUP_ZOOM
        if all_bands:
            # A layer without metadata is taken to have one band.
            numbands = {row[0]: row[-1] or 1 for row in found_rows}
            return self.all_bands(rows, numbands, xcoord, ycoord, tilez, statistic, start, end)
        try:
            values = get_raster_pixel_values([row[0] for row in rows], xcoord, ycoord, tilez)
        except ValueError as exc:
            raise TimeSeriesParameterError(str(exc)) from None

        if statistic is None:
            # One entry per date and lead day (they differ only when the
            # forecast rule is off and several lead days were selected).
            series = [
                {'date': date.isoformat(), 'fc_day': day, 'value': _mean_or_none(group)}
                for (date, day), group in _group(rows, values, lambda row: (row[1], row[2])).items()
            ]
            return JsonResponse(series, safe=False, json_dumps_params={'allow_nan': False})

        # The statistic over the dates, each date's layers averaged first, as
        # in the tile view. One requested date: stat is ignored and the
        # value is that date's (django-nginx ignores stat for one date).
        by_date = [_mean_or_none(group) for group in _group(rows, values, lambda row: row[1]).values()]
        found = numpy.array([value for value in by_date if value is not None], dtype=numpy.float64)
        if not found.size:
            value = None
        elif start is not None and start == end:
            value = _finite_or_none(found[0])
        else:
            value = _finite_or_none(time_statistic(found, statistic))
        return JsonResponse({'stat': statistic, 'value': value, 'count': int(found.size)},
                            json_dumps_params={'allow_nan': False})

    def all_bands(self, rows, numbands, xcoord, ycoord, tilez, statistic, start, end):
        """
        ``bands=all``: the series' values of every band at the point, read
        per band (one query each) for the layers that have it, then grouped
        and reduced as band 1's are. More bands than
        ``RASTER_TIMESERIES_MAX_POINT_BANDS`` are refused (400).
        """
        cap, count = max_point_bands(), max(numbands.values(), default=0)
        if count > cap:
            raise TimeSeriesParameterError(
                'The layers have {} bands; bands=all reads at most {} ({}).'.format(count, cap,
                                                                                 MAX_POINT_BANDS_SETTING))
        values = []
        for band in range(count):
            ids = [row[0] for row in rows if numbands[row[0]] > band]
            try:
                values.append(get_raster_pixel_values(ids, xcoord, ycoord, tilez, band=band))
            except ValueError as exc:
                raise TimeSeriesParameterError(str(exc)) from None

        def band_means(group):
            count = max(numbands[pk] for pk in group)
            return [_mean_or_none([values[band].get(pk) for pk in group if numbands[pk] > band])
                    for band in range(count)]

        if statistic is None:
            groups = _group(rows, {row[0]: row[0] for row in rows}, lambda row: (row[1], row[2]))
            series = [{'date': date.isoformat(), 'fc_day': day, 'values': band_means(group)}
                      for (date, day), group in groups.items()]
            return JsonResponse(series, safe=False, json_dumps_params={'allow_nan': False})

        by_date = [band_means(group) for group in _group(rows, {row[0]: row[0] for row in rows},
                                                         lambda row: row[1]).values()]
        results, counts = [], []
        for band in range(max(numbands.values(), default=0)):
            found = numpy.array([means[band] for means in by_date if len(means) > band and means[band] is not None],
                                dtype=numpy.float64)
            if not found.size:
                results.append(None)
            elif start is not None and start == end:
                results.append(_finite_or_none(found[0]))
            else:
                results.append(_finite_or_none(time_statistic(found, statistic)))
            counts.append(int(found.size))
        return JsonResponse({'stat': statistic, 'values': results, 'counts': counts},
                            json_dumps_params={'allow_nan': False})


def _all_bands(request):
    """True for ``bands=all`` (case ignored); False when absent; 400 otherwise."""
    value = _param(request, 'bands')
    if value is None:
        return False
    if value.lower() != 'all':
        raise TimeSeriesParameterError("'bands' must be 'all' (every band's value), or left out (band 1).")
    return True


def _group(rows, values, key):
    """The pixel values of ``rows`` grouped by ``key(row)``, in row order."""
    groups = {}
    for row in rows:
        groups.setdefault(key(row), []).append(values.get(row[0]))
    return groups


def _mean_or_none(group):
    """The mean of the values that are not None, or None."""
    found = [value for value in group if value is not None]
    # Divide first: summing two values near the float maximum overflows.
    return _finite_or_none(math.fsum(value / len(found) for value in found)) if found else None
