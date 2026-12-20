"""
Fixes to the original raster views: the RGB scale, layer and legend lookups
by name, the export bbox, and the parser's check for mixed band data types.
"""
import io
import json
import os
import shutil
import tempfile
import zipfile
from urllib.parse import urlencode

import numpy
from PIL import Image

from django.contrib.gis.gdal import GDALRaster
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from raster.exceptions import RasterException
from raster.models import RasterLayer, RasterLayerMetadata, RasterLayerParseStatus
from raster.tiles.parser import RasterLayerParser
from tests.raster_testcase import RasterTestCase


class RgbScaleTests(RasterTestCase):

    def rgb(self, **params):
        url = self.algebra_tile_url + '?' + urlencode(dict(
            {'layers': 'r={0},g={0},b={0}'.format(self.rasterlayer.id)}, **params))
        return self.client.get(url)

    def test_scale_maps_min_to_0_and_max_to_255(self):
        # Review: 255 * (v - min) / max put max at 255 * (max - min) / max,
        # not at 255, for any min other than 0.
        response = self.rgb(scale='2,6')
        self.assertEqual(response.status_code, 200)
        got = numpy.asarray(Image.open(io.BytesIO(response.content)))
        data = self.tile.rast.bands[0].data().astype('float64')
        expected = (255 * (numpy.clip(data, 2, 6) - 2) / (6 - 2)).astype('uint8')
        for channel in range(3):
            numpy.testing.assert_array_equal(got[:, :, channel], expected)
        self.assertEqual(got[:, :, 0][data >= 6].min(), 255)
        self.assertEqual(got[:, :, 0][data <= 2].max(), 0)

    def test_single_value_scale_means_0_to_max(self):
        # scale=<max> means 0..max. The old code subtracted the integer 0
        # from the uint8 band, so 255 * v wrapped around (6 drew as 41).
        got = numpy.asarray(Image.open(io.BytesIO(self.rgb(scale='6').content)))
        data = self.tile.rast.bands[0].data().astype('float64')
        expected = (255 * numpy.clip(data, 0, 6) / 6).astype('uint8')
        numpy.testing.assert_array_equal(got[:, :, 1], expected)

    def test_bad_scale_is_400(self):
        for scale in ('x', '1,x', 'nan', '1,inf', '5,5', '6,2', '0', '-1', '1,2,3', '1e999'):
            with self.subTest(scale=scale):
                self.assertEqual(self.rgb(scale=scale).status_code, 400)


