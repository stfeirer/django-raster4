"""
Time-series lookups over RasterLayer subclasses (ORM only, no views).

A time series is the set of layers of one variable (``datavar``) over time
(``date``), optionally limited to an area (``dataarea``) and, for forecasts,
a lead day (``fc_day``). The fields come from
``raster.models.TimeSeriesRasterLayerMixin``; the concrete model is named in
the ``RASTER_TIMESERIES_MODEL`` setting (``"app_label.ModelName"``), or passed
to each helper as ``model=``.

``fc_day`` arguments: ``None`` (the default) does not filter on the lead day
-- observed layers have ``fc_day`` NULL, and a forecast variable then returns
every lead day of every run --; an integer selects that lead day.

Tile access for many layers at once is ``raster.tiles.lookup.get_raster_tiles``.
"""
import math
from dataclasses import dataclass

from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db.models import Count, Max, Q
from raster.models import RasterLayer, RasterLayerBandMetadata, RasterLayerParseStatus

SETTING_NAME = 'RASTER_TIMESERIES_MODEL'

# Fields every time-series model needs; 'dataarea' and 'fc_day' are needed
# only by the helpers' ``area`` and ``fc_day`` arguments.
REQUIRED_FIELDS = ('date', 'datavar')


def _check_model(model, label):
    if not (isinstance(model, type) and issubclass(model, RasterLayer)):
        raise ImproperlyConfigured(
            '{} refers to {!r}, which is not a subclass of raster.RasterLayer.'.format(label, model)
        )
    missing = [name for name in REQUIRED_FIELDS if not _has_field(model, name)]
    if missing:
        raise ImproperlyConfigured(
            '{} refers to {}, which has no {} field. Add '
            'raster.models.TimeSeriesRasterLayerMixin to its bases.'.format(
                label, model._meta.label, ' or '.join(repr(name) for name in missing))
        )
    return model


def _has_field(model, name):
    try:
        model._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def get_timeseries_model():
    """
    The model named in ``RASTER_TIMESERIES_MODEL``.

    Raises ImproperlyConfigured when the setting is missing or empty, is not
    ``"app_label.ModelName"``, names a model that is not installed, or a model
    that is not a RasterLayer subclass with ``date`` and ``datavar`` fields.
    """
    dotted = getattr(settings, SETTING_NAME, None)
    if not dotted:
        raise ImproperlyConfigured(
            '{0} is not set. Name the time-series layer model in it, e.g. '
            '{0} = "myapp.MyRasterLayer".'.format(SETTING_NAME)
        )
    if not isinstance(dotted, str):
        raise ImproperlyConfigured(
            '{} must be a string of the form "app_label.ModelName", got {!r}.'.format(SETTING_NAME, dotted)
        )
    try:
        model = apps.get_model(dotted, require_ready=False)
    except ValueError:
        raise ImproperlyConfigured(
            '{} must be of the form "app_label.ModelName", got {!r}.'.format(SETTING_NAME, dotted)
        ) from None
    except LookupError:
        raise ImproperlyConfigured(
            '{} refers to model {!r}, which is not installed.'.format(SETTING_NAME, dotted)
        ) from None
    return _check_model(model, SETTING_NAME)


def _resolve(model):
    if model is None:
        return get_timeseries_model()
    return _check_model(model, 'model')


def _filtered(model, datavar, area, fc_day):
    if not isinstance(datavar, str) or not datavar:
        raise ValueError('datavar must be a non-empty string.')
    # PostgreSQL text cannot hold NUL; psycopg refuses it with an error that
    # would otherwise surface as a 500 when these come from a query string.
    if '\x00' in datavar:
        raise ValueError('datavar must not contain NUL characters.')
    query = {'datavar': datavar}
    if area is not None:
        if not isinstance(area, str) or '\x00' in area:
            raise ValueError('area must be a string without NUL characters, or None.')
        if not _has_field(model, 'dataarea'):
            raise ValueError('{} has no dataarea field; area cannot be used.'.format(model._meta.label))
        query['dataarea'] = area
    if fc_day is not None:
        if not _has_field(model, 'fc_day'):
            raise ValueError('{} has no fc_day field; fc_day cannot be used.'.format(model._meta.label))
        if isinstance(fc_day, bool) or not isinstance(fc_day, int) or fc_day < 0:
            raise ValueError('fc_day must be a non-negative integer or None.')
        query['fc_day'] = fc_day
    return model.objects.filter(**query)


