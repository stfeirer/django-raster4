from django.contrib.gis.gdal import GDALRaster, OGRGeometry
from django.contrib.gis.geos import Point
from django.test import TestCase
from raster.rasterize import rasterize


class RasterizeGeometryTests(TestCase):

    def setUp(self):
        self.rast = GDALRaster({
            'datatype': 1,
            'driver': 'MEM',
            'width': 2,
            'height': 2,
            'nr_of_bands': 1,
            'srid': 3086,
            'origin': (500000, 400000),
            'scale': (100, -100),
            'skew': (0, 0),
            'bands': [{
                'nodata_value': 10,
                'data': range(4)
            }],
        })

    def test_covering_geom_rasterization(self):
        geom = OGRGeometry.from_bbox(self.rast.extent)
        geom.srid = 3086
        result = rasterize(geom, self.rast)

        self.assertEqual(result.bands[0].data().ravel().tolist(), [1, 1, 1, 1])
        self.assertEqual(result.geotransform, self.rast.geotransform)
        self.assertEqual(result.srs.wkt, self.rast.srs.wkt)

    def test_half_covering_geom_rasterization(self):
        geom = OGRGeometry.from_bbox((500000.0, 399800.0, 500200.0, 399900.0))
        geom.srid = 3086
        result = rasterize(geom, self.rast)
        self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 1, 1])

    def test_burn_value_option(self):
        geom = OGRGeometry.from_bbox((500000.0, 399800.0, 500200.0, 399900.0))
        geom.srid = 3086
        result = rasterize(geom, self.rast, burn_value=99)
        self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 99, 99])

    def test_rasterize_tiny_geom(self):
        # A 1 mm square inside the top-left pixel, away from its edges. (This
        # used to be the square just above the raster's top-left corner,
        # (5e5, 4e5, 5e5 + 1e-3, 4e5 + 1e-3), which only touches the pixel's
        # border. GDAL 3.6.2 and 3.10.3 burn neither that nor a 1 mm square
        # inside the pixel at the raster corner, even with ALL_TOUCHED.)
        geom = OGRGeometry.from_bbox((500040.0, 399940.0, 500040.001, 399940.001))
        geom.srid = 3086
        # Test default configuration for small geometries (not all touched).
        result = rasterize(geom, self.rast)
        self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 0, 0])
        # Switch the all touched option on.
        result = rasterize(geom, self.rast, all_touched=True)
        self.assertEqual(result.bands[0].data().ravel().tolist(), [1, 0, 0, 0])

    def test_rasterize_merge_algorithm_add(self):
        geom = OGRGeometry.from_bbox((500000.0, 399800.0, 500200.0, 399900.0))
        geom.srid = 3086
        result = rasterize(geom, self.rast)
        self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 1, 1])
        result = rasterize(geom, result, add=True)
        # This might fail on older GDAL versions.
        self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 2, 2])

    def test_rasterize_options_repeatedly(self):
        # GDAL reads the options as a NULL-terminated list. Without the
        # terminator it read past the array: garbage options or a segfault
        # (seen in test_rasterize_all_options_active on GDAL 3.6 and 3.10).
        # Many calls with every option combination make that likely to show.
        geom = OGRGeometry.from_bbox((500000.0, 399800.0, 500200.0, 399900.0))
        geom.srid = 3086
        small = OGRGeometry.from_bbox((500060.5, 399810.25, 500139.75, 399840.5))
        small.srid = 3086
        point = Point(5e5 + 150.25, 4e5 - 149.75, srid=3086)
        for i in range(300):
            result = rasterize(geom, self.rast, burn_value=7)
            self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 7, 7])
            # Inside the bottom row, between the pixel centres: burns only
            # when ALL_TOUCHED is actually passed to GDAL.
            result = rasterize(small, self.rast)
            self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 0, 0])
            result = rasterize(small, self.rast, all_touched=True)
            self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 0, 1, 1])
            result = rasterize(point, self.rast, burn_value=99, all_touched=True, add=True)
            self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 1, 2, 102])

    def test_rasterize_all_options_active(self):
        geom = Point(5e5 + 150, 4e5 - 150, srid=3086)
        # Test both options at the same time.
        result = rasterize(geom, self.rast, burn_value=99, all_touched=True, add=True)
        # Original raster is unchanged.
        self.assertEqual(self.rast.bands[0].data().ravel().tolist(), [0, 1, 2, 3])
        # Target raster is incremented. This might fail on older GDAL versions.
        self.assertEqual(result.bands[0].data().ravel().tolist(), [0, 1, 2, 102])
