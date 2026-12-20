"""
The time-series endpoints (raster.timeseries_views): tiles of a statistic
over a date range, the dates of a series and the values at a point.

The layers are parsed from GeoTIFFs derived from tests/raster.tif.zip (the
fixture the TMS tests parse), so they go through the real parser. Expected
values come from an independent oracle: the stored tiles read with
get_raster_tile and reduced with numpy.ma (not the nan-functions the views
use), and pixel values read with raster.utils.pixel_value_from_point (not
PostGIS ST_Value, which the pixel endpoint uses).
"""
import io
import json
import math
import os
import shutil
import tempfile
import warnings
from datetime import date
from unittest import mock
from urllib.parse import urlencode

import numpy
from PIL import Image

from django.contrib.gis.gdal import GDALRaster
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.db import connection
from django.db.models import Max
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from raster.models import (
    Legend, LegendEntry, LegendSemantics, RasterLayer, RasterLayerBandMetadata, RasterLayerParseStatus, RasterTile
)
from raster.shortcuts import set_session_colormap
from raster.tiles import lookup as lookup_module
from raster.tiles.const import WEB_MERCATOR_TILESHIFT
from raster.tiles.lookup import get_raster_pixel_values, get_raster_tile
from raster.tiles.utils import tile_bounds, tile_index_range, tile_scale
from raster.timeseries import series_band_statistics
from raster.timeseries_views import (
    _REDUCERS, _finite_or_none, _mean_or_none, forecast_suffix, max_layers_per_request, max_point_layers,
    statistic_value_range, time_statistic
)
from raster.utils import pixel_value_from_point
from tests.tsapp.models import MixinLayer

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, 'raster.tif.zip')
TILESIZE = 100
STATISTICS = ('mean', 'median', 'min', 'max', 'sum', 'std', 'var')

D1, D2, D3, D4 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 4)

ORACLE = {
    'mean': numpy.ma.mean, 'median': numpy.ma.median, 'min': numpy.ma.min, 'max': numpy.ma.max,
    'sum': numpy.ma.sum, 'std': numpy.ma.std, 'var': numpy.ma.var,
}


def source():
    """The fixture raster: (band 0 as float64, valid-pixel mask, the raster)."""
    rast = GDALRaster('/vsizip/' + SOURCE + '/raster.tif')
    band = rast.bands[0]
    data = band.data()
    valid = numpy.ones(data.shape, dtype=bool) if band.nodata_value is None else data != band.nodata_value
    return data.astype('float64'), valid, rast


def derived_tif(template, data, nodata):
    """GeoTIFF bytes of ``data`` (float32) georeferenced like ``template``."""
    rast = GDALRaster({
        'name': '/vsimem/timeseries-views-{}.tif'.format(id(data)),
        'driver': 'GTiff',
        'srid': template.srs.wkt,
        'width': template.width, 'height': template.height,
        'origin': template.origin, 'scale': template.scale, 'skew': template.skew,
        'datatype': 6,
        'bands': [{'data': data.astype('float32'), 'nodata_value': nodata}],
    })
    return bytes(rast.vsi_buffer)


def masked_tile(layer_id, z, x, y):
    """A layer's tile as get_raster_tile returns it, nodata and NaN masked (float64)."""
    rast = get_raster_tile(layer_id, z, x, y)
    if rast is None:
        return None
    band = rast.bands[0]
    raw = band.data()
    data = raw.astype('float64')
    mask = numpy.isnan(data)
    if band.nodata_value is not None and not math.isnan(band.nodata_value):
        mask |= raw == band.nodata_value
    return numpy.ma.masked_array(data, mask)


def oracle_tile(layers, z, x, y, statistic):
    """
    ``layers``: [(layer id, date)]. The dates' layers averaged per pixel, then
    ``statistic`` over the dates, with numpy.ma; None if no layer has data.
    """
    by_date = {}
    for layer_id, day in layers:
        tile = masked_tile(layer_id, z, x, y)
        if tile is not None:
            by_date.setdefault(day, []).append(tile)
    if not by_date:
        return None
    per_date = [numpy.ma.mean(numpy.ma.stack(tiles), axis=0) for _, tiles in sorted(by_date.items())]
    return ORACLE[statistic](numpy.ma.stack(per_date), axis=0)


def oracle_pixel(layer_id, z, x, y, point):
    """The value of a layer at ``point`` via get_raster_tile + pixel_value_from_point; None for nodata/NaN."""
    rast = get_raster_tile(layer_id, z, x, y)
    if rast is None:
        return None
    value = pixel_value_from_point(rast, point)
    nodata = rast.bands[0].nodata_value
    if value is None or numpy.isnan(value) or (nodata is not None and value == nodata):
        return None
    return float(value)


def pixel_centre(z, x, y, row, col):
    bounds = tile_bounds(x, y, z)
    scale = tile_scale(z)
    return (bounds[0] + (col + 0.5) * scale, bounds[3] - (row + 0.5) * scale)


@override_settings(RASTER_TILESIZE=TILESIZE)
class TimeSeriesViewTestCase(TestCase):
    """
    Series 'tsv' (observed):
      D1  west (A1, legend)  S + 1   on the western 60% of the columns, -9999 nodata elsewhere
      D1  east (B1)          2 * S   on the eastern 60%, NaN (nodata NaN) elsewhere
      D2  west (A2)          S*S/3
      D4  west (A4)          9 - S   tiled one zoom level lower than the others
    Series 'tsvfc' (forecast, area None): D1 lead days 0 and 1, D2 lead day 0.
    S is the fixture's band; its own nodata pixels are nodata in every layer.
    """

    @classmethod
    def setUpTestData(cls):
        cls.media_root = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.media_root, True)
        data, valid, template = source()
        cols = numpy.arange(data.shape[1])[numpy.newaxis, :]
        west = valid & (cols < 0.6 * data.shape[1])
        east = valid & (cols >= 0.4 * data.shape[1])

        sem = LegendSemantics.objects.create(name='Range')
        cls.legend = Legend.objects.create(title='Series legend')
        LegendEntry.objects.create(legend=cls.legend, semantics=sem, expression='(x >= 2) & (x < 5)',
                                   color='#123456', code='1')
        LegendEntry.objects.create(legend=cls.legend, semantics=sem, expression='x >= 5', color='#654321', code='2')

        def parse(name, values, nodata, **fields):
            content = ContentFile(derived_tif(template, values, nodata), name=name + '.tif')
            # MEDIA_ROOT outermost: with celery the parse runs when
            # captureOnCommitCallbacks exits.
            with override_settings(MEDIA_ROOT=cls.media_root), cls.captureOnCommitCallbacks(execute=True):
                return MixinLayer.objects.create(name=name, datatype='co', rasterfile=content, **fields)

        cls.a1 = parse('a1', numpy.where(west, data + 1, -9999), -9999, datavar='tsv', date=D1, dataarea='west',
                       legend=cls.legend)
        cls.b1 = parse('b1', numpy.where(east, 2 * data, numpy.nan), float('nan'), datavar='tsv', date=D1,
                       dataarea='east')
        cls.a2 = parse('a2', numpy.where(west, data * data / 3, -9999), -9999, datavar='tsv', date=D2,
                       dataarea='west')
        cls.zoom = RasterTile.objects.filter(rasterlayer_id=cls.a1.pk).aggregate(z=Max('tilez'))['z']
        cls.a4 = parse('a4', numpy.where(west, 9 - data, -9999), -9999, datavar='tsv', date=D4, dataarea='west',
                       max_zoom=cls.zoom - 1)
        cls.fc = {
            (day, lead): parse('fc{}{}'.format(day.day, lead), numpy.where(valid, data + offset, -9999), -9999,
                               datavar='tsvfc', date=day, fc_day=lead)
            for day, lead, offset in ((D1, 0, 0), (D1, 1, 2), (D2, 0, 4))
        }
        cls.series = [(cls.a1.pk, D1), (cls.b1.pk, D1), (cls.a2.pk, D2), (cls.a4.pk, D4)]

        # The max-zoom tile with the most pixels where A1 and B1 overlap that
        # also has pixels with A1 only and pixels without any data.
        best = None
        tiles = RasterTile.objects.filter(rasterlayer_id=cls.a1.pk, tilez=cls.zoom).order_by('tilex', 'tiley')
        for tilex, tiley in tiles.values_list('tilex', 'tiley'):
            a1 = masked_tile(cls.a1.pk, cls.zoom, tilex, tiley)
            b1 = masked_tile(cls.b1.pk, cls.zoom, tilex, tiley)
            if b1 is None:
                continue
            both, west_only, neither = ~a1.mask & ~b1.mask, ~a1.mask & b1.mask, a1.mask & b1.mask
            if west_only.any() and neither.any() and (best is None or both.sum() > best[0]):
                best = (int(both.sum()), tilex, tiley, both, west_only, neither)
        assert best is not None and best[0] > 0, 'no tile with overlap, A1-only and empty pixels'
        _, cls.tilex, cls.tiley, both, west_only, neither = best
        # (row, col) in the chosen tile, and the pixel centres as points.
        cls.cells = {
            name: tuple(int(index) for index in numpy.argwhere(where)[0])
            for name, where in (('both', both), ('west_only', west_only), ('neither', neither))
        }
        cls.points = {name: pixel_centre(cls.zoom, cls.tilex, cls.tiley, *cell) for name, cell in cls.cells.items()}

    def subtile(self, levels, cell='both'):
        """(z, x, y) ``levels`` zoom levels below the chosen tile, holding ``cell``."""
        row, col = self.cells[cell]
        factor = 2 ** levels
        return (self.zoom + levels, self.tilex * factor + col * factor // TILESIZE,
                self.tiley * factor + row * factor // TILESIZE)

    def tile_url(self, datavar='tsv', z=None, x=None, y=None, frmt='tif', **params):
        url = reverse('timeseries-tiles', kwargs={
            'datavar': datavar, 'z': self.zoom if z is None else z, 'x': self.tilex if x is None else x,
            'y': self.tiley if y is None else y, 'frmt': frmt,
        })
        return url + ('?' + urlencode(params) if params else '')

    def pixel_url(self, point, datavar='tsv', **params):
        url = reverse('timeseries-pixel', kwargs={
            'datavar': datavar, 'xcoord': '{:.6f}'.format(point[0]), 'ycoord': '{:.6f}'.format(point[1]),
        })
        return url + ('?' + urlencode(params) if params else '')

    def strict_json(self, response):
        def refuse(name):
            raise AssertionError('response is not strict JSON: {}'.format(name))
        return json.loads(response.content, parse_constant=refuse)

    def assertTifMatches(self, response, expected, z=None, x=None, y=None):
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response['Content-Type'], 'image/tiff')
        result = GDALRaster(bytes(response.content))
        z = self.zoom if z is None else z
        bounds = tile_bounds(self.tilex if x is None else x, self.tiley if y is None else y, z)
        self.assertEqual(result.srid, 3857)
        self.assertEqual((result.width, result.height), (TILESIZE, TILESIZE))
        numpy.testing.assert_allclose(result.origin, (bounds[0], bounds[3]))
        self.assertTrue(math.isnan(result.bands[0].nodata_value))
        got = result.bands[0].data()
        self.assertEqual(got.dtype, numpy.float32)
        numpy.testing.assert_array_equal(numpy.isnan(got), numpy.ma.getmaskarray(expected))
        numpy.testing.assert_allclose(got[~numpy.isnan(got)], expected.compressed(), rtol=1e-5, atol=1e-5)

    def assertBadRequest(self, response, message=''):
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn(message, self.strict_json(response)['error'])


