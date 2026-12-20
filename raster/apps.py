from django.apps import AppConfig


class RasterConfig(AppConfig):
    """
    App configuration for django-raster.

    Pins the primary-key type for this app's models.

    Without this, the consuming project's ``DEFAULT_AUTO_FIELD`` applies to
    django-raster's models. Eight of them declare no explicit primary key, so
    a project whose setting differs from what the app's migrations create
    sees a permanent mismatch: ``makemigrations`` then tries to write an
    ``AlterField`` for every one of those models *into the installed
    package*, inside site-packages, where it is lost on the next upgrade.
    Declaring it here makes the app's primary keys independent of the
    project setting, which is what a reusable app should do.

    The value is ``BigAutoField`` because migration
    ``0040_alter_legend_id_alter_legendentry_id_and_more`` turns those eight
    ``id`` columns into ``bigint``. That migration is a verbatim copy of the
    one that installations using ``BigAutoField`` (the ``startproject``
    default since Django 3.2) already generated inside site-packages and
    applied under exactly this name, so their recorded migration history
    matches this package and their own migrations can keep depending on it.

    ``RasterTile.rid`` keeps its explicit ``AutoField``.
    """

    name = 'raster'
    verbose_name = 'Raster'

    # Must match raster/migrations/0040_alter_legend_id_alter_legendentry_id_and_more.py.
    default_auto_field = 'django.db.models.BigAutoField'

    def ready(self):
        from raster import checks  # noqa: F401  (registers the system checks)
