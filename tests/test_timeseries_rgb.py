"""
The multi-band colour endpoint (timeseries/rgb), the point endpoint's
``bands=all``, the dates endpoint's ``numbands``, and the stretch maths
(raster.stretch).

The fixture is a synthetic 3-band UInt16 series: each layer is one 4x4 tile
(RASTER_TILESIZE=4) aligned with tile (Z, X, Y), so the parser stores its
pixels unchanged and its histogram counts exactly the valid pixels. Expected
pixels are computed here from the known values with plain Python/numpy
(bisection on the CDF, numpy.std), not with raster.stretch.
"""
import io
import json
import math
import shutil
import tempfile
import uuid
import warnings
from bisect import bisect_right
from datetime import date
from urllib.parse import urlencode

import numpy
from PIL import Image

from django.contrib.gis.gdal import GDALRaster
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from raster.models import RasterLayerBandMetadata, RasterLayerMetadata, RasterLayerParseStatus, RasterTile
from raster.stretch import BandDistribution, linear_stretch, stretched_to_bytes
from raster.tiles.lookup import get_raster_pixel_values
from raster.tiles.utils import tile_bounds, tile_scale
from raster.timeseries import series_band_distribution
from raster.timeseries_views import max_point_bands
from tests.tsapp.models import MixinLayer

TS = 4
Z, X, Y = 12, 655, 1583
DATES = [date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 4)]
NODATA = 65535
NAN = float('nan')


def rgbs_values(k):
    """Bands (3, 4, 4) of date k of series 'rgbs', NaN where nodata."""
    i = numpy.arange(16, dtype='float64')
    bands = numpy.stack([10 * k + i + 1, 100 * (k + 1) + i * i, 1000 - 7 * i + 13 * k])
    bands[1, 3] = NAN
    if k == 2:
        bands[2, 7] = NAN
    if k == 3:
        bands[:, 0] = NAN
    return bands.reshape(3, 4, 4)


# Series 'rgb2': two layers (areas a and b) on DATES[0], overlapping.
RGB2_A = numpy.stack([numpy.arange(16.0) + 1, numpy.arange(16.0) + 101, numpy.arange(16.0) + 201]).reshape(3, 4, 4)
RGB2_A[0, 0, 0] = NAN   # band 1 of pixel 0 only in B
RGB2_A[:, 3, 3] = NAN   # pixel 15 only in B
RGB2_B = RGB2_A[:, ::-1, ::-1] * 2 + 5
RGB2_B[0, 0, 0] = 77.0
RGB2_B[:, 3, 3] = 9.0
RGB2_B[1, 0, 1] = NAN   # pixel 1: band 2 from A only
RGB2_B[2, 2, 2] = NAN
RGB2_A[2, 2, 2] = NAN   # pixel 10: band 3 in neither layer -> transparent


def tif_bytes(bands, datatype=2, dtype='uint16', nodata=NODATA):
    bounds = tile_bounds(X, Y, Z)
    scale = tile_scale(Z)
    rast = GDALRaster({
        'name': '/vsimem/rgb-{}.tif'.format(uuid.uuid4()), 'driver': 'GTiff', 'srid': 3857,
        'width': TS, 'height': TS, 'origin': (bounds[0], bounds[3]), 'scale': (scale, -scale),
        'datatype': datatype,
        'bands': [{'data': numpy.where(numpy.isnan(band), nodata, band).astype(dtype), 'nodata_value': nodata}
                  for band in bands],
    })
    return bytes(rast.vsi_buffer)


# The oracle: the parser's histogram of a layer's band, the pooled CDF and
# its inverse, written out plainly.

def layer_histogram(values):
    valid = values[~numpy.isnan(values)]
    edges = numpy.histogram([], range=(float(valid.min()), float(valid.max())), bins=100)[1]
    return [float(edge) for edge in edges], [int(count) for count in numpy.histogram(valid, bins=edges)[0]]


def pooled_cdf(x, histograms):
    if math.isnan(x):
        return NAN
    total = done = 0.0
    for edges, counts in histograms:
        total += sum(counts)
        if x <= edges[0]:
            continue
        if x >= edges[-1]:
            done += sum(counts)
            continue
        j = bisect_right(edges, x) - 1
        done += sum(counts[:j]) + counts[j] * (x - edges[j]) / (edges[j + 1] - edges[j])
    return done / total


def pooled_quantile(q, histograms):
    """
    The smallest x with pooled_cdf(x) >= q. The pooled CDF is linear between
    the bin edges of all histograms: find the first edge where it reaches q
    and interpolate back to the edge before it.
    """
    points = sorted({edge for edges, _ in histograms for edge in edges})
    cdf = [pooled_cdf(x, histograms) for x in points]
    if q <= 0:
        # The low edge of the first bin with pixels.
        return points[next(i for i, f in enumerate(cdf) if f > 0) - 1]
    i = next(i for i, f in enumerate(cdf) if f >= q)
    return points[i - 1] + (q - cdf[i - 1]) / (cdf[i] - cdf[i - 1]) * (points[i] - points[i - 1])


def linear(values, low, high):
    return numpy.clip((values - low) / (high - low), 0, 1)


def to_scaled(stretched, gamma=1.0):
    return 255 * numpy.clip(stretched, 0, 1) ** (1.0 / gamma)


def to_bytes(stretched, gamma=1.0):
    return numpy.floor(to_scaled(stretched, gamma) + 0.5)


def on_rounding_boundary(stretched, gamma=1.0):
    """Pixels whose scaled value is within 1e-6 of k + 0.5: the oracle's last bits decide between k and k + 1."""
    scaled = numpy.nan_to_num(to_scaled(stretched, gamma), nan=0.0)
    return numpy.abs(scaled - numpy.floor(scaled) - 0.5) < 1e-6


@override_settings(RASTER_TILESIZE=TS)
class RgbTestCase(TestCase):
    # The series the generic tests (StretchTests) draw, and its values.
    DATAVAR = 'rgbs'
    values_of = staticmethod(rgbs_values)

    @classmethod
    def setUpTestData(cls):
        cls.media_root = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.media_root, True)

        def parse(name, bands, **fields):
            content = ContentFile(tif_bytes(bands), name=name + '.tif')
            with override_settings(MEDIA_ROOT=cls.media_root), cls.captureOnCommitCallbacks(execute=True):
                return MixinLayer.objects.create(name=name, datatype='co', rasterfile=content, max_zoom=Z, **fields)

        cls.rgbs = [parse('rgbs{}'.format(k), rgbs_values(k), datavar='rgbs', date=day)
                    for k, day in enumerate(DATES)]
        cls.rgb1 = [parse('rgb1-{}'.format(k), rgbs_values(k)[:1], datavar='rgb1', date=day)
                    for k, day in enumerate(DATES[:2])]
        cls.rgb2 = [parse('rgb2a', RGB2_A, datavar='rgb2', date=DATES[0], dataarea='a'),
                    parse('rgb2b', RGB2_B, datavar='rgb2', date=DATES[0], dataarea='b')]
        cls.rgbfc = parse('rgbfc', rgbs_values(0), datavar='rgbfc', date=DATES[0], fc_day=0)

    def url(self, datavar=None, z=Z, x=X, y=Y, frmt='png', **params):
        datavar = datavar or self.DATAVAR
        url = reverse('timeseries-rgb', kwargs={'datavar': datavar, 'z': z, 'x': x, 'y': y, 'frmt': frmt})
        return url + ('?' + urlencode(params) if params else '')

    def get_rgba(self, **params):
        params.setdefault('date', DATES[0].isoformat())
        response = self.client.get(self.url(**params))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response['Content-Type'], 'image/png')
        image = Image.open(io.BytesIO(response.content))
        self.assertEqual((image.mode, image.size), ('RGBA', (TS, TS)))
        return numpy.asarray(image), json.loads(response['stretch'])

    def expected_rgba(self, values, channels):
        """values (3, 4, 4) raw, channels: three (4, 4) byte arrays."""
        valid = ~numpy.isnan(values).any(axis=0)
        rgba = numpy.zeros((TS, TS, 4), dtype='uint8')
        for index, channel in enumerate(channels):
            rgba[:, :, index] = numpy.where(valid, channel, 0)
        rgba[:, :, 3] = numpy.where(valid, 255, 0)
        return rgba

    def assertBadRequest(self, response, message=''):
        self.assertEqual(response.status_code, 400, response.content[:300])
        body = json.loads(response.content)
        self.assertIn(message, body['error'])

    # Per band: the values of one date, of every date, and their histograms.

    def band(self, k, b):
        return self.values_of(k)[b - 1]

    def series_values(self, b):
        values = numpy.concatenate([self.band(k, b).ravel() for k in range(4)])
        return values[~numpy.isnan(values)]