def timeseries_layers(datavar, start_date=None, end_date=None, *, area=None, fc_day=None, model=None):
    """
    QuerySet of the layers of ``datavar`` with ``start_date <= date <= end_date``.

    Either bound may be None (open). Layers without a date are not part of
    the series and are left out. Ordered by date, then fc_day, then id.
    """
    model = _resolve(model)
    layers = _filtered(model, datavar, area, fc_day).filter(date__isnull=False)
    if start_date is not None:
        layers = layers.filter(date__gte=start_date)
    if end_date is not None:
        layers = layers.filter(date__lte=end_date)
    order = ['date', 'fc_day', 'pk'] if _has_field(model, 'fc_day') else ['date', 'pk']
    return layers.order_by(*order)


def available_dates(datavar, *, area=None, fc_day=None, model=None, descending=True):
    """
    The distinct dates of ``datavar``'s layers (newest first by default).

    Layers without a date are left out. For forecasts these are issue dates.
    """
    layers = _filtered(_resolve(model), datavar, area, fc_day).filter(date__isnull=False)
    return list(
        layers.order_by('-date' if descending else 'date').values_list('date', flat=True).distinct()
    )


def available_fc_days(datavar, *, area=None, model=None, descending=True):
    """
    ``{issue date: [lead days]}`` of ``datavar``'s forecast layers.

    Only layers with a date and a non-null fc_day are counted; lead days are
    ascending, dates newest first by default (in dict order).
    """
    model = _resolve(model)
    if not _has_field(model, 'fc_day'):
        raise ValueError('{} has no fc_day field.'.format(model._meta.label))
    layers = _filtered(model, datavar, area, None).filter(date__isnull=False, fc_day__isnull=False)
    rows = layers.order_by('-date' if descending else 'date', 'fc_day').values_list('date', 'fc_day').distinct()
    result = {}
    for date, day in rows:
        result.setdefault(date, []).append(day)
    return result


def latest_date(datavar, *, area=None, fc_day=None, model=None):
    """The newest date of ``datavar``'s layers, or None if it has none."""
    return _filtered(_resolve(model), datavar, area, fc_day).aggregate(latest=Max('date'))['latest']


@dataclass(frozen=True)
class SeriesBandStatistics:
    """
    Statistics of one band over the layers of a time series.

    Only layers whose parse FINISHED count: a layer being parsed stores its
    mean/std before its histogram is complete, and a failed one may hold
    partial values.

    ``min`` and ``max`` are the extremes over those layers' finite stored
    min/max. They are not checked for placeholders: the files that carry
    -9999 placeholders store a real min and max.

    ``mean`` and ``std`` pool the layers whose stored mean and std are
    usable: finite, std >= 0, and neither equal to -9999, the "not computed"
    placeholder some source files carry (see RasterLayerParser.
    extract_metadata). Missing values are skipped too, so ``mean_std_layers``
    can be lower than ``finished_layers``.

    Each pooled layer is weighted by its area: its pixel count (the sum of
    its stored histogram, which counts the band's pixels at the parser's max
    zoom level for the layer) divided by 4 ** that zoom level, so a layer
    tiled one level deeper does not weigh 4x as much. A layer without pixel
    counts, or without a known max zoom (no metadata max zoom and no
    ``max_zoom`` of its own), is left out of the mean/std; its min/max still
    count.

    This is area in Web Mercator, not on the ground: a Mercator pixel covers
    cos(latitude)**2 times its nominal area, so layers nearer the poles weigh
    more, e.g. about 1.30x at 42 deg N relative to 32 deg N.

    The pooled std is the population std of the union:
    sqrt(sum(w * (std**2 + (mean - pooled_mean)**2)) / sum(w)).
    """
    layers: int                    # layers matching the query (any parse status)
    finished_layers: int           # of those, layers whose parse finished
    band_layers: int               # of those, layers with a metadata row for the band
    min: float | None = None
    max: float | None = None
    minmax_layers: int = 0         # layers whose min/max were used
    mean: float | None = None
    std: float | None = None
    mean_std_layers: int = 0       # layers whose mean/std were pooled
    weighting: str | None = None   # 'pixels' (area-normalised), or None when nothing was pooled


# Stored instead of a mean or std by tools that did not compute them
# (ArcGIS Pro writes STATISTICS_MEAN = STATISTICS_STDDEV = -9999).
PLACEHOLDER_STATISTIC = -9999.0


def _finite(value):
    return value is not None and math.isfinite(value)