class FixtureTests(TimeSeriesViewTestCase):

    def test_layers_are_parsed(self):
        layers = [self.a1, self.b1, self.a2, self.a4] + list(self.fc.values())
        for layer in layers:
            status = RasterLayerParseStatus.objects.get(rasterlayer_id=layer.pk)
            self.assertEqual(status.status, status.FINISHED, status.log)
        self.assertEqual(RasterTile.objects.filter(rasterlayer_id=self.a4.pk).aggregate(z=Max('tilez'))['z'],
                         self.zoom - 1)


class TileTests(TimeSeriesViewTestCase):

    def test_every_statistic_matches_the_oracle(self):
        for statistic in STATISTICS:
            with self.subTest(statistic=statistic):
                response = self.client.get(self.tile_url(start='2026-01-01', end='2026-01-04', stat=statistic))
                self.assertTifMatches(response, oracle_tile(self.series, self.zoom, self.tilex, self.tiley, statistic))

    def test_default_statistic_is_mean_and_names_are_case_insensitive(self):
        expected = oracle_tile(self.series, self.zoom, self.tilex, self.tiley, 'mean')
        self.assertTifMatches(self.client.get(self.tile_url(start='2026-01-01', end='2026-01-04')), expected)
        self.assertTifMatches(self.client.get(self.tile_url(start='2026-01-01', end='2026-01-04', stat='MEAN')),
                              expected)

    def test_same_date_layers_are_averaged_ignoring_nodata_and_nan(self):
        # A1 (nodata -9999 outside) and B1 (NaN outside) on D1.
        response = self.client.get(self.tile_url(date='2026-01-01'))
        a1 = masked_tile(self.a1.pk, self.zoom, self.tilex, self.tiley)
        b1 = masked_tile(self.b1.pk, self.zoom, self.tilex, self.tiley)
        expected = numpy.ma.mean(numpy.ma.stack([a1, b1]), axis=0)
        self.assertTifMatches(response, expected)
        got = GDALRaster(bytes(response.content)).bands[0].data()
        overlap = ~a1.mask & ~b1.mask
        west_only = ~a1.mask & b1.mask
        numpy.testing.assert_allclose(got[overlap], ((a1 + b1) / 2)[overlap])
        numpy.testing.assert_allclose(got[west_only], a1[west_only])
        self.assertTrue(numpy.isnan(got[a1.mask & b1.mask]).all())

    def test_a_single_date_ignores_the_statistic(self):
        # As in django-nginx: one date shows that date's (averaged) values,
        # whatever stat says; std/var would otherwise be 0 everywhere.
        expected = oracle_tile(self.series[:2], self.zoom, self.tilex, self.tiley, 'mean')
        for statistic in STATISTICS:
            for params in ({'date': '2026-01-01'}, {'start': '2026-01-01', 'end': '2026-01-01'}):
                with self.subTest(statistic=statistic, **params):
                    self.assertTifMatches(self.client.get(self.tile_url(stat=statistic, **params)), expected)
        # stat is still validated.
        self.assertBadRequest(self.client.get(self.tile_url(date='2026-01-01', stat='mode')), "'stat'")
        # A range with one date that has layers is a range: std is 0 there.
        response = self.client.get(self.tile_url(start='2026-01-02', end='2026-01-03', stat='std'))
        self.assertTifMatches(response, oracle_tile([(self.a2.pk, D2)], self.zoom, self.tilex, self.tiley, 'std'))

    def test_range_is_inclusive_and_dates_without_layers_are_skipped(self):
        response = self.client.get(self.tile_url(start='2026-01-02', end='2026-01-03', stat='sum'))
        self.assertTifMatches(response, oracle_tile([(self.a2.pk, D2)], self.zoom, self.tilex, self.tiley, 'sum'))

    def test_deeper_zoom_uses_each_layers_highest_tile(self):
        # Three levels below the max zoom: every layer's tile is a warped
        # parent, A4's from one level higher up than the others'.
        z, x, y = self.subtile(3)
        response = self.client.get(self.tile_url(z=z, x=x, y=y, start='2026-01-01', end='2026-01-04', stat='max'))
        expected = oracle_tile(self.series, z, x, y, 'max')
        self.assertIsNotNone(expected)
        self.assertTifMatches(response, expected, z, x, y)

    def test_lower_zoom(self):
        z, x, y = self.zoom - 1, self.tilex // 2, self.tiley // 2
        response = self.client.get(self.tile_url(z=z, x=x, y=y, start='2026-01-01', end='2026-01-04', stat='median'))
        self.assertTifMatches(response, oracle_tile(self.series, z, x, y, 'median'), z, x, y)

    def test_area(self):
        response = self.client.get(self.tile_url(start='2026-01-01', end='2026-01-04', area='west', stat='mean'))
        west = [(self.a1.pk, D1), (self.a2.pk, D2), (self.a4.pk, D4)]
        self.assertTifMatches(response, oracle_tile(west, self.zoom, self.tilex, self.tiley, 'mean'))

    def test_no_layers_or_no_tile_is_the_tms_empty_tile(self):
        with open(os.path.join(HERE, 'expected_tiles', 'test_tms_nonexisting_tile.png'), 'rb') as f:
            empty = f.read()
        for url in (self.tile_url('nothing', frmt='png', date='2026-01-01'),
                    self.tile_url(frmt='png', date='2026-01-03'),
                    self.tile_url(frmt='png', x=0, y=0, date='2026-01-01')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, empty)
                self.assertEqual(response['aggregation'], '{}')

    def test_png_nodata_is_transparent(self):
        expected = oracle_tile(self.series, self.zoom, self.tilex, self.tiley, 'mean')
        colormap = json.dumps({'continuous': True, 'from': '#000000', 'to': '#FFFFFF', 'range': [-20, 100]})
        response = self.client.get(self.tile_url(frmt='png', start='2026-01-01', end='2026-01-04',
                                                 colormap=colormap))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/png')
        alpha = numpy.asarray(Image.open(io.BytesIO(response.content)).convert('RGBA'))[:, :, 3]
        numpy.testing.assert_array_equal(alpha == 0, numpy.ma.getmaskarray(expected))

    def test_continuous_colormap_without_range_covers_the_statistic(self):
        # The default range comes from the layers' stored min/max, widened for
        # sum (3 dates) and narrowed for std/var, so every value is drawn.
        # With the plain min/max range, sums above the max would be cut off.
        colormap = json.dumps({'continuous': True, 'from': '#000000', 'to': '#FFFFFF'})
        for statistic in STATISTICS:
            with self.subTest(statistic=statistic):
                expected = oracle_tile(self.series, self.zoom, self.tilex, self.tiley, statistic)
                response = self.client.get(self.tile_url(frmt='png', start='2026-01-01', end='2026-01-04',
                                                         stat=statistic, colormap=colormap))
                self.assertEqual(response.status_code, 200)
                alpha = numpy.asarray(Image.open(io.BytesIO(response.content)).convert('RGBA'))[:, :, 3]
                numpy.testing.assert_array_equal(alpha == 0, numpy.ma.getmaskarray(expected))

    def test_legend_parameter_counts_match_the_oracle(self):
        expected = oracle_tile(self.series, self.zoom, self.tilex, self.tiley, 'max')
        values = expected.compressed()
        counts = {'(x >= 2) & (x < 5)': int(((values >= 2) & (values < 5)).sum()), 'x >= 5': int((values >= 5).sum())}
        for legend in (str(self.legend.id), 'series legend'):
            with self.subTest(legend=legend):
                response = self.client.get(self.tile_url(frmt='png', start='2026-01-01', end='2026-01-04',
                                                         stat='max', legend=legend))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(json.loads(response['aggregation']), counts)
        response = self.client.get(self.tile_url(frmt='png', start='2026-01-01', end='2026-01-04', stat='max',
                                                 legend=self.legend.id, entries='x >= 5'))
        self.assertEqual(json.loads(response['aggregation']), {'x >= 5': counts['x >= 5']})

    def test_default_legend_is_the_first_layers(self):
        # A1 (first in date order) has the legend.
        response = self.client.get(self.tile_url(frmt='png', start='2026-01-01', end='2026-01-04'))
        self.assertEqual(sorted(json.loads(response['aggregation'])), ['(x >= 2) & (x < 5)', 'x >= 5'])
        # B1 (area east) has none: continuous grayscale, no class counts.
        response = self.client.get(self.tile_url(frmt='png', date='2026-01-01', area='east'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['aggregation'], '{}')
        alpha = numpy.asarray(Image.open(io.BytesIO(response.content)).convert('RGBA'))[:, :, 3]
        self.assertTrue(alpha.any())

    def test_session_colormap_and_jpeg(self):
        session = self.client.session
        set_session_colormap(session, 'mine', {'4': '#FF0000'})
        session.save()
        response = self.client.get(self.tile_url(frmt='png', date='2026-01-01', legend='mine', store='session'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(json.loads(response['aggregation'])), ['4'])
        response = self.client.get(self.tile_url(frmt='jpg', date='2026-01-01', enhance_contrast='1.2'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/jpeg')
        img = Image.open(io.BytesIO(response.content))
        self.assertEqual((img.format, img.mode), ('JPEG', 'RGB'))
        # Nodata is black (up to JPEG artefacts).
        nodata = numpy.ma.getmaskarray(oracle_tile(self.series[:2], self.zoom, self.tilex, self.tiley, 'mean'))
        self.assertLessEqual(numpy.median(numpy.asarray(img)[nodata]), 5)

    def test_layer_cap(self):
        url = self.tile_url(start='2026-01-01', end='2026-01-04')
        with self.settings(RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST=3):
            self.assertBadRequest(self.client.get(url), 'The request selects more than 3 layers; at most 3 are allowed')
            # A shorter range is fine.
            self.assertEqual(self.client.get(self.tile_url(start='2026-01-02', end='2026-01-04')).status_code, 200)
        with self.settings(RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST=4):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_layer_cap_setting(self):
        self.assertEqual(max_layers_per_request(), 120)
        for value in (0, -1, '5', 2.0, True, None):
            with self.subTest(value=value), self.settings(RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST=value):
                with self.assertRaises(ImproperlyConfigured):
                    max_layers_per_request()

    def test_forecast_variables_need_fc_day(self):
        # By name, as django-nginx: 'tsvfc' ends in the default suffix 'fc'.
        required = "'fc_day' is required for forecast variable 'tsvfc'."
        self.assertBadRequest(self.client.get(self.tile_url('tsvfc', start='2026-01-01', end='2026-01-02')), required)
        # Also where the dates hold only one lead day (D2).
        self.assertBadRequest(self.client.get(self.tile_url('tsvfc', date='2026-01-02')), required)
        for lead in (0, 1):
            with self.subTest(fc_day=lead):
                layers = [(layer.pk, day) for (day, day_lead), layer in self.fc.items() if day_lead == lead]
                response = self.client.get(self.tile_url('tsvfc', start='2026-01-01', end='2026-01-02', fc_day=lead,
                                                         stat='max'))
                self.assertTifMatches(response, oracle_tile(layers, self.zoom, self.tilex, self.tiley, 'max'))
        # fc_day on an observed variable.
        self.assertBadRequest(self.client.get(self.tile_url(date='2026-01-01', fc_day=0)),
                              "'fc_day' only applies to forecast variables (names ending in 'fc').")

    def test_forecast_suffix_setting(self):
        all_leads = [(layer.pk, day) for (day, _), layer in self.fc.items()]
        for off in (None, ''):
            with self.subTest(suffix=off), self.settings(RASTER_TIMESERIES_FORECAST_SUFFIX=off):
                # Rule off: the lead days of a date are averaged like any layers.
                response = self.client.get(self.tile_url('tsvfc', start='2026-01-01', end='2026-01-02'))
                self.assertTifMatches(response, oracle_tile(all_leads, self.zoom, self.tilex, self.tiley, 'mean'))
                # fc_day filters any variable (none of tsv's layers has one).
                self.assertEqual(self.client.get(self.tile_url(frmt='png', date='2026-01-01', fc_day=0)).status_code,
                                 200)
        with self.settings(RASTER_TIMESERIES_FORECAST_SUFFIX='vfc'):
            self.assertBadRequest(self.client.get(self.tile_url('tsvfc', date='2026-01-01')),
                                  "'fc_day' is required for forecast variable 'tsvfc'.")
        with self.settings(RASTER_TIMESERIES_FORECAST_SUFFIX='zz'):
            self.assertEqual(self.client.get(self.tile_url('tsvfc', date='2026-01-01')).status_code, 200)
            self.assertBadRequest(self.client.get(self.tile_url(date='2026-01-01', fc_day=0)), "ending in 'zz'")
        for value in (5, ['fc'], True):
            with self.subTest(value=value), self.settings(RASTER_TIMESERIES_FORECAST_SUFFIX=value):
                with self.assertRaises(ImproperlyConfigured):
                    forecast_suffix()
        self.assertEqual(forecast_suffix(), 'fc')

    def test_bad_parameters(self):
        cases = [
            ({}, "Pass 'date', or both 'start' and 'end'."),
            ({'start': '2026-01-01'}, "Pass 'date', or both"),
            ({'date': '2026-01-01', 'start': '2026-01-01', 'end': '2026-01-02'}, 'not both'),
            ({'date': '01/01/2026'}, "'date' must be a date as YYYY-MM-DD."),
            ({'date': '2026-02-31'}, "'date' is not a valid date."),
            ({'date': '0000-01-01'}, "'date' is not a valid date."),
            ({'date': '2026-01-01\x00'}, 'YYYY-MM-DD'),
            ({'start': '2026-01-03', 'end': '2026-01-01'}, "'start' must not be after 'end'."),
            ({'date': '2026-01-01', 'stat': 'mode'}, "'stat' must be one of mean, median, min, max, sum, std, var."),
            ({'date': '2026-01-01', 'fc_day': '-1'}, "'fc_day' must be an integer from 0 to 32767."),
            ({'date': '2026-01-01', 'fc_day': '1.5'}, "'fc_day'"),
            ({'date': '2026-01-01', 'fc_day': '40000'}, "'fc_day'"),
            ({'date': '2026-01-01', 'fc_day': '\u0663'}, "'fc_day'"),  # ARABIC-INDIC DIGIT THREE
            ({'date': '2026-01-01', 'area': 'we\x00st'}, 'NUL'),
            ({'date': '2026-01-01', 'colormap': '{"continuous": '}, 'not valid JSON'),
            ({'date': '2026-01-01', 'colormap': '[1, 2]'}, 'must be a JSON object'),
            ({'date': '2026-01-01', 'colormap': '{"continuous": true, "range": [0, NaN]}'}, 'finite'),
            ({'date': '2026-01-01', 'colormap': '{"continuous": true, "range": [0]}'}, 'invalid colour or range'),
            ({'date': '2026-01-01', 'colormap': '{"continuous": true, "range": [0, 1e999]}'}, 'finite'),
            ({'date': '2026-01-01', 'enhance_color': 'bright'}, 'enhance_color must be a number.'),
            ({'date': '2026-01-01', 'enhance_color': 'inf'}, 'enhance_color must be a finite number.'),
        ]
        for params, message in cases:
            with self.subTest(params=params):
                self.assertBadRequest(self.client.get(self.tile_url(frmt='png', **params)), message)

    def test_bad_tile_indexes_and_datavar(self):
        self.assertBadRequest(self.client.get(self.tile_url(z=32, x=0, y=0, date='2026-01-01')),
                              'Zoom levels above 31 are not supported.')
        self.assertBadRequest(self.client.get(self.tile_url(z=2, x=4, y=0, date='2026-01-01')), 'below 2 ** z')
        self.assertBadRequest(self.client.get(self.tile_url(z=31, x=10 ** 30, y=0, date='2026-01-01')),
                              'too large')
        self.assertEqual(self.client.get(self.tile_url(z=31, x=2 ** 31 - 1, y=0, date='2026-01-01')).status_code, 200)
        self.assertBadRequest(self.client.get(self.tile_url('ts\x00v', date='2026-01-01')), 'NUL')

    def test_unknown_legend_title_is_404(self):
        self.assertEqual(self.client.get(self.tile_url(frmt='png', date='2026-01-01', legend='nope')).status_code, 404)


class DatesTests(TimeSeriesViewTestCase):

    def dates(self, datavar, **params):
        url = reverse('timeseries-dates', kwargs={'datavar': datavar})
        response = self.client.get(url + ('?' + urlencode(params) if params else ''))
        return response.status_code, self.strict_json(response)

    def test_observed_series(self):
        self.assertEqual(self.dates('tsv'), (200, {'dates': ['2026-01-04', '2026-01-02', '2026-01-01'],
                                                   'numbands': 1}))
        self.assertEqual(self.dates('tsv', area='east'), (200, {'dates': ['2026-01-01'], 'numbands': 1}))
        self.assertEqual(self.dates('nothing'), (200, {'dates': [], 'numbands': None}))

    def test_forecast_series(self):
        self.assertEqual(self.dates('tsvfc'), (200, {
            'dates': ['2026-01-02', '2026-01-01'], 'numbands': 1,
            'fc_days': {'2026-01-02': [0], '2026-01-01': [0, 1]},
        }))
        self.assertEqual(self.dates('tsvfc', fc_day=1), (200, {
            'dates': ['2026-01-01'], 'numbands': 1, 'fc_days': {'2026-01-01': [1]},
        }))
        self.assertEqual(self.dates('tsvfc', fc_day=5), (200, {'dates': [], 'numbands': None}))

    def test_trailing_slash_is_optional(self):
        url = reverse('timeseries-dates', kwargs={'datavar': 'tsv'})
        self.assertFalse(url.endswith('/'))
        for path in (url, url + '/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(self.strict_json(response)['dates']), 3)

    def test_bad_parameters(self):
        for datavar, params in (('tsv', {'fc_day': 'x'}), ('tsv', {'area': 'a\x00'}), ('t\x00sv', {}),
                                ('tsv', {'fc_day': '0'})):
            with self.subTest(datavar=datavar, params=params):
                status, body = self.dates(datavar, **params)
                self.assertEqual(status, 400)
                self.assertIn('error', body)


class PixelTests(TimeSeriesViewTestCase):

    def oracle_series(self, point, layers):
        """``layers``: [(layer id, date, fc_day)] -> [{date, fc_day, value}] from the oracle."""
        groups = {}
        for layer_id, day, lead in layers:
            value = oracle_pixel(layer_id, self.zoom, self.tilex, self.tiley, point)
            groups.setdefault((day, lead), []).append(value)
        result = []
        for (day, lead), values in groups.items():
            found = [value for value in values if value is not None]
            result.append({'date': day.isoformat(), 'fc_day': lead,
                           'value': sum(found) / len(found) if found else None})
        return result

    def assertSeriesEqual(self, got, expected):
        self.assertEqual([(e['date'], e['fc_day']) for e in got], [(e['date'], e['fc_day']) for e in expected])
        for g, e in zip(got, expected):
            if e['value'] is None:
                self.assertIsNone(g['value'], g)
            else:
                self.assertAlmostEqual(g['value'], e['value'], places=5)

    def series_layers(self):
        return [(self.a1.pk, D1, None), (self.b1.pk, D1, None), (self.a2.pk, D2, None), (self.a4.pk, D4, None)]

    def test_series_matches_the_oracle(self):
        for name, point in self.points.items():
            with self.subTest(point=name):
                response = self.client.get(self.pixel_url(point))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Content-Type'], 'application/json')
                got = self.strict_json(response)
                self.assertSeriesEqual(got, self.oracle_series(point, self.series_layers()))
        both = self.strict_json(self.client.get(self.pixel_url(self.points['both'])))
        neither = self.strict_json(self.client.get(self.pixel_url(self.points['neither'])))
        self.assertTrue(all(entry['value'] is not None for entry in both[:1]))
        # Nodata (-9999 in A1) and NaN (B1) are null, not NaN.
        self.assertEqual([entry['value'] for entry in neither], [None, None, None])

    def test_same_date_layers_are_averaged(self):
        point = self.points['both']
        a1 = oracle_pixel(self.a1.pk, self.zoom, self.tilex, self.tiley, point)
        b1 = oracle_pixel(self.b1.pk, self.zoom, self.tilex, self.tiley, point)
        got = self.strict_json(self.client.get(self.pixel_url(point, end='2026-01-01')))
        self.assertEqual(got, [{'date': '2026-01-01', 'fc_day': None, 'value': (a1 + b1) / 2}])
        point = self.points['west_only']
        got = self.strict_json(self.client.get(self.pixel_url(point, end='2026-01-01')))
        self.assertEqual(got[0]['value'], oracle_pixel(self.a1.pk, self.zoom, self.tilex, self.tiley, point))

    def test_float32_values_are_returned_as_their_shortest_decimal(self):
        point = self.points['both']
        got = self.strict_json(self.client.get(self.pixel_url(point, start='2026-01-02', end='2026-01-02')))
        stored = oracle_pixel(self.a2.pk, self.zoom, self.tilex, self.tiley, point)
        self.assertEqual(got[0]['value'], float(str(numpy.float32(stored))))

    def test_start_and_end(self):
        point = self.points['both']
        layers = self.series_layers()
        for params, keep in (({'start': '2026-01-02'}, (D2, D4)), ({'end': '2026-01-01'}, (D1,)),
                             ({'start': '2026-01-02', 'end': '2026-01-03'}, (D2,)), ({}, (D1, D2, D4))):
            with self.subTest(params=params):
                got = self.strict_json(self.client.get(self.pixel_url(point, **params)))
                self.assertSeriesEqual(got, self.oracle_series(point, [row for row in layers if row[1] in keep]))

    def test_every_statistic_matches_the_oracle(self):
        for name, point in self.points.items():
            values = [entry['value'] for entry in self.oracle_series(point, self.series_layers())
                      if entry['value'] is not None]
            for statistic in STATISTICS:
                with self.subTest(point=name, statistic=statistic):
                    got = self.strict_json(self.client.get(self.pixel_url(point, stat=statistic)))
                    self.assertEqual((got['stat'], got['count']), (statistic, len(values)))
                    if values:
                        expected = float(ORACLE[statistic](numpy.ma.masked_array(values, dtype='float64')))
                        self.assertAlmostEqual(got['value'], expected, places=5)
                    else:
                        self.assertIsNone(got['value'])

    def test_area_and_unknown_series(self):
        point = self.points['both']
        got = self.strict_json(self.client.get(self.pixel_url(point, area='east')))
        self.assertSeriesEqual(got, self.oracle_series(point, [(self.b1.pk, D1, None)]))
        self.assertEqual(self.strict_json(self.client.get(self.pixel_url(point, 'nothing'))), [])
        self.assertEqual(self.strict_json(self.client.get(self.pixel_url(point, 'nothing', stat='sum'))),
                         {'stat': 'sum', 'value': None, 'count': 0})

    def test_forecast_series(self):
        point = self.points['both']
        layers = [(layer.pk, day, lead) for (day, lead), layer in self.fc.items()]
        # A forecast variable (name ends in 'fc') needs fc_day, list or stat.
        for params in ({}, {'stat': 'mean'}, {'start': '2026-01-02', 'end': '2026-01-02'}):
            with self.subTest(**params):
                self.assertBadRequest(self.client.get(self.pixel_url(point, 'tsvfc', **params)),
                                      "'fc_day' is required for forecast variable 'tsvfc'.")
        got = self.strict_json(self.client.get(self.pixel_url(point, 'tsvfc', fc_day=0)))
        self.assertSeriesEqual(got, self.oracle_series(point, [row for row in layers if row[2] == 0]))
        got = self.strict_json(self.client.get(self.pixel_url(point, 'tsvfc', stat='mean', fc_day=0)))
        values = [e['value'] for e in self.oracle_series(point, [row for row in layers if row[2] == 0])]
        self.assertEqual(got['count'], 2)
        self.assertAlmostEqual(got['value'], sum(values) / 2, places=5)
        got = self.strict_json(self.client.get(self.pixel_url(point, 'tsvfc', fc_day=1)))
        self.assertEqual([(e['date'], e['fc_day']) for e in got], [('2026-01-01', 1)])
        self.assertBadRequest(self.client.get(self.pixel_url(point, fc_day=0)),
                              "'fc_day' only applies to forecast variables (names ending in 'fc').")

    def test_forecast_rule_off(self):
        point = self.points['both']
        layers = [(layer.pk, day, lead) for (day, lead), layer in self.fc.items()]
        with self.settings(RASTER_TIMESERIES_FORECAST_SUFFIX=None):
            # The list keeps lead days apart.
            got = self.strict_json(self.client.get(self.pixel_url(point, 'tsvfc')))
            self.assertSeriesEqual(got, self.oracle_series(point, layers))
            self.assertEqual([(e['date'], e['fc_day']) for e in got],
                             [('2026-01-01', 0), ('2026-01-01', 1), ('2026-01-02', 0)])
            # A statistic averages each date's layers first, as the tile view.
            d1 = [e['value'] for e in got if e['date'] == '2026-01-01']
            d2 = [e['value'] for e in got if e['date'] == '2026-01-02']
            got = self.strict_json(self.client.get(self.pixel_url(point, 'tsvfc', stat='max')))
            self.assertEqual(got['count'], 2)
            self.assertAlmostEqual(got['value'], max(sum(d1) / 2, d2[0]), places=5)

    def test_single_date_ignores_the_statistic(self):
        for name, point in self.points.items():
            series = self.oracle_series(point, self.series_layers()[:2])
            for statistic in STATISTICS:
                with self.subTest(point=name, statistic=statistic):
                    got = self.strict_json(self.client.get(self.pixel_url(
                        point, start='2026-01-01', end='2026-01-01', stat=statistic)))
                    value = series[0]['value']
                    self.assertEqual((got['stat'], got['count']), (statistic, 0 if value is None else 1))
                    if value is None:
                        self.assertIsNone(got['value'])
                    else:
                        self.assertAlmostEqual(got['value'], value, places=5)

    def test_point_layer_cap(self):
        point = self.points['both']
        with self.settings(RASTER_TIMESERIES_MAX_POINT_LAYERS=3):
            self.assertBadRequest(self.client.get(self.pixel_url(point)),
                                  'The request selects more than 3 layers; at most 3 are allowed per point request '
                                  '(RASTER_TIMESERIES_MAX_POINT_LAYERS).')
            self.assertEqual(self.client.get(self.pixel_url(point, start='2026-01-02')).status_code, 200)
        with self.settings(RASTER_TIMESERIES_MAX_POINT_LAYERS=4):
            self.assertEqual(self.client.get(self.pixel_url(point)).status_code, 200)
        self.assertEqual(max_point_layers(), 1000)
        for value in (0, -1, '5', 2.0, True, None):
            with self.subTest(value=value), self.settings(RASTER_TIMESERIES_MAX_POINT_LAYERS=value):
                with self.assertRaises(ImproperlyConfigured):
                    max_point_layers()

    def test_trailing_slash_is_optional(self):
        url = self.pixel_url(self.points['both'])
        self.assertFalse(url.endswith('/'))
        self.assertEqual(self.client.get(url).content, self.client.get(url + '/').content)
        self.assertEqual(len(self.strict_json(self.client.get(url + '/'))), 3)

    def test_bad_parameters(self):
        point = self.points['both']
        for url, message in (
            (self.pixel_url(point, stat='avg'), "'stat' must be one of"),
            (self.pixel_url(point, start='2026-13-01'), "'start' is not a valid date."),
            (self.pixel_url(point, start='2026-01-02', end='2026-01-01'), "'start' must not be after 'end'."),
            (self.pixel_url(point, fc_day='-2'), "'fc_day'"),
            (self.pixel_url(point, 'ts\x00v'), 'NUL'),
            (self.pixel_url((20037508.35, 0)), 'outside the Web Mercator world'),
            (self.pixel_url((0, -30000000)), 'outside the Web Mercator world'),
            (self.pixel_url(point).replace('{:.6f}'.format(point[0]), '9' * 400), 'outside the Web Mercator world'),
        ):
            with self.subTest(url=url):
                self.assertBadRequest(self.client.get(url), message)

    def test_world_edge_is_not_an_error(self):
        response = self.client.get(self.pixel_url((20037508.342789244, -20037508.342789244)))
        self.assertEqual(self.strict_json(response), [
            {'date': '2026-01-01', 'fc_day': None, 'value': None},
            {'date': '2026-01-02', 'fc_day': None, 'value': None},
            {'date': '2026-01-04', 'fc_day': None, 'value': None},
        ])


class PixelLookupTests(TimeSeriesViewTestCase):
    """get_raster_pixel_values (ST_Value in the database) against get_raster_tile + pixel_value_from_point."""

    def test_matches_the_tile_lookup(self):
        layers = [self.a1, self.b1, self.a2, self.a4] + list(self.fc.values())
        ids = [layer.pk for layer in layers]
        rng = numpy.random.default_rng(3)
        cells = [tuple(int(index) for index in cell) for cell in rng.integers(0, TILESIZE, size=(12, 2))]
        for levels in (0, 2):
            # The chosen tile, and the tile two levels below it holding the
            # 'both' pixel (every layer's tile there is a warped parent).
            z, x, y = self.subtile(levels)
            for row, col in cells + [self.cells['both']]:
                point = pixel_centre(z, x, y, row, col)
                with self.subTest(z=z, row=row, col=col):
                    with self.assertNumQueries(1):
                        got = get_raster_pixel_values(ids, point[0], point[1], z)
                    for layer_id in ids:
                        expected = oracle_pixel(layer_id, z, x, y, point)
                        if expected is None:
                            self.assertIsNone(got.get(layer_id))
                        else:
                            self.assertAlmostEqual(got[layer_id], expected, places=5)

    def test_layers_without_a_tile_are_left_out(self):
        self.assertEqual(get_raster_pixel_values([self.a1.pk], -20037508.0, 20037508.0, self.zoom), {})
        with self.assertNumQueries(0):
            self.assertEqual(get_raster_pixel_values([], 0, 0, 5), {})

    def test_invalid_arguments(self):
        for args, error in (((0, 0, 32), ValueError), ((0, 0, -1), ValueError), ((float('nan'), 0, 5), ValueError),
                            ((0, 3e7, 5), ValueError)):
            with self.subTest(args=args), self.assertRaises(error):
                get_raster_pixel_values([self.a1.pk], *args)
        with self.assertRaises(TypeError):
            get_raster_pixel_values(str(self.a1.pk), 0, 0, 5)


class HelperTests(SimpleTestCase):

    def test_statistic_value_range(self):
        self.assertEqual(statistic_value_range('mean', -2, 8, 5), (-2, 8))
        self.assertEqual(statistic_value_range('median', -2, 8, 5), (-2, 8))
        self.assertEqual(statistic_value_range('sum', -2, 8, 5), (-10, 40))
        self.assertEqual(statistic_value_range('sum', 2, 8, 5), (2, 40))
        self.assertEqual(statistic_value_range('std', -2, 8, 5), (0.0, 5.0))
        self.assertEqual(statistic_value_range('var', -2, 8, 5), (0.0, 25.0))
        # The bounds hold: std/var of values in [low, high] peak at a 50/50 split.
        values = numpy.array([-2.0, 8.0] * 3)
        self.assertEqual(values.std(), 5.0)

    def test_finite_or_none(self):
        self.assertEqual([_finite_or_none(v) for v in (None, 1, numpy.float32(2.5), float('inf'), float('nan'))],
                         [None, 1.0, 2.5, None, None])

    def test_statistics_accumulate_in_float64(self):
        # Review F8 / probe R4: float32 accumulation lost 1.6% on std with a
        # 1e6 offset.
        stack = (1e6 + numpy.random.default_rng(0).normal(0, 1, (120, 8, 8))).astype(numpy.float32)
        exact = stack.astype(numpy.float64)
        for statistic, reference in (('std', numpy.std), ('var', numpy.var), ('mean', numpy.mean),
                                     ('sum', numpy.sum)):
            with self.subTest(statistic=statistic):
                expected = reference(exact, axis=0)
                error = numpy.max(numpy.abs(time_statistic(stack, statistic) - expected) / numpy.abs(expected))
                self.assertLess(error, 1e-5)

    def test_no_warnings_for_pixels_without_values(self):
        # Review F7 / probe R5: numpy warned once per all-NaN pixel (62208
        # warnings for one median tile), and silencing them with
        # catch_warnings is not thread-safe.
        stack = numpy.full((5, 16, 16), numpy.nan, numpy.float32)
        stack[:, :3, :] = numpy.arange(5, dtype=numpy.float32)[:, None, None]
        stack[1, 3, 0] = 7.0  # one value
        for statistic in STATISTICS:
            with self.subTest(statistic=statistic), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                result = time_statistic(stack, statistic)
                self.assertEqual(caught, [])
                self.assertTrue(numpy.isnan(result[4:]).all())
                self.assertTrue(numpy.isnan(result[3, 1:]).all())
                expected = ORACLE[statistic](numpy.ma.masked_invalid(stack[:, :4]), axis=0)
                numpy.testing.assert_allclose(result[:4][~expected.mask], expected.compressed(), rtol=1e-6)

    def test_reducers_see_only_pixels_with_values(self):
        # Review F7: all-NaN pixels are left out before reducing, so numpy
        # has nothing to warn about and no warning filter (not thread-safe)
        # is needed.
        stack = numpy.full((5, 16, 16), numpy.nan, numpy.float32)
        stack[:, :3, :] = 1.0
        seen = []

        def spy(values, axis=0):
            seen.append(bool(numpy.isnan(values).all(axis=axis).any()))
            return numpy.zeros(values.shape[1:])

        for statistic in STATISTICS:
            with self.subTest(statistic=statistic), mock.patch.dict(_REDUCERS, {statistic: spy}):
                seen.clear()
                time_statistic(stack, statistic)
                self.assertEqual(seen, [False])

    def test_infinite_values_do_not_warn(self):
        # Review 2 F7-inf / R2-6: inf and -inf on one pixel gave a
        # RuntimeWarning ("invalid value encountered in reduce").
        stack = numpy.array([[[numpy.inf]], [[-numpy.inf]]], numpy.float32)
        for statistic in STATISTICS:
            with self.subTest(statistic=statistic), warnings.catch_warnings():
                warnings.simplefilter('error')
                result = time_statistic(stack, statistic)
                self.assertEqual(result.shape, (1, 1))
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            self.assertTrue(numpy.isnan(time_statistic(stack, 'mean')[0, 0]))
            self.assertEqual(time_statistic(stack, 'max')[0, 0], numpy.inf)

    def test_no_copy_when_every_pixel_has_a_value(self):
        # Review 2 R2-7: the stack is passed as it is when no pixel is empty.
        stack = numpy.arange(24, dtype=numpy.float32).reshape(2, 3, 4)
        seen = []

        def spy(values, axis=0):
            seen.append(values is stack)
            return numpy.zeros(values.shape[1:])

        with mock.patch.dict(_REDUCERS, {'mean': spy}):
            time_statistic(stack, 'mean')
            stack[0, 0, 0] = numpy.nan
            stack[1, 0, 0] = numpy.nan
            time_statistic(stack, 'mean')
        self.assertEqual(seen, [True, False])

    def test_mean_of_huge_values(self):
        # Review F10 / probe R10: math.fsum raised OverflowError.
        self.assertEqual(_mean_or_none([1.7e308, 1.7e308]), 1.7e308)
        self.assertEqual(_mean_or_none([None, 2.0, 4.0]), 3.0)
        self.assertIsNone(_mean_or_none([None]))


class ReviewFixTests(TimeSeriesViewTestCase):
    """Review findings F1-F11 (probes R1-R11) and the finished-layers rule."""

    def test_point_reads_date(self):
        # F1 / R1: the point endpoint ignored date= and returned the series.
        point = self.points['both']
        got = self.strict_json(self.client.get(self.pixel_url(point, date='2026-01-02')))
        self.assertEqual([entry['date'] for entry in got], ['2026-01-02'])
        a2 = oracle_pixel(self.a2.pk, self.zoom, self.tilex, self.tiley, point)
        got = self.strict_json(self.client.get(self.pixel_url(point, date='2026-01-02', stat='std')))
        self.assertEqual(got['count'], 1)
        self.assertAlmostEqual(got['value'], a2, places=5)
        self.assertBadRequest(self.client.get(self.pixel_url(point, date='2026-01-02', start='2026-01-01')),
                              'not both')

    def test_start_date_and_end_date_are_aliases(self):
        # User decision: django-nginx's start_date/end_date are aliases of
        # start/end, on the point and the tile endpoint.
        point = self.points['both']
        for new, old in (({'start': '2026-01-02', 'end': '2026-01-04'}, {'start_date': '2026-01-02',
                                                                         'end_date': '2026-01-04'}),
                         ({'start': '2026-01-02'}, {'start_date': '2026-01-02'}),
                         ({'end': '2026-01-02'}, {'end_date': '2026-01-02'})):
            with self.subTest(old=old):
                expected = self.client.get(self.pixel_url(point, **new))
                got = self.client.get(self.pixel_url(point, **old))
                self.assertEqual(got.status_code, 200)
                self.assertEqual(got.content, expected.content)
        tif = self.client.get(self.tile_url(start='2026-01-01', end='2026-01-04', stat='max'))
        aliased = self.client.get(self.tile_url(start_date='2026-01-01', end_date='2026-01-04', stat='max'))
        self.assertEqual(aliased.status_code, 200)
        self.assertEqual(aliased.content, tif.content)
        both_start = {'start': '2026-01-01', 'start_date': '2026-01-01', 'end': '2026-01-04'}
        both_end = {'start': '2026-01-01', 'end': '2026-01-04', 'end_date': '2026-01-04'}
        for params, message in ((both_start, "Pass either 'start' or 'start_date', not both."),
                                (both_end, "Pass either 'end' or 'end_date', not both.")):
            with self.subTest(params=params):
                self.assertBadRequest(self.client.get(self.pixel_url(point, **params)), message)
                self.assertBadRequest(self.client.get(self.tile_url(**params)), message)
        self.assertBadRequest(self.client.get(self.pixel_url(point, start_date='2026-02-31')),
                              "'start_date' is not a valid date.")

    def test_grayscale_default_uses_the_series_range(self):
        # F2 / R2: without a legend, the grayscale stretch was per tile, so
        # neighbouring tiles disagreed. Find a tile whose own value range is
        # narrower than the series' (the chosen max-zoom tile spans it all).
        stats = series_band_statistics('tsv', D1, D1, area='east')
        low, high = float(stats.min), float(stats.max)
        found = None
        for levels in (2, 3):
            factor = 2 ** levels
            for dx in range(factor):
                for dy in range(factor):
                    z, x, y = self.zoom + levels, self.tilex * factor + dx, self.tiley * factor + dy
                    response = self.client.get(self.tile_url(z=z, x=x, y=y, date='2026-01-01', area='east'))
                    result = GDALRaster(bytes(response.content))
                    if len(result.bands) != 1:
                        continue  # the empty tile (an RGBA TIFF)
                    values = result.bands[0].data()
                    if numpy.isnan(values).all():
                        continue
                    if numpy.nanmin(values) > low or numpy.nanmax(values) < high:
                        found = (z, x, y, values)
                        break
                if found:
                    break
            if found:
                break
        self.assertIsNotNone(found, 'no tile with a narrower range than the series')
        z, x, y, values = found
        rgba = numpy.asarray(Image.open(io.BytesIO(self.client.get(
            self.tile_url(z=z, x=x, y=y, frmt='png', date='2026-01-01', area='east')).content)).convert('RGBA'))
        valid = ~numpy.isnan(values)
        expected = numpy.floor(255 * (values[valid].astype('float64') - low) / (high - low))
        self.assertLessEqual(numpy.max(numpy.abs(rgba[..., 0][valid] - expected)), 1)
        self.assertTrue((rgba[..., 3][valid] == 255).all())
        self.assertTrue((rgba[..., 3][~valid] == 0).all())

    def test_rows_query_is_limited(self):
        # F6 / R6: the layer rows were all fetched before the cap check.
        point = self.points['both']
        for setting, url, kind in (
            ('RASTER_TIMESERIES_MAX_LAYERS_PER_REQUEST', self.tile_url(start='2026-01-01', end='2026-01-04'), 'tile'),
            ('RASTER_TIMESERIES_MAX_POINT_LAYERS', self.pixel_url(point), 'point'),
        ):
            with self.subTest(kind=kind):
                with self.settings(**{setting: 2}), CaptureQueriesContext(connection) as queries:
                    response = self.client.get(url)
                rows_sql = [query['sql'] for query in queries.captured_queries if '"datavar"' in query['sql']]
                self.assertEqual(len(rows_sql), 1)
                self.assertIn('LIMIT 3', rows_sql[0])
                self.assertBadRequest(response,
                                      'The request selects more than 2 layers; at most 2 are allowed per {} request '
                                      '({}).'.format(kind, setting))

    def test_render_errors_are_json(self):
        # F5 / R8: a colormap the renderer cannot apply was an HTML 500.
        client = Client(raise_request_exception=False)
        for colormap in ('{")": "FF0000"}', '{"4": [1, 2]}', '{"continuous": true, "from": [0, 0]}'):
            with self.subTest(colormap=colormap):
                response = client.get(self.tile_url(frmt='png', date='2026-01-01', colormap=colormap))
                self.assertEqual((response.status_code, response['Content-Type']), (400, 'application/json'))
        response = client.get(self.tile_url(frmt='png', date='2026-01-01', legend='nope'))
        self.assertEqual((response.status_code, response['Content-Type']), (404, 'application/json'))

    def test_default_range_is_computed_once(self):
        # Review 2 R2-8: when the layers have no stored statistics (range
        # None), RasterView.get_colormap and the grayscale override each
        # computed the default range, two series_band_statistics queries.
        colormap = json.dumps({'continuous': True, 'from': '#000000', 'to': '#FFFFFF'})
        for without_statistics in (False, True):
            if without_statistics:
                RasterLayerBandMetadata.objects.filter(rasterlayer__in=[row[0] for row in self.series]).delete()
            for params in ({'colormap': colormap}, {'area': 'east'}):
                with self.subTest(without_statistics=without_statistics, **params):
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get(self.tile_url(frmt='png', start='2026-01-01', end='2026-01-04',
                                                                 **params))
                    self.assertEqual(response.status_code, 200)
                    band_queries = [q for q in queries.captured_queries if 'rasterlayerbandmetadata' in q['sql']]
                    self.assertEqual(len(band_queries), 1)

    def test_renderer_errors(self):
        # Review 2 R2-9: a renderer error with the request's own colormap or
        # legend is the request's fault (400, logged as a warning by
        # raster.timeseries_views; Django also logs every 4xx on
        # django.request). With the default legend or grayscale it is a
        # server bug: 500 (logged as an error by django.request), not 400.
        client = Client(raise_request_exception=False)
        with mock.patch('raster.timeseries_views.band_data_to_image', side_effect=TypeError('renderer bug')):
            with self.assertLogs('django.request', 'ERROR'), self.assertNoLogs('raster.timeseries_views'):
                response = client.get(self.tile_url(frmt='png', date='2026-01-01'))
            self.assertEqual(response.status_code, 500)
            with self.assertLogs('raster.timeseries_views', 'WARNING') as logs:
                response = client.get(self.tile_url(frmt='png', date='2026-01-01', colormap='{")": "FF0000"}'))
            self.assertEqual((response.status_code, response['Content-Type']), (400, 'application/json'))
            self.assertIn('could not be applied', logs.output[0])

    def test_start_after_end_names_the_parameters_used(self):
        # Review 2 R2-4: the message names the spelling the request used.
        point = self.points['both']
        for params, message in (
            ({'start': '2026-01-02', 'end': '2026-01-01'}, "'start' must not be after 'end'."),
            ({'start_date': '2026-01-02', 'end': '2026-01-01'}, "'start_date' must not be after 'end'."),
            ({'start': '2026-01-02', 'end_date': '2026-01-01'}, "'start' must not be after 'end_date'."),
            ({'start_date': '2026-01-02', 'end_date': '2026-01-01'}, "'start_date' must not be after 'end_date'."),
        ):
            with self.subTest(**params):
                self.assertBadRequest(self.client.get(self.pixel_url(point, **params)), message)
                self.assertBadRequest(self.client.get(self.tile_url(**params)), message)

    def test_unpadded_dates_are_refused(self):
        # User decision: strict YYYY-MM-DD (django-nginx accepts 2026-1-2).
        for name in ('date', 'start', 'start_date', 'end', 'end_date'):
            with self.subTest(name=name):
                self.assertBadRequest(self.client.get(self.pixel_url(self.points['both'], **{name: '2026-1-2'})),
                                      "'{}' must be a date as YYYY-MM-DD.".format(name))

    def test_dates_lists_only_finished_layers(self):
        # User decision (review 2): as tiles and points, so every listed date
        # can be drawn. Review 2 probe B: a FAILED layer's date was listed.
        dates_url = reverse('timeseries-dates', kwargs={'datavar': 'tsv'})
        for status in (RasterLayerParseStatus.FAILED, RasterLayerParseStatus.CREATING_TILES):
            with self.subTest(status=status):
                RasterLayerParseStatus.objects.filter(rasterlayer_id=self.a2.pk).update(status=status)
                self.assertEqual(self.strict_json(self.client.get(dates_url))['dates'],
                                 ['2026-01-04', '2026-01-01'])
        # D1 stays while one of its two layers is finished.
        RasterLayerParseStatus.objects.filter(rasterlayer_id=self.b1.pk).update(
            status=RasterLayerParseStatus.FAILED)
        self.assertEqual(self.strict_json(self.client.get(dates_url))['dates'], ['2026-01-04', '2026-01-01'])
        # fc_days follow the same rule.
        RasterLayerParseStatus.objects.filter(rasterlayer_id=self.fc[(D1, 1)].pk).update(
            status=RasterLayerParseStatus.FAILED)
        url = reverse('timeseries-dates', kwargs={'datavar': 'tsvfc'})
        self.assertEqual(self.strict_json(self.client.get(url)),
                         {'dates': ['2026-01-02', '2026-01-01'], 'numbands': 1,
                          'fc_days': {'2026-01-02': [0], '2026-01-01': [0]}})

    def test_unconfigured_endpoints_are_404(self):
        # F4 / R9: an unset RASTER_TIMESERIES_MODEL was a 500 on every request.
        client = Client(raise_request_exception=False)
        urls = (reverse('timeseries-dates', kwargs={'datavar': 'tsv'}), self.tile_url(date='2026-01-01'),
                self.pixel_url(self.points['both']))
        for value in (None, ''):
            for url in urls:
                with self.subTest(value=value, url=url), self.settings(RASTER_TIMESERIES_MODEL=value):
                    response = client.get(url)
                    self.assertEqual((response.status_code, response['Content-Type']), (404, 'application/json'))
                    self.assertEqual(json.loads(response.content),
                                     {'error': 'Time-series endpoints are not configured.'})

    def test_layers_still_being_parsed_are_left_out(self):
        # User decision: only layers whose parse FINISHED, as
        # series_band_statistics.
        RasterLayerParseStatus.objects.filter(rasterlayer_id=self.a2.pk).update(
            status=RasterLayerParseStatus.CREATING_TILES)
        rest = [row for row in self.series if row[0] != self.a2.pk]
        response = self.client.get(self.tile_url(start='2026-01-01', end='2026-01-04', stat='mean'))
        self.assertTifMatches(response, oracle_tile(rest, self.zoom, self.tilex, self.tiley, 'mean'))
        got = self.strict_json(self.client.get(self.pixel_url(self.points['both'])))
        self.assertEqual([entry['date'] for entry in got], ['2026-01-01', '2026-01-04'])
        RasterLayerParseStatus.objects.filter(rasterlayer_id=self.a2.pk).delete()
        got = self.strict_json(self.client.get(self.pixel_url(self.points['both'])))
        self.assertEqual([entry['date'] for entry in got], ['2026-01-01', '2026-01-04'])

    def test_fixture_tile_edges(self):
        # R7 (kept as a regression test): points on the west/north edge of a
        # stored tile that tile_index_range assigns to the neighbour. The
        # fixture's neighbouring pixels often hold equal values; see
        # PixelEdgeTests for distinct ones.
        z = self.zoom
        tiles = set(RasterTile.objects.filter(rasterlayer_id=self.a1.pk, tilez=z).values_list('tilex', 'tiley'))
        hits = 0
        for tilex, tiley in sorted(tiles):
            bounds = tile_bounds(tilex, tiley, z)
            for index in range(0, TILESIZE, 7):
                for neighbour, point in (
                    ((tilex - 1, tiley), (bounds[0], bounds[3] - (index + 0.5) * tile_scale(z))),
                    ((tilex, tiley - 1), (bounds[0] + (index + 0.5) * tile_scale(z), bounds[3])),
                ):
                    if neighbour not in tiles:
                        continue
                    candidates = {oracle_pixel(self.a1.pk, z, tx, ty, point) for tx, ty in ((tilex, tiley), neighbour)}
                    candidates.discard(None)
                    if not candidates:
                        continue
                    hits += 1
                    got = get_raster_pixel_values([self.a1.pk], point[0], point[1], z).get(self.a1.pk)
                    self.assertIn(got, candidates, (tilex, tiley, neighbour, point))
        self.assertGreater(hits, 10)


@override_settings(RASTER_TILESIZE=TILESIZE)
class MixedTileSizeTests(TimeSeriesViewTestCase):
    """F11 / R11: a layer parsed with another RASTER_TILESIZE (64 px) in the series."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        data, valid, template = source()
        content = ContentFile(derived_tif(template, numpy.where(valid, data, -9999), -9999), name='mixed.tif')
        with override_settings(MEDIA_ROOT=cls.media_root, RASTER_TILESIZE=64), \
                cls.captureOnCommitCallbacks(execute=True):
            cls.mixed = MixinLayer.objects.create(name='mixed', datatype='co', rasterfile=content, datavar='tsv',
                                                  date=D3, dataarea='west')

    def test_mixed_tile_sizes(self):
        for params in ({'start': '2026-01-01', 'end': '2026-01-04'}, {'date': '2026-01-03'}):
            with self.subTest(**params):
                response = Client(raise_request_exception=False).get(self.tile_url(**params))
                self.assertEqual(response.status_code, 200)
                result = GDALRaster(bytes(response.content))
                self.assertEqual((result.width, result.height), (TILESIZE, TILESIZE))
                self.assertFalse(numpy.isnan(result.bands[0].data()).all())


TS_EDGE = 8


def edge_pixel_value(col, row):
    """The value PixelEdgeTests stores at a global pixel column and row."""
    return col % 100000 + (row % 100000) / 1e6


@override_settings(RASTER_TILESIZE=TS_EDGE)
class PixelEdgeTests(TestCase):
    """
    Review F9: points within a few float ulps of a tile boundary. Python's
    tile_index_range and PostGIS' ST_Value can disagree on which side of the
    boundary such a point is, and ST_Value returned NULL for the tile Python
    picked. Each pixel value encodes its global column and row, so the
    returned value shows which pixel was read.
    """

    @staticmethod
    def ulps(value, steps):
        direction = math.inf if steps > 0 else -math.inf
        for _ in range(abs(steps)):
            value = math.nextafter(value, direction)
        return value

    def tile(self, layer, z, x, y):
        bounds = tile_bounds(x, y, z)
        scale = tile_scale(z)
        rows, cols = numpy.mgrid[0:TS_EDGE, 0:TS_EDGE]
        # Global column and row, each mod 1e5 so the value keeps 1e-11 precision.
        data = edge_pixel_value((x * TS_EDGE + cols).astype('float64'), y * TS_EDGE + rows)
        RasterTile.objects.create(rasterlayer=layer, tilez=z, tilex=x, tiley=y, rast=GDALRaster({
            'srid': 3857, 'width': TS_EDGE, 'height': TS_EDGE, 'datatype': 7,
            'origin': [bounds[0], bounds[3]], 'scale': [scale, -scale], 'bands': [{'data': data, 'nodata_value': -1}],
        }))

    def test_points_next_to_tile_boundaries(self):
        layer = RasterLayer.objects.create(name='edges')
        for z in (3, 12, 20, 26, 31):
            x0, y0 = (2 ** z) // 3, (2 ** z) // 5
            for dx in (0, 1):
                for dy in (0, 1):
                    self.tile(layer, z, x0 + dx, y0 + dy)
            scale = tile_scale(z)
            west, north = tile_bounds(x0, y0, z)[0], tile_bounds(x0, y0, z)[3]
            boundary_x = tile_bounds(x0 + 1, y0, z)[0]
            boundary_y = tile_bounds(x0, y0 + 1, z)[3]
            value = edge_pixel_value
            for steps in range(-4, 5):
                cases = (
                    # Across the vertical boundary, in row 3: column x0's last or x0+1's first.
                    ((self.ulps(boundary_x, steps), north - 3.5 * scale),
                     {value(x0 * TS_EDGE + TS_EDGE - 1, y0 * TS_EDGE + 3), value((x0 + 1) * TS_EDGE, y0 * TS_EDGE + 3)}),
                    # Across the horizontal boundary, in column 3: row y0's last or y0+1's first.
                    ((west + 3.5 * scale, self.ulps(boundary_y, steps)),
                     {value(x0 * TS_EDGE + 3, y0 * TS_EDGE + TS_EDGE - 1), value(x0 * TS_EDGE + 3, (y0 + 1) * TS_EDGE)}),
                )
                for point, allowed in cases:
                    with self.subTest(z=z, steps=steps, point=point):
                        got = get_raster_pixel_values([layer.id], point[0], point[1], z)
                        self.assertIn(layer.id, got)
                        self.assertIsNotNone(got[layer.id], 'tile {}'.format(
                            tile_index_range([point[0], point[1], point[0], point[1]], z)[:2]))
                        self.assertTrue(any(abs(got[layer.id] - value) < 1e-7 for value in allowed),
                                        (got[layer.id], allowed))

    def test_world_edges(self):
        # Review 2 P9-2: points on the world's west, north, east and south
        # edges and corners read the edge pixel. On the east and south edges
        # PostGIS rounds the column (row) of a point exactly on the tile's
        # far edge to the last one at some zoom levels and outside at others,
        # so the lookup reads such points from the last pixel's centre.
        layer = RasterLayer.objects.create(name='world')
        for z in (1, 3, 12, 20, 26, 31):
            last_tile, last_pixel = 2 ** z - 1, 2 ** z * TS_EDGE - 1
            for x in (0, last_tile):
                for y in (0, last_tile):
                    if not RasterTile.objects.filter(rasterlayer=layer, tilez=z, tilex=x, tiley=y).exists():
                        self.tile(layer, z, x, y)
            scale = tile_scale(z)
            shift = WEB_MERCATOR_TILESHIFT
            inner_x, inner_y = -shift + 3.5 * scale, shift - 3.5 * scale     # column 3, row 3
            cases = {
                'west': ((-shift, inner_y), (0, 3)),
                'north': ((inner_x, shift), (3, 0)),
                'northwest': ((-shift, shift), (0, 0)),
                'east': ((shift, inner_y), (last_pixel, 3)),
                'south': ((inner_x, -shift), (3, last_pixel)),
                'southeast': ((shift, -shift), (last_pixel, last_pixel)),
                'northeast': ((shift, shift), (last_pixel, 0)),
                'southwest': ((-shift, -shift), (0, last_pixel)),
            }
            for name, (point, (col, row)) in cases.items():
                with self.subTest(z=z, edge=name):
                    got = get_raster_pixel_values([layer.id], point[0], point[1], z).get(layer.id)
                    self.assertIsNotNone(got)
                    self.assertAlmostEqual(got, edge_pixel_value(col, row), places=7)

    def test_retry_reads_only_the_tiles_across_the_near_edges(self):
        # Review 2 R2-1 / P9-3: the second query read all eight neighbours;
        # only those across an edge within 1/100 pixel of the point can hold it.
        retried = []
        original = lookup_module._pixel_rows

        def spy(tiles, *args, **kwargs):
            retried.append(tiles.count())
            return original(tiles, *args, **kwargs)

        layer = RasterLayer.objects.create(name='retry')
        retries = 0
        with mock.patch.object(lookup_module, '_pixel_rows', spy):
            for z in (12, 20, 26, 31):
                x0, y0 = (2 ** z) // 3, (2 ** z) // 5
                for dx in (0, 1):
                    for dy in (0, 1):
                        self.tile(layer, z, x0 + dx, y0 + dy)
                scale = tile_scale(z)
                bounds = tile_bounds(x0, y0, z)
                boundary_x, boundary_y = tile_bounds(x0 + 1, y0, z)[0], tile_bounds(x0, y0 + 1, z)[3]
                for steps in range(-4, 5):
                    for point, most in (((self.ulps(boundary_x, steps), bounds[3] - 3.5 * scale), 1),
                                        ((bounds[0] + 3.5 * scale, self.ulps(boundary_y, steps)), 1),
                                        ((self.ulps(boundary_x, steps), self.ulps(boundary_y, steps)), 3)):
                        retried.clear()
                        got = get_raster_pixel_values([layer.id], point[0], point[1], z).get(layer.id)
                        with self.subTest(z=z, steps=steps, point=point):
                            self.assertIsNotNone(got)
                            if len(retried) == 2:
                                retries += 1
                                self.assertLessEqual(retried[1], most)
        # Retries did happen in this test (else it shows nothing).
        self.assertGreater(retries, 5)
