"""
Fixes to the original raster views: the RGB scale, layer and legend lookups
by name, the export bbox, and the parser's check for mixed band data types.
"""
import io
import os
import shutil
import tempfile
from urllib.parse import urlencode

import numpy
from PIL import Image

from django.contrib.gis.gdal import GDALRaster
from django.core.files.base import ContentFile
from django.test import TestCase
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

    def test_unknown_or_ambiguous_layer_name(self):
        self.assertEqual(self.client.get(self.tms('no_such_file.tif')).status_code, 404)
        # 'raster' is part of both layers' file names.
        self.assertEqual(self.client.get(self.tms('raster')).status_code, 400)
        self.assertEqual(self.client.get(reverse('legend') + '?layer=raster').status_code, 400)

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
        response = self.export('-82.9,27.7,-82.6,90')
        self.assertEqual(response.status_code, 200)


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