class LookupByNameTests(RasterTestCase):

    def tms(self, layer, frmt='png'):
        return reverse('tms', kwargs={'z': self.tile.tilez, 'x': self.tile.tilex, 'y': self.tile.tiley,
                                      'layer': layer, 'frmt': frmt})

    def test_tile_by_file_name_renders_like_the_id(self):
        # The layer may be named by its file name (get_ids); the default
        # legend and range lookups then raised ValueError (a 500).
        by_id = self.client.get(self.tms(self.rasterlayer.id))
        self.assertEqual(by_id.status_code, 200)
        for frmt in ('png', 'jpg'):
            with self.subTest(frmt=frmt):
                by_name = self.client.get(self.tms('raster.tif', frmt))
                self.assertEqual(by_name.status_code, 200)
                if frmt == 'png':
                    self.assertEqual(by_name.content, by_id.content)
        continuous = urlencode({'colormap': '{"continuous": true, "from": "000000", "to": "FFFFFF"}'})
        by_name = self.client.get(self.tms('raster.tif') + '?' + continuous)
        self.assertEqual(by_name.status_code, 200)
        self.assertEqual(by_name.content, self.client.get(self.tms(self.rasterlayer.id) + '?' + continuous).content)

    def test_names_match_exactly(self):
        # User decision (review 1 D1): the name is the stored file name
        # rasters/<name>, or rasters/<name>.zip; a prefix matched before, so
        # names could be found one character at a time.
        self.assertEqual(self.rasterlayer.rasterfile.name, 'rasters/raster.tif.zip')
        got = {name: self.client.get(self.tms(name)).status_code
               for name in ('raster.tif.zip', 'raster.tif', 'raster.', 'raster', 'rast', 'r', 'nothing',
                            'RASTER.TIF', 'aster.tif')}
        self.assertEqual(got, {'raster.tif.zip': 200, 'raster.tif': 200, 'raster.': 404, 'raster': 404,
                               'rast': 404, 'r': 404, 'nothing': 404, 'RASTER.TIF': 404, 'aster.tif': 404})
        self.assertEqual(self.client.get(reverse('legend') + '?layer=raster').status_code, 404)
        # The other layer's file name, which storage made unique.
        other = self.empty_rasterlayer.rasterfile.name[len('rasters/'):]
        self.assertTrue(other.startswith('raster_') and other.endswith('.tif.zip'), other)
        self.assertEqual(self.client.get(self.tms(other[:-len('.zip')])).status_code, 200)

    def test_ambiguous_name_is_400(self):
        # 'raster.tif' is both rasters/raster.tif and rasters/raster.tif.zip.
        RasterLayer.objects.filter(pk=self.empty_rasterlayer.pk).update(rasterfile='rasters/raster.tif')
        self.assertEqual(self.client.get(self.tms('raster.tif')).status_code, 400)
        self.assertEqual(self.client.get(reverse('legend') + '?layer=raster.tif').status_code, 400)
        self.assertEqual(self.client.get(self.tms('raster.tif.zip')).status_code, 200)

    def test_nul_characters_are_not_sent_to_the_database(self):
        # psycopg refuses NUL in a query parameter (ValueError, a 500).
        self.assertEqual(self.client.get(self.tms('a\x00b')).status_code, 404)
        self.assertEqual(self.client.get(reverse('legend') + '?layer=a%00b').status_code, 404)
        # RasterView.get_colormap, which the time-series tile view uses too.
        self.assertEqual(self.client.get(self.tms(self.rasterlayer.id) + '?legend=a%00b').status_code, 404)

    def test_legend_detail_with_a_non_numeric_id_is_404(self):
        for legend_id in ('abc', 'MyLegend', '1.5', '99999999999999999999999'):
            with self.subTest(legend_id=legend_id):
                response = self.client.get(reverse('legend-detail', kwargs={'legend_id': legend_id}))
                self.assertEqual(response.status_code, 404)


class ExportBboxTests(RasterTestCase):

    def export(self, bbox):
        return self.client.get(reverse('export') + '?' + urlencode({
            'layers': 'a={}'.format(self.rasterlayer.id), 'formula': 'a', 'bbox': bbox, 'zoom': 3,
        }))

    def test_bad_bbox_is_400(self):
        # A malformed bbox raised "String input unrecognized as WKT" (500).
        for bbox in ('abc', '1,2,3', '1,2,3,x', '1,2,3,4,5', 'nan,0,1,1', '0,0,inf,1', '1,0,0,1', '0,1,1,0',
                     '-181,0,1,1', '0,0,181,1', '0,-91,1,1', '0,0,1,91', '0,0,1,1e999', ',,,'):
            with self.subTest(bbox=bbox):
                response = self.export(bbox)
                self.assertEqual(response.status_code, 400)

    def test_bbox_beyond_web_mercator_latitudes_is_clamped(self):
        # Latitude 90 is clamped to 85.05: the range starts at the top row.
        response = self.export('-82.9,27.7,-82.6,90')
        self.assertEqual(response.status_code, 200)
        readme = readme_of(response)
        self.assertIn('Tile index range x: 2 - 2', readme)
        self.assertIn('Tile index range y: 0 - 3', readme)


def readme_of(response):
    return zipfile.ZipFile(io.BytesIO(b''.join(response.streaming_content))).read('README.txt').decode()


class ExportTests(RasterTestCase):

    def export(self, **params):
        return self.client.get(reverse('export') + '?' + urlencode(dict(
            {'layers': 'a={}'.format(self.rasterlayer.id), 'formula': 'a'}, **params)))

    def test_credentials_are_not_written_to_the_readme(self):
        # Review 1 P3: README.txt repeated the request url, api_key included.
        response = self.export(api_key='SECRET123', Token='T0K', description='kept')
        self.assertEqual(response.status_code, 200)
        readme = readme_of(response)
        self.assertNotIn('SECRET123', readme)
        self.assertNotIn('T0K', readme)
        self.assertIn('formula=a', readme)
        self.assertIn('description=kept', readme)
        # Without credentials the url is written as it was.
        self.assertIn('?layers=a%3D{}&formula=a\n'.format(self.rasterlayer.id), readme_of(self.export()))

    @override_settings(RASTER_EXPORT_MAX_PIXELS=3 * 256 * 256)
    def test_size_limit_counts_every_tile(self):
        # Review 1 P4: the inclusive tile range was counted one short each
        # way, so a strip one tile wide was 0 pixels. Zoom 3, x 4..4, y 2..5:
        # 4 tiles = 262144 pixels, over the limit of 3 tiles.
        self.assertEqual(self.export(zoom=3, bbox='1,-60,2,60').status_code, 400)
        # 3 tiles (x 4..4, y 2..4) fit.
        self.assertEqual(self.export(zoom=3, bbox='1,-30,2,60').status_code, 200)