class StoredStatisticsTests(RgbTestCase):

    def test_parser_stores_the_values_unchanged(self):
        # The oracle relies on this: one tile per layer at Z, holding the
        # values as written, and a histogram of exactly the valid pixels.
        for k, layer in enumerate(self.rgbs):
            self.assertEqual(RasterLayerMetadata.objects.get(rasterlayer=layer).numbands, 3)
            tile = RasterTile.objects.get(rasterlayer=layer, tilez=Z)
            self.assertEqual((tile.tilex, tile.tiley), (X, Y))
            for b in (1, 2, 3):
                values = self.band(k, b)
                stored = tile.rast.bands[b - 1].data().astype('float64')
                numpy.testing.assert_array_equal(numpy.where(numpy.isnan(values), NODATA, values), stored)
                meta = RasterLayerBandMetadata.objects.get(rasterlayer=layer, band=b - 1)
                edges, counts = layer_histogram(values)
                self.assertEqual(meta.hist_values, counts)
                numpy.testing.assert_allclose(meta.hist_bins, edges, rtol=1e-12)
                valid = values[~numpy.isnan(values)]
                self.assertEqual((meta.min, meta.max), (valid.min(), valid.max()))
                self.assertAlmostEqual(meta.mean, valid.mean(), places=9)
                # GDAL's std is the population std (ddof=0).
                self.assertAlmostEqual(meta.std, valid.std(), places=9)


class StretchTests(RgbTestCase):

    def check(self, params, limits_for, k=0, bands=(1, 2, 3)):
        """
        Request date k with params; limits_for(b) -> (lo, hi), or a function
        of the raw values for histeq. Compares every pixel.
        """
        rgba, header = self.get_rgba(date=DATES[k].isoformat(), bands=','.join(map(str, bands)), **params)
        values = numpy.stack([self.band(k, b) for b in bands])
        channels = []
        boundary = numpy.zeros((TS, TS, 4), dtype=bool)
        for index, b in enumerate(bands):
            limits = limits_for(b)
            if callable(limits):
                stretched = limits(values[index])
            else:
                stretched = linear(values[index], *limits)
                self.assertAlmostEqual(header['lo'][index], limits[0], delta=1e-9 * abs(limits[1] - limits[0]))
                self.assertAlmostEqual(header['hi'][index], limits[1], delta=1e-9 * abs(limits[1] - limits[0]))
            channels.append(to_bytes(stretched))
            boundary[:, :, index] = on_rounding_boundary(stretched)
        expected = self.expected_rgba(values, channels)
        got = rgba.astype(int)
        # Exact everywhere, except +-1 where the exact value is k + 0.5.
        numpy.testing.assert_array_equal(got[~boundary], expected[~boundary])
        self.assertLessEqual(int(numpy.abs(got - expected)[boundary].max(initial=0)), 1)
        self.assertLess(int(boundary.sum()), 8)
        self.assertEqual(header['bands'], list(bands))
        return rgba

    def test_linear(self):
        for k in range(4):
            with self.subTest(stats='date', k=k):
                def date_limits(b, k=k):
                    valid = self.band(k, b)[~numpy.isnan(self.band(k, b))]
                    return valid.min(), valid.max()
                self.check({'stretch': 'linear', 'stats': 'date'}, date_limits, k=k)
            with self.subTest(stats='series', k=k):
                self.check({'stretch': 'linear', 'stats': 'series'},
                           lambda b: (self.series_values(b).min(), self.series_values(b).max()), k=k)

    def test_percentile(self):
        for clip in (None, '2,98', '10,75', '0,100'):
            low, high = (2.0, 98.0) if clip is None else map(float, clip.split(','))
            params = {} if clip is None else {'clip': clip}
            for k in (0, 3):
                with self.subTest(clip=clip, stats='date', k=k):
                    def date_limits(b, k=k):
                        histograms = [layer_histogram(self.band(k, b))]
                        return pooled_quantile(low / 100, histograms), pooled_quantile(high / 100, histograms)
                    self.check(dict(params, stretch='percentile', stats='date'), date_limits, k=k)
                with self.subTest(clip=clip, stats='series', k=k):
                    def series_limits(b):
                        histograms = [layer_histogram(self.band(j, b)) for j in range(4)]
                        return pooled_quantile(low / 100, histograms), pooled_quantile(high / 100, histograms)
                    self.check(dict(params, stretch='percentile', stats='series'), series_limits, k=k)

    def test_percentile_0_100_is_the_histogram_range(self):
        rgba, header = self.get_rgba(bands='2,2,2', clip='0,100', stats='series')
        self.assertEqual(header['lo'], [self.series_values(2).min()] * 3)
        self.assertEqual(header['hi'], [self.series_values(2).max()] * 3)

    def test_stddev(self):
        for n_std in (None, '1.5', '0.25'):
            n = 2.0 if n_std is None else float(n_std)
            params = {} if n_std is None else {'n_std': n_std}
            for k in (1, 2):
                with self.subTest(n_std=n_std, stats='date', k=k):
                    def date_limits(b, k=k):
                        valid = self.band(k, b)[~numpy.isnan(self.band(k, b))]
                        return valid.mean() - n * valid.std(), valid.mean() + n * valid.std()
                    self.check(dict(params, stretch='stddev', stats='date'), date_limits, k=k)
                with self.subTest(n_std=n_std, stats='series', k=k):
                    # Equal weights (one zoom level): the pooled mean and std
                    # are those of all valid values together.
                    def series_limits(b):
                        valid = self.series_values(b)
                        return valid.mean() - n * valid.std(), valid.mean() + n * valid.std()
                    self.check(dict(params, stretch='stddev', stats='series'), series_limits, k=k)

    def test_histeq(self):
        for k in (0, 2):
            with self.subTest(stats='date', k=k):
                def date_cdf(b, k=k):
                    histograms = [layer_histogram(self.band(k, b))]
                    return lambda values: numpy.vectorize(lambda v: pooled_cdf(v, histograms))(values)
                self.check({'stretch': 'histeq', 'stats': 'date'}, date_cdf, k=k)
            with self.subTest(stats='series', k=k):
                def series_cdf(b):
                    histograms = [layer_histogram(self.band(j, b)) for j in range(4)]
                    return lambda values: numpy.vectorize(lambda v: pooled_cdf(v, histograms))(values)
                self.check({'stretch': 'histeq', 'stats': 'series'}, series_cdf, k=k)

    def test_explicit(self):
        limits = {1: (5.0, 12.5), 2: (100.0, 300.0), 3: (950.0, 1010.0)}
        self.check({'stats': 'explicit', 'min': '5,100,950', 'max': '12.5,300,1010'}, lambda b: limits[b])
        self.check({'stats': 'explicit', 'stretch': 'linear', 'min': '5,100,950', 'max': '12.5,300,1010'},
                   lambda b: limits[b], k=2)
        # One value for all three channels.
        self.check({'stats': 'explicit', 'min': '3', 'max': '400'}, lambda b: (3.0, 400.0), bands=(2, 1, 1))

    def test_default_is_percentile_2_98_over_the_series(self):
        default, _ = self.get_rgba(bands='1,2,3')
        explicit, _ = self.get_rgba(bands='1,2,3', stretch='percentile', clip='2,98', stats='series')
        numpy.testing.assert_array_equal(default, explicit)
        self.assertEqual(self.get_rgba(bands='1,2,3')[1],
                         dict(self.get_rgba(bands='1,2,3')[1], stretch='percentile', stats='series'))

    def test_names_are_case_insensitive(self):
        lower, _ = self.get_rgba(bands='1,2,3', stretch='histeq', stats='date')
        upper, _ = self.get_rgba(bands='1,2,3', stretch='HistEq', stats='DATE')
        numpy.testing.assert_array_equal(lower, upper)


