-- Runs after the postgis image's own 10_postgis.sh.
--
-- django-raster's RasterField needs the postgis_raster extension (split out of
-- postgis in PostGIS 3). Django creates its test database as a copy of
-- template1, and Django's PostGIS backend only creates the `postgis`
-- extension, so without this the raster migrations fail with
-- 'type "raster" does not exist'. Adding both extensions to template1 makes
-- every database created on this server (test databases included) start with
-- them, without any change to the project's DATABASES settings.
\connect template1
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS postgis_raster;

\connect raster
CREATE EXTENSION IF NOT EXISTS postgis_raster;