class AlgebraBandIndexTests(RasterTestCase):

    def test_band_index_the_layer_lacks_is_400(self):
        # Review 1 P1: BandList raises GDALException (not IndexError) for a
        # band the raster lacks, a 500.
        for key in ('r:5', 'r:-1', 'r:1', 'r:x'):
            with self.subTest(key=key):
                url = self.algebra_tile_url + '?' + urlencode(
                    {'layers': '{1}={0},g={0},b={0}'.format(self.rasterlayer.id, key)})
                self.assertEqual(self.client.get(url).status_code, 400)
        url = self.algebra_tile_url + '?' + urlencode({'layers': 'r:0={0},g={0},b={0}'.format(self.rasterlayer.id)})
        self.assertEqual(self.client.get(url).status_code, 200)


class PlainBadRequestTests(RasterTestCase):
    """
    Review 1 F10: the 400s added in this fork for bad input are plain
    responses. SuspiciousOperation subclasses are logged at ERROR on
    django.security.* with the request (and mailed to ADMINS, query string
    and any api_key included).
    """

    def test_no_security_log(self):
        layers = 'r={0},g={0},b={0}'.format(self.rasterlayer.id)
        urls = [
            self.algebra_tile_url + '?' + urlencode({'layers': layers, 'scale': 'x'}),
            self.algebra_tile_url + '?' + urlencode({'layers': layers.replace('r=', 'r:7=')}),
            reverse('export') + '?' + urlencode({'layers': 'a={}'.format(self.rasterlayer.id), 'formula': 'a',
                                                 'bbox': 'abc'}),
        ]
        RasterLayer.objects.filter(pk=self.empty_rasterlayer.pk).update(rasterfile='rasters/raster.tif')
        urls.append(reverse('tms', kwargs={'z': 1, 'x': 0, 'y': 0, 'layer': 'raster.tif', 'frmt': 'png'}))
        for url in urls:
            with self.subTest(url=url), self.assertNoLogs('django.security', level='ERROR'):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
                self.assertTrue(response.content)

    def test_older_400s_are_plain(self):
        # User decision (round 3): the 400s the original views raised as
        # RasterException / RasterAlgebraException (SuspiciousOperation) for
        # bad request input are plain text/plain responses too, with the
        # same messages.
        layer = self.rasterlayer.id
        tms, algebra, pixel = self.tile_url, self.algebra_tile_url, self.pixel_url

        def export(**params):
            return reverse('export') + '?' + urlencode(dict({'layers': 'a={}'.format(layer), 'formula': 'a'},
                                                            **params))

        cases = [
            (tms + '?colormap=nope', 'The colormap parameter is not valid JSON.'),
            (tms + '?' + urlencode({'colormap': '[1, 2]'}), 'The colormap parameter must be a JSON object.'),
            (tms + '?' + urlencode({'colormap': '{"4": 5}'}), 'The colormap parameter has an invalid colour or range.'),
            (tms + '?' + urlencode({'colormap': '{"4": "#12-45"}'}), 'Invalid color, could not convert hex to rgb.'),
            (tms + '?' + urlencode({'colormap': '{"continuous": true, "range": [0, 1e999]}'}),
             'The colormap range must be two finite numbers.'),
            (tms + '?enhance_contrast=x', 'enhance_contrast must be a number.'),
            (tms + '?enhance_sharpness=inf', 'enhance_sharpness must be a finite number.'),
            (algebra + '?' + urlencode({'layers': 'a', 'formula': 'a'}), 'Layer parameter is not valid.'),
            (algebra + '?' + urlencode({'layers': 'a=x', 'formula': 'a'}), 'Layer parameter is not valid.'),
            (algebra + '?' + urlencode({'layers': 'a={}'.format(layer)}),
             'Specify raster algebra formula or provide rgb layer keys.'),
            (algebra + '?' + urlencode({'layers': 'a={}'.format(layer), 'formula': 'a*b'}),
             'Failed to evaluate raster algebra.'),
            (pixel + '?' + urlencode({'layers': 'a', 'formula': 'a'}), 'Layer parameter is not valid.'),
            (export(zoom='abc'), 'Zoom level is not valid.'),
            (export(zoom='32'), 'Zoom level must be between 0 and 31.'),
            (export(bbox='0,0,45,45'), 'Export raster too large.'),
            (export(formula='a*b'), 'Failed to evaluate raster algebra.'),
            (export(layers='a'), 'Layer parameter is not valid.'),
        ]
        for url, message in cases:
            with self.subTest(url=url):
                # The log check alone in the block, so its failure is the one reported.
                with self.assertNoLogs('django.security', level='ERROR'):
                    response = self.client.get(url)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
                self.assertEqual(response.content.decode(), message)

    def test_colormap_the_renderer_refuses(self):
        # Review 2 N1: a request colormap that parses but that the renderer
        # cannot apply was a django.security log (RasterAlgebraException from
        # an expression key) or a 500 (ParseException, ValueError,
        # IndexError, RecursionError). Now a plain 400, logged as a WARNING on
        # raster.views (as the time-series tile view does).
        colormaps = ['{"foo": "#FFFFFF"}', '{"*": "#FFFFFF"}', '{"4": [1, 2]}',
                     '{"continuous": true, "from": [1, 2]}',
                     '{"' + '(' * 2000 + 'x' + ')' * 2000 + '": "#FFFFFF"}']
        urls = [self.tile_url + '?' + urlencode({'colormap': colormap}) for colormap in colormaps]
        urls.append(self.algebra_tile_url + '?' + urlencode({'layers': 'a={}'.format(self.rasterlayer.id),
                                                             'formula': 'a', 'colormap': colormaps[0]}))
        for url in urls:
            with self.subTest(url=url[:120]):
                try:
                    with self.assertNoLogs('django.security', level='ERROR'), \
                            self.assertLogs('raster.views', level='WARNING') as logs:
                        response = self.client.get(url)
                except AssertionError:
                    raise
                except Exception as exc:  # the test client re-raises a view's exception (a 500)
                    self.fail('500: {}: {}'.format(type(exc).__name__, str(exc)[:100]))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
                self.assertEqual(response.content.decode(), 'The colormap cannot be applied to this tile.')
                self.assertIn('A requested colormap could not be applied', logs.output[0])

    def test_renderer_warning_size(self):
        # Review 3 R4-b: the WARNING carried the full traceback, ~1000 frames
        # (225 KB) for a RecursionError from a 4 KB query string. It names the
        # exception and its first 200 characters; other errors keep their
        # (short) traceback.
        deep = '{"' + '(' * 2000 + 'x' + ')' * 2000 + '": "#FFFFFF"}'
        with self.assertLogs('raster.views', level='WARNING') as logs:
            self.client.get(self.tile_url + '?' + urlencode({'colormap': deep}))
        self.assertLess(len(logs.output[0]), 2000)
        self.assertIn('RecursionError', logs.output[0])
        self.assertNotIn('Traceback', logs.output[0])
        with self.assertLogs('raster.views', level='WARNING') as logs:
            self.client.get(self.tile_url + '?' + urlencode({'colormap': '{"*": "#FFFFFF"}'}))
        self.assertIn('Traceback', logs.output[0])
        self.assertIn('ParseException', logs.output[0])