class BandsTests(RgbTestCase):

    def test_band_order_and_one_based_numbers(self):
        reference, _ = self.get_rgba(bands='1,2,3', stretch='linear', stats='date')
        swapped, header = self.get_rgba(bands='3,1,2', stretch='linear', stats='date')
        self.assertEqual(header['bands'], [3, 1, 2])
        # Channel = band: R shows band 3 (reference B), G band 1, B band 2.
        numpy.testing.assert_array_equal(swapped[:, :, 0], reference[:, :, 2])
        numpy.testing.assert_array_equal(swapped[:, :, 1], reference[:, :, 0])
        numpy.testing.assert_array_equal(swapped[:, :, 2], reference[:, :, 1])
        # 1-based: band 1 is the first band (the values 1..16 on date 0).
        grey, header = self.get_rgba(bands='1,1,1', stretch='linear', stats='date')
        expected = to_bytes(linear(self.band(0, 1), 1, 16))
        for channel in range(3):
            numpy.testing.assert_array_equal(grey[:, :, channel], expected)
        self.assertEqual(header['lo'], [1, 1, 1])
        self.assertEqual(header['hi'], [16, 16, 16])

    def test_nodata_in_any_selected_band_is_transparent(self):
        # Band 2 is nodata at pixel 3 on every date; with bands 1 and 3 only
        # that pixel is drawn.
        with_band_2, _ = self.get_rgba(bands='1,2,3')
        without, _ = self.get_rgba(bands='1,3,3')
        self.assertEqual(with_band_2[0, 3, 3], 0)
        self.assertEqual(without[0, 3, 3], 255)
        # Date 2: band 3 nodata at pixel 7; date 3: all bands at pixel 0.
        date2, _ = self.get_rgba(date=DATES[2].isoformat(), bands='1,1,3')
        self.assertEqual(date2[1, 3, 3], 0)
        self.assertEqual(int((date2[:, :, 3] == 0).sum()), 1)
        date3, _ = self.get_rgba(date=DATES[3].isoformat(), bands='1,2,3')
        self.assertEqual(date3[0, 0].tolist(), [0, 0, 0, 0])
        self.assertEqual(date3[0, 3].tolist(), [0, 0, 0, 0])

    def test_bands_are_required_for_three_or_more_bands(self):
        response = self.client.get(self.url(date=DATES[0].isoformat()))
        self.assertBadRequest(response, "'bands' is required")

    def test_one_band_series_defaults_to_grey(self):
        rgba, header = self.get_rgba(datavar='rgb1', stretch='linear', stats='date')
        self.assertEqual(header['bands'], [1, 1, 1])
        expected = to_bytes(linear(self.band(0, 1), 1, 16))
        for channel in range(3):
            numpy.testing.assert_array_equal(rgba[:, :, channel], expected)
        self.assertBadRequest(self.client.get(self.url('rgb1', date=DATES[0].isoformat(), bands='1,1,2')),
                              "'bands' must be between 1 and 1")

    def test_bad_bands(self):
        for bands in ('1,2', '1,2,3,4', 'a,b,c', '0,1,2', '4,1,2', '1,,2', '1.5,2,3', '-1,2,3', ' ',
                      '99999999999999999999,1,1', 'all'):
            with self.subTest(bands=bands):
                response = self.client.get(self.url(date=DATES[0].isoformat(), bands=bands))
                if bands == ' ':
                    self.assertBadRequest(response, "'bands' is required")
                else:
                    self.assertBadRequest(response, "'bands'")


class ColourStabilityTests(RgbTestCase):

    def value_to_colour(self, stats, stretch, b):
        """{value: set of channel bytes} for band b over the four dates."""
        seen = {}
        for k in range(4):
            rgba, _ = self.get_rgba(date=DATES[k].isoformat(), bands='{0},{0},{0}'.format(b),
                                    stats=stats, stretch=stretch)
            values = self.band(k, b)
            for value, byte in zip(values.ravel(), rgba[:, :, 0].ravel()):
                if not math.isnan(value):
                    seen.setdefault(float(value), set()).add(int(byte))
        return seen

    def test_series_stats_give_one_colour_per_value(self):
        for stretch in ('linear', 'percentile', 'stddev', 'histeq'):
            for b in (1, 2, 3):
                with self.subTest(stretch=stretch, band=b):
                    seen = self.value_to_colour('series', stretch, b)
                    # Band 1 repeats values across dates (11 on dates 0 and 1).
                    if b == 1:
                        self.assertEqual(len(seen[11.0]), 1)
                    self.assertTrue(all(len(bytes_) == 1 for bytes_ in seen.values()), seen)

    def test_date_stats_do_not(self):
        for stretch in ('linear', 'percentile', 'stddev', 'histeq'):
            with self.subTest(stretch=stretch):
                seen = self.value_to_colour('date', stretch, 1)
                self.assertGreater(len(seen[11.0]), 1)

    def test_series_stats_ignore_area(self):
        # stats=series pools every finished layer of the datavar, whatever
        # the request's area; stats=date only the layers drawn.
        _, both = self.get_rgba(datavar='rgb2', bands='1,2,3', stretch='linear')
        _, area_a = self.get_rgba(datavar='rgb2', bands='1,2,3', stretch='linear', area='a')
        self.assertEqual(both['lo'], area_a['lo'])
        # Layer b holds 9 in every band (pixel 15); layer a's minima are 2, 101, 201.
        self.assertEqual(both['lo'], [2.0, 9.0, 9.0])
        _, date_a = self.get_rgba(datavar='rgb2', bands='1,2,3', stretch='linear', area='a', stats='date')
        self.assertEqual(date_a['lo'], [2.0, 101.0, 201.0])


