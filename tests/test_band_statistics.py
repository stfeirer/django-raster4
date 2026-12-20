"""
Band statistics are computed from the pixels at parse time, not read from
statistics stored in the file.

GeoTIFFs written by ArcGIS Pro (CopyRaster) store STATISTICS_MEAN =
STATISTICS_STDDEV = -9999 ("not computed") next to a real minimum and
maximum, and those placeholders used to become the layer's band mean and
std. The test file below carries the same metadata items.
"""
import os
import shutil
import tempfile

import numpy

from django.contrib.gis.gdal import GDALRaster
from django.core.files import File
from django.test import TransactionTestCase
from django.test.utils import override_settings
from raster.models import RasterLayer
from raster.tiles.const import WEB_MERCATOR_SRID

VALUES = numpy.arange(16, dtype='float32')


@override_settings(RASTER_TILESIZE=100)
class StoredPlaceholderStatisticsTests(TransactionTestCase):

    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root)
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        self.path = os.path.join(workdir, 'placeholder_stats.tif')
        rst = GDALRaster({
            'name': self.path, 'driver': 'tif', 'width': 4, 'height': 4, 'srid': WEB_MERCATOR_SRID,
            'origin': (-5e4, 5e4), 'scale': (100, -100), 'datatype': 6,
            'bands': [{'nodata_value': -1, 'data': VALUES}],
        })
        rst.bands[0].metadata = {'DEFAULT': {
            'STATISTICS_MINIMUM': '0', 'STATISTICS_MAXIMUM': '15',
            'STATISTICS_MEAN': '-9999', 'STATISTICS_STDDEV': '-9999',
        }}
        rst = None  # closing the dataset writes the metadata into the file

    def test_placeholder_statistics_are_not_stored(self):
        with open(self.path, 'rb') as source, self.settings(MEDIA_ROOT=self.media_root):
            layer = RasterLayer.objects.create(
                name='Placeholder statistics', rasterfile=File(source, name='placeholder_stats.tif'),
            )
            # The uploaded file really carries the placeholders (GDAL returns
            # stored statistics unless asked to compute them).
            stored = GDALRaster(layer.rasterfile.path).bands[0].statistics()
        self.assertEqual(stored, (0.0, 15.0, -9999.0, -9999.0))

        layer.parsestatus.refresh_from_db()
        self.assertEqual(layer.parsestatus.status, layer.parsestatus.FINISHED, layer.parsestatus.log)
        meta = layer.rasterlayerbandmetadata_set.get(band=0)
        self.assertEqual((meta.min, meta.max), (0.0, 15.0))
        self.assertAlmostEqual(meta.mean, float(VALUES.mean()))
        self.assertAlmostEqual(meta.std, float(VALUES.std()))