class PixelAndExportInputTests(RasterTestCase):
    """
    Round 4 audit of the helpers that receive request data in the original
    views (not only the renderer): these were 500s.
    """

    def pixel(self, x, y, layers=None):
        url = reverse('pixel', kwargs={'xcoord': x, 'ycoord': y})
        return self.client.get(url + '?' + urlencode({'layers': layers or 'a={}'.format(self.rasterlayer.id),
                                                      'formula': 'a'}))

    def test_point_outside_the_web_mercator_world_is_400(self):
        # '9' * 400 is inf as a float (OverflowError), 1e20 m is off the map.
        for x in ('9' * 400, '1' + '0' * 20, '20037509'):
            with self.subTest(x=x[:30]):
                with self.assertNoLogs('django.security', level='ERROR'):
                    response = self.pixel(x, '1')
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
                self.assertEqual(response.content.decode(), 'The point is outside the Web Mercator world.')

    def test_point_without_data_is_null(self):
        # No tile there (KeyError: the empty-image answer needs a format the
        # pixel url does not have), or no such layer (max_zoom None).
        for x, y, layers in (('0', '0', None), ('-9218229', '3229269', 'a=987654'),
                             ('-9218229', '3229269', 'a=' + '9' * 20)):
            with self.subTest(x=x, layers=layers):
                response = self.pixel(x, y, layers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'x': float(x), 'y': float(y), 'value': None})
        # The fixture's point still has its value.
        self.assertEqual(self.pixel('-9218229', '3229269').json()['value'], 3.0)

    def test_export_of_a_layer_that_does_not_exist_is_404(self):
        # min() of an empty list (no bbox), or RasterLayer.DoesNotExist in
        # README.txt (with a bbox): 500s.
        for params in ({}, {'zoom': 3}, {'bbox': '-82.9,27.7,-82.6,28.0', 'zoom': 3}):
            with self.subTest(**params):
                response = self.client.get(reverse('export') + '?' + urlencode(dict(
                    {'layers': 'a={},b=987654'.format(self.rasterlayer.id), 'formula': 'a'}, **params)))
                self.assertEqual(response.status_code, 404)


