import math
import operator

import numpy

from django.conf import settings
from django.contrib.gis.db.models import GeometryField
from django.db.models import CharField, F, FloatField, Func, Q, Value
from raster.models import RasterTile
from raster.tiles.const import WEB_MERCATOR_SRID, WEB_MERCATOR_TILESHIFT, WEB_MERCATOR_TILESIZE
from raster.tiles.utils import tile_bounds, tile_index_range, tile_scale

# Tile indexes above this zoom level do not fit the integer tile columns.
MAX_LOOKUP_ZOOM = 31


def _check_zoom(tilez):
    if tilez > MAX_LOOKUP_ZOOM:
        raise ValueError('Zoom levels above {} are not supported.'.format(MAX_LOOKUP_ZOOM))


def _covering_tiles(tilez, tilex, tiley):
    """
    Q for the tile (z, x, y) and every tile covering it at a lower zoom
    level: (z, x, y), (z-1, x//2, y//2), ... (0, 0, 0).
    """
    covering = Q()
    for zoom in range(tilez, -1, -1):
        shift = tilez - zoom
        covering |= Q(tilez=zoom, tilex=tilex >> shift, tiley=tiley >> shift)
    return covering


def _warp_to_tile(rast, tilez, tilex, tiley):
    """
    Warp a parent tile's raster to the extent and scale of tile (z, x, y).
    """
    # Compute bounds, scale and size of child tile
    bounds = tile_bounds(tilex, tiley, tilez)
    tilesize = int(getattr(settings, 'RASTER_TILESIZE', WEB_MERCATOR_TILESIZE))
    tilescale = tile_scale(tilez)

    # Warp parent tile to child tile in memory.
    return rast.warp({
        'driver': 'MEM',
        'width': tilesize,
        'height': tilesize,
        'scale': [tilescale, -tilescale],
        'origin': [bounds[0], bounds[3]],
    })


def get_raster_tile(layer_id, tilez, tilex, tiley):
    """
    Get the raster from a tile for further processing. If the requested tile
    does not exists in the database, higher level tiles are searched. If a
    higher level tile is found, it is warped to the requested zoom level. This
    ensures that a tile can be requested at any zoom level up to 31 (higher
    zoom levels raise ValueError).
    """
    _check_zoom(int(tilez))
    # Loop through zoom levels to search for a tile
    for zoom in range(tilez, -1, -1):
        # Compute multiplier to find parent raster
        multiplier = 2 ** (tilez - zoom)
        # Fetch tile
        tile = RasterTile.objects.filter(
            tilex=tilex / multiplier,
            tiley=tiley / multiplier,
            tilez=zoom,
            rasterlayer_id=layer_id,
        )

        if tile.exists():
            # Extract raster from tile model
            result = tile[0].rast
            # If the tile is a parent of the original, warp it to the
            # original request tile.
            if zoom < tilez:
                result = _warp_to_tile(result, tilez, tilex, tiley)

            return result


def get_raster_tiles(layer_ids, tilez, tilex, tiley):
    """
    Get the rasters of many layers at one tile, in one database query.

    Returns ``{layer_id: GDALRaster}``. For each layer this is the raster
    ``get_raster_tile(layer_id, tilez, tilex, tiley)`` returns: the stored
    tile at (z, x, y), or else the tile covering it at the highest lower zoom
    level, warped to (z, x, y). Layers without such a tile are left out.
    One difference: when a layer has several tiles at one index, this uses
    the one with the lowest ``rid``, where ``get_raster_tile`` takes whichever
    the database returns first.

    The query selects, per layer, the covering tile with the highest zoom
    level (``DISTINCT ON (rasterlayer_id)``, PostgreSQL only) among the
    ``tilez + 1`` candidate indexes (z, x, y), (z-1, x//2, y//2), ... (0, 0, 0).
    It is built with the ORM, so every value is a query parameter.

    Raises ValueError for a negative index or a zoom level above 31, and
    TypeError when ``layer_ids`` is a string. The number of layers is not
    limited here; every returned tile is decoded, so callers that take ids
    from a request should cap them.
    """
    tilez, tilex, tiley = int(tilez), int(tilex), int(tiley)
    if min(tilez, tilex, tiley) < 0:
        raise ValueError('Tile indexes must not be negative.')
    _check_zoom(tilez)
    if isinstance(layer_ids, (str, bytes)):
        raise TypeError('layer_ids must be an iterable of layer ids, not a string.')
    layer_ids = list(layer_ids)
    if not layer_ids:
        return {}

    tiles = RasterTile.objects.filter(
        _covering_tiles(tilez, tilex, tiley), rasterlayer_id__in=layer_ids,
    ).order_by('rasterlayer_id', '-tilez', 'rid').distinct('rasterlayer_id')

    result = {}
    for tile in tiles:
        rast = tile.rast
        if tile.tilez < tilez:
            rast = _warp_to_tile(rast, tilez, tilex, tiley)
        result[tile.rasterlayer_id] = rast
    return result


