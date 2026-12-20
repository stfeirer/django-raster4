from raster.models import RasterLayer, TimeSeriesRasterLayerMixin


class MixinLayer(TimeSeriesRasterLayerMixin, RasterLayer):
    """A time-series layer built from the mixin, with its default Meta."""
