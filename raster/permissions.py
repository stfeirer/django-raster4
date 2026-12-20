"""
Access control for the views in ``raster.urls``: every request is refused
(403) unless the project names permission classes for the view's
capability.

=============  ===========================================  ==========================================
Capability     Setting                                      Views
=============  ===========================================  ==========================================
``tiles``      ``RASTER_TILE_PERMISSION_CLASSES``           ``tiles/``, ``algebra/``,
                                                            ``timeseries/tiles/``, ``timeseries/rgb/``
``json_data``  ``RASTER_JSON_DATA_PERMISSION_CLASSES``      ``pixel/``, ``timeseries/pixel/``,
                                                            ``timeseries/dates/``
``legends``    ``RASTER_LEGEND_PERMISSION_CLASSES``         ``legend``, ``legend/<id>``
``export``     ``RASTER_EXPORT_PERMISSION_CLASSES``         ``export``
=============  ===========================================  ==========================================

Each setting is a list of permission classes, as dotted paths (or the
classes themselves). A class needs one method, as in Django REST
Framework, so DRF's own classes work too::

    class MyPermission:
        def has_permission(self, request, view) -> bool: ...

Every listed class must allow the request. A setting that is missing, None
or empty refuses every request: name ``raster.permissions.AllowAny`` to
make a capability public. (DRF treats an empty list as "allow"; here it
does not, so a project that mounts ``raster.urls`` without thinking about
access serves nothing.) The capability names match django-raster-timeseries'
``RASTER_TIMESERIES_*_PERMISSION_CLASSES``.
"""
import logging

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import JsonResponse
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

CAPABILITY_SETTINGS = {
    'tiles': 'RASTER_TILE_PERMISSION_CLASSES',
    'json_data': 'RASTER_JSON_DATA_PERMISSION_CLASSES',
    'legends': 'RASTER_LEGEND_PERMISSION_CLASSES',
    'export': 'RASTER_EXPORT_PERMISSION_CLASSES',
}

DENIED_MESSAGE = 'Permission denied.'

# Capabilities whose missing setting has been logged (once per process).
_warned = set()


class AllowAny:
    """Allows every request."""

    def has_permission(self, request, view):
        return True


class IsAuthenticated:
    """Allows logged-in users (``request.user.is_authenticated``)."""

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(user is not None and user.is_authenticated)


class IsAdminUser:
    """Allows staff users (``request.user.is_staff``), as DRF's IsAdminUser."""

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(user is not None and user.is_staff)


def permission_classes(capability):
    """
    The classes named in the capability's setting; an empty list when it is
    missing, None or empty. ImproperlyConfigured for a string instead of a
    list, or a path that cannot be imported.
    """
    name = CAPABILITY_SETTINGS[capability]
    value = getattr(settings, name, None)
    if not value:
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ImproperlyConfigured('{} must be a list of permission classes (dotted paths), got {!r}.'.format(
            name, value))
    classes = []
    for path in value:
        if not isinstance(path, str):
            classes.append(path)
            continue
        try:
            classes.append(import_string(path))
        except ImportError as exc:
            raise ImproperlyConfigured('{} names {!r}, which cannot be imported: {}'.format(name, path, exc)) from exc
    return classes


def has_permission(capability, request, view):
    """True if every class of the capability's setting allows the request; False if none is set."""
    classes = permission_classes(capability)
    if not classes:
        if capability not in _warned:
            _warned.add(capability)
            logger.warning('%s is not set: the raster views for %r refuse every request (403).',
                           CAPABILITY_SETTINGS[capability], capability)
        return False
    return all(cls().has_permission(request, view) for cls in classes)


class RasterPermissionMixin:
    """
    Checks the view's capability (``get_capability()``, by default the
    ``capability`` attribute) before dispatching. A refused request gets
    403: ``{"error": "Permission denied."}`` when ``json_errors`` is set (the
    time-series views), else Django's PermissionDenied page.
    """
    capability = None
    json_errors = False

    def get_capability(self):
        return self.capability

    def dispatch(self, request, *args, **kwargs):
        if not has_permission(self.get_capability(), request, self):
            if self.json_errors:
                return JsonResponse({'error': DENIED_MESSAGE}, status=403)
            raise PermissionDenied(DENIED_MESSAGE)
        return super().dispatch(request, *args, **kwargs)
