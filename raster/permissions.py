"""
Access control for the views in ``raster.urls``: every request is refused
(403) unless the project names permission classes for the view's
capability.

=============  ===========================================  ==========================================
Capability     Setting                                      Views
=============  ===========================================  ==========================================
``tiles``      ``RASTER_TILE_PERMISSION_CLASSES``           ``tiles/``, ``algebra/``,
                                                            ``timeseries/tiles/``, ``timeseries/rgb/``
                                                            as PNG or JPEG
``export``     ``RASTER_EXPORT_PERMISSION_CLASSES``         ``export``, and every ``.tif`` (raw data)
                                                            of the four tile urls above
``json_data``  ``RASTER_JSON_DATA_PERMISSION_CLASSES``      ``pixel/``, ``timeseries/pixel/``
``discovery``  ``RASTER_DISCOVERY_PERMISSION_CLASSES``      ``timeseries/dates/``
``legends``    ``RASTER_LEGEND_PERMISSION_CLASSES``         ``legend``, ``legend/<id>``
=============  ===========================================  ==========================================

The design follows django-raster-timeseries' ``raster_timeseries.permissions``
(same capability names, ``RASTER_TIMESERIES_*`` there):

* Each setting is a list of permission classes, as dotted paths (or the
  classes themselves), with one method, as in Django REST Framework::

      class MyPermission:
          def has_permission(self, request, view) -> bool: ...

  Every listed class must allow the request. ``request`` is Django's
  HttpRequest, not DRF's Request: a DRF class works only if it reads
  what an HttpRequest has (``request.user``, ``request.META``,
  ``request.method``), not ``request.auth`` or ``request.query_params``.
* A setting that is missing, None or empty refuses every request: name
  ``raster.permissions.AllowAny`` to make a capability public. (DRF treats
  an empty list as "allow"; here it does not, so a project that mounts
  ``raster.urls`` without thinking about access serves nothing.) The
  first refusal per capability and process logs a WARNING naming the
  setting, and the system check ``raster.W001`` lists every unset one.
* A refusal is ``403 {"detail": "Authentication credentials were not
  provided."}`` (JSON), the body django-nginx's views send, on every view.
"""
import logging

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import JsonResponse
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

CAPABILITY_SETTINGS = {
    'tiles': 'RASTER_TILE_PERMISSION_CLASSES',
    'json_data': 'RASTER_JSON_DATA_PERMISSION_CLASSES',
    'legends': 'RASTER_LEGEND_PERMISSION_CLASSES',
    'export': 'RASTER_EXPORT_PERMISSION_CLASSES',
    'discovery': 'RASTER_DISCOVERY_PERMISSION_CLASSES',
}

#: django-nginx's 403 body (and django-raster-timeseries'), for every refusal.
FORBIDDEN_DETAIL = 'Authentication credentials were not provided.'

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


def forbidden_response():
    """The 403 every view in raster.urls sends when a request is refused."""
    return JsonResponse({'detail': FORBIDDEN_DETAIL}, status=403)


def unconfigured_capabilities():
    """Capabilities whose setting is missing, None or empty (every request refused)."""
    return [capability for capability, name in CAPABILITY_SETTINGS.items() if not getattr(settings, name, None)]


def permission_classes(capability):
    """
    The classes named in the capability's setting; an empty list when it is
    missing, None or empty. ImproperlyConfigured for a string instead of a
    list, or a path that cannot be imported (raised on every request until
    the setting is fixed).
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
        try:
            cls = import_string(path) if isinstance(path, str) else path
        except ImportError as exc:
            raise ImproperlyConfigured('{} names {!r}, which cannot be imported: {}'.format(name, path, exc)) from exc
        # callable, not a class check: DRF's composed permissions
        # (IsAuthenticated | IsAdminUser) are callable instances. An entry such
        # as True or an instance was a TypeError on every request (review 3 R4-d).
        if not callable(cls):
            raise ImproperlyConfigured('{} names {!r}, which is not a permission class.'.format(name, path))
        classes.append(cls)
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
    ``capability`` attribute) before dispatching; a refused request gets
    ``forbidden_response()``.
    """
    capability = None

    def get_capability(self):
        return self.capability

    def dispatch(self, request, *args, **kwargs):
        if not has_permission(self.get_capability(), request, self):
            return forbidden_response()
        return super().dispatch(request, *args, **kwargs)