def strict_json(response):
    """The body as JSON, refusing NaN and Infinity (which json.loads accepts by default)."""
    def refuse(name):
        raise AssertionError('not strict JSON: {}'.format(name))
    return json.loads(response.content, parse_constant=refuse)


class PixelValueTests(RasterTestCase):
    """
    Review 3 R4-a: pixel/ inside a tile where the algebra result has no
    value. The fixture band's nodata is 255; masked inputs make the formula
    result a masked array, which the evaluator fills with its fill_value
    (masked_values sets it to the nodata value, 255, not numpy's 1e20) and
    returns 255 as the result's nodata. So the endpoint answered the nodata
    value 255.0 as a value; a NaN or infinite result was answered as NaN or
    Infinity (not JSON). All are null now, as for a point without a tile.
    """

    POINT = ('-9218229', '3229269')   # the fixture's value there is 3

    def pixel(self, formula, x=None, y=None):
        url = reverse('pixel', kwargs={'xcoord': x or self.POINT[0], 'ycoord': y or self.POINT[1]})
        response = self.client.get(url + '?' + urlencode({'layers': 'a={}'.format(self.rasterlayer.id),
                                                          'formula': formula}))
        self.assertEqual(response.status_code, 200, response.content[:200])
        return strict_json(response)

    def nodata_point(self):
        """The centre of a pixel of the fixture tile holding the nodata value 255."""
        rast = self.tile.rast
        self.assertEqual(rast.bands[0].nodata_value, 255)
        rows, cols = numpy.nonzero(rast.bands[0].data() == 255)
        row, col = int(rows[0]), int(cols[0])
        x = rast.origin[0] + (col + 0.5) * rast.scale[0]
        y = rast.origin[1] + (row + 0.5) * rast.scale[1]
        return '{:.4f}'.format(x), '{:.4f}'.format(y)

    def test_values_are_unchanged(self):
        self.assertEqual(self.pixel('a')['value'], 3.0)
        self.assertEqual(self.pixel('a*2')['value'], 6.0)

    def test_nodata_input_pixel_is_null(self):
        x, y = self.nodata_point()
        self.assertIsNone(self.pixel('a', x, y)['value'])
        self.assertIsNone(self.pixel('a*2+1', x, y)['value'])

    def test_masked_result_is_null(self):
        # numpy.ma.log masks the log of a negative number.
        self.assertIsNone(self.pixel('log(a-1000)')['value'])
        # numpy.ma.divide masks a division by zero.
        self.assertIsNone(self.pixel('a/0')['value'])

    def test_nan_and_infinite_results_are_null(self):
        for formula in ('a+INF-INF', 'a+INF', 'a-INF', 'a*INF'):
            with self.subTest(formula=formula):
                self.assertIsNone(self.pixel(formula)['value'])