def get_raster_pixel_values(layer_ids, xcoord, ycoord, tilez, *, band=0):
    """
    The value of band ``band`` (0-based; PostGIS band ``band + 1``) of many
    layers at one Web Mercator point, in one query (two when the point lies
    on a tile boundary, see below). Pass only layers that have that band: a
    layer without it gets None.

    Returns ``{layer_id: value}`` for every layer that has a tile at the
    point: ``value`` is a float, or None where the pixel is the band's
    nodata value, NaN or infinite. Layers without a tile there are left out.

    A point within a few float ulps of a tile boundary may be placed in one
    tile by ``tile_index_range`` and in its neighbour by PostGIS; for such
    layers the neighbouring tiles at the same zoom level are read in a
    second query, so the value comes from the tile PostGIS places the point
    in (a pixel on either side of the boundary).

    The tile is chosen per layer as ``get_raster_tiles`` chooses it for the
    tile (``tilez``, x, y) holding the point: that tile, or else the covering
    tile at the highest lower zoom level (lowest ``rid`` on ties). The value
    is read in the database (PostGIS ``ST_Value``) from the pixel of that
    tile containing the point, without decoding the tile in Python. Warping a
    lower-zoom tile to ``tilez`` with nearest-neighbour resampling, as
    ``get_raster_tiles`` does, gives that same pixel's value, because pixels
    at higher zoom levels nest inside the pixels below them.

    Nodata is decided as in the tile views: a value equal to the band's
    nodata value. For 32-bit float bands both are compared as float32, as
    numpy compares a float32 tile with the nodata value, and the value is
    returned as the shortest decimal that is the same float32
    (0.30000001192092896 is returned as 0.3).

    Raises ValueError for a point outside the Web Mercator world, a
    non-finite coordinate, a zoom level outside 0-31 or a negative band;
    TypeError when ``layer_ids`` is a string.
    """
    # Any integer, numpy integers included (operator.index), but not a bool
    # or a float (review 1 F9).
    if isinstance(band, (bool, numpy.bool_)):
        raise ValueError('band must be a non-negative integer.')
    try:
        band = operator.index(band)
    except TypeError:
        raise ValueError('band must be a non-negative integer.') from None
    if band < 0:
        raise ValueError('band must be a non-negative integer.')
    tilez = int(tilez)
    if tilez < 0:
        raise ValueError('Zoom levels must not be negative.')
    _check_zoom(tilez)
    xcoord, ycoord = float(xcoord), float(ycoord)
    if not (math.isfinite(xcoord) and math.isfinite(ycoord)
            and abs(xcoord) <= WEB_MERCATOR_TILESHIFT and abs(ycoord) <= WEB_MERCATOR_TILESHIFT):
        raise ValueError('The point is outside the Web Mercator world.')
    if isinstance(layer_ids, (str, bytes)):
        raise TypeError('layer_ids must be an iterable of layer ids, not a string.')
    layer_ids = list(layer_ids)
    if not layer_ids:
        return {}

    # A point in the outer half of a pixel on the world's edge is read at
    # that pixel's centre (the same pixel). PostGIS places a point exactly
    # on a raster's far (east, south) edge inside or outside depending on
    # float rounding of its inverse geotransform: inside at zoom 1, outside
    # at zoom 20 and 31, where such points returned no value.
    inner = WEB_MERCATOR_TILESHIFT - tile_scale(tilez) / 2.0
    xcoord, ycoord = min(max(xcoord, -inner), inner), min(max(ycoord, -inner), inner)

    # The tile holding the point; a point on the world's east or south edge
    # belongs to the last tile.
    last = 2 ** tilez - 1
    tilex, tiley = (min(max(index, 0), last) for index in tile_index_range([xcoord, ycoord, xcoord, ycoord], tilez)[:2])

    # Choose the tile per layer in a subquery, so ST_Value reads one tile per
    # layer, not every candidate tile.
    chosen = RasterTile.objects.filter(
        _covering_tiles(tilez, tilex, tiley), rasterlayer_id__in=layer_ids,
    ).order_by('rasterlayer_id', '-tilez', 'rid').distinct('rasterlayer_id').values('rid')
    fields = ('rasterlayer_id', 'tilez', 'tilex', 'tiley', 'pixel_value', 'pixel_nodata', 'pixel_type')
    result = {}
    outside = {}
    for layer_id, z, x, y, value, nodata, pixel_type in _pixel_rows(RasterTile.objects.filter(rid__in=chosen), band,
                                                                    xcoord, ycoord).values_list(*fields):
        if value is None:
            # With exclude_nodata_value=false, ST_Value is NULL only for a
            # point outside the tile. Python (tile_index_range) and PostGIS
            # can put a point within a few float ulps of a tile boundary on
            # different sides of it (found at zoom levels 12 to 31), so read
            # the neighbouring tiles at the same zoom level.
            outside[layer_id] = (z, x, y)
        result[layer_id] = _pixel_value(value, nodata, pixel_type)

    if outside:
        # Only neighbours whose shared edge is within 1/100 pixel of the point can
        # hold it, and one condition per chosen tile (a per-layer OR plans badly).
        by_tile = {}
        for layer_id, tile in outside.items():
            by_tile.setdefault(tile, []).append(layer_id)
        neighbours = Q()
        for (z, x, y), layers in by_tile.items():
            xmin, ymin, xmax, ymax = tile_bounds(x, y, z)
            tolerance = (xmax - xmin) / 25600.0
            xs = [x] + [x - 1] * (xcoord - xmin <= tolerance) + [x + 1] * (xmax - xcoord <= tolerance)
            ys = [y] + [y - 1] * (ymax - ycoord <= tolerance) + [y + 1] * (ycoord - ymin <= tolerance)
            neighbours |= Q(rasterlayer_id__in=layers, tilez=z, tilex__in=xs, tiley__in=ys) & ~Q(tilex=x, tiley=y)
        retry = _pixel_rows(RasterTile.objects.filter(neighbours), band, xcoord, ycoord).order_by('rasterlayer_id', 'rid')
        for layer_id, _, _, _, value, nodata, pixel_type in retry.values_list(*fields):
            if value is not None and outside.pop(layer_id, None) is not None:
                result[layer_id] = _pixel_value(value, nodata, pixel_type)
    return result


