from django.core.exceptions import SuspiciousOperation


class RasterException(SuspiciousOperation):
    """Something raster related went wrong."""


class RasterAlgebraException(SuspiciousOperation):
    """Raster Algebra Evaluation Failed."""


class RasterAggregationException(Exception):
    pass


class RasterRequestError(Exception):
    """
    A request parameter is invalid: answered with a plain 400 (text, or JSON
    in the time-series views). Unlike RasterException, not a
    SuspiciousOperation, which Django logs at ERROR on django.security.*
    with the request (and mails to ADMINS, query string included).
    """
