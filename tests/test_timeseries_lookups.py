"""
raster.timeseries helpers, the RASTER_TIMESERIES_MODEL setting and the
batched tile lookup raster.tiles.lookup.get_raster_tiles.
"""
import math
from datetime import date

import numpy

from django.contrib.gis.gdal import GDALRaster
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.test.utils import override_settings
from raster.models import RasterLayer, RasterLayerBandMetadata, RasterLayerMetadata, RasterLayerParseStatus, RasterTile
from raster.tiles.const import WEB_MERCATOR_SRID
from raster.tiles.lookup import get_raster_tile, get_raster_tiles
from raster.tiles.utils import tile_bounds, tile_scale
from raster.timeseries import (
    available_dates, available_fc_days, get_timeseries_model, latest_date, series_band_statistics, timeseries_layers
)
from tests.nginxapp.models import CopiesLayer
from tests.tsapp.models import MixinLayer

D = date


class TimeseriesModelSettingTests(TestCase):

    def test_resolves_the_configured_model(self):
        self.assertIs(get_timeseries_model(), MixinLayer)

    def test_a_django_nginx_shaped_model_without_the_mixin_is_accepted(self):
        with self.settings(RASTER_TIMESERIES_MODEL='nginxapp.CopiesLayer'):
            self.assertIs(get_timeseries_model(), CopiesLayer)

    def test_invalid_settings(self):
        cases = [
            (None, 'RASTER_TIMESERIES_MODEL is not set'),
            ('', 'RASTER_TIMESERIES_MODEL is not set'),
            (42, 'must be a string of the form "app_label.ModelName"'),
            ('MixinLayer', 'must be of the form "app_label.ModelName"'),
            ('tsapp.Missing', "refers to model 'tsapp.Missing', which is not installed"),
            ('raster.Legend', 'which is not a subclass of raster.RasterLayer'),
            ('nginxapp.PlainSubclassLayer', "has no 'date' or 'datavar' field"),
        ]
        for value, message in cases:
            with self.subTest(value=value), self.settings(RASTER_TIMESERIES_MODEL=value):
                with self.assertRaisesMessage(ImproperlyConfigured, message):
                    get_timeseries_model()

    def test_unset_setting(self):
        with self.settings():
            from django.conf import settings
            del settings.RASTER_TIMESERIES_MODEL
            with self.assertRaisesMessage(ImproperlyConfigured, 'RASTER_TIMESERIES_MODEL is not set'):
                latest_date('ndvi')

    def test_model_argument_is_checked(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'not a subclass of raster.RasterLayer'):
            latest_date('ndvi', model=RasterLayerBandMetadata)


class LookupTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        def layer(datavar, day, area='A', fc_day=None):
            return MixinLayer.objects.create(name='{}_{}'.format(datavar, day), datavar=datavar, date=day,
                                             dataarea=area, fc_day=fc_day)
        cls.a1 = layer('ndvi', D(2026, 1, 1))
        cls.a2 = layer('ndvi', D(2026, 1, 2))
        cls.b2 = layer('ndvi', D(2026, 1, 2), area='B')
        cls.a3 = layer('ndvi', D(2026, 1, 3))
        cls.b5 = layer('ndvi', D(2026, 1, 5), area='B')
        cls.undated = layer('ndvi', None)
        cls.fc = {
            (issue, day): layer('ndvifc', issue, fc_day=day)
            for issue, days in ((D(2026, 1, 10), (2, 0, 1)), (D(2026, 1, 11), (1, 0)))
            for day in days
        }
        layer('lst', D(2026, 2, 1))

    def test_layers_in_date_order(self):
        self.assertEqual(list(timeseries_layers('ndvi')), [self.a1, self.a2, self.b2, self.a3, self.b5])

    def test_date_range_is_inclusive(self):
        self.assertEqual(list(timeseries_layers('ndvi', D(2026, 1, 2), D(2026, 1, 3))), [self.a2, self.b2, self.a3])
        self.assertEqual(list(timeseries_layers('ndvi', start_date=D(2026, 1, 3))), [self.a3, self.b5])
        self.assertEqual(list(timeseries_layers('ndvi', end_date=D(2026, 1, 1))), [self.a1])
        self.assertEqual(list(timeseries_layers('ndvi', D(2026, 1, 4), D(2026, 1, 4))), [])

    def test_area_and_fc_day(self):
        self.assertEqual(list(timeseries_layers('ndvi', area='B')), [self.b2, self.b5])
        self.assertEqual(
            list(timeseries_layers('ndvifc', fc_day=0)),
            [self.fc[(D(2026, 1, 10), 0)], self.fc[(D(2026, 1, 11), 0)]],
        )
        # fc_day=None does not filter; lead days come in order within a run.
        self.assertEqual(
            [(lyr.date, lyr.fc_day) for lyr in timeseries_layers('ndvifc')],
            [(D(2026, 1, 10), 0), (D(2026, 1, 10), 1), (D(2026, 1, 10), 2),
             (D(2026, 1, 11), 0), (D(2026, 1, 11), 1)],
        )

    def test_one_query(self):
        with self.assertNumQueries(1):
            list(timeseries_layers('ndvi', D(2026, 1, 1), D(2026, 1, 31), area='A'))

    def test_explicit_model(self):
        layer = CopiesLayer.objects.create(name='c', datavar='ndvi', date=D(2026, 3, 1))
        self.assertEqual(list(timeseries_layers('ndvi', model=CopiesLayer)), [layer])

    def test_invalid_arguments(self):
        for kwargs in ({'datavar': ''}, {'datavar': None}, {'datavar': 'nd\x00vi'},
                       {'datavar': 'ndvi', 'area': 'A\x00'}, {'datavar': 'ndvi', 'area': 1},
                       {'datavar': 'ndvi', 'fc_day': -1},
                       {'datavar': 'ndvi', 'fc_day': True}, {'datavar': 'ndvi', 'fc_day': '1'}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                timeseries_layers(**kwargs)

    def test_available_dates(self):
        self.assertEqual(available_dates('ndvi'), [D(2026, 1, 5), D(2026, 1, 3), D(2026, 1, 2), D(2026, 1, 1)])
        self.assertEqual(available_dates('ndvi', descending=False)[0], D(2026, 1, 1))
        self.assertEqual(available_dates('ndvi', area='B'), [D(2026, 1, 5), D(2026, 1, 2)])
        self.assertEqual(available_dates('ndvifc', fc_day=2), [D(2026, 1, 10)])
        self.assertEqual(available_dates('nothing'), [])

    def test_available_fc_days(self):
        result = available_fc_days('ndvifc')
        self.assertEqual(result, {D(2026, 1, 11): [0, 1], D(2026, 1, 10): [0, 1, 2]})
        self.assertEqual(list(result), [D(2026, 1, 11), D(2026, 1, 10)])
        self.assertEqual(available_fc_days('ndvi'), {})

    def test_latest_date(self):
        self.assertEqual(latest_date('ndvi'), D(2026, 1, 5))
        self.assertEqual(latest_date('ndvi', area='A'), D(2026, 1, 3))
        self.assertEqual(latest_date('ndvifc', fc_day=2), D(2026, 1, 10))
        self.assertIsNone(latest_date('nothing'))
        with self.assertNumQueries(1):
            latest_date('ndvi')


class SeriesBandStatisticsTests(TestCase):

    def band(self, layer, band=0, **values):
        meta = RasterLayerBandMetadata(rasterlayer=layer, band=band, **{
            key: value for key, value in values.items() if key != 'count'})
        meta.save()
        hist = [0] * RasterLayerBandMetadata.HISTOGRAM_BINS
        hist[0] = values.get('count', 0)
        RasterLayerBandMetadata.objects.filter(pk=meta.pk).update(hist_values=hist)

    def layer(self, day, datavar='ndvi', status=RasterLayerParseStatus.FINISHED, zoom=9, tile_levels=None,
              **fields):
        """
        A layer whose parse ended with ``status``, tiled up to ``zoom`` (the
        metadata's max zoom, as the parser stores it). ``tile_levels``
        defaults to 0..zoom; ``fields`` are RasterLayer fields.
        """
        layer = MixinLayer.objects.create(name=str(day), datavar=datavar, date=day, **fields)
        RasterLayerParseStatus.objects.filter(rasterlayer_id=layer.pk).update(
            status=status, tile_levels=list(range(zoom + 1)) if tile_levels is None else tile_levels)
        RasterLayerMetadata.objects.filter(rasterlayer_id=layer.pk).update(max_zoom=zoom)
        return layer

    def test_mixed_zoom_levels_and_a_layer_without_counts(self):
        # Review R2-6 probe P3-1.
        self.band(self.layer(D(2026, 1, 1), zoom=9), min=0, max=2, mean=1, std=0.5, count=1000)
        self.band(self.layer(D(2026, 1, 2), zoom=10), min=1, max=5, mean=3, std=1, count=2000)
        self.band(self.layer(D(2026, 1, 3), zoom=9), min=100, max=100, mean=100, std=1, count=0)
        stats = series_band_statistics('ndvi')
        self.assertEqual(
            (self.summary(stats), stats.min, stats.max, stats.minmax_layers, stats.finished_layers),
            (('pixels', 1.6667, 1.1785, 2), 0.0, 100.0, 3, 3),
        )

    def test_weighting_zoom_does_not_depend_on_tile_levels(self):
        # Review R2-6: tile_levels can miss a level (concurrent celery tasks
        # each save the whole parse-status row); the histogram's zoom is the
        # parser's max zoom, which the metadata row records.
        self.band(self.layer(D(2026, 1, 1), zoom=9), min=1, max=1, mean=1, std=0, count=1000)
        self.band(self.layer(D(2026, 1, 2), zoom=10, tile_levels=list(range(10))),
                  min=3, max=3, mean=3, std=0, count=4000)
        self.assertEqual(self.summary(series_band_statistics('ndvi')), ('pixels', 2.0, 1.0, 2))

    def test_weighting_zoom_follows_the_parser(self):
        # RasterLayerParser.max_zoom: the layer's own max_zoom if set, else the
        # metadata's, one lower when next_higher is off.
        self.band(self.layer(D(2026, 1, 1), zoom=9), min=1, max=1, mean=1, std=0, count=1000)
        self.band(self.layer(D(2026, 1, 2), zoom=12, max_zoom=10, tile_levels=list(range(11))),
                  min=3, max=3, mean=3, std=0, count=4000)
        self.band(self.layer(D(2026, 1, 3), zoom=11, next_higher=False, tile_levels=list(range(11))),
                  min=3, max=3, mean=3, std=0, count=4000)
        self.assertEqual(self.summary(series_band_statistics('ndvi')), ('pixels', round(7 / 3, 4), 0.9428, 3))

    def summary(self, stats):
        return (stats.weighting, round(stats.mean, 4), round(stats.std, 4), stats.mean_std_layers)

    def test_layer_without_pixel_counts_is_left_out_of_the_pooling(self):
        # Review F7 S1: one layer without histogram counts used to switch the
        # whole series to equal weights.
        self.band(self.layer(D(2026, 1, 1)), min=0, max=0, mean=0, std=1, count=1000)
        self.band(self.layer(D(2026, 1, 2)), min=10, max=10, mean=10, std=1, count=1000)
        self.band(self.layer(D(2026, 1, 3)), min=100, max=100, mean=100, std=1, count=0)
        stats = series_band_statistics('ndvi')
        self.assertEqual(self.summary(stats), ('pixels', 5.0, round(math.sqrt(26), 4), 2))
        # Its min/max still count.
        self.assertEqual((stats.min, stats.max, stats.minmax_layers), (0, 100, 3))

    def test_only_finished_layers_count(self):
        # Review F7: a layer still being parsed (statistics stored before its
        # histogram) or one that failed is left out.
        self.band(self.layer(D(2026, 1, 1)), min=0, max=10, mean=5, std=2, count=100)
        self.band(self.layer(D(2026, 1, 2), status=RasterLayerParseStatus.CREATING_TILES),
                  min=-50, max=50, mean=40, std=9, count=100)
        self.band(self.layer(D(2026, 1, 3), status=RasterLayerParseStatus.FAILED),
                  min=-60, max=60, mean=40, std=9, count=100)
        stats = series_band_statistics('ndvi')
        self.assertEqual((stats.layers, stats.finished_layers, stats.band_layers), (3, 1, 1))
        self.assertEqual((stats.min, stats.max, stats.mean, stats.std), (0, 10, 5, 2))

    def test_weights_are_normalised_for_the_histogram_zoom(self):
        # Review F7 S2: the histogram counts pixels at the layer's highest
        # zoom level, so the same extent one level up has 4x the pixels.
        self.band(self.layer(D(2026, 1, 1), zoom=11), min=2, max=2, mean=2, std=0, count=1000)
        self.band(self.layer(D(2026, 1, 2), zoom=12), min=4, max=4, mean=4, std=0, count=4000)
        self.assertEqual(self.summary(series_band_statistics('ndvi')), ('pixels', 3.0, 1.0, 2))

    def test_minus_9999_mean_is_a_placeholder(self):
        # Review F9: a -9999 mean with a valid std is a placeholder too.
        self.band(self.layer(D(2026, 1, 1)), min=0, max=10, mean=5, std=2, count=100)
        self.band(self.layer(D(2026, 1, 2)), min=0, max=10, mean=-9999, std=0, count=100)
        self.assertEqual(self.summary(series_band_statistics('ndvi')), ('pixels', 5.0, 2.0, 1))

    def test_pooled_statistics_match_numpy_on_the_union(self):
        rng = numpy.random.default_rng(7)
        arrays = [rng.normal(5, 2, 100), rng.normal(10, 4, 300), rng.normal(-1, 0.5, 40)]
        for i, values in enumerate(arrays):
            self.band(self.layer(D(2026, 1, i + 1)), min=values.min(), max=values.max(), mean=values.mean(),
                      std=values.std(), count=len(values))
        union = numpy.concatenate(arrays)
        stats = series_band_statistics('ndvi')
        self.assertEqual((stats.layers, stats.band_layers, stats.minmax_layers, stats.mean_std_layers), (3, 3, 3, 3))
        self.assertEqual(stats.weighting, 'pixels')
        self.assertAlmostEqual(stats.min, union.min())
        self.assertAlmostEqual(stats.max, union.max())
        self.assertAlmostEqual(stats.mean, union.mean())
        self.assertAlmostEqual(stats.std, union.std())

    def test_placeholders_and_missing_rows_are_skipped(self):
        self.band(self.layer(D(2026, 1, 1)), min=0, max=10, mean=5, std=2, count=100)
        self.band(self.layer(D(2026, 1, 2)), min=-1, max=20, mean=10, std=4, count=300)
        # ArcGIS placeholders: min/max real, mean = std = -9999.
        self.band(self.layer(D(2026, 1, 3)), min=-5, max=30, mean=-9999, std=-9999, count=50)
        self.band(self.layer(D(2026, 1, 4)), min=1, max=2, mean=float('nan'), std=None, count=10)
        self.layer(D(2026, 1, 5))  # no metadata row
        stats = series_band_statistics('ndvi')
        self.assertEqual((stats.layers, stats.band_layers, stats.minmax_layers, stats.mean_std_layers), (5, 4, 4, 2))
        self.assertEqual((stats.min, stats.max), (-5, 30))
        self.assertAlmostEqual(stats.mean, 8.75)
        self.assertAlmostEqual(stats.std, math.sqrt(17.6875))
        self.assertEqual(stats.weighting, 'pixels')

    def test_no_weighting_without_pixel_counts(self):
        self.band(self.layer(D(2026, 1, 1)), min=0, max=10, mean=5, std=2, count=0)
        stats = series_band_statistics('ndvi')
        self.assertEqual((stats.min, stats.max, stats.mean, stats.std, stats.weighting), (0, 10, None, None, None))

    def test_date_range_band_and_empty(self):
        self.band(self.layer(D(2026, 1, 1)), min=0, max=10, mean=5, std=2, count=100)
        later = self.layer(D(2026, 2, 1))
        self.band(later, min=100, max=200, mean=150, std=10, count=100)
        self.band(later, band=1, min=-3, max=-1, mean=-2, std=0.5, count=100)
        stats = series_band_statistics('ndvi', D(2026, 1, 15), D(2026, 2, 28))
        self.assertEqual((stats.layers, stats.min, stats.max, stats.mean), (1, 100, 200, 150))
        stats = series_band_statistics('ndvi', band=1)
        self.assertEqual((stats.layers, stats.band_layers, stats.min, stats.mean), (2, 1, -3, -2))
        empty = series_band_statistics('nothing')
        self.assertEqual((empty.layers, empty.min, empty.mean, empty.weighting), (0, None, None, None))

    def test_two_queries(self):
        self.band(self.layer(D(2026, 1, 1)), min=0, max=10, mean=5, std=2, count=100)
        with self.assertNumQueries(2):
            series_band_statistics('ndvi')


TILESIZE = 8


@override_settings(RASTER_TILESIZE=TILESIZE)
class GetRasterTilesTests(TestCase):

    def tile(self, layer, z, x, y, value):
        bounds = tile_bounds(x, y, z)
        scale = tile_scale(z)
        data = numpy.arange(TILESIZE * TILESIZE, dtype='float32').reshape(TILESIZE, TILESIZE) + value
        return RasterTile.objects.create(
            rasterlayer=layer, tilez=z, tilex=x, tiley=y,
            rast=GDALRaster({
                'srid': WEB_MERCATOR_SRID, 'width': TILESIZE, 'height': TILESIZE, 'datatype': 6,
                'origin': [bounds[0], bounds[3]], 'scale': [scale, -scale],
                'bands': [{'data': data, 'nodata_value': -1}],
            }),
        )

    def setUp(self):
        self.layers = [RasterLayer.objects.create(name='layer {}'.format(i)) for i in range(5)]
        exact, parent, missing, two_parents, empty = self.layers
        # The request is z=5, x=9, y=13; its parents are (4, 4, 6), (3, 2, 3), (2, 1, 1), ...
        self.tile(exact, 5, 9, 13, 100)
        self.tile(exact, 4, 4, 6, 200)
        self.tile(parent, 3, 2, 3, 300)
        self.tile(missing, 5, 8, 13, 400)   # a neighbour, not a parent
        self.tile(two_parents, 2, 1, 1, 500)
        self.tile(two_parents, 4, 4, 6, 600)

    def assertSameRaster(self, a, b):
        self.assertEqual(a.geotransform, b.geotransform)
        self.assertEqual((a.width, a.height), (b.width, b.height))
        numpy.testing.assert_array_equal(a.bands[0].data(), b.bands[0].data())

    def test_matches_get_raster_tile_for_each_layer(self):
        ids = [layer.id for layer in self.layers]
        with self.assertNumQueries(1):
            result = get_raster_tiles(ids, 5, 9, 13)
        exact, parent, missing, two_parents, empty = ids
        self.assertEqual(sorted(result), sorted([exact, parent, two_parents]))
        for layer_id in ids:
            single = get_raster_tile(layer_id, 5, 9, 13)
            if single is None:
                self.assertNotIn(layer_id, result)
            else:
                self.assertSameRaster(result[layer_id], single)
        # Exact tile as stored; the parents were warped to the requested tile.
        self.assertEqual(result[exact].bands[0].data()[0, 0], 100)
        self.assertEqual(result[parent].width, TILESIZE)
        self.assertEqual(result[parent].geotransform[0], tile_bounds(9, 13, 5)[0])
        self.assertTrue(numpy.all(result[two_parents].bands[0].data() >= 600))

    def test_duplicate_tiles_use_the_lowest_rid(self):
        layer = self.layers[4]
        first = self.tile(layer, 5, 9, 13, 1000)
        self.tile(layer, 5, 9, 13, 2000)
        self.assertLess(first.rid, RasterTile.objects.filter(rasterlayer=layer).order_by('-rid')[0].rid)
        self.assertEqual(get_raster_tiles([layer.id], 5, 9, 13)[layer.id].bands[0].data()[0, 0], 1000)

    def test_empty_input_and_bad_indexes(self):
        with self.assertNumQueries(0):
            self.assertEqual(get_raster_tiles([], 5, 9, 13), {})
        with self.assertRaises(ValueError):
            get_raster_tiles([self.layers[0].id], 5, -1, 13)

    def test_zoom_cap(self):
        # Review F6: zoom levels above 31 do not fit the integer tile columns;
        # refuse them before building a query with one term per zoom level.
        layer_id = self.layers[0].id
        for lookup in (lambda z: get_raster_tiles([layer_id], z, 0, 0), lambda z: get_raster_tile(layer_id, z, 0, 0)):
            with self.assertNumQueries(0):
                with self.assertRaisesMessage(ValueError, 'Zoom levels above 31 are not supported.'):
                    lookup(32)
            lookup(31)

    def test_string_ids_are_refused(self):
        # Review F6: '12' would silently become layers 1 and 2.
        with self.assertRaises(TypeError):
            get_raster_tiles(str(self.layers[0].id), 5, 9, 13)
        with self.assertRaises(TypeError):
            get_raster_tiles(b'12', 5, 9, 13)

    def test_zoom_zero(self):
        layer = self.layers[4]
        self.tile(layer, 0, 0, 0, 7)
        result = get_raster_tiles([layer.id], 0, 0, 0)
        self.assertSameRaster(result[layer.id], get_raster_tile(layer.id, 0, 0, 0))