def _pixel_rows(tiles, band, xcoord, ycoord):
    """``tiles`` annotated with the band 0 value at the point, its nodata value and pixel type."""
    point = Func(
        Func(Value(xcoord), Value(ycoord), function='ST_MakePoint'),
        Value(WEB_MERCATOR_SRID), function='ST_SetSRID', output_field=GeometryField(srid=WEB_MERCATOR_SRID),
    )
    return tiles.annotate(
        # exclude_nodata_value=false: the raw value, NULL only outside the
        # tile; nodata is decided by _pixel_value.
        pixel_value=Func(F('rast'), Value(band + 1), point, Value(False), function='ST_Value', output_field=FloatField()),
        pixel_nodata=Func(F('rast'), Value(band + 1), function='ST_BandNoDataValue', output_field=FloatField()),
        pixel_type=Func(F('rast'), Value(band + 1), function='ST_BandPixelType', output_field=CharField()),
    )


def _pixel_value(value, nodata, pixel_type):
    if value is None or not math.isfinite(value):
        return None
    if pixel_type == '32BF':
        with numpy.errstate(over='ignore'):
            single = numpy.float32(value)
            if nodata is not None and single == numpy.float32(nodata):
                return None
        return float(str(single))
    if nodata is not None and value == nodata:
        return None
    return value
