"""
URL configurations for the system check tests (tests/test_permissions.py):
raster.urls not mounted, mounted under a namespace, nested, or one raster
view mounted on its own. Each is a small module object, used directly as
ROOT_URLCONF (Django accepts a module there as well as a dotted path).
"""
import types

from django.http import HttpResponse
from django.urls import include, path
from raster.views import LegendView


def _module(name, patterns):
    module = types.ModuleType('tests.testproj.urlconfs.' + name)
    module.urlpatterns = patterns
    return module


def _other(request):
    return HttpResponse('other')


#: The project has its own urls only (django-nginx's case).
not_mounted = _module('not_mounted', [path('other/', _other)])

#: raster.urls under an application namespace and an instance namespace.
namespaced = _module('namespaced', [
    path('other/', _other),
    path('maps/raster/', include(('raster.urls', 'raster'), namespace='maps-raster')),
])

#: raster.urls two includes deep.
nested = _module('nested', [
    path('api/', include([path('v1/', include('raster.urls'))])),
])

#: One of raster's views mounted directly, without raster.urls.
view_only = _module('view_only', [path('legends/<legend_id>', LegendView.as_view())])