def vrt(bands, source):
    """
    A VRT whose bands have the given GDAL type names, band n read from band
    n of the GeoTIFF ``source`` (an absolute path, which the parser's copy
    of the VRT still finds).
    """
    return (
        '<VRTDataset rasterXSize="4" rasterYSize="4">'
        '<SRS>EPSG:3857</SRS>'
        '<GeoTransform>0.0, 1000.0, 0.0, 4000.0, 0.0, -1000.0</GeoTransform>'
        + ''.join('<VRTRasterBand dataType="{0}" band="{1}"><SimpleSource>'
                  '<SourceFilename relativeToVRT="0">{2}</SourceFilename><SourceBand>{1}</SourceBand>'
                  '</SimpleSource></VRTRasterBand>'.format(name, index + 1, source)
                  for index, name in enumerate(bands))
        + '</VRTDataset>'
    ).encode()


class MixedBandTypeTests(TestCase):

    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, True)
        # Two Float32 bands with fractions, so a Byte copy would lose them.
        self.source = os.path.join(self.media_root, 'source.tif')
        GDALRaster({
            'name': self.source, 'driver': 'GTiff', 'srid': 3857, 'width': 4, 'height': 4,
            'origin': (0.0, 4000.0), 'scale': (1000.0, -1000.0), 'datatype': 6,
            'bands': [{'data': numpy.arange(16, dtype='float32') + 0.5 + b, 'nodata_value': -1} for b in range(2)],
        })

    def create(self, bands):
        content = ContentFile(vrt(bands, self.source), name='bands.vrt')
        with self.settings(MEDIA_ROOT=self.media_root), self.captureOnCommitCallbacks(execute=True):
            return RasterLayer.objects.create(name='vrt', datatype='co', rasterfile=content)

    def test_mixed_band_types_fail_with_a_clear_error(self):
        # The parser stored every band in band 0's type: a Float32 band
        # after a Byte band was truncated to bytes.
        with self.assertRaisesMessage(RasterException, 'mixed data types'):
            self.create(['Byte', 'Float32'])
        status = RasterLayerParseStatus.objects.get(rasterlayer__name='vrt')
        self.assertEqual(status.status, status.FAILED)
        self.assertIn('band 2 is Float32 and band 1 is Byte', status.log)

    def test_check_band_datatypes(self):
        parser = RasterLayerParser.__new__(RasterLayerParser)
        for bands, mixed in ((['Byte', 'Float32'], True), (['Float32', 'Float32'], False),
                             (['Float32', 'Int16'], True), (['UInt16'], False)):
            with self.subTest(bands=bands):
                path = os.path.join(self.media_root, '{}.vrt'.format('-'.join(bands)))
                with open(path, 'wb') as f:
                    f.write(vrt(bands, self.source))
                parser.dataset = GDALRaster(path)
                self.assertEqual([band.datatype(as_string=True)[4:] for band in parser.dataset.bands], bands)
                if mixed:
                    with self.assertRaisesMessage(RasterException, 'band 2 is {} and band 1 is {}'.format(
                            bands[1], bands[0])):
                        parser.check_band_datatypes()
                else:
                    parser.check_band_datatypes()

    def test_one_band_type_parses(self):
        rast = GDALRaster({
            'name': '/vsimem/three-bands.tif', 'driver': 'GTiff', 'srid': 3857, 'width': 4, 'height': 4,
            'origin': (0.0, 4000.0), 'scale': (1000.0, -1000.0), 'datatype': 2,
            'bands': [{'data': numpy.arange(16, dtype='uint16') * (b + 1), 'nodata_value': 9999} for b in range(3)],
        })
        content = ContentFile(bytes(rast.vsi_buffer), name='three.tif')
        with self.settings(MEDIA_ROOT=self.media_root), self.captureOnCommitCallbacks(execute=True):
            layer = RasterLayer.objects.create(name='tif', datatype='co', rasterfile=content)
        status = RasterLayerParseStatus.objects.get(rasterlayer=layer)
        self.assertEqual(status.status, status.FINISHED, status.log)
        self.assertEqual(RasterLayerMetadata.objects.get(rasterlayer=layer).numbands, 3)
        tile = layer.rastertile_set.first()
        self.assertEqual([band.datatype(as_string=True) for band in tile.rast.bands], ['GDT_UInt16'] * 3)
