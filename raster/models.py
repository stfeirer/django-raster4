import json
import math
from datetime import timedelta
from operator import itemgetter

import numpy
from colorful.fields import RGBColorField

from django.conf import settings
from django.contrib.gis.db import models
from django.contrib.gis.gdal import Envelope, OGRGeometry, SpatialReference
from django.contrib.postgres.fields import ArrayField
from django.db.models import Max, Min
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from raster.mixins import ValueCountMixin
from raster.tiles.const import WEB_MERCATOR_SRID
from raster.utils import hex_to_rgba


class LegendSemantics(models.Model):
    """
    Labels for pixel types (urban, forest, warm, cold, etc)
    """
    name = models.CharField(max_length=50)
    description = models.TextField(null=True, blank=True)
    keyword = models.TextField(null=True, blank=True, max_length=100)

    def __str__(self):
        return self.name


class LegendEntry(models.Model):
    """
    One row in a Legend.
    """
    legend = models.ForeignKey('Legend', null=True, on_delete=models.CASCADE)
    semantics = models.ForeignKey(LegendSemantics, on_delete=models.CASCADE)
    expression = models.CharField(max_length=500,
        help_text='Use a number or a valid numpy logical expression where x is the'
                  'pixel value. For instance: "(-3.0 < x) & (x <= 1)" or "x <= 1".')
    color = RGBColorField()
    code = models.CharField(max_length=100, blank=True, default='')

    def __str__(self):
        return '{}, {}, {}'.format(self.semantics.name, self.expression, self.color)


class Legend(models.Model):
    """
    Legend object for Rasters.
    """
    title = models.CharField(max_length=200)
    description = models.TextField(null=True, blank=True)
    json = models.TextField(null=True, blank=True)
    modified = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title

    def update_json(self):
        data = []
        for entry in self.legendentry_set.all():
            data.append({
                'name': entry.semantics.name,
                'expression': entry.expression,
                'code': entry.code,
                'color': entry.color,
            })
        # Sort data by name and code.
        data = sorted(sorted(data, key=itemgetter('name')), key=itemgetter('code'))
        self.json = json.dumps(data)

    @property
    def colormap(self):
        legend = json.loads(self.json)
        cmap = {}
        for leg in legend:
            cmap[leg['expression']] = hex_to_rgba(leg['color'])
        return cmap

    def save(self, *args, **kwargs):
        if self.id:
            self.update_json()
        super(Legend, self).save(*args, **kwargs)


@receiver(post_save, sender=LegendEntry)
@receiver(post_delete, sender=LegendEntry)
def legend_entries_changed(sender, instance, **kwargs):
    """
    Updates style json upon adding or removing legend entries.
    """
    try:
        instance.legend.update_json()
        instance.legend.save()
    except Legend.DoesNotExist:
        pass


@receiver(post_save, sender=LegendSemantics)
def update_dependent_legends_on_semantics_change(sender, instance, **kwargs):
    """
    Updates dependent Legends on a change in Semantics.
    """
    legend_ids = LegendEntry.objects.filter(semantics_id=instance.id).values_list('legend_id', flat=True)
    for legend in Legend.objects.filter(id__in=legend_ids):
        legend.update_json()
        legend.save()