class GammaTests(RgbTestCase):

    def test_gamma(self):
        for gamma, per_channel in (('2', (2.0, 2.0, 2.0)), ('0.5,1,3', (0.5, 1.0, 3.0))):
            with self.subTest(gamma=gamma):
                rgba, header = self.get_rgba(bands='1,2,3', stretch='linear', stats='date', gamma=gamma)
                self.assertEqual(header['gamma'], list(per_channel))
                values = rgbs_values(0)
                channels = []
                for index in range(3):
                    valid = values[index][~numpy.isnan(values[index])]
                    channels.append(to_bytes(linear(values[index], valid.min(), valid.max()), per_channel[index]))
                numpy.testing.assert_array_equal(rgba, self.expected_rgba(values, channels))
        # Gamma 2 brightens: a mid value goes up.
        plain, _ = self.get_rgba(bands='1,1,1', stretch='linear', stats='date')
        bright, _ = self.get_rgba(bands='1,1,1', stretch='linear', stats='date', gamma='2')
        self.assertGreater(int(bright[1, 3, 0]), int(plain[1, 3, 0]))


class FormatTests(RgbTestCase):

    def test_jpg_is_the_png_over_black(self):
        rgba, _ = self.get_rgba(date=DATES[3].isoformat(), bands='1,2,3')
        response = self.client.get(self.url(date=DATES[3].isoformat(), bands='1,2,3', frmt='jpg'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/jpeg')
        over_black = Image.fromarray(rgba, 'RGBA')
        background = Image.new('RGBA', over_black.size, (0, 0, 0, 255))
        expected = io.BytesIO()
        Image.alpha_composite(background, over_black).convert('RGB').save(expected, format='JPEG')
        self.assertEqual(response.content, expected.getvalue())

    def test_tif_returns_the_raw_bands(self):
        response = self.client.get(self.url(date=DATES[2].isoformat(), bands='3,1,2', frmt='tif'))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response['Content-Type'], 'image/tiff')
        rast = GDALRaster(bytes(response.content))
        bounds = tile_bounds(X, Y, Z)
        self.assertEqual((rast.srid, rast.width, rast.height, len(rast.bands)), (3857, TS, TS, 3))
        numpy.testing.assert_allclose(rast.origin, (bounds[0], bounds[3]))
        numpy.testing.assert_allclose(rast.scale, (tile_scale(Z), -tile_scale(Z)))
        values = rgbs_values(2)
        for index, b in enumerate((3, 1, 2)):
            band = rast.bands[index]
            self.assertEqual(band.datatype(as_string=True), 'GDT_Float32')
            self.assertTrue(math.isnan(band.nodata_value))
            numpy.testing.assert_array_equal(band.data(), values[b - 1].astype('float32'))
        # No stretch parameters apply to tif, and none change it.
        again = self.client.get(self.url(date=DATES[2].isoformat(), bands='3,1,2', frmt='tif', stretch='histeq',
                                         gamma='3'))
        numpy.testing.assert_array_equal(GDALRaster(bytes(again.content)).bands[0].data(), rast.bands[0].data())

    def test_layers_of_one_date_are_averaged_per_band(self):
        response = self.client.get(self.url('rgb2', date=DATES[0].isoformat(), bands='1,2,3', frmt='tif'))
        rast = GDALRaster(bytes(response.content))
        with numpy.errstate(invalid='ignore'):
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                expected = numpy.nanmean(numpy.stack([RGB2_A, RGB2_B]), axis=0)
        for b in range(3):
            numpy.testing.assert_array_equal(rast.bands[b].data(), expected[b].astype('float32'))
        self.assertEqual(float(rast.bands[0].data()[0, 0]), 77.0)   # band 1 of pixel 0 from B only
        self.assertTrue(math.isnan(rast.bands[2].data()[2, 2]))
        rgba, _ = self.get_rgba(datavar='rgb2', bands='1,2,3', stretch='linear', stats='date')
        self.assertEqual(int((rgba[:, :, 3] == 0).sum()), 1)
        self.assertEqual(rgba[2, 2, 3], 0)


class EmptyAndErrorTests(RgbTestCase):

    def assertEmptyTile(self, response, frmt='png'):
        self.assertEqual(response.status_code, 200)
        image = Image.open(io.BytesIO(response.content))
        self.assertEqual(image.size, (256, 256))
        if frmt == 'png':
            self.assertEqual(image.getextrema()[3], (0, 0))

    def test_no_layers_or_no_tile_is_the_empty_tile(self):
        self.assertEmptyTile(self.client.get(self.url(date='2026-02-01', bands='1,2,3')))
        self.assertEmptyTile(self.client.get(self.url(x=X + 1, date=DATES[0].isoformat(), bands='1,2,3')))
        self.assertEmptyTile(self.client.get(self.url(area='nowhere', date=DATES[0].isoformat(), bands='1,2,3')))

    def test_bad_parameters(self):
        good = {'date': DATES[0].isoformat(), 'bands': '1,2,3'}
        cases = [
            ({'date': None}, "'date'"),
            ({'date': '2026-3-1'}, "'date'"),
            ({'date': '2026-02-31'}, "'date'"),
            ({'start': '2026-03-01', 'end': '2026-03-02'}, "one 'date'"),
            ({'start_date': '2026-03-01'}, "one 'date'"),
            ({'stretch': 'log'}, "'stretch'"),
            ({'clip': '2'}, "'clip'"),
            ({'clip': '98,2'}, "'clip'"),
            ({'clip': '-1,50'}, "'clip'"),
            ({'clip': '0,101'}, "'clip'"),
            ({'clip': 'x,y'}, "'clip'"),
            ({'clip': 'nan,5'}, "'clip'"),
            ({'clip': '1e999,5'}, "'clip'"),
            ({'clip': '5,5'}, "'clip'"),
            ({'stretch': 'linear', 'clip': '2,98'}, "'clip' applies only"),
            ({'stretch': 'stddev', 'n_std': '0'}, "'n_std'"),
            ({'stretch': 'stddev', 'n_std': '-1'}, "'n_std'"),
            ({'stretch': 'stddev', 'n_std': 'inf'}, "'n_std'"),
            ({'stretch': 'stddev', 'n_std': 'x'}, "'n_std'"),
            ({'n_std': '2'}, "'n_std' applies only"),
            ({'gamma': '0'}, "'gamma'"),
            ({'gamma': '-1'}, "'gamma'"),
            ({'gamma': 'nan'}, "'gamma'"),
            ({'gamma': '1,2'}, "'gamma'"),
            ({'gamma': 'x'}, "'gamma'"),
            ({'gamma': '1e999'}, "'gamma'"),
            ({'stats': 'layer'}, "'stats'"),
            ({'min': '1,1,1', 'max': '9,9,9'}, "stats=explicit"),
            ({'stats': 'explicit'}, "'min' and 'max'"),
            ({'stats': 'explicit', 'min': '1,1,1'}, "'min' and 'max'"),
            ({'stats': 'explicit', 'min': '1,1', 'max': '2,2'}, "'min'"),
            ({'stats': 'explicit', 'min': '1,1,1', 'max': '2,1,2'}, "'min'"),
            ({'stats': 'explicit', 'min': '1,1,x', 'max': '2,2,2'}, "'min'"),
            ({'stats': 'explicit', 'min': '1,1,nan', 'max': '2,2,2'}, "'min'"),
            ({'stats': 'explicit', 'min': '1,1,1', 'max': '2,2,1e999'}, "'max'"),
            ({'stats': 'explicit', 'stretch': 'percentile', 'min': '1,1,1', 'max': '2,2,2'}, "stretch=linear"),
            ({'fc_day': '0'}, "'fc_day' only applies"),
            ({'fc_day': 'x'}, "'fc_day'"),
            ({'area': 'a\x00b'}, 'NUL'),
        ]
        for change, message in cases:
            params = {key: value for key, value in dict(good, **change).items() if value is not None}
            with self.subTest(**{key: repr(value) for key, value in change.items()}):
                self.assertBadRequest(self.client.get(self.url(**params)), message)

    def test_bad_tile_indexes_and_datavar(self):
        good = {'date': DATES[0].isoformat(), 'bands': '1,2,3'}
        self.assertBadRequest(self.client.get(self.url(z=32, x=0, y=0, **good)), 'Zoom')
        self.assertBadRequest(self.client.get(self.url(z=2, x=4, y=0, **good)), '2 ** z')
        self.assertBadRequest(self.client.get(self.url(z='1' * 13, x=0, y=0, **good)), 'too large')
        self.assertBadRequest(self.client.get(self.url(datavar='a\x00b', **good)), 'NUL')

    def test_forecast_rule(self):
        self.assertBadRequest(self.client.get(self.url('rgbfc', date=DATES[0].isoformat(), bands='1,2,3')),
                              "'fc_day' is required")
        rgba, header = self.get_rgba(datavar='rgbfc', fc_day='0', bands='1,2,3', stretch='linear', stats='date')
        # The forecast layer holds date 0's values: same limits and bytes.
        expected, expected_header = self.get_rgba(bands='1,2,3', stretch='linear', stats='date')
        numpy.testing.assert_array_equal(rgba, expected)
        self.assertEqual((header['lo'], header['hi']), (expected_header['lo'], expected_header['hi']))

    @override_settings(RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST=1)
    def test_layer_cap(self):
        self.assertBadRequest(self.client.get(self.url('rgb2', date=DATES[0].isoformat(), bands='1,2,3')),
                              'RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST')

    @override_settings(RASTER_TIMESERIES_MODEL=None)
    def test_unconfigured_is_404(self):
        response = self.client.get(self.url(date=DATES[0].isoformat(), bands='1,2,3'))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content), {'error': 'Time-series endpoints are not configured.'})

    def test_missing_statistics_are_400(self):
        RasterLayerBandMetadata.objects.filter(rasterlayer__in=self.rgbs, band=1).update(mean=-9999, std=-9999)
        self.assertBadRequest(self.client.get(self.url(date=DATES[0].isoformat(), bands='1,2,3',
                                                       stretch='stddev')), 'band 2')
        RasterLayerBandMetadata.objects.filter(rasterlayer__in=self.rgbs, band=2).delete()
        for stretch in ('linear', 'percentile', 'histeq'):
            with self.subTest(stretch=stretch):
                self.assertBadRequest(self.client.get(self.url(date=DATES[0].isoformat(), bands='1,3,1',
                                                               stretch=stretch)), 'band 3')

    def test_limits_beyond_the_float_range_are_400(self):
        RasterLayerBandMetadata.objects.filter(rasterlayer__in=self.rgbs, band=0).update(std=1e308)
        with self.assertNoLogs('raster.timeseries_views', level='WARNING'):
            self.assertBadRequest(self.client.get(self.url(date=DATES[0].isoformat(), bands='1,2,3',
                                                           stretch='stddev', n_std='10', stats='date')), 'not finite')
        # Review 1 F11: without n_std the client did nothing wrong; the
        # stored std is bad, so the server says so in its log.
        with self.assertLogs('raster.timeseries_views', level='WARNING') as logs:
            self.assertBadRequest(self.client.get(self.url(date=DATES[0].isoformat(), bands='1,2,3',
                                                           stretch='stddev', stats='date')), 'not finite')
        self.assertIn("band 1 of 'rgbs'", logs.output[0])

    def test_tile_renderer_warning_size(self):
        # Review 3 R4-b, in the time-series tile view: no 225 KB traceback for
        # a RecursionError in a requested colormap.
        deep = '{"' + '(' * 2000 + 'x' + ')' * 2000 + '": "#FFFFFF"}'
        url = reverse('timeseries-tiles', kwargs={'datavar': 'rgbs', 'z': Z, 'x': X, 'y': Y, 'frmt': 'png'})
        with self.assertLogs('raster.timeseries_views', level='WARNING') as logs:
            response = self.client.get(url + '?' + urlencode({'date': DATES[0].isoformat(), 'colormap': deep}))
        self.assertBadRequest(response, 'The colormap cannot be applied to this tile.')
        self.assertLess(len(logs.output[0]), 2000)
        self.assertIn('RecursionError', logs.output[0])

    def test_explicit_limits_spanning_float64(self):
        # Review 1 P5v: max - min overflowed to inf and every pixel drew black.
        rgba, _ = self.get_rgba(bands='1,2,3', stats='explicit', min='-1.5e308', max='1.5e308')
        drawn = rgba[..., 3] == 255
        self.assertEqual(set(rgba[..., 0][drawn].tolist()), {128})

    def test_tif_when_no_pixel_has_all_three_bands(self):
        # Review 1 P7: the .tif was the empty RGBA tile unless some pixel had
        # all three bands, though each band has data.
        bands = rgbs_values(0).copy()
        bands[1] = NAN
        bands[1, 0, 0] = 5.0   # band 2: pixel 0 only
        bands[0, 0, 0] = NAN   # band 1: every pixel but 0
        content = ContentFile(tif_bytes(bands), name='rgbt.tif')
        with override_settings(MEDIA_ROOT=self.media_root), self.captureOnCommitCallbacks(execute=True):
            MixinLayer.objects.create(name='rgbt', datatype='co', rasterfile=content, max_zoom=Z,
                                      datavar='rgbt', date=DATES[0])
        response = self.client.get(self.url('rgbt', frmt='tif', date=DATES[0].isoformat(), bands='1,2,3'))
        self.assertEqual(response.status_code, 200)
        rast = GDALRaster(bytes(response.content))
        self.assertEqual((len(rast.bands), rast.width), (3, TS))
        numpy.testing.assert_array_equal(rast.bands[1].data(), bands[1].astype('float32'))
        # The PNG has no pixel to draw: the empty tile.
        png = self.client.get(self.url('rgbt', date=DATES[0].isoformat(), bands='1,2,3'))
        self.assertEqual(Image.open(io.BytesIO(png.content)).size, (256, 256))

    def test_smallest_band_count_of_the_date(self):
        # Review 1 G2: a one-band layer on the date limits bands to 1.
        content = ContentFile(tif_bytes(rgbs_values(0)[:1]), name='rgbs-one.tif')
        with override_settings(MEDIA_ROOT=self.media_root), self.captureOnCommitCallbacks(execute=True):
            MixinLayer.objects.create(name='rgbs-one', datatype='co', rasterfile=content, max_zoom=Z,
                                      datavar='rgbs', date=DATES[0], dataarea='other')
        dates = json.loads(self.client.get(reverse('timeseries-dates', kwargs={'datavar': 'rgbs'})).content)
        self.assertEqual(dates['numbands'], 1)
        self.assertBadRequest(self.client.get(self.url(date=DATES[0].isoformat(), bands='1,2,3')),
                              "'bands' must be between 1 and 1")

    def test_png_responses_name_the_stretch(self):
        _, header = self.get_rgba(bands='1,2,3', stretch='stddev', n_std='1', stats='date', gamma='1,2,1')
        self.assertEqual(sorted(header), ['bands', 'gamma', 'hi', 'lo', 'stats', 'stretch'])
        self.assertEqual((header['stretch'], header['stats'], header['gamma']), ('stddev', 'date', [1, 2, 1]))
        _, header = self.get_rgba(bands='1,2,3', stretch='histeq')
        self.assertNotIn('lo', header)


