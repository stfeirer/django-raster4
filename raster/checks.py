"""
System checks for django-raster (``manage.py check``).

raster.E001  A capability's ``RASTER_*_PERMISSION_CLASSES`` setting is a
             string instead of a list, names a class that cannot be
             imported, or holds an entry that is not callable: every request
             to its views fails (ImproperlyConfigured). Always reported: a
             broken setting is a mistake wherever the views are served
             (review 3 R4-c).
raster.W001  A capability's ``RASTER_*_PERMISSION_CLASSES`` setting is not set:
             every request to its views in ``raster.urls`` is refused with 403
             (see raster.permissions). Like django-raster-timeseries'
             ``raster_timeseries.W002``. Reported only when the project serves
             raster's views: when a url pattern anywhere in ROOT_URLCONF
             (through any include, namespaced or not) is one of them. A project
             that installs ``raster`` without mounting its urls (e.g. only for
             the models and the parser) does not get it (user decision, review
             2 N4). A project view that calls a raster view itself is not
             found by that walk, nor are per-request urlconfs.
"""
from django.core.checks import Error, Warning, register
from django.core.exceptions import ImproperlyConfigured


def _serves_raster_views(patterns):
    """True if a pattern in ``patterns``, or in any include below them, is a raster view."""
    from django.urls import URLPattern, URLResolver
    from raster.permissions import RasterPermissionMixin

    stack, seen = list(patterns), set()
    while stack:
        pattern = stack.pop()
        if isinstance(pattern, URLResolver):
            # Each urlconf once: a urlconf that includes itself looped forever
            # (review 3 R4-e).
            key = pattern.urlconf_name if isinstance(pattern.urlconf_name, str) else id(pattern.urlconf_name)
            if key in seen:
                continue
            seen.add(key)
            stack.extend(pattern.url_patterns)
        elif isinstance(pattern, URLPattern):
            # as_view() sets view_class; functools.wraps keeps it on decorated views.
            view_class = getattr(pattern.callback, 'view_class', None)
            if isinstance(view_class, type) and issubclass(view_class, RasterPermissionMixin):
                return True
    return False


def raster_views_are_served():
    """
    True if ROOT_URLCONF serves any of raster's views (raster.urls mounted,
    under any prefix or namespace, or a raster view mounted on its own).
    True as well when the url configuration cannot be read: then Django's
    own checks report that, and these checks should not go quiet.
    """
    from django.urls import get_resolver
    try:
        return _serves_raster_views(get_resolver().url_patterns)
    except Exception:
        return True


@register()
def check_permission_settings(app_configs, **kwargs):
    from raster.permissions import CAPABILITY_SETTINGS, permission_classes, unconfigured_capabilities

    messages = []
    for capability in CAPABILITY_SETTINGS:
        try:
            permission_classes(capability)
        except ImproperlyConfigured as exc:
            messages.append(Error(
                str(exc),
                hint="Each RASTER_*_PERMISSION_CLASSES setting is a list of dotted paths to importable classes, "
                     "e.g. ['raster.permissions.AllowAny'] (see raster.permissions).",
                id='raster.E001',
            ))
    missing = unconfigured_capabilities()
    if missing and raster_views_are_served():
        names = ', '.join(CAPABILITY_SETTINGS[capability] for capability in missing)
        messages.append(Warning(
            '{} not set: every request to those raster views is refused with 403 (capabilities: {}).'.format(
                names, ', '.join(missing)),
            hint="List the project's permission classes, or ['raster.permissions.AllowAny'] to open a "
                 "capability to everyone (see raster.permissions).",
            id='raster.W001',
        ))
    return messages
