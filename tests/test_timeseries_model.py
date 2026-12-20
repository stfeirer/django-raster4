"""
raster.models.TimeSeriesRasterLayerMixin.

The contract: django-nginx's ``RasterApp.CustomRasterLayer`` can be rebased
onto the mixin, keeping its own ``class Meta``, without a migration. Checked
the way ``makemigrations --check`` checks it: the migration autodetector
compares the state django-nginx's migrations 0001-0005 build (their
operations are copied below, verbatim) with a model built from the mixin.
"""
import os
import shutil
import tempfile
from datetime import date

import django.db.models.deletion
from django.apps import apps as global_apps
from django.core.files import File
from django.core.management import call_command
from django.db import connection, migrations, models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.questioner import MigrationQuestioner
from django.db.migrations.state import ModelState, ProjectState
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import isolate_apps, override_settings
from raster.models import RasterLayer, RasterLayerParseStatus, TimeSeriesRasterLayerMixin
from tests.nginxapp.models import CopiesLayer
from tests.tsapp.models import MixinLayer

TS_FIELDS = ('date', 'datavar', 'dataarea', 'fc_day')


def django_nginx_operations():
    """
    The operations of django-nginx's RasterApp migrations 0001-0005
    (repository at 76e3494), in order. 0005 only runs SQL on
    raster_rastertile and changes no model state.
    """
    return [
        # 0001_initial
        migrations.CreateModel(
            name='CustomRasterLayer',
            fields=[
                ('rasterlayer_ptr', models.OneToOneField(auto_created=True, on_delete=django.db.models.deletion.CASCADE, parent_link=True, primary_key=True, serialize=False, to='raster.rasterlayer')),
                ('date', models.DateField(blank=True, help_text='Date associated with the raster layer', null=True)),
                ('datavar', models.CharField(blank=True, max_length=255, null=True)),
                ('dataarea', models.CharField(blank=True, max_length=255, null=True)),
            ],
            bases=('raster.rasterlayer',),
        ),
        # 0002_alter_customrasterlayer_table
        migrations.AlterModelTable(
            name='customrasterlayer',
            table='RastersApp_customrasterlayer',
        ),
        # 0003_alter_customrasterlayer_table
        migrations.AlterModelTable(
            name='customrasterlayer',
            table='rastersapp_customrasterlayer',
        ),
        # 0004_customrasterlayer_fc_day
        migrations.AddField(
            model_name='customrasterlayer',
            name='fc_day',
            field=models.PositiveSmallIntegerField(blank=True, help_text="Forecast lead day (days after the issue date in 'date'); empty for observed data", null=True),
        ),
        migrations.AddIndex(
            model_name='customrasterlayer',
            index=models.Index(fields=['datavar', 'date', 'fc_day'], name='customraster_var_date_fcday'),
        ),
        # 0005_drop_duplicate_tile_gist_index
        migrations.RunSQL(
            sql="DROP INDEX IF EXISTS raster_rastertile_rast_st_convexhull_idx;",
            reverse_sql=(
                "CREATE INDEX IF NOT EXISTS raster_rastertile_rast_st_convexhull_idx "
                "ON raster_rastertile USING gist (ST_ConvexHull(rast));"
            ),
        ),
    ]


def django_nginx_migrated_state():
    state = ProjectState.from_apps(global_apps)
    for operation in django_nginx_operations():
        operation.state_forwards('RasterApp', state)
    return state


def changes_against_django_nginx(model):
    """What makemigrations would write for RasterApp if its model were ``model``."""
    to_state = ProjectState.from_apps(global_apps)
    to_state.add_model(ModelState.from_model(model))
    # specified_apps: RasterApp is not installed here, and without it the
    # questioner would drop every change for it (no migration graph for it).
    questioner = MigrationQuestioner(specified_apps={'RasterApp'})
    autodetector = MigrationAutodetector(django_nginx_migrated_state(), to_state, questioner)
    return autodetector.changes(graph=MigrationGraph())