def _histogram_zoom(layer_zoom, metadata_zoom, next_higher):
    """
    The zoom level a layer's histogram counts pixels at: the parser's max
    zoom (RasterLayerParser.max_zoom), i.e. the layer's own ``max_zoom`` if
    set, else the metadata's, one lower when ``next_higher`` is off. Taken
    from the layer and its metadata rather than the parse status'
    ``tile_levels``, which concurrent celery tasks can leave incomplete
    (each saves the whole status row).
    """
    if layer_zoom is not None:
        return layer_zoom
    if metadata_zoom is None:
        return None
    return metadata_zoom if next_higher else metadata_zoom - 1


def _usable_mean_std(mean, std):
    return (_finite(mean) and _finite(std) and std >= 0
            and mean != PLACEHOLDER_STATISTIC and std != PLACEHOLDER_STATISTIC)


def series_band_statistics(datavar, start_date=None, end_date=None, *, band=0, area=None, fc_day=None,
                           model=None):
    """
    ``SeriesBandStatistics`` of ``band`` over ``timeseries_layers(...)``.

    Reads the stored per-layer statistics (RasterLayerBandMetadata) of the
    layers whose parse finished, in two queries; no raster data is read.
    """
    finished = RasterLayerParseStatus.FINISHED
    layers = timeseries_layers(datavar, start_date, end_date, area=area, fc_day=fc_day, model=model)
    counts = layers.order_by().aggregate(
        layers=Count('pk'), finished=Count('pk', filter=Q(parsestatus__status=finished)),
    )
    rows = list(
        RasterLayerBandMetadata.objects.filter(
            rasterlayer_id__in=layers.order_by().values('pk'), band=band,
            rasterlayer__parsestatus__status=finished,
        ).values_list('min', 'max', 'mean', 'std', 'hist_values',
                      'rasterlayer__max_zoom', 'rasterlayer__metadata__max_zoom', 'rasterlayer__next_higher')
    )

    lows = [row[0] for row in rows if _finite(row[0]) and _finite(row[1]) and row[0] <= row[1]]
    highs = [row[1] for row in rows if _finite(row[0]) and _finite(row[1]) and row[0] <= row[1]]
    pooled = []
    for _, _, mean, std, hist, layer_zoom, metadata_zoom, next_higher in rows:
        count = sum(hist or ())
        zoom = _histogram_zoom(layer_zoom, metadata_zoom, next_higher)
        if _usable_mean_std(mean, std) and count > 0 and zoom is not None:
            pooled.append((mean, std, count * 4.0 ** -zoom))

    result = {
        'layers': counts['layers'],
        'finished_layers': counts['finished'],
        'band_layers': len(rows),
        'minmax_layers': len(lows),
        'min': min(lows) if lows else None,
        'max': max(highs) if highs else None,
        'mean_std_layers': len(pooled),
    }
    if pooled:
        total = sum(w for _, _, w in pooled)
        mean = sum(w * m for m, _, w in pooled) / total
        variance = sum(w * (s * s + (m - mean) ** 2) for m, s, w in pooled) / total
        result['mean'] = mean
        result['std'] = math.sqrt(max(variance, 0.0))
        result['weighting'] = 'pixels'
    return SeriesBandStatistics(**result)


def series_band_distribution(datavar, start_date=None, end_date=None, *, band=0, area=None, fc_day=None,
                             model=None):
    """
    The distribution of ``band`` (0-based) over ``timeseries_layers(...)``,
    pooled from the stored 100-bin histograms of the layers whose parse
    finished (``raster.stretch.BandDistribution``), or None when none has a
    histogram with pixels. One query; no raster data is read.

    Each layer's pixels are weighted as in ``series_band_statistics`` (Web
    Mercator area: 4 ** -zoom per pixel, zoom being the parser's max zoom for
    the layer); a layer without a known max zoom is left out. The parser's
    histogram counts the pixels of the max-zoom tiles that fall in the
    band's [min, max] range, so a nodata value inside that range is counted
    as a value.
    """
    from raster.stretch import BandDistribution

    layers = timeseries_layers(datavar, start_date, end_date, area=area, fc_day=fc_day, model=model)
    rows = RasterLayerBandMetadata.objects.filter(
        rasterlayer_id__in=layers.order_by().values('pk'), band=band,
        rasterlayer__parsestatus__status=RasterLayerParseStatus.FINISHED,
    ).values_list('hist_values', 'hist_bins', 'rasterlayer__max_zoom', 'rasterlayer__metadata__max_zoom',
                  'rasterlayer__next_higher')
    histograms = []
    for counts, edges, layer_zoom, metadata_zoom, next_higher in rows:
        zoom = _histogram_zoom(layer_zoom, metadata_zoom, next_higher)
        if zoom is not None and counts and edges:
            histograms.append((edges, counts, 4.0 ** -zoom))
    return BandDistribution.from_histograms(histograms)
