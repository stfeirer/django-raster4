"""
Access to the views in raster.urls: refused (403) unless the project names
permission classes for the view's capability (raster.permissions).

Same design as django-raster-timeseries' permissions: the refusal body is
django-nginx's ``{"detail": "Authentication credentials were not
provided."}``, ``discovery`` covers the dates endpoint, and an unset
capability is reported by a system check.
"""
import json
import threading
import types

from django.contrib.auth import get_user_model
from django.core.checks import ERROR, run_checks
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import include, path, reverse
from raster.checks import _serves_raster_views
from raster.permissions import AllowAny, has_permission
from raster.views import AlgebraView

ALLOW = 'raster.permissions.AllowAny'
AUTHENTICATED = 'raster.permissions.IsAuthenticated'
STAFF = 'raster.permissions.IsAdminUser'
SETTINGS = {
    'tiles': 'RASTER_TILE_PERMISSION_CLASSES',
    'json_data': 'RASTER_JSON_DATA_PERMISSION_CLASSES',
    'legends': 'RASTER_LEGEND_PERMISSION_CLASSES',
    'export': 'RASTER_EXPORT_PERMISSION_CLASSES',
    'discovery': 'RASTER_DISCOVERY_PERMISSION_CLASSES',
}
UNSET = {name: None for name in SETTINGS.values()}
ALL_ALLOWED = {name: [ALLOW] for name in SETTINGS.values()}
REFUSED_BODY = {'detail': 'Authentication credentials were not provided.'}