class RasterLayer(models.Model, ValueCountMixin):
    """
    Source data model for raster layers
    """
    CONTINUOUS = 'co'
    CATEGORICAL = 'ca'
    MASK = 'ma'
    RANK_ORDERED = 'ro'

    DATATYPES = (
        (CONTINUOUS, 'Continuous'),
        (CATEGORICAL, 'Categorical'),
        (MASK, 'Mask'),
        (RANK_ORDERED, 'Rank Ordered'),
    )

    name = models.CharField(max_length=100, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    datatype = models.CharField(max_length=2, choices=DATATYPES, default='co')
    rasterfile = models.FileField(upload_to='rasters', null=True, blank=True)
    source_url = models.CharField(default='', blank=True, max_length=2500,
        help_text='External url to get the raster file from. If a value is set,'
                  'the rasterfile field will be ignored.')
    nodata = models.CharField(max_length=100, null=True, blank=True,
        help_text='Leave blank to keep the internal band nodata values. If a nodata '
                  'value is specified here, it will be used for all bands of this raster.')
    srid = models.IntegerField(null=True, blank=True,
        help_text='Leave blank to use the internal raster srid. If a srid is '
                  'specified here, it will be used for all calculations.')
    max_zoom = models.IntegerField(null=True, blank=True,
        help_text='Leave blank to automatically determine the max zoom level '
                  'from the raster scale. Otherwise the raster parsed up to '
                  'the zoom level specified here.')
    build_pyramid = models.BooleanField(default=True,
        help_text='Should the tile pyramid be built? If unchecked, tiles will '
                  'only be generated at the max zoom level.')
    next_higher = models.BooleanField(default=True,
        help_text='Compared to the scale of the rasterlayer, use the next-higher '
                  'zoomlevel as max zoom? If unchecked, the next-lower zoom level '
                  'is used. This flag is ignored if the max_zoom is manually '
                  'specified.')
    store_reprojected = models.BooleanField(default=True,
        help_text='Should the reprojected raster be stored? If unchecked, the '
                  'reprojected version of the raster is not stored.')
    legend = models.ForeignKey(Legend, blank=True, null=True, on_delete=models.CASCADE)
    modified = models.DateTimeField(auto_now=True)

    def __str__(self):
        return '{} {} (type: {})'.format(self.id, self.name, self.datatype)

    @property
    def discrete(self):
        """
        Returns true for discrete rasters.
        """
        return self.datatype in (self.CATEGORICAL, self.MASK, self.RANK_ORDERED)

    _bbox = None
    _bbox_srid = None

    def extent(self, srid=WEB_MERCATOR_SRID):
        """
        Returns bbox for layer.
        """
        if not self._bbox or self._bbox_srid != srid:
            # Get bbox for raster in original coordinates
            meta = self.metadata
            xmin = meta.uperleftx
            ymax = meta.uperlefty
            xmax = xmin + meta.width * meta.scalex
            ymin = ymax + meta.height * meta.scaley

            # Create Polygon box
            geom = OGRGeometry(Envelope((xmin, ymin, xmax, ymax)).wkt)

            # Set original srs
            if meta.srs_wkt:
                geom.srs = SpatialReference(meta.srs_wkt)
            else:
                geom.srid = meta.srid

            # Transform to requested srid
            geom.transform(srid)

            # Calculate value range for bbox
            coords = geom.coords[0]
            xvals = [x[0] for x in coords]
            yvals = [x[1] for x in coords]

            # Set bbox
            self._bbox = (min(xvals), min(yvals), max(xvals), max(yvals))
            self._bbox_srid = srid
        return self._bbox

    def index_range(self, zoom):
        """
        Compute the index range for this rasterlayer at a given zoom leve.
        """
        return self.rastertile_set.filter(tilez=zoom).aggregate(
            Min('tilex'), Max('tilex'), Min('tiley'), Max('tiley')
        )


class TimeSeriesRasterLayerMixin(models.Model):
    """
    Time-series fields for a ``RasterLayer`` subclass.

    Each layer is one time step of a variable over an area::

        class MyLayer(TimeSeriesRasterLayerMixin, RasterLayer):
            pass

    The mixin is abstract: it creates no table and ``RasterLayer`` itself
    gets no new fields. Name the concrete model in the
    ``RASTER_TIMESERIES_MODEL`` setting to use the helpers in
    ``raster.timeseries``.

    The field definitions (types, max_length, null/blank, help_text) and the
    index columns are those of django-nginx's ``RasterApp.CustomRasterLayer``
    (its migrations 0001 and 0004), so that model can be rebased onto this
    mixin with no migration. ``tests/test_timeseries_model.py`` checks this
    against those migrations. Do not change a field here without a migration
    plan for that project.

    The default index has no fixed name (Django derives one from the table,
    so every subclass gets its own). A subclass that declares its own
    ``class Meta`` does not inherit it and keeps whatever indexes it lists.
    """
    date = models.DateField(
        help_text="Date associated with the raster layer",
        null=True,
        blank=True
    )

    datavar = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    dataarea = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    # Forecast layers only: days ahead of the issue date stored in `date`.
    # Null for observed data.
    fc_day = models.PositiveSmallIntegerField(
        help_text="Forecast lead day (days after the issue date in 'date'); empty for observed data",
        null=True,
        blank=True
    )

    class Meta:
        abstract = True
        indexes = [
            models.Index(fields=['datavar', 'date', 'fc_day']),
        ]

    @property
    def valid_date(self):
        """Date the data describes: the issue date plus fc_day for forecasts."""
        if self.date is None or self.fc_day is None:
            return self.date
        return self.date + timedelta(days=self.fc_day)


# Changing any of these fields invalidates a parsed raster: saving a layer
# with a new value resets its parse status (and removes its stored
# reprojected copy), so it is parsed again.
RESET_ON_FIELDS = (
    'rasterfile',
    'nodata',
    'max_zoom',
    'srid',
    'source_url',
    'build_pyramid',
    'next_higher',
)


def handles_layer_signals(sender):
    """
    True if the RasterLayer receivers below act on saves of ``sender``.

    Always for ``RasterLayer``. For subclasses (multi-table and proxy) too,
    unless ``RASTER_SUBCLASS_SIGNALS = False``. Before, the receivers were
    connected with ``sender=RasterLayer`` only, which Django matches by
    identity, so saving a subclass instance never parsed it and every project
    with a subclass connected its own copies of these receivers. Those copies
    can stay: see the notes in the receivers and in ``raster.tasks.parse``.
    """
    if not (isinstance(sender, type) and issubclass(sender, RasterLayer)):
        return False
    return sender is RasterLayer or _subclass_signals_on(sender)


def _subclass_signals_on(sender):
    return (sender is not RasterLayer and isinstance(sender, type) and issubclass(sender, RasterLayer)
            and getattr(settings, 'RASTER_SUBCLASS_SIGNALS', True))


def _reset_field_value(layer, field):
    value = getattr(layer, field)
    return value.name if field == 'rasterfile' else value


def _reset_if_data_changed(instance):
    try:
        obj = RasterLayer.objects.get(pk=instance.pk)
    except RasterLayer.DoesNotExist:
        return
    # If filename or nodata value has changed, clear parse status to
    # trigger re-parsing. Also remove the reprojected copy of the previous
    # file if it exists.
    if any(_reset_field_value(obj, field) != _reset_field_value(instance, field)
           for field in RESET_ON_FIELDS):
        # A queryset delete, not instance.reprojected.delete(): when a
        # project's own copy of this receiver runs for the same save, the
        # second delete then finds no row instead of raising ValueError on an
        # instance that was already deleted (its pk set to None). The cached
        # relation is dropped so a copy running after this one sees no
        # reprojected copy at all.
        RasterLayerReprojected.objects.filter(rasterlayer_id=instance.pk).delete()
        reprojected = RasterLayer.reprojected.related
        if reprojected.is_cached(instance):
            reprojected.delete_cached_value(instance)
        # Resetting twice (here and in a project's copy) is harmless.
        try:
            instance.parsestatus.reset()
        except RasterLayerParseStatus.DoesNotExist:
            # Saved while these receivers ignored it (RASTER_SUBCLASS_SIGNALS
            # off, bulk_create): post_save creates the status and parses.
            pass


def _parse_if_unparsed(instance):
    # A project's own copy of this receiver, running after this one, finds
    # the status FINISHED or FAILED after a synchronous parse and does
    # nothing; after a queued (celery) parse it calls parse() again, which
    # then sees the queued parse and does not queue a second one.
    from raster.tasks import parse
    RasterLayerMetadata.objects.get_or_create(rasterlayer=instance)
    status, created = RasterLayerParseStatus.objects.get_or_create(rasterlayer=instance)
    if (instance.rasterfile.name or instance.source_url) and status.status == status.UNPARSED:
        parse(instance.id)


# Receivers for RasterLayer itself, connected exactly as in earlier versions
# (sender=RasterLayer, no dispatch_uid), so the documented way to switch them
# off still works:
#   post_save.disconnect(parse_raster_layer_if_status_is_unparsed, sender=RasterLayer)
@receiver(pre_save, sender=RasterLayer)
def reset_parse_log_if_data_changed(sender, instance, **kwargs):
    _reset_if_data_changed(instance)


@receiver(post_save, sender=RasterLayer)
def parse_raster_layer_if_status_is_unparsed(sender, instance, created, **kwargs):
    _parse_if_unparsed(instance)


# Receivers for subclasses (multi-table and proxy), connected for any sender
# because Django matches senders by identity. They skip RasterLayer itself
# (handled above) and do nothing when RASTER_SUBCLASS_SIGNALS is False.
# Switch them off with e.g. post_save.disconnect(dispatch_uid=SUBCLASS_POST_SAVE_UID).
SUBCLASS_PRE_SAVE_UID = 'raster.models.reset_parse_log_if_subclass_data_changed'
SUBCLASS_POST_SAVE_UID = 'raster.models.parse_subclass_layer_if_status_is_unparsed'


@receiver(pre_save, dispatch_uid=SUBCLASS_PRE_SAVE_UID)
def reset_parse_log_if_subclass_data_changed(sender, instance, **kwargs):
    if _subclass_signals_on(sender):
        _reset_if_data_changed(instance)


@receiver(post_save, dispatch_uid=SUBCLASS_POST_SAVE_UID)
def parse_subclass_layer_if_status_is_unparsed(sender, instance, created, **kwargs):
    if _subclass_signals_on(sender):
        _parse_if_unparsed(instance)


class RasterLayerReprojected(models.Model):
    """
    Stores reprojected version of raster.
    """
    rasterlayer = models.OneToOneField(RasterLayer, related_name='reprojected', on_delete=models.CASCADE)
    rasterfile = models.FileField(upload_to='rasters/reprojected', null=True, blank=True)

    def __str__(self):
        return self.rasterlayer.name


class RasterLayerMetadata(models.Model):
    """
    Stores meta data for a raster layer
    """
    rasterlayer = models.OneToOneField(RasterLayer, related_name='metadata', on_delete=models.CASCADE)
    uperleftx = models.FloatField(null=True, blank=True)
    uperlefty = models.FloatField(null=True, blank=True)
    width = models.IntegerField(null=True, blank=True)
    height = models.IntegerField(null=True, blank=True)
    scalex = models.FloatField(null=True, blank=True)
    scaley = models.FloatField(null=True, blank=True)
    skewx = models.FloatField(null=True, blank=True)
    skewy = models.FloatField(null=True, blank=True)
    numbands = models.IntegerField(null=True, blank=True)
    srs_wkt = models.TextField(null=True, blank=True)
    srid = models.PositiveSmallIntegerField(null=True, blank=True)
    max_zoom = models.PositiveSmallIntegerField(null=True, blank=True)

    def __str__(self):
        return self.rasterlayer.name


class RasterLayerParseStatus(models.Model):
    """
    Tracks the parsing status of the raster layer.
    """
    UNPARSED = 0
    DOWNLOADING_FILE = 1
    REPROJECTING_RASTER = 2
    CREATING_TILES = 3
    DROPPING_EMPTY_TILES = 4
    FINISHED = 5
    FAILED = 6

    STATUS_CHOICES = (
        (UNPARSED, 'Layer not yet parsed'),
        (DOWNLOADING_FILE, 'Downloading file'),
        (REPROJECTING_RASTER, 'Reprojecting'),
        (CREATING_TILES, 'Creating tiles'),
        (DROPPING_EMPTY_TILES, 'Dropping empty tiles'),
        (FINISHED, 'Finished parsing'),
        (FAILED, 'Failed parsing'),
    )
    rasterlayer = models.OneToOneField(RasterLayer, related_name='parsestatus', on_delete=models.CASCADE)
    status = models.IntegerField(choices=STATUS_CHOICES, default=UNPARSED)
    log = models.TextField(default='', editable=False)
    tile_levels = ArrayField(models.PositiveIntegerField(), default=list)

    def __str__(self):
        return '{0} - {1}'.format(self.rasterlayer.name, self.get_status_display())

    def reset(self):
        self.tile_levels = []
        self.log = ''
        self.status = self.UNPARSED
        self.save()


class RasterLayerBandMetadata(models.Model):

    HISTOGRAM_BINS = 100

    rasterlayer = models.ForeignKey(RasterLayer, on_delete=models.CASCADE)
    band = models.PositiveIntegerField()
    nodata_value = models.FloatField(null=True)
    min = models.FloatField()
    max = models.FloatField()
    mean = models.FloatField(null=True)
    std = models.FloatField(null=True)
    hist_values = ArrayField(models.BigIntegerField(), size=HISTOGRAM_BINS)
    hist_bins = ArrayField(models.FloatField(), size=HISTOGRAM_BINS + 1)

    class Meta:
        unique_together = ('rasterlayer', 'band')

    def __str__(self):
        return '{} - Min {} - Max {}'.format(self.rasterlayer.name, self.min, self.max)

    def histogram_range(self):
        """
        The (low, high) range the histogram bins should span.

        Uses the band's actual min/max. This used to snap the range outward to
        whole numbers with math.floor/math.ceil, which silently destroyed the
        histogram for any band whose values sit inside a single integer
        interval -- exactly the common case for fractions, ratios, indices and
        probabilities.

        A band spanning 0.003 to 0.24, for example, became a 0-1 range binned
        at 0.01, so all of its data fell into 24 of the 100 buckets and every
        bin edge was a multiple of 0.01. Quantile breaks computed from those
        edges came out with duplicates, producing empty classes. A band
        spanning 0.001 to 0.005 collapsed into a single bucket entirely.

        Integer-valued bands are unaffected: floor/ceil were no-ops for them.
        """
        low = float(self.min)
        high = float(self.max)

        if not (math.isfinite(low) and math.isfinite(high)):
            # Degenerate metadata; fall back to a unit range so numpy does not
            # raise and the row can still be stored.
            return 0.0, 1.0

        if low == high:
            # A constant band. numpy would pick its own arbitrary padding, so
            # be explicit and keep the bins symmetric around the value.
            pad = abs(low) * 1e-6 or 1e-6
            return low - pad, high + pad

        return low, high

    def save(self, *args, **kwargs):
        if not self.pk:
            # Construct empty histogram
            hist = numpy.histogram(
                [],
                range=self.histogram_range(),
                bins=self.HISTOGRAM_BINS
            )
            # Set empty histogram values
            self.hist_values = hist[0].tolist()
            self.hist_bins = hist[1].tolist()

        super(RasterLayerBandMetadata, self).save(*args, **kwargs)

    def statistics(self):
        return (self.min, self.max, self.mean, self.std)


class RasterTile(models.Model):
    """
    Store individual tiles of a raster data source layer.
    """
    ZOOMLEVELS = (
        (1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (6, 6), (7, 7),
        (8, 8), (9, 9), (10, 10), (11, 11), (12, 12), (13, 13),
        (14, 14), (15, 15), (16, 16), (17, 17), (18, 18)
    )
    rid = models.AutoField(primary_key=True)
    rast = models.RasterField(null=True, blank=True, srid=WEB_MERCATOR_SRID)
    rasterlayer = models.ForeignKey(RasterLayer, null=True, blank=True, db_index=True, on_delete=models.CASCADE)
    tilex = models.IntegerField(db_index=True, null=True)
    tiley = models.IntegerField(db_index=True, null=True)
    tilez = models.IntegerField(db_index=True, null=True, choices=ZOOMLEVELS)

    def __str__(self):
        return '{} {}'.format(self.rid, self.rasterlayer.name)