class DjangoNginxContractTests(SimpleTestCase):

    @isolate_apps('tests.tsapp')
    def test_rebasing_custom_rasterlayer_on_the_mixin_needs_no_migration(self):
        class CustomRasterLayer(TimeSeriesRasterLayerMixin, RasterLayer):
            class Meta:
                app_label = 'RasterApp'
                db_table = 'rastersapp_customrasterlayer'
                indexes = [
                    models.Index(fields=['datavar', 'date', 'fc_day'], name='customraster_var_date_fcday'),
                ]

        self.assertEqual(changes_against_django_nginx(CustomRasterLayer), {})

    @isolate_apps('tests.tsapp')
    def test_the_check_detects_a_field_difference(self):
        # Control: the same model with one field changed is reported.
        class CustomRasterLayer(TimeSeriesRasterLayerMixin, RasterLayer):
            dataarea = models.CharField(max_length=100, null=True, blank=True)

            class Meta:
                app_label = 'RasterApp'
                db_table = 'rastersapp_customrasterlayer'
                indexes = [
                    models.Index(fields=['datavar', 'date', 'fc_day'], name='customraster_var_date_fcday'),
                ]

        changes = changes_against_django_nginx(CustomRasterLayer)
        operations = [op for migration in changes.get('RasterApp', []) for op in migration.operations]
        self.assertEqual([(type(op).__name__, op.name) for op in operations], [('AlterField', 'dataarea')])

    @isolate_apps('tests.tsapp')
    def test_the_check_detects_a_dropped_meta(self):
        # Control: without its own Meta the model gets the mixin's default
        # table name and index, which is a migration. django-nginx must keep
        # its Meta when it switches.
        class CustomRasterLayer(TimeSeriesRasterLayerMixin, RasterLayer):
            class Meta(TimeSeriesRasterLayerMixin.Meta):
                app_label = 'RasterApp'

        self.assertNotEqual(changes_against_django_nginx(CustomRasterLayer), {})

    def test_fields_match_the_verbatim_copy(self):
        # tests.nginxapp.CopiesLayer is django-nginx's model copied verbatim.
        for name in TS_FIELDS:
            with self.subTest(field=name):
                self.assertEqual(
                    MixinLayer._meta.get_field(name).deconstruct()[1:],
                    CopiesLayer._meta.get_field(name).deconstruct()[1:],
                )

    def test_default_index_columns(self):
        self.assertEqual([index.fields for index in MixinLayer._meta.indexes], [['datavar', 'date', 'fc_day']])
        self.assertEqual([index.fields for index in CopiesLayer._meta.indexes], [['datavar', 'date', 'fc_day']])

    def test_mixin_creates_no_table_and_raster_layer_gets_no_field(self):
        self.assertTrue(TimeSeriesRasterLayerMixin._meta.abstract)
        raster_fields = {field.name for field in RasterLayer._meta.get_fields()}
        for name in TS_FIELDS:
            self.assertNotIn(name, raster_fields)

    def test_valid_date(self):
        self.assertEqual(MixinLayer(date=date(2026, 10, 5), fc_day=3).valid_date, date(2026, 10, 8))
        self.assertEqual(MixinLayer(date=date(2026, 10, 5), fc_day=0).valid_date, date(2026, 10, 5))
        self.assertEqual(MixinLayer(date=date(2026, 10, 5)).valid_date, date(2026, 10, 5))
        self.assertIsNone(MixinLayer(fc_day=2).valid_date)


class MixinTableTests(TestCase):

    def test_test_app_migrations_match_their_models(self):
        try:
            call_command('makemigrations', 'nginxapp', 'tsapp', check=True, dry_run=True, verbosity=0)
        except SystemExit:
            self.fail('makemigrations --check found changes in tests.nginxapp / tests.tsapp')

    def test_default_index_exists_in_the_database(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, MixinLayer._meta.db_table)
        indexed = [c['columns'] for c in constraints.values() if c['index'] and not c['primary_key']]
        self.assertIn(['datavar', 'date', 'fc_day'], indexed)


@override_settings(RASTER_TILESIZE=100)
class MixinLayerParsingTests(TransactionTestCase):

    def test_mixin_layer_is_parsed_once_without_own_receivers(self):
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root)
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'raster.tif.zip')
        with open(path, 'rb') as source, self.settings(MEDIA_ROOT=media_root):
            layer = MixinLayer.objects.create(
                name='Mixin', datatype='ca', rasterfile=File(source, name='raster.tif.zip'),
                datavar='ndvi', date=date(2026, 1, 1),
            )
        status = RasterLayerParseStatus.objects.get(rasterlayer_id=layer.pk)
        self.assertEqual(status.status, status.FINISHED)
        self.assertEqual(status.log.count('Started parsing raster.'), 1)
        self.assertEqual(layer.rastertile_set.count(), 9 + 4 + 6 * 1)
