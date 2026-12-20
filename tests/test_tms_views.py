import io
import os
import sys
from unittest import skipIf, skipUnless
from urllib.parse import urlencode

import numpy
from PIL import Image

from django.urls import reverse
from raster.shortcuts import set_session_colormap
from tests.raster_testcase import RasterTestCase


class RasterTmsParameterTests(RasterTestCase):
    """
    Image formats and invalid rendering parameters. Unlike RasterTmsTests
    these do not compare PNG bytes, so they run on every Python version.
    """

    def test_jpg_tile(self):
        # Pillow refuses to write RGBA as JPEG: every .jpg tile was a 500.
        response = self.client.get(self.tile_url.replace('.png', '.jpg'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-type'], 'image/jpeg')
        img = Image.open(io.BytesIO(response.content))
        self.assertEqual((img.format, img.mode, img.size), ('JPEG', 'RGB', (256, 256)))
        # Transparent (unclassified or nodata) pixels of the PNG are black in
        # the JPEG, up to JPEG artefacts.
        png = numpy.asarray(Image.open(io.BytesIO(self.client.get(self.tile_url).content)).convert('RGBA'))
        transparent = png[:, :, 3] == 0
        self.assertTrue(transparent.any())
        self.assertLessEqual(numpy.median(numpy.asarray(img)[transparent]), 5)

    def test_jpg_algebra_tile(self):
        url = self.algebra_tile_url.replace('.png', '.jpg') + '?layers=x={}&formula=x'.format(self.rasterlayer.id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Image.open(io.BytesIO(response.content)).format, 'JPEG')

    def test_invalid_colormap_is_400(self):
        for colormap in ('nope', '{"4": ', '"text"', '[1, 2]', '{"4": 5}',
                         '{"continuous": true, "range": [0, "x"]}', '{"continuous": true, "range": [0]}',
                         '{"continuous": true, "range": [0, NaN]}', '{"continuous": true, "range": [0, 1e999]}'):
            with self.subTest(colormap=colormap):
                response = self.client.get(self.tile_url + '?' + urlencode({'colormap': colormap}))
                self.assertEqual(response.status_code, 400)

    def test_invalid_enhancement_is_400(self):
        for value in ('x', 'inf', 'nan', ''):
            with self.subTest(value=value):
                response = self.client.get(self.tile_url + '?' + urlencode({'enhance_contrast': value}))
                self.assertEqual(response.status_code, 400)

    def test_unknown_legend_is_404(self):
        for legend in ('No such legend', '99999'):
            with self.subTest(legend=legend):
                response = self.client.get(self.tile_url + '?' + urlencode({'legend': legend}))
                self.assertEqual(response.status_code, 404)

    def test_valid_parameters_still_render(self):
        for params in ({'colormap': '{"4": "654321"}'}, {'legend': 'other'}, {'enhance_contrast': '1.2'},
                       {'colormap': '{"continuous": true, "from": "000000", "to": "FFFFFF", "range": [0, 9]}'}):
            with self.subTest(**params):
                response = self.client.get(self.tile_url + '?' + urlencode(params))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Content-type'], 'image/png')


@skipUnless(sys.version_info[:2] == (3, 5), 'The binary version of the output files depends on the python version')
class RasterTmsTests(RasterTestCase):

    def test_tms_nonexisting_layer(self):
        url = reverse('tms', kwargs={
            'z': self.tile.tilez, 'y': self.tile.tiley, 'x': self.tile.tilex,
            'layer': 'raster_nonexistent.tif', 'frmt': 'png'
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_tms_nonexisting_tile(self):
        url = reverse('tms', kwargs={'z': 100, 'y': 0, 'x': 0, 'layer': self.rasterlayer.id, 'frmt': 'png'})
        response = self.client.get(url)
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_nonexisting_tile')
        self.assertEqual(response.status_code, 200)

    def test_tms_nonexisting_tile_tif(self):
        url = reverse('tms', kwargs={'z': 100, 'y': 0, 'x': 0, 'layer': self.rasterlayer.id, 'frmt': 'tif'})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-type'], 'image/tiff')
        self.assertIsExpectedTile(response.content, 'test_tms_nonexisting_tile', frmt='tif')

    def test_tms_duplicated_layer_filename(self):
        # A name matching several layers is a 400 now (it raised
        # MultipleObjectsReturned); see tests/test_view_fixes.py.
        url = reverse('tms', kwargs={'z': 100, 'y': 0, 'x': 0, 'layer': 'raster', 'frmt': 'png'})
        self.assertEqual(self.client.get(url).status_code, 400)

    def test_tms_existing_tile(self):
        # Get tms tile rendered with legend
        response = self.client.get(self.tile_url)
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_existing_tile')
        self.assertEqual(response.status_code, 200)

    def test_tms_existing_tile_without_legend(self):
        # Get tms tile for layer without legend
        self.rasterlayer.legend = None
        self.rasterlayer.save()
        response = self.client.get(self.tile_url)
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_existing_tile_without_legend')
        self.assertEqual(response.status_code, 200)

    def test_tms_existing_tile_using_rasterlayer_id_in_url(self):
        url = reverse('tms', kwargs={
            'z': self.tile.tilez, 'y': self.tile.tiley, 'x': self.tile.tilex,
            'layer': self.rasterlayer.id, 'frmt': 'png'
        })

        # Get tms tile rendered with legend
        response = self.client.get(url)
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_existing_tile_using_rasterlayer_id_in_url')
        self.assertEqual(response.status_code, 200)

    def test_tms_legend_query_arg(self):
        response = self.client.get(self.tile_url + '?legend=other')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_legend_query_arg')
        self.assertEqual(response.status_code, 200)

    def test_tms_manual_colormap_query_arg(self):
        response = self.client.get(self.tile_url + '?colormap={"4": [101, 67, 33, 255]}')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_manual_colormap_query_arg')
        self.assertEqual(response.status_code, 200)

    def test_tms_manual_colormap_query_arg_hex(self):
        response = self.client.get(self.tile_url + '?colormap={"4": "654321"}')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_manual_colormap_query_arg_hex')
        self.assertEqual(response.status_code, 200)

    def test_tms_entries_query_arg(self):
        response = self.client.get(self.tile_url + '?entries=4&legend=dual')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_entries_query_arg')
        self.assertEqual(response.status_code, 200)

    def test_tms_session_colormap(self):
        session = self.client.session
        set_session_colormap(session, 'SessionLegend', {
            "4": [255, 0, 255, 255],
        })
        session.save()
        response = self.client.get(self.tile_url + '?legend=SessionLegend&store=session')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_session_colormap')
        self.assertEqual(response.status_code, 200)

    def test_tms_session_colormap_overrides_database_legend(self):
        session = self.client.session
        set_session_colormap(session, 'MyLegend', {
            "4": [255, 0, 255, 255],
        })
        session.save()

        response = self.client.get(self.tile_url + '?legend=MyLegend&store=session')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_session_colormap_overrides_database_legend_store=session')
        self.assertEqual(response.status_code, 200)

        response = self.client.get(self.tile_url + '?legend=MyLegend')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_session_colormap_overrides_database_legend_store=database')
        self.assertEqual(response.status_code, 200)

    def test_tms_session_colormap_invalid_legend(self):
        response = self.client.get(self.tile_url + '?legend=MyLegend&store=session')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_existing_tile_without_legend')
        self.assertEqual(response.status_code, 200)

    def test_tms_continuous_colormap(self):
        response = self.client.get(self.tile_url + '?colormap={"continuous": "True", "from": [237, 248, 177], "to": "7fcdbb", "over": [44, 127, 184]}')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_continuous_colormap')
        self.assertEqual(response.status_code, 200)

        response = self.client.get(self.tile_url + '?colormap={"continuous": "True", "from": [237, 248, 177], "to": "7fcdbb", "over": [44, 127, 184], "range": [0, 9]}')
        self.assertEqual(response['Content-type'], 'image/png')
        self.assertIsExpectedTile(response.content, 'test_tms_continuous_colormap')
        self.assertEqual(response.status_code, 200)

    @skipIf('TRAVIS' in os.environ, 'The binary version of the output files depends on the environment.')
    def test_tms_tif_output(self):
        # Get tms tile rendered as tif file.
        response = self.client.get(self.tile_url.split('.')[0] + '.tif')
        self.assertEqual(response['Content-type'], 'image/tiff')
        self.assertEqual(response.status_code, 200)
        self.assertIsExpectedTile(response.content, 'test_tms_tif_format', frmt='tif')
