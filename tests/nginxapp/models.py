"""
RasterLayer subclasses as projects define them today, without
raster.models.TimeSeriesRasterLayerMixin (so they also load with older
versions of the package).

``CopiesLayer`` is django-nginx's ``RasterApp.CustomRasterLayer`` (its
RasterApp/models.py at 76e3494, lines 10-109): the same fields and Meta, and
its own copies of raster's pre_save/post_save receivers plus a post_delete,
connected for the subclass. Only the class name differs. The receivers are
copied verbatim (apart from flake8 line breaks); they must stay as they are,
because the tests check that raster's subclass-aware receivers do not double
their work.
"""
from datetime import timedelta

from django.db import models
from django.db.models.signals import post_delete, post_save, pre_save
from raster.models import RasterLayer, RasterLayerMetadata, RasterLayerParseStatus
from raster.tasks import parse


class PlainSubclassLayer(RasterLayer):
    """A subclass that relies on raster's own receivers."""


class ProxyLayer(RasterLayer):
    class Meta:
        proxy = True


class CopiesLayer(RasterLayer):
    """
    Extends RasterLayer to include a DateField while preserving all original functionality.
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

    # Forecast layers only (see RasterApp/forecast.py): days ahead of the issue
    # date stored in `date`. Null for observed data.
    fc_day = models.PositiveSmallIntegerField(
        help_text="Forecast lead day (days after the issue date in 'date'); empty for observed data",
        null=True,
        blank=True
    )

    class Meta:
        db_table = 'rastersapp_customrasterlayer'
        indexes = [
            models.Index(fields=['datavar', 'date', 'fc_day'], name='customraster_var_date_fcday'),
        ]

    @property
    def valid_date(self):
        """Date the data describes: the issue date plus fc_day for forecasts."""
        if self.date is None or self.fc_day is None:
            return self.date
        return self.date + timedelta(days=self.fc_day)

    def save(self, *args, **kwargs):
        """
        Override the save method to ensure the original RasterLayer save functionality runs.
        """
        # Call parent save method to trigger all related logic
        super().save(*args, **kwargs)


# Connect signals to ensure functionality matches the original RasterLayer
def custom_rasterlayer_presave(sender, instance, **kwargs):
    """
    Logic from RasterLayer pre_save signal.
    Resets parse log if data changes (e.g., raster file or nodata values).
    """
    try:
        obj = RasterLayer.objects.get(pk=instance.pk)
    except RasterLayer.DoesNotExist:
        pass
    else:
        if (obj.rasterfile.name != instance.rasterfile.name
                or obj.nodata != instance.nodata
                or obj.max_zoom != instance.max_zoom
                or obj.srid != instance.srid
                or obj.source_url != instance.source_url
                or obj.build_pyramid != instance.build_pyramid
                or obj.next_higher != instance.next_higher):
            if hasattr(instance, 'reprojected'):
                instance.reprojected.delete()
            instance.parsestatus.reset()


def custom_rasterlayer_postsave(sender, instance, created, **kwargs):
    """
    Logic from RasterLayer post_save signal.
    Triggers raster parsing if status is unparsed.
    """
    RasterLayerMetadata.objects.get_or_create(rasterlayer=instance)
    status, created = RasterLayerParseStatus.objects.get_or_create(rasterlayer=instance)
    if (instance.rasterfile.name or instance.source_url) and status.status == status.UNPARSED:
        parse(instance.id)


def custom_rasterlayer_postdelete(sender, instance, **kwargs):
    """
    Logic from RasterLayer post_delete signal.
    Cleans up associated data when a RasterLayer is deleted.
    """
    if hasattr(instance, 'metadata'):
        instance.metadata.delete()
    if hasattr(instance, 'parsestatus'):
        instance.parsestatus.delete()


# Connect the signals to the CopiesLayer model
pre_save.connect(custom_rasterlayer_presave, sender=CopiesLayer)
post_save.connect(custom_rasterlayer_postsave, sender=CopiesLayer)
post_delete.connect(custom_rasterlayer_postdelete, sender=CopiesLayer)
