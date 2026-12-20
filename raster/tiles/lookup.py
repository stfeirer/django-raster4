from django.conf import settings
from django.db.models import Q
from raster.models import RasterTile
from raster.tiles.const import WEB_MERCATOR_TILESIZE
from raster.tiles.utils import tile_bounds, tile_scale

# Tile indexes above this zoom level do not fit the integer tile columns.
MAX_LOOKUP_ZOOM = 31


def _check_zoom(tilez):
    if tilez > MAX_LOOKUP_ZOOM:
        raise ValueError('Zoom levels above {} are not supported.'.format(MAX_LOOKUP_ZOOM))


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

    covering = Q()
    for zoom in range(tilez, -1, -1):
        shift = tilez - zoom
        covering |= Q(tilez=zoom, tilex=tilex >> shift, tiley=tiley >> shift)

    tiles = RasterTile.objects.filter(
        covering, rasterlayer_id__in=layer_ids,
    ).order_by('rasterlayer_id', '-tilez', 'rid').distinct('rasterlayer_id')

    result = {}
    for tile in tiles:
        rast = tile.rast
        if tile.tilez < tilez:
            rast = _warp_to_tile(rast, tilez, tilex, tiley)
        result[tile.rasterlayer_id] = rast
    return result