class PixelBandsTests(RgbTestCase):

    def pixel(self, row, col, datavar='rgbs', **params):
        bounds = tile_bounds(X, Y, Z)
        scale = tile_scale(Z)
        point = (bounds[0] + (col + 0.5) * scale, bounds[3] - (row + 0.5) * scale)
        url = reverse('timeseries-pixel', kwargs={
            'datavar': datavar, 'xcoord': '{:.6f}'.format(point[0]), 'ycoord': '{:.6f}'.format(point[1])})
        return self.client.get(url + ('?' + urlencode(params) if params else ''))

    def test_bands_all_returns_every_band_per_date(self):
        for row, col in ((0, 0), (0, 3), (1, 3), (2, 1)):
            with self.subTest(row=row, col=col):
                response = self.pixel(row, col, bands='all')
                self.assertEqual(response.status_code, 200)
                expected = [
                    {'date': day.isoformat(), 'fc_day': None,
                     'values': [None if math.isnan(v) else v for v in rgbs_values(k)[:, row, col].tolist()]}
                    for k, day in enumerate(DATES)
                ]
                self.assertEqual(json.loads(response.content), expected)

    def test_default_is_band_1_as_before(self):
        response = self.pixel(1, 2)
        self.assertEqual(json.loads(response.content),
                         [{'date': day.isoformat(), 'fc_day': None, 'value': rgbs_values(k)[0, 1, 2]}
                          for k, day in enumerate(DATES)])
        self.assertEqual(json.loads(self.pixel(1, 2, stat='max').content),
                         {'stat': 'max', 'value': 37.0, 'count': 4})

    def test_bands_all_with_a_statistic(self):
        response = self.pixel(0, 3, bands='all', stat='mean')
        values = numpy.stack([rgbs_values(k)[:, 0, 3] for k in range(4)])
        expected_values, counts = [], []
        for b in range(3):
            column = values[:, b][~numpy.isnan(values[:, b])]
            expected_values.append(float(column.mean()) if column.size else None)
            counts.append(int(column.size))
        self.assertEqual(json.loads(response.content), {'stat': 'mean', 'values': expected_values,
                                                        'counts': counts})
        self.assertEqual(counts, [4, 0, 4])
        self.assertIsNone(expected_values[1])

    def test_bands_all_averages_the_layers_of_a_date(self):
        response = self.pixel(0, 1, datavar='rgb2', bands='all')
        a, b = RGB2_A[:, 0, 1], RGB2_B[:, 0, 1]
        self.assertEqual(json.loads(response.content)[0]['values'],
                         [(a[0] + b[0]) / 2, a[1], (a[2] + b[2]) / 2])

    def test_one_band_series(self):
        response = self.pixel(0, 2, datavar='rgb1', bands='all')
        self.assertEqual([entry['values'] for entry in json.loads(response.content)], [[3.0], [13.0]])

    def test_bad_bands(self):
        for value in ('1', '1,2,3', 'none', 'ALL ', ''):
            with self.subTest(value=value):
                response = self.pixel(0, 0, bands=value)
                if value == '':
                    self.assertEqual(response.status_code, 200)   # empty means absent, as for other parameters
                elif value == 'ALL ':
                    self.assertEqual(response.status_code, 200)   # stripped, case ignored
                else:
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("'bands'", json.loads(response.content)['error'])

    def test_band_cap(self):
        # User decision (review 1 F8): one query per band, so the number of
        # bands is capped (RASTER_TIMESERIES_MAX_POINT_BANDS, default 16).
        self.assertEqual(self.pixel(0, 1, bands='all').status_code, 200)
        with self.settings(RASTER_TIMESERIES_MAX_POINT_BANDS=2):
            response = self.pixel(0, 1, bands='all')
            self.assertEqual(response.status_code, 400)
            self.assertIn('RASTER_TIMESERIES_MAX_POINT_BANDS', json.loads(response.content)['error'])
            # Band 1 alone is one query whatever the cap.
            self.assertEqual(self.pixel(0, 1).status_code, 200)
        with self.settings(RASTER_TIMESERIES_MAX_POINT_BANDS=3):
            self.assertEqual(self.pixel(0, 1, bands='all').status_code, 200)
        for value in (0, -1, '16', True, 2.5):
            with self.subTest(value=value), self.settings(RASTER_TIMESERIES_MAX_POINT_BANDS=value):
                with self.assertRaises(ImproperlyConfigured):
                    self.pixel(0, 1, bands='all')

    def test_default_band_cap_is_16(self):
        self.assertEqual(max_point_bands(), 16)