# Every route in raster.urls: (url name, kwargs, capability, status once
# allowed). Requests carry '?date=bad'; the permission check comes first.
# Raw GeoTIFF (.tif) responses need 'export' (user decision, review 1 F2).
ROUTES = [
    ('tms', {'layer': '1', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', 200),        # no tile: empty image
    ('tms', {'layer': '1', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'jpg'}, 'tiles', 200),
    ('tms', {'layer': '1', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'tif'}, 'export', 200),
    ('tms', {'layer': 'name.tif', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', 404),
    ('algebra', {'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', 400),                   # no layers
    ('algebra', {'z': 1, 'x': 0, 'y': 0, 'frmt': 'tif'}, 'export', 400),
    ('pixel', {'xcoord': '1', 'ycoord': '2'}, 'json_data', 400),
    ('legend', {}, 'legends', 404),
    ('legend-detail', {'legend_id': '1'}, 'legends', 404),
    ('export', {}, 'export', 400),
    ('timeseries-tiles', {'datavar': 'v', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', 400),   # bad date
    ('timeseries-tiles', {'datavar': 'v', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'tif'}, 'export', 400),
    ('timeseries-rgb', {'datavar': 'v', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'png'}, 'tiles', 400),
    ('timeseries-rgb', {'datavar': 'v', 'z': 1, 'x': 0, 'y': 0, 'frmt': 'tif'}, 'export', 400),
    ('timeseries-dates', {'datavar': 'v'}, 'discovery', 200),                              # date not a parameter
    ('timeseries-pixel', {'datavar': 'v', 'xcoord': '1', 'ycoord': '2'}, 'json_data', 400),
]


def url_of(name, kwargs):
    return reverse(name, kwargs=kwargs) + '?date=bad'


class DenyByDefaultTests(SimpleTestCase):
    """SimpleTestCase: a refused request must not reach the database."""

    def assertRefused(self, response):
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(json.loads(response.content), REFUSED_BODY)

    def test_every_route_is_refused_without_settings(self):
        for value in (None, [], ()):
            with self.settings(**{name: value for name in SETTINGS.values()}):
                for name, kwargs, _, _ in ROUTES:
                    with self.subTest(route=name, kwargs=kwargs, value=value):
                        self.assertRefused(self.client.get(url_of(name, kwargs)))

    def test_every_method_is_refused(self):
        # Review 1 G1: HEAD, OPTIONS and POST are refused like GET.
        with self.settings(**UNSET):
            for name, kwargs, _, _ in ROUTES:
                for method in ('head', 'options', 'post'):
                    with self.subTest(route=name, kwargs=kwargs, method=method):
                        response = getattr(self.client, method)(reverse(name, kwargs=kwargs))
                        self.assertEqual(response.status_code, 403)

    def test_settings_absent_altogether(self):
        from django.conf import settings
        with self.settings():
            # Inside an override, del hides the setting until it ends.
            for name in SETTINGS.values():
                if hasattr(settings, name):
                    delattr(settings, name)
                self.assertFalse(hasattr(settings, name))
            for name, kwargs, _, _ in ROUTES:
                with self.subTest(route=name, kwargs=kwargs):
                    self.assertRefused(self.client.get(url_of(name, kwargs)))

    def test_each_capability_has_its_own_setting(self):
        for capability, setting in SETTINGS.items():
            with self.settings(**dict(UNSET, **{setting: [ALLOW]})):
                for name, kwargs, needed, _ in ROUTES:
                    if needed == capability:
                        continue
                    with self.subTest(allowed=capability, route=name, kwargs=kwargs):
                        self.assertRefused(self.client.get(url_of(name, kwargs)))

    def test_bad_settings(self):
        for value in ('raster.permissions.AllowAny', ['no.such.Class'], 'x'):
            with self.subTest(value=value), self.settings(RASTER_TILE_PERMISSION_CLASSES=value):
                with self.assertRaises(ImproperlyConfigured):
                    self.client.get(reverse('timeseries-tiles', kwargs=ROUTES[10][1]))

    def test_tests_settings_allow_everything(self):
        # The suite's settings name AllowAny for every capability, so the
        # other test modules exercise the views themselves.
        from django.conf import settings
        for name in SETTINGS.values():
            self.assertEqual(getattr(settings, name), [ALLOW])


@override_settings(**ALL_ALLOWED)
class AllowedTests(TestCase):

    def setUp(self):
        self.user = get_user_model().objects.create_user('u', password='p')

    def test_allowed_requests_reach_the_view(self):
        # Allowed: each view gives its own answer to these requests.
        for name, kwargs, capability, status in ROUTES:
            with self.subTest(route=name, kwargs=kwargs):
                with self.settings(**dict(UNSET, **{SETTINGS[capability]: [ALLOW]})):
                    self.assertEqual(self.client.get(url_of(name, kwargs)).status_code, status)

    def test_tif_needs_export_not_tiles(self):
        # Review 1 P2: with 'tiles' only, a picture is served but raw data is not.
        with self.settings(**dict(UNSET, RASTER_TILE_PERMISSION_CLASSES=[ALLOW])):
            kwargs = {'layer': '1', 'z': 1, 'x': 0, 'y': 0}
            self.assertEqual(self.client.get(reverse('tms', kwargs=dict(kwargs, frmt='png'))).status_code, 200)
            self.assertEqual(self.client.get(reverse('tms', kwargs=dict(kwargs, frmt='tif'))).status_code, 403)

    def test_dates_need_discovery_not_json_data(self):
        url = reverse('timeseries-dates', kwargs={'datavar': 'v'})
        with self.settings(**dict(UNSET, RASTER_JSON_DATA_PERMISSION_CLASSES=[ALLOW])):
            self.assertEqual(self.client.get(url).status_code, 403)
        with self.settings(**dict(UNSET, RASTER_DISCOVERY_PERMISSION_CLASSES=[ALLOW])):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_classes_are_combined_with_and(self):
        url = reverse('timeseries-dates', kwargs={'datavar': 'v'})
        with self.settings(RASTER_DISCOVERY_PERMISSION_CLASSES=[AUTHENTICATED]):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.user)
            self.assertEqual(self.client.get(url).status_code, 200)
        with self.settings(RASTER_DISCOVERY_PERMISSION_CLASSES=[AUTHENTICATED, STAFF]):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.user.is_staff = True
            self.user.save()
            self.assertEqual(self.client.get(url).status_code, 200)

    @override_settings(RASTER_DISCOVERY_PERMISSION_CLASSES=['tests.test_permissions.ViewRecorder'],
                       RASTER_JSON_DATA_PERMISSION_CLASSES=['tests.test_permissions.ViewRecorder'])
    def test_classes_get_the_request_and_the_view(self):
        ViewRecorder.seen = []
        self.client.get(reverse('timeseries-dates', kwargs={'datavar': 'v'}))
        self.client.get(reverse('pixel', kwargs={'xcoord': '1', 'ycoord': '2'}))
        self.assertEqual([type(view).__name__ for _, view in ViewRecorder.seen],
                         ['TimeSeriesDatesView', 'AlgebraView'])
        self.assertTrue(all(request.method == 'GET' for request, _ in ViewRecorder.seen))


class SystemCheckTests(SimpleTestCase):

    def warnings(self):
        return [message for message in run_checks() if message.id == 'raster.W001']

    def test_unset_capabilities_are_reported(self):
        with self.settings(**dict(ALL_ALLOWED, RASTER_EXPORT_PERMISSION_CLASSES=None,
                                  RASTER_DISCOVERY_PERMISSION_CLASSES=[])):
            found = self.warnings()
        self.assertEqual(len(found), 1)
        self.assertIn('RASTER_EXPORT_PERMISSION_CLASSES', found[0].msg)
        self.assertIn('RASTER_DISCOVERY_PERMISSION_CLASSES', found[0].msg)
        self.assertNotIn('RASTER_TILE_PERMISSION_CLASSES', found[0].msg)

    def test_nothing_reported_when_all_are_set(self):
        with self.settings(**ALL_ALLOWED):
            self.assertEqual(self.warnings(), [])

    def raster_ids(self):
        return sorted(message.id for message in run_checks() if message.id.startswith('raster.'))

    def test_bad_settings_are_errors(self):
        # Review 2 N3: a string instead of a list, or a class that cannot be
        # imported, raised ImproperlyConfigured only on requests; W001 did
        # not see it. Now raster.E001 (an Error) names the setting.
        for value in ('raster.permissions.AllowAny', ['no.such.Class'], ['raster.permissions.NoSuchClass'],
                      # Review 3 R4-d: not classes (TypeError on every request, unseen by the check).
                      [True], ['raster.permissions.FORBIDDEN_DETAIL'], [AllowAny()]):
            with self.subTest(value=value), self.settings(**dict(ALL_ALLOWED, RASTER_TILE_PERMISSION_CLASSES=value)):
                errors = [message for message in run_checks() if message.id == 'raster.E001']
                self.assertEqual(self.raster_ids(), ['raster.E001'])
                self.assertEqual(errors[0].level, ERROR)
                self.assertIn('RASTER_TILE_PERMISSION_CLASSES', errors[0].msg)

    def test_quiet_when_raster_urls_are_not_mounted(self):
        # User decision (review 2 N4): a project that installs raster but
        # does not mount its urls (django-nginx) gets neither W001 nor E001.
        from tests.testproj import urlconfs
        unset_and_bad = dict(UNSET, RASTER_TILE_PERMISSION_CLASSES='raster.permissions.AllowAny')
        cases = [
            ('raster.urls as ROOT_URLCONF', 'raster.urls', ['raster.E001', 'raster.W001']),
            # Review 3 R4-c: E001 (a broken setting) is reported whether or not the
            # urls are mounted; only W001 (unset settings) depends on it.
            ('not mounted', urlconfs.not_mounted, ['raster.E001']),
            ('under a namespace', urlconfs.namespaced, ['raster.E001', 'raster.W001']),
            ('nested includes', urlconfs.nested, ['raster.E001', 'raster.W001']),
            ('one raster view on its own', urlconfs.view_only, ['raster.E001', 'raster.W001']),
        ]
        for name, urlconf, expected in cases:
            with self.subTest(name), self.settings(ROOT_URLCONF=urlconf, **unset_and_bad):
                self.assertEqual(self.raster_ids(), expected)
        # Unset settings alone: W001, and only where the urls are mounted.
        for urlconf, expected in (('raster.urls', ['raster.W001']), (urlconfs.not_mounted, [])):
            with self.subTest(urlconf=str(urlconf)), self.settings(ROOT_URLCONF=urlconf, **UNSET):
                self.assertEqual(self.raster_ids(), expected)

    def test_a_callable_that_is_not_a_class_is_accepted(self):
        # R4-d checks callable(), not isinstance(type): DRF's composed
        # permissions (IsAuthenticated | IsAdminUser) are callable instances.
        with self.settings(**dict(ALL_ALLOWED, RASTER_TILE_PERMISSION_CLASSES=[allow_factory])):
            self.assertEqual(self.raster_ids(), [])
            self.assertTrue(has_permission('tiles', RequestFactory().get('/'), None))

    def test_url_walk_ends_on_a_self_including_urlconf(self):
        # Review 3 R4-e: the walk had no visited set and looped forever.
        looping = types.ModuleType('tests_self_including')
        looping.urlpatterns = [path('loop/', include(looping))]
        result = []
        thread = threading.Thread(target=lambda: result.append(_serves_raster_views(looping.urlpatterns)),
                                  daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), 'the walk is still running after 5 s')
        self.assertEqual(result, [False])

    def test_a_project_view_calling_a_raster_view_is_not_seen_but_e001_still_is(self):
        # Review 3 R4-c (diagnostic): a project function that calls
        # AlgebraView.as_view() itself is not found by the url walk, so W001
        # is quiet there; a broken setting is still an E001.

        def wrapped(request, **kwargs):
            return AlgebraView.as_view()(request, **kwargs)

        urlconf = types.ModuleType('tests_wrapped')
        urlconf.urlpatterns = [path('t/<layer>/<int:z>/<int:x>/<int:y>.<frmt>', wrapped)]
        with self.settings(ROOT_URLCONF=urlconf, **dict(UNSET, RASTER_TILE_PERMISSION_CLASSES='x')):
            self.assertEqual(self.raster_ids(), ['raster.E001'])


def allow_factory():
    """A callable that is not a class, returning a permission object."""
    return AllowAny()


class ViewRecorder:
    seen = []

    def has_permission(self, request, view):
        ViewRecorder.seen.append((request, view))
        return True
