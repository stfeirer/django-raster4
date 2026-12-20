"""
System checks for django-raster (``manage.py check``).

raster.W001  A capability's ``RASTER_*_PERMISSION_CLASSES`` setting is not set:
             every request to its views in ``raster.urls`` is refused with 403
             (see raster.permissions). Like django-raster-timeseries'
             ``raster_timeseries.W002``. A project that does not mount
             ``raster.urls`` can silence it with
             ``SILENCED_SYSTEM_CHECKS = ['raster.W001']``.
"""
from django.core.checks import Warning, register


@register()
def check_permission_settings(app_configs, **kwargs):
    from raster.permissions import CAPABILITY_SETTINGS, unconfigured_capabilities

    missing = unconfigured_capabilities()
    if not missing:
        return []
    names = ', '.join(CAPABILITY_SETTINGS[capability] for capability in missing)
    return [
        Warning(
            '{} not set: every request to those raster views is refused with 403 (capabilities: {}).'.format(
                names, ', '.join(missing)),
            hint="List the project's permission classes, or ['raster.permissions.AllowAny'] to open a "
                 "capability to everyone (see raster.permissions). A project that does not mount raster.urls "
                 "can add 'raster.W001' to SILENCED_SYSTEM_CHECKS.",
            id='raster.W001',
        )
    ]