class DatesNumbandsTests(RgbTestCase):

    def dates(self, datavar, **params):
        url = reverse('timeseries-dates', kwargs={'datavar': datavar})
        return json.loads(self.client.get(url + ('?' + urlencode(params) if params else '')).content)

    def test_numbands(self):
        self.assertEqual(self.dates('rgbs'), {'dates': [d.isoformat() for d in reversed(DATES)], 'numbands': 3})
        self.assertEqual(self.dates('rgb1')['numbands'], 1)
        self.assertEqual(self.dates('rgbfc', fc_day='0')['numbands'], 3)
        self.assertEqual(self.dates('nothing'), {'dates': [], 'numbands': None})


class SeriesDistributionTests(RgbTestCase):

    def test_layers_are_weighted_by_area(self):
        # A layer whose histogram counts pixels one zoom level lower covers
        # 4x the area per pixel, as in series_band_statistics.
        MixinLayer.objects.filter(pk=self.rgbs[0].pk).update(max_zoom=Z - 1)
        histograms = [layer_histogram(self.band(k, 1)) for k in range(4)]
        weighted = [(edges, [count * (4 if k == 0 else 1) for count in counts])
                    for k, (edges, counts) in enumerate(histograms)]
        dist = series_band_distribution('rgbs', band=0)
        for q in (0.02, 0.3, 0.5, 0.98):
            with self.subTest(q=q):
                self.assertAlmostEqual(dist.quantile(q), pooled_quantile(q, weighted), places=9)
                self.assertNotAlmostEqual(dist.quantile(q), pooled_quantile(q, histograms), places=3)
        # A layer without a known max zoom is left out.
        MixinLayer.objects.filter(pk=self.rgbs[0].pk).update(max_zoom=None)
        RasterLayerMetadata.objects.filter(rasterlayer_id=self.rgbs[0].pk).update(max_zoom=None)
        self.assertAlmostEqual(series_band_distribution('rgbs', band=0).quantile(0.5),
                               pooled_quantile(0.5, histograms[1:]), places=9)
        self.assertIsNone(series_band_distribution('rgbs', band=7))

    def test_only_finished_layers(self):
        # Review 1 G3.
        RasterLayerParseStatus.objects.filter(rasterlayer_id=self.rgbs[0].pk).update(
            status=RasterLayerParseStatus.FAILED)
        histograms = [layer_histogram(rgbs_values(k)[0]) for k in range(1, 4)]
        self.assertAlmostEqual(series_band_distribution('rgbs', band=0).quantile(0.5),
                               pooled_quantile(0.5, histograms), places=9)


