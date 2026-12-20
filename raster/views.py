import io
import json
import logging
import math
import os
import re
import uuid
import zipfile
from datetime import datetime
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

import numpy
from PIL import Image
from pyparsing import ParseBaseException

from django.conf import settings
from django.contrib.gis.gdal import GDALRaster
from django.contrib.gis.gdal.raster.const import VSI_MEM_FILESYSTEM_BASE_PATH
from django.contrib.gis.geos import Polygon
from django.db.models import Max, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.template.defaultfilters import slugify
from django.utils.functional import cached_property
from django.views.generic import View
from raster.algebra.const import ALGEBRA_PIXEL_TYPE_GDAL, BAND_INDEX_SEPARATOR
from raster.algebra.parser import RasterAlgebraParser
from raster.const import (
    EXPORT_MAX_PIXELS, EXPORT_README_HIDDEN_PARAMS, IMG_ENHANCEMENTS, IMG_FORMATS, MAX_EXPORT_NAME_LENGTH,
    README_TEMPLATE
)
from raster.exceptions import RasterAlgebraException, RasterException, RasterRequestError
from raster.models import Legend, RasterLayer, RasterLayerBandMetadata, RasterLayerMetadata
from raster.permissions import RasterPermissionMixin
from raster.shortcuts import get_session_colormap
from raster.tiles.const import WEB_MERCATOR_SRID, WEB_MERCATOR_TILESHIFT, WEB_MERCATOR_TILESIZE
from raster.tiles.lookup import MAX_LOOKUP_ZOOM, get_raster_tile
from raster.tiles.utils import tile_bounds, tile_index_range, tile_scale
from raster.utils import band_data_to_image, colormap_to_rgba, pixel_value_from_point

logger = logging.getLogger(__name__)

# Primary keys are positive bigints (BigAutoField); a larger number in a url
# matches no row.
MAX_ID = 2 ** 63 - 1

# Latitude limit of the Web Mercator world (EPSG:3857).
WEB_MERCATOR_MAX_LATITUDE = 85.0511287798066


