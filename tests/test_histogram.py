import numpy

from tests.raster_testcase import RasterTestCase


class RasterLayerBandHistogram(RasterTestCase):

    def test_histogram_creation(self):
        self.assertEqual(self.rasterlayer.rasterlayerbandmetadata_set.count(), 1)

    def test_histogram_values(self):
        self.assertEqual(
            self.rasterlayer.rasterlayerbandmetadata_set.first().hist_values,
            [21741.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 695.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 56.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4131.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 31490.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1350.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2977.0]
        )

    def test_histogram_bins(self):
        # 101 edges 0.09 apart over the band's 0-9 range. Compared with a
        # tolerance: the last bits differ between numpy versions (linspace
        # gives 0.44999999999999996 where older numpy gave 0.45).
        bins = self.rasterlayer.rasterlayerbandmetadata_set.first().hist_bins
        self.assertEqual(len(bins), 101)
        numpy.testing.assert_allclose(bins, [round(0.09 * i, 2) for i in range(101)], rtol=0, atol=1e-12)