class AlgebraRgbTests(RgbTestCase):
    """The algebra view's RGB mode on the 3-band fixture (bands are 0-based there: r:2 is band 3)."""

    def test_rgb_mode_with_another_tile_size_and_scale(self):
        # It reshaped to 256 x 256 whatever RASTER_TILESIZE was (a 500).
        layer = self.rgbs[0].pk
        url = reverse('algebra', kwargs={'z': Z, 'x': X, 'y': Y, 'frmt': 'png'}) + '?' + urlencode({
            'layers': 'r:2={0},g:1={0},b:0={0}'.format(layer), 'scale': '100,300'})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content[:300])
        got = numpy.asarray(Image.open(io.BytesIO(response.content)))
        self.assertEqual(got.shape, (TS, TS, 3))
        raw = numpy.where(numpy.isnan(rgbs_values(0)), NODATA, rgbs_values(0))
        for channel, band in enumerate((2, 1, 0)):
            expected = (255 * (numpy.clip(raw[band], 100, 300) - 100) / 200).astype('uint8')
            numpy.testing.assert_array_equal(got[:, :, channel], expected)


class PixelLookupBandTests(RgbTestCase):

    def test_band_argument(self):
        bounds = tile_bounds(X, Y, Z)
        scale = tile_scale(Z)
        point = (bounds[0] + 2.5 * scale, bounds[3] - 1.5 * scale)   # row 1, col 2: pixel 6
        ids = [layer.pk for layer in self.rgbs]
        for band in range(3):
            got = get_raster_pixel_values(ids, point[0], point[1], Z, band=band)
            self.assertEqual(got, {pk: rgbs_values(k)[band, 1, 2] for k, pk in enumerate(ids)})
        self.assertEqual(get_raster_pixel_values(ids, point[0], point[1], Z),
                         get_raster_pixel_values(ids, point[0], point[1], Z, band=0))
        for band in (-1, True, 1.0, '1', numpy.int64(-1), numpy.bool_(True)):
            with self.subTest(band=band), self.assertRaises(ValueError):
                get_raster_pixel_values(ids, point[0], point[1], Z, band=band)
        # Review 1 P8: numpy integers are integers.
        for band in (numpy.int64(1), numpy.int32(2), numpy.uint8(0)):
            with self.subTest(band=band):
                self.assertEqual(get_raster_pixel_values(ids, point[0], point[1], Z, band=band),
                                 get_raster_pixel_values(ids, point[0], point[1], Z, band=int(band)))


class BandDistributionTests(SimpleTestCase):
    """raster.stretch.BandDistribution against hand-computed numbers."""

    def test_one_histogram(self):
        # Bins [0, 1) with 1 pixel and [1, 2] with 3: CDF 0, 0.25, 1 at 0, 1, 2.
        dist = BandDistribution.from_histograms([([0.0, 1.0, 2.0], [1, 3], 1.0)])
        self.assertAlmostEqual(dist.quantile(0.5), 1 + 0.25 / 0.75)
        self.assertAlmostEqual(dist.quantile(0.25), 1.0)
        self.assertAlmostEqual(dist.quantile(0.1), 0.4)
        self.assertEqual(dist.quantile(0.0), 0.0)
        self.assertEqual(dist.quantile(1.0), 2.0)
        numpy.testing.assert_allclose(dist.cdf(numpy.array([-1.0, 0.5, 1.0, 1.5, 2.0, 3.0])),
                                      [0.0, 0.125, 0.25, 0.625, 1.0, 1.0])

    def test_pooled_with_weights(self):
        # A: 2 pixels on [0, 2], weight 1; B: 2 pixels on [1, 3], weight 0.5.
        # Mass 2 + 1 = 3; CDF at 0, 1, 2, 3 = 0, 1/3, 5/6, 1.
        dist = BandDistribution.from_histograms([([0.0, 2.0], [2], 1.0), ([1.0, 3.0], [2], 0.5)])
        numpy.testing.assert_allclose(dist.cdf(numpy.array([0.0, 1.0, 2.0, 3.0, 2.5])),
                                      [0.0, 1 / 3, 5 / 6, 1.0, 5 / 6 + 1 / 12])
        self.assertAlmostEqual(dist.quantile(0.5), 1 + (0.5 - 1 / 3) / 0.5)
        self.assertAlmostEqual(dist.quantile(0.9), 2 + (0.9 - 5 / 6) / (1 / 6))

    def test_empty_bins_and_leading_gap(self):
        # Bins [0,1) empty, [1,2) 2 pixels, [2,3) empty, [3,4] 2 pixels.
        dist = BandDistribution.from_histograms([([0.0, 1.0, 2.0, 3.0, 4.0], [0, 2, 0, 2], 1.0)])
        self.assertEqual(dist.quantile(0.0), 1.0)
        self.assertAlmostEqual(dist.quantile(0.5), 2.0)
        self.assertAlmostEqual(dist.quantile(0.75), 3.5)
        self.assertEqual(dist.quantile(1.0), 4.0)

    def test_nothing_to_pool(self):
        self.assertIsNone(BandDistribution.from_histograms([]))
        self.assertIsNone(BandDistribution.from_histograms([([0.0, 1.0], [0], 1.0)]))
        self.assertIsNone(BandDistribution.from_histograms([([0.0, 1.0], [5], 0.0)]))

    def test_byte_conversion(self):
        numpy.testing.assert_array_equal(
            stretched_to_bytes(numpy.array([0.0, 0.5, 1.0, -1.0, 2.0, 0.25]), 1.0), [0, 128, 255, 0, 255, 64])
        # gamma 2: 0.25 ** 0.5 = 0.5 -> 128.
        numpy.testing.assert_array_equal(stretched_to_bytes(numpy.array([0.25]), 2.0), [128])

    def test_linear_with_equal_limits_is_mid_grey(self):
        numpy.testing.assert_array_equal(linear_stretch(numpy.array([1.0, 2.0, 3.0]), 2.0, 2.0), [0.0, 0.5, 1.0])

    def test_linear_span_beyond_float64(self):
        # Review 1 P5u: high - low overflowed to inf (s = 0, black) with a warning.
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            stretched = linear_stretch(numpy.array([[-0.9e308, 0.0, 0.9e308]]), -1.5e308, 1.5e308)
        numpy.testing.assert_allclose(stretched, [[0.2, 0.5, 0.8]])
        self.assertEqual(stretched_to_bytes(stretched, 1.0).tolist(), [[51, 128, 204]])

    def test_near_point_mass_next_to_a_wide_histogram(self):
        # Review 1 P6: a band constant at 1e-12 (parser bins 2e-18 wide) has a
        # density of 3e22 per unit; summing it with a [0, 1] band's density
        # lost the [0, 1] band entirely (CDF ~1.0 at 0.5).
        a = numpy.linspace(1e-12 - 1e-18, 1e-12 + 1e-18, 101)
        b = numpy.linspace(0.0, 1.0, 101)
        dist = BandDistribution.from_histograms([(a, [655] * 100, 1.0), (b, [655] * 100, 1.0)])
        numpy.testing.assert_allclose(dist.cdf(numpy.array([0.5, 0.9])), [0.75, 0.95], atol=1e-6)
        self.assertAlmostEqual(dist.quantile(0.75), 0.5, places=6)
        # The point mass still holds half the pixels, at (about) 1e-12.
        self.assertAlmostEqual(dist.quantile(0.25), 1e-12, delta=1e-9)

    def test_one_far_outlier_layer_does_not_widen_the_others(self):
        # Review 2 N2: the widening threshold was 1e-9 of the full pooled
        # range, so one layer reaching -1e30 (an unflagged fill value, 0.015%
        # of the mass) widened every other layer to +-5e20. It is now 1e-9 of
        # the range of the central 98% of the mass.
        normal = [(numpy.linspace(0.0, 1.0, 101), [655] * 100, 1.0) for _ in range(10)]
        outlier = (numpy.linspace(-1e30, 1.0, 101), [1] + [0] * 98 + [100], 1.0)
        dist = BandDistribution.from_histograms(normal + [outlier])
        self.assertAlmostEqual(dist.quantile(0.02), 0.01985, delta=1e-3)
        self.assertAlmostEqual(dist.quantile(0.98), 0.98, delta=1e-3)
        numpy.testing.assert_allclose(dist.cdf(numpy.array([0.5])), [0.5], atol=1e-3)

    def test_quantile_is_monotonic_next_to_0_and_1(self):
        # Review 1 F6: within 1e-12 of 0 or 1 the quantile could step back
        # (clip=0,1e-10 gave lo > hi). One pixel against 1e13 pixels.
        for histograms in ([([0.0, 1.0], [1], 1.0), ([1.0, 2.0], [10 ** 13], 1.0)],
                           [([0.0, 1.0], [10 ** 13], 1.0), ([1.0, 2.0], [1], 1.0)]):
            dist = BandDistribution.from_histograms(histograms)
            qs = [0.0, 1e-15, 5e-14, 1e-13, 1e-12, 2e-12, 1e-11, 0.5, 1 - 1e-11, 1 - 2e-12, 1 - 1e-12,
                  1 - 1e-13, 1 - 5e-14, 1.0]
            got = [dist.quantile(q) for q in qs]
            with self.subTest(histograms=histograms):
                self.assertEqual(got, sorted(got))