def _id_or_none(value):
    """``value`` as a primary key (a positive int that fits a bigint), or None."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= MAX_ID else None


def _layer_by_id_or_name(value):
    """
    The RasterLayer with this id, or whose stored file is exactly
    ``rasters/<value>`` or ``rasters/<value>.zip``. Http404 if there is
    none, RasterRequestError (400) if the name matches more than one layer.

    The match is exact (user decision, review 1 D1): a prefix match
    (``rasterfile__contains``, as before) let anyone allowed to see tiles
    find stored file names one character at a time from 404/400/200.
    """
    if '\x00' in value:
        # PostgreSQL text cannot hold NUL; psycopg refused it with a 500.
        raise Http404('No layer with this name.')
    try:
        int(value)
    except ValueError:
        name = 'rasters/' + value
        layers = list(RasterLayer.objects.filter(Q(rasterfile=name) | Q(rasterfile=name + '.zip'))[:2])
        if not layers:
            raise Http404('No layer with this name.')
        if len(layers) > 1:
            raise RasterRequestError('More than one layer matches this name; use the layer id.')
        return layers[0]
    layer_id = _id_or_none(value)
    if layer_id is None:
        raise Http404('No layer with this id.')
    return get_object_or_404(RasterLayer, id=layer_id)


class RasterView(RasterPermissionMixin, View):

    @property
    def is_pixel_request(self):
        return 'xcoord' in self.kwargs

    def get_capability(self):
        """
        raster.permissions capability: values at a point are data, raw
        GeoTIFF tiles (.tif) export (user decision, review 1 F2), the rest
        tiles.
        """
        if self.capability is not None:
            return self.capability
        if self.is_pixel_request:
            return 'json_data'
        return 'export' if self.kwargs.get('frmt') == 'tif' else 'tiles'

    def dispatch(self, request, *args, **kwargs):
        # Permission first (RasterPermissionMixin), then the view; a bad
        # parameter is a plain 400 (see RasterRequestError).
        try:
            return super().dispatch(request, *args, **kwargs)
        except RasterRequestError as exc:
            return HttpResponseBadRequest(str(exc), content_type='text/plain; charset=utf-8')

    def get_colormap(self, layer=None):
        """
        Returns colormap from request and layer, looking for a colormap in the
        request or session, a custom legend name to construct the legend or the
        default colormap from the layer legend.

        A ``colormap`` parameter that is not a JSON object, or whose colours or
        ``range`` cannot be read, raises RasterRequestError (a plain 400); a legend title
        that matches no legend raises Http404, as an unknown legend id does.
        """
        colormap = None

        if 'colormap' in self.request.GET:
            colormap = self.get_colormap_from_query()
        elif 'legend' in self.request.GET:
            store = self.request.GET.get('store', 'database')
            if store == 'session':
                colormap = get_session_colormap(
                    self.request.session,
                    self.request.GET['legend']
                )
            else:
                legend_input = self.request.GET['legend']
                try:
                    legend_input = int(legend_input)
                except ValueError:
                    pass

                # Try to get legend by id, name or from input layer
                if isinstance(legend_input, int):
                    if _id_or_none(legend_input) is None:
                        raise Http404('No legend with this id.')
                    legend = get_object_or_404(Legend, id=legend_input)
                elif '\x00' in legend_input:
                    raise Http404('No legend with this title.')
                else:
                    legend = Legend.objects.filter(title__iexact=legend_input).first()
                    if legend is None:
                        raise Http404('No legend with this title.')
                colormap = legend.colormap

        else:
            colormap = self.get_default_colormap()

        if not colormap:
            # Use a continous grayscale color scheme.
            colormap = {
                'continuous': True,
                'from': (0, 0, 0),
                'to': (255, 255, 255),
            }
        else:
            # Add layer level value range to continuous colormaps if it was
            # not provided manually.
            if 'continuous' in colormap and 'range' not in colormap:
                value_range = self.get_default_range()
                if value_range:
                    colormap['range'] = value_range

            # Filter by custom entries if requested
            if colormap and 'entries' in self.request.GET:
                entries = self.request.GET['entries'].split(',')
                colormap = {k: v for (k, v) in colormap.items() if str(k) in entries}

        return colormap

    def get_colormap_from_query(self):
        """
        The colormap of the ``colormap`` query parameter, a JSON object,
        with its colours converted to RGBA and its ``range`` (if any) to two
        finite floats. Raises RasterRequestError (a plain 400) when it cannot be read.
        """
        try:
            colormap = json.loads(self.request.GET['colormap'])
        except ValueError:
            raise RasterRequestError('The colormap parameter is not valid JSON.')
        if not isinstance(colormap, dict):
            raise RasterRequestError('The colormap parameter must be a JSON object.')
        try:
            colormap = colormap_to_rgba(colormap)
            # Ensure colormap range is in float format.
            if 'range' in colormap:
                colormap['range'] = (float(colormap['range'][0]), float(colormap['range'][1]))
        except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError):
            raise RasterRequestError('The colormap parameter has an invalid colour or range.')
        except RasterException as exc:
            # raster.utils.hex_to_rgba refuses a malformed hex colour with
            # RasterException ("Invalid color, ..."); here it is request input.
            raise RasterRequestError(str(exc)) from None
        if 'range' in colormap and not all(math.isfinite(value) for value in colormap['range']):
            raise RasterRequestError('The colormap range must be two finite numbers.')
        return colormap

    def get_default_colormap(self):
        """
        Colormap used when the request names neither a colormap nor a legend:
        the legend of the layer in the url, if it has one.
        """
        if 'layer' not in self.kwargs:
            return None
        # Get legend for the input layer, named in the url by id or file
        # name (get_ids resolves either; the name itself raised ValueError).
        legend = Legend.objects.filter(rasterlayer=self.get_ids()['x']).first()
        if legend and hasattr(legend, 'colormap'):
            return legend.colormap
        return None

    def get_default_range(self):
        """
        Value range (min, max) for a continuous colormap without a ``range``:
        the stored statistics of the layer in the url, or None.
        """
        if 'layer' not in self.kwargs:
            return None
        meta = RasterLayerBandMetadata.objects.filter(rasterlayer_id=self.get_ids()['x']).first()
        if meta:
            return (meta.min, meta.max)
        return None

    def get_format(self):
        """
        Returns image format requested.
        """
        return IMG_FORMATS[self.kwargs.get('frmt')]

    def enhance(self, img):
        for key, enhancer in IMG_ENHANCEMENTS.items():
            if key in self.request.GET:
                try:
                    factor = float(self.request.GET.get(key))
                except ValueError:
                    raise RasterRequestError('{} must be a number.'.format(key))
                if not math.isfinite(factor):
                    raise RasterRequestError('{} must be a finite number.'.format(key))
                img = enhancer(img).enhance(factor)
        return img

    def write_img_to_response(self, img, stats):
        """
        Writes rgba numpy array to http response.
        """
        # Get requested format and corresponding content type.
        frmt, content_type = self.get_format()
        # Enhance image if requested.
        img = self.enhance(img)
        # JPEG has no alpha channel (Pillow refuses to write RGBA as JPEG):
        # draw the image over black, so transparent (nodata) pixels are black.
        if frmt == 'JPEG' and img.mode != 'RGB':
            background = Image.new('RGBA', img.size, (0, 0, 0, 255))
            img = Image.alpha_composite(background, img.convert('RGBA')).convert('RGB')
        # Save image to io buffer.
        with io.BytesIO() as output:
            img.save(output, format=frmt)
            # Create response with image content.
            response = HttpResponse(
                output.getvalue(),
                content_type=content_type,
            )
            # Add aggregation statistics to response headers.
            response['aggregation'] = json.dumps(stats)
            return response

    def get_tile(self, layer_id, zlevel=None):
        """
        Returns a tile for rendering. If the tile does not exists, higher
        level tiles are searched and warped to lower level if found.
        """
        if self.is_pixel_request:
            tilez = self.max_zoom
            if tilez is None:
                # No metadata for the layers (e.g. no such layer): no tile.
                return None
            # Derive the tile index from the input coordinates.
            xcoord = float(self.kwargs.get('xcoord'))
            ycoord = float(self.kwargs.get('ycoord'))
            bbox = [xcoord, ycoord, xcoord, ycoord]
            indexrange = tile_index_range(bbox, tilez)
            tilex = indexrange[0]
            tiley = indexrange[1]
        else:
            # Get tile indices from the request url parameters.
            tilez = int(self.kwargs.get('z'))
            tilex = int(self.kwargs.get('x'))
            tiley = int(self.kwargs.get('y'))

        try:
            return get_raster_tile(layer_id, tilez, tilex, tiley)
        except ValueError:
            # Zoom levels above 31 hold no tiles; answer with an empty tile
            # as for any other missing tile.
            return None

    def get_layer(self):
        """
        Gets layer from request data trying both name and id.
        """
        # Get layer query data from input
        if 'layer' in self.kwargs:
            data = self.kwargs.get('layer')
        elif 'layer' in self.request.GET:
            data = self.request.GET.get('layer')
        else:
            raise Http404
        return _layer_by_id_or_name(data)

    @cached_property
    def max_zoom(self):
        return RasterLayerMetadata.objects.filter(
            rasterlayer_id__in=self.get_ids().values()
        ).aggregate(zlevel=Max('max_zoom'))['zlevel']


class AlgebraView(RasterView):
    """
    A view to calculate map algebra on raster layers.
    """

    _layer_ids = None

    def get_ids(self):
        if self._layer_ids is not None:
            return self._layer_ids

        if 'layer' in self.kwargs:
            # For tms requests, construct simple ids dictionary.
            data = self.kwargs.get('layer')
            # Determine query paremeter type
            try:
                layer_id = int(data)
            except ValueError:
                layer_id = _layer_by_id_or_name(data).id
            # For TMS tile request, get the layer id from the url.
            self._layer_ids = {'x': layer_id}
        else:
            # For algebra requests, get the layer ids from the query parameter.
            ids = self.request.GET.get('layers', '').split(',')

            # Check if layer parameter is valid
            if not len(ids) or not all('=' in idx for idx in ids):
                raise RasterRequestError('Layer parameter is not valid.')

            # Split id/name input pairs
            ids = [idx.split('=') for idx in ids]

            # Convert ids to integer
            try:
                ids = {idx[0]: int(idx[1]) for idx in ids}
            except ValueError:
                raise RasterRequestError('Layer parameter is not valid.')
            self._layer_ids = ids

        return self._layer_ids

    def get_formula(self):
        if 'layer' in self.kwargs:
            # Set the formula to trivial for TMS requests.
            return 'x'
        else:
            return self.request.GET.get('formula', None)

    def pixel_point(self):
        """
        The pixel url's point; RasterRequestError (400) when it is not a
        finite point of the Web Mercator world (an infinite coordinate was an
        OverflowError, a 500).
        """
        xcoord, ycoord = float(self.kwargs.get('xcoord')), float(self.kwargs.get('ycoord'))
        if not all(math.isfinite(value) and abs(value) <= WEB_MERCATOR_TILESHIFT for value in (xcoord, ycoord)):
            raise RasterRequestError('The point is outside the Web Mercator world.')
        return xcoord, ycoord

    def get(self, request, *args, **kwargs):
        # Get layer ids
        ids = self.get_ids()
        if self.is_pixel_request:
            point = self.pixel_point()

        # Prepare unique list of layer ids to be efficient if the same layer
        # is used multiple times (for band access for instance).
        layerids = set(ids.values())

        # Get the tiles for each unique layer.
        tiles = {}
        for layerid in layerids:
            tile = self.get_tile(layerid)
            if tile:
                tiles[layerid] = tile
            elif self.is_pixel_request:
                # No tile at the point (or no such layer): no value. The
                # empty image below needs a format the pixel url does not
                # have (KeyError, a 500).
                return HttpResponse(json.dumps({'x': point[0], 'y': point[1], 'value': None}),
                                    content_type='application/json')
            else:
                # Create empty image if any layer misses the required tile
                img = Image.new("RGBA", (WEB_MERCATOR_TILESIZE, WEB_MERCATOR_TILESIZE), (0, 0, 0, 0))
                return self.write_img_to_response(img, {})

        # Map tiles to a dict with formula names as keys.
        data = {}
        for name, layerid in ids.items():
            data[name] = tiles[layerid]

        # Get formula from request
        formula = self.get_formula()

        # Dispatch by request type. If a formula was provided, use raster
        # algebra otherwise look for rgb request.
        if formula:
            return self.get_algebra(data, formula)
        else:
            keys = [key.split(BAND_INDEX_SEPARATOR)[0] for key in data.keys()]
            if 'r' in keys and 'g' in keys and 'b' in keys:
                return self.get_rgb(data)
            else:
                raise RasterRequestError(
                    'Specify raster algebra formula or provide rgb layer keys.'
                )

    def get_algebra(self, data, formula):
        parser = RasterAlgebraParser()

        # Evaluate raster algebra expression, return 400 if not successful
        try:
            # Evaluate raster algebra expression
            result = parser.evaluate_raster_algebra(data, formula)
        except:
            raise RasterRequestError('Failed to evaluate raster algebra.')

        # For pixel value requests, return result as json.
        if self.is_pixel_request:
            xcoord, ycoord = self.pixel_point()
            val = pixel_value_from_point(result, [xcoord, ycoord])
            # No value is null, as for a point without a tile (review 3
            # R4-a): the result's nodata (a nodata input pixel, or a result
            # numpy.ma masked, e.g. log of a negative or a division by zero,
            # is filled with the input's nodata value) was answered as a
            # value (255.0 on an 8-bit layer); NaN and infinite results as
            # NaN / Infinity, which is not JSON.
            nodata = result.bands[0].nodata_value
            if val is not None and (not math.isfinite(val) or (nodata is not None and val == nodata)):
                val = None
            return HttpResponse(
                json.dumps({'x': xcoord, 'y': ycoord, 'value': None if val is None else float(val)},
                           allow_nan=False),
                content_type='application/json',
            )

        # For tif requests, skip colormap and return georeferenced tif file.
        if self.kwargs.get('frmt') == 'tif':
            vsi_path = os.path.join(VSI_MEM_FILESYSTEM_BASE_PATH, str(uuid.uuid4()))
            rast = result.warp({
                'name': vsi_path,
                'driver': 'tif',
                'compress': 'DEFLATE',
            })
            content_type = IMG_FORMATS['tif'][1]
            return HttpResponse(rast.vsi_buffer, content_type)

        # Get array from algebra result
        if result.bands[0].nodata_value is None:
            result = result.bands[0].data()
        else:
            result = numpy.ma.masked_values(
                result.bands[0].data(),
                result.bands[0].nodata_value,
            )

        # Get colormap.
        colormap = self.get_colormap()

        # Render tile using the legend data. A colormap or legend the request
        # chose that the renderer cannot apply (an expression key that does
        # not parse or evaluates to nothing usable, a colour of the wrong
        # length, ...) is the client's: a plain 400 and a WARNING (review 2
        # N1; it was a django.security log or a 500). The layer's own legend
        # or the grayscale failing is not: it is raised.
        try:
            img, stats = band_data_to_image(result, colormap)
        except (RasterAlgebraException, ArithmeticError, IndexError, KeyError, TypeError, ValueError,
                RecursionError, ParseBaseException) as exc:
            if 'colormap' not in self.request.GET and 'legend' not in self.request.GET:
                raise
            # No traceback for RecursionError: ~1000 frames (225 KB) per request from a
            # few KB of query string (review 3 R4-b).
            logger.warning('A requested colormap could not be applied to a tile: %s: %.200s', type(exc).__name__,
                           exc, exc_info=not isinstance(exc, RecursionError))
            raise RasterRequestError('The colormap cannot be applied to this tile.') from None

        # Return rendered image
        return self.write_img_to_response(img, stats)

    def get_rgb_scale(self):
        if 'scale' not in self.request.GET:
            return

        # The scale is either a number (the maximum, from 0) or two numbers
        # separated by comma (minimum, maximum).
        scale = self.request.GET.get('scale').split(',')
        if len(scale) not in (1, 2):
            raise RasterRequestError('scale must be one number (max) or two (min,max).')
        try:
            scale = [float(value) for value in scale]
        except ValueError:
            raise RasterRequestError('scale must be numbers.') from None
        if not all(math.isfinite(value) for value in scale):
            raise RasterRequestError('scale must be finite numbers.')
        if len(scale) == 1:
            scale = [0.0] + scale
        scale_min, scale_max = scale
        if not scale_min < scale_max:
            raise RasterRequestError('The scale minimum must be below its maximum.')

        return scale_min, scale_max

    def get_alpha(self):
        return 'alpha' in self.request.GET

    def get_rgb(self, data):
        # Get data arrays from tiles, by band if requested.
        for key, tile in data.items():

            keysplit = key.split(BAND_INDEX_SEPARATOR)
            variable = keysplit[0]

            try:
                band_index = int(keysplit[1]) if len(keysplit) > 1 else 0
            except ValueError:
                raise RasterRequestError('Layer parameter has an invalid band index.') from None
            # BandList raises GDALException (not IndexError) for a band the
            # raster lacks, a 500 (review 1 F1).
            if not 0 <= band_index < len(tile.bands):
                raise RasterRequestError('Layer parameter has an invalid band index.')
            band = tile.bands[band_index]
            if variable == 'r':
                red = band.data()
                red_nodata = band.nodata_value
                red_gdal_dtype = band.datatype()
            elif variable == 'g':
                green = band.data()
                green_nodata = band.nodata_value
            elif variable == 'b':
                blue = band.data()
                blue_nodata = band.nodata_value

        # For tif requests, skip rgb rendering and return georeferenced tif file.
        if self.kwargs.get('frmt') == 'tif':
            vsi_path = os.path.join(VSI_MEM_FILESYSTEM_BASE_PATH, str(uuid.uuid4()))
            # Construct 3 band raster, assuming all
            ref = next(iter(data.values()))
            result = GDALRaster({
                'name': vsi_path,
                'driver': 'tif',
                'srid': WEB_MERCATOR_SRID,
                'datatype': red_gdal_dtype,
                'width': ref.width,
                'height': ref.height,
                'origin': ref.origin,
                'scale': ref.scale,
                'skew': ref.skew,
                'bands': [
                    {'data': red, 'nodata_value': red_nodata},
                    {'data': green.astype(red.dtype), 'nodata_value': green_nodata},
                    {'data': blue.astype(red.dtype), 'nodata_value': blue_nodata},
                ],
                'papsz_options': {
                    'compress': 'deflate',
                },
            })
            content_type = IMG_FORMATS['tif'][1]
            return HttpResponse(result.vsi_buffer, content_type)

        # Get scale for the image value range.
        scale = self.get_rgb_scale()
        if scale is not None:
            # Clip to the scale and map min..max to 0..255, in float64: in the
            # band's own type, clipping to a fractional minimum truncated it
            # and 255 * v wrapped around for 8-bit bands. (The scale used to
            # divide by max, not max - min.)
            red, green, blue = (
                255 * (numpy.clip(band.astype('float64'), scale[0], scale[1]) - scale[0]) / (scale[1] - scale[0])
                for band in (red, green, blue)
            )

        if self.get_alpha():
            mode = 'RGBA'
            reshape = 4
            # Create the alpha channel.
            alpha = 255 * (red > 0) * (blue > 0) * (green > 0)
            img_array = numpy.array((red.ravel(), green.ravel(), blue.ravel(), alpha.ravel()))
        else:
            mode = 'RGB'
            reshape = 3
            img_array = numpy.array((red.ravel(), green.ravel(), blue.ravel()))

        # Reshape array into the tiles' size (RASTER_TILESIZE; it was always
        # 256 here, a 500 for any other tile size).
        img_array = img_array.T.reshape(red.shape[0], red.shape[1], reshape).astype('uint8')

        # Create image from array
        img = Image.fromarray(img_array, mode=mode)
        stats = {}

        # Return rendered image
        return self.write_img_to_response(img, stats)


class LegendView(RasterView):

    capability = 'legends'

    def get(self, request, legend_id=None):
        """
        Returns the legend for this layer as a json string. The legend is a list of
        legend entries with the attributes "name", "expression" and "color".
        """
        if legend_id:
            # Get legend from id; an id that is not a number is no legend's
            # (it raised ValueError, a 500).
            legend_id = _id_or_none(legend_id)
            if legend_id is None:
                raise Http404('No legend with this id.')
            legend = get_object_or_404(Legend, id=legend_id)
        else:
            # Try to get legend from layer
            lyr = self.get_layer()
            if not lyr.legend:
                raise Http404
            legend = lyr.legend

        return HttpResponse(legend.json, content_type='application/json')


class ExportView(AlgebraView):

    capability = 'export'

    def readme_url(self):
        """
        The request url for README.txt, without credential parameters
        (``EXPORT_README_HIDDEN_PARAMS``: api_key and the like), which the
        zip would otherwise carry to whoever it is passed on to.
        """
        if not any(key.lower() in EXPORT_README_HIDDEN_PARAMS for key in self.request.GET):
            return self.request.build_absolute_uri()
        query = urlencode([(key, value) for key, values in self.request.GET.lists()
                           if key.lower() not in EXPORT_README_HIDDEN_PARAMS for value in values])
        return self.request.build_absolute_uri(self.request.path) + ('?' + query if query else '')

    def get_bbox(self):
        """
        The ``bbox`` parameter, ``xmin,ymin,xmax,ymax`` in longitude and
        latitude (EPSG:4326), as a polygon in Web Mercator. Latitudes beyond
        the Web Mercator limit (about 85.05 degrees) are clamped to it.
        RasterRequestError (a plain 400) for anything else than four finite
        numbers with xmin <= xmax and ymin <= ymax within -180..180 and
        -90..90 (it raised "String input unrecognized as WKT", a 500).
        """
        message = 'bbox must be xmin,ymin,xmax,ymax in degrees (longitude -180..180, latitude -90..90).'
        values = self.request.GET.get('bbox').split(',')
        if len(values) != 4:
            raise RasterRequestError(message)
        try:
            xmin, ymin, xmax, ymax = (float(value) for value in values)
        except ValueError:
            raise RasterRequestError(message) from None
        if not (all(math.isfinite(value) for value in (xmin, ymin, xmax, ymax))
                and -180 <= xmin <= xmax <= 180 and -90 <= ymin <= ymax <= 90):
            raise RasterRequestError(message)
        ymin, ymax = (min(max(value, -WEB_MERCATOR_MAX_LATITUDE), WEB_MERCATOR_MAX_LATITUDE) for value in (ymin, ymax))
        bbox = Polygon.from_bbox((xmin, ymin, xmax, ymax))
        bbox.srid = 4326
        bbox.transform(WEB_MERCATOR_SRID)
        return bbox

    def construct_raster(self, z, xmin, xmax, ymin, ymax):
        """
        Create an empty tif raster file on disk using the input tile range. The
        new raster aligns with the xyz tile scheme and can be filled
        sequentially with raster algebra results.
        """
        # Compute bounds and scale to construct raster.
        bounds = []
        for x in range(xmin, xmax + 1):
            for y in range(ymin, ymax + 1):
                bounds.append(tile_bounds(x, y, z))
        bounds = [
            min([bnd[0] for bnd in bounds]),
            min([bnd[1] for bnd in bounds]),
            max([bnd[2] for bnd in bounds]),
            max([bnd[3] for bnd in bounds]),
        ]
        scale = tile_scale(z)
        # Create tempfile.
        raster_workdir = getattr(settings, 'RASTER_WORKDIR', None)
        self.exportfile = NamedTemporaryFile(dir=raster_workdir, suffix='.tif')
        # Instantiate raster using the tempfile path.
        return GDALRaster({
            'srid': WEB_MERCATOR_SRID,
            'width': (xmax - xmin + 1) * WEB_MERCATOR_TILESIZE,
            'height': (ymax - ymin + 1) * WEB_MERCATOR_TILESIZE,
            'scale': (scale, -scale),
            'origin': (bounds[0], bounds[3]),
            'driver': 'tif',
            'bands': [{'data': [0], 'nodata_value': 0}],
            'name': self.exportfile.name,
            'datatype': ALGEBRA_PIXEL_TYPE_GDAL,
        })

    def get_tile_range(self):
        """
        Compute a xyz tile range from the query parameters. If no bbox
        parameter is found, the range defaults to the maximum extent of
        all input raster layers.
        """
        # Get raster layers
        layers = RasterLayer.objects.filter(id__in=self.get_ids().values())
        # Establish zoom level
        if self.request.GET.get('zoom', None):
            try:
                zlevel = int(self.request.GET.get('zoom'))
            except ValueError:
                raise RasterRequestError('Zoom level is not valid.')
            if not 0 <= zlevel <= MAX_LOOKUP_ZOOM:
                raise RasterRequestError('Zoom level must be between 0 and {}.'.format(MAX_LOOKUP_ZOOM))
        else:
            # Get highest zoom level of all input layers
            zlevel = self.max_zoom
        # Use bounding box to compute tile range
        if self.request.GET.get('bbox', None):
            tile_range = tile_index_range(self.get_bbox().extent, zlevel)
        else:
            # Get list of tile ranges
            layer_ranges = []
            for layer in layers:
                layer_ranges.append(tile_index_range(layer.extent(), zlevel))
            # Estabish overlap of tile index ranges
            tile_range = [
                min([rng[0] for rng in layer_ranges]),
                min([rng[1] for rng in layer_ranges]),
                max([rng[2] for rng in layer_ranges]),
                max([rng[3] for rng in layer_ranges]),
            ]
        return [zlevel, ] + tile_range

    def write_colormap(self, zfile):
        # Try to get colormap
        colormap = self.get_colormap()
        # Set a simple header for this colormap
        colorstr = '# Raster Algebra Colormap\n'
        # Check if this is a continuous legend.
        colorstr += 'INTERPOLATION: ' + ('CONTINUOUS' if colormap.pop('continuous', None) else 'DISCRETE') + '\n'
        # Add expressions and colors of the colormap
        for key, val in colormap.items():
            colorstr += str(key) + ',' + ','.join((str(x) for x in val)) + ',' + str(key) + '\n'
        # Write colormap file
        zfile.writestr('COLORMAP.txt', colorstr)

    def write_readme(self, zfile):
        # Get tile index range
        zoom, xmin, ymin, xmax, ymax = self.get_tile_range()
        # Construct layer names string
        layerstr = ''
        for name, layerid in self.get_ids().items():
            layer = RasterLayer.objects.get(id=layerid)
            layerstr += '{layerid} "{name}" (Formula label: {label})\n'.format(
                name=layer.name,
                label=name,
                layerid=layerid
            )
        # Get description, append newline if provided
        description = self.request.GET.get('description', '')
        if description:
            description += '\n'
        # Initiate metadata object
        readmedata = {
            'datetime': datetime.now().strftime('%Y-%m-%d at %H:%M'),
            'url': self.readme_url(),
            'bbox': self.request.GET.get('bbox', 'Minimum bounding-box covering all layers.'),
            'formula': self.request.GET.get('formula'),
            'zoom': str(zoom),
            'xindexrange': '{} - {}'.format(xmin, xmax),
            'yindexrange': '{} - {}'.format(ymin, ymax),
            'layers': layerstr,
            'description': description,
        }
        # Write readme file
        readme = README_TEMPLATE.format(**readmedata)
        zfile.writestr('README.txt', readme)

    def get(self, request):
        # Initiate algebra parser
        parser = RasterAlgebraParser()
        # Get formula from request
        formula = request.GET.get('formula')
        # Get id list from request
        ids = self.get_ids()
        # Every layer must exist: the tile range (min() of no ranges) and
        # README.txt (RasterLayer.objects.get) failed with a 500 otherwise.
        if RasterLayer.objects.filter(id__in=set(ids.values())).count() != len(set(ids.values())):
            raise Http404('No layer with this id.')
        # Compute tile index range
        zoom, xmin, ymin, xmax, ymax = self.get_tile_range()
        # Check maximum size of target raster in pixels
        max_pixels = getattr(settings, 'RASTER_EXPORT_MAX_PIXELS', EXPORT_MAX_PIXELS)
        # The tile range is inclusive: a strip one tile wide was counted as 0 pixels.
        if WEB_MERCATOR_TILESIZE * (xmax - xmin + 1) * WEB_MERCATOR_TILESIZE * (ymax - ymin + 1) > max_pixels:
            raise RasterRequestError('Export raster too large.')
        # Construct an empty raster with the output dimensions
        result_raster = self.construct_raster(zoom, xmin, xmax, ymin, ymax)
        target = result_raster.bands[0]
        # Get raster data as 1D arrays and store in dict that can be used
        # for formula evaluation.
        for xindex, x in enumerate(range(xmin, xmax + 1)):
            for yindex, y in enumerate(range(ymin, ymax + 1)):
                data = {}
                for name, layerid in ids.items():
                    tile = get_raster_tile(layerid, zoom, x, y)
                    if tile:
                        data[name] = tile
                # Ignore this tile if data is not found for all layers
                if len(data) != len(ids):
                    continue
                # Evaluate raster algebra expression, return 400 if not successful
                try:
                    # Evaluate raster algebra expression
                    tile_result = parser.evaluate_raster_algebra(data, formula)
                except:
                    raise RasterRequestError('Failed to evaluate raster algebra.')
                # Update nodata value on target
                target.nodata_value = tile_result.bands[0].nodata_value
                # Update results raster with algebra
                target.data(
                    data=tile_result.bands[0].data(),
                    size=(WEB_MERCATOR_TILESIZE, WEB_MERCATOR_TILESIZE),
                    offset=(xindex * WEB_MERCATOR_TILESIZE, yindex * WEB_MERCATOR_TILESIZE),
                )
        # Create filename base with datetime stamp
        filename_base = 'algebra_export'
        # Add name slug to filename if provided
        if request.GET.get('filename', ''):
            # Sluggify name
            slug = slugify(request.GET.get('filename'))
            # Remove all unwanted characters
            slug = "".join([c for c in slug if re.match(r'\w|\-', c)])
            # Limit length of custom name slug
            slug = slug[:MAX_EXPORT_NAME_LENGTH]
            # Add name slug to filename base
            filename_base += '_' + slug
        filename_base += '_{0}'.format(datetime.now().strftime('%Y_%m_%d_%H_%M'))
        # Compress resulting raster file into a zip archive
        raster_workdir = getattr(settings, 'RASTER_WORKDIR', None)
        dest = NamedTemporaryFile(dir=raster_workdir, suffix='.zip')
        dest_zip = zipfile.ZipFile(dest.name, 'w', allowZip64=True)
        dest_zip.write(
            filename=self.exportfile.name,
            arcname=filename_base + '.tif',
            compress_type=zipfile.ZIP_DEFLATED,
        )
        # Write README.txt and COLORMAP.txt files to zip file
        self.write_readme(dest_zip)
        self.write_colormap(dest_zip)
        # Close zip file before returning
        dest_zip.close()
        # Create file based response containing zip file and return for download
        response = FileResponse(
            open(dest.name, 'rb'),
            content_type='application/zip'
        )
        response['Content-Disposition'] = 'attachment; filename="{0}"'.format(filename_base + '.zip')
        return response