INT16_NODATA = -32768


def rgbi_values(k):
    """Series 'rgbi' (Int16, negative values): bands (3, 4, 4) of date k, NaN where nodata."""
    i = numpy.arange(16, dtype='float64')
    bands = numpy.stack([-400 + 37 * i + 23 * k, -(i * i) + 40 * k - 10, 300 - 45 * i + 17 * k])
    bands[1, 0] = NAN
    if k == 1:
        bands[0, 5] = NAN
    if k == 3:
        bands[2, 9] = NAN
    return bands.reshape(3, 4, 4)


class Int16StretchTests(StretchTests):
    """Every stretch test again on an Int16 series with negative values (review 1: UInt16 only)."""
    DATAVAR = 'rgbi'
    values_of = staticmethod(rgbi_values)

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.rgbi = []
        for k, day in enumerate(DATES):
            content = ContentFile(tif_bytes(rgbi_values(k), datatype=3, dtype='int16', nodata=INT16_NODATA),
                                  name='rgbi{}.tif'.format(k))
            with override_settings(MEDIA_ROOT=cls.media_root), cls.captureOnCommitCallbacks(execute=True):
                cls.rgbi.append(MixinLayer.objects.create(name='rgbi{}'.format(k), datatype='co',
                                                          rasterfile=content, max_zoom=Z, datavar='rgbi', date=day))

    def test_negative_values_are_stored(self):
        for k, layer in enumerate(self.rgbi):
            tile = RasterTile.objects.get(rasterlayer=layer, tilez=Z)
            self.assertEqual(tile.rast.bands[1].datatype(as_string=True), 'GDT_Int16')
            for b in (1, 2, 3):
                values = self.band(k, b)
                numpy.testing.assert_array_equal(tile.rast.bands[b - 1].data(),
                                                 numpy.where(numpy.isnan(values), INT16_NODATA, values))
                meta = RasterLayerBandMetadata.objects.get(rasterlayer=layer, band=b - 1)
                self.assertEqual((meta.min, meta.max), (numpy.nanmin(values), numpy.nanmax(values)))
        self.assertLess(self.series_values(2).max(), 120)
        self.assertLess(self.series_values(1).min(), 0)


class NodataInRangeTests(RgbTestCase):
    """
    A nodata value inside the band's [min, max]: the pixels are transparent,
    min and max leave them out, but the parser's histogram counts them as
    values (documented in docs/timeseries.rst), and so do the percentiles.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        i = numpy.arange(16, dtype='float64')
        # Band 1 holds 50 at pixel 5: the nodata value, between 0 and 150.
        cls.raw = numpy.stack([10 * i, 10 * i + 1, 10 * i + 2]).reshape(3, 4, 4)
        content = ContentFile(tif_bytes(cls.raw, nodata=50), name='rgbn.tif')
        with override_settings(MEDIA_ROOT=cls.media_root), cls.captureOnCommitCallbacks(execute=True):
            cls.rgbn = MixinLayer.objects.create(name='rgbn', datatype='co', rasterfile=content, max_zoom=Z,
                                                 datavar='rgbn', date=DATES[0])

    def test_nodata_inside_the_range(self):
        meta = RasterLayerBandMetadata.objects.get(rasterlayer=self.rgbn, band=0)
        self.assertEqual((meta.min, meta.max), (0.0, 150.0))
        self.assertEqual(sum(meta.hist_values), 16)   # the nodata pixel included
        rgba, header = self.get_rgba(datavar='rgbn', bands='1,2,3', stretch='linear', stats='date')
        self.assertEqual(rgba[1, 1, 3], 0)            # pixel 5
        self.assertEqual(int((rgba[..., 3] == 0).sum()), 1)
        self.assertEqual(header['lo'][0], 0.0)
        self.assertEqual(header['hi'][0], 150.0)
        _, header = self.get_rgba(datavar='rgbn', bands='1,2,3', stretch='percentile', clip='10,60', stats='date')
        edges = numpy.histogram([], range=(0.0, 150.0), bins=100)[1]
        counted = [(list(edges), list(numpy.histogram(self.raw[0].ravel(), bins=edges)[0]))]
        self.assertAlmostEqual(header['lo'][0], pooled_quantile(0.10, counted), places=9)
        self.assertAlmostEqual(header['hi'][0], pooled_quantile(0.60, counted), places=9)
        valid_only = [layer_histogram(numpy.where(self.raw[0] == 50, NAN, self.raw[0]))]
        self.assertNotAlmostEqual(header['hi'][0], pooled_quantile(0.60, valid_only), places=3)
