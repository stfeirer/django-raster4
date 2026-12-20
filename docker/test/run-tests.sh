#!/bin/sh
# Test one matrix cell (see docker-compose.test.yml).
#
# 1. Build a wheel from the tree mounted at /src and install it (no deps: the
#    image already holds the cell's pinned dependencies).
# 2. Copy only tests/ to /tmp/run and run from there, so `raster` can only be
#    imported from site-packages.
# 3. Run the suite, `makemigrations raster --check`, and (STRICT=1) the suite
#    again with DeprecationWarning and FutureWarning turned into errors.
#
# The last line is a one-line summary; the exit status is non-zero if any
# step failed.
set -u

CELL="${CELL:-unknown}"
STRICT="${STRICT:-1}"
LOGDIR=/tmp/logs
rm -rf /tmp/build /tmp/dist /tmp/run "$LOGDIR"
mkdir -p /tmp/build /tmp/dist /tmp/run "$LOGDIR"

echo "=== [$CELL] copying source tree"
tar -C /src \
    --exclude=.git --exclude='*.egg-info' --exclude=build --exclude=dist \
    --exclude=.scratch --exclude='__pycache__' \
    -cf - . | tar -C /tmp/build -xf -

echo "=== [$CELL] building and installing the wheel"
if ! python -m pip wheel --no-deps --no-build-isolation -q -w /tmp/dist /tmp/build; then
    echo "HARNESS SUMMARY cell=$CELL wheel=FAILED"
    exit 2
fi
ls /tmp/dist
python -m pip install --no-deps --force-reinstall -q /tmp/dist/*.whl || {
    echo "HARNESS SUMMARY cell=$CELL install=FAILED"
    exit 2
}

echo "=== [$CELL] pip check"
python -m pip check
PIPCHECK=$?

cp -r /tmp/build/tests /tmp/run/tests
cd /tmp/run
export PYTHONPATH=/tmp/run

echo "=== [$CELL] environment"
python /harness/env_report.py
ENVRC=$?

summarize() {
    # $1 = log file. Prints "ran=N result=OK|FAILED(...)".
    ran=$(grep -E '^Ran [0-9]+ tests?' "$1" | tail -1 | awk '{print $2}')
    res=$(grep -E '^(OK|FAILED)' "$1" | tail -1 | tr -d ' ')
    echo "ran=${ran:-?} result=${res:-NONE}"
}

echo "=== [$CELL] test suite"
python -m django test tests --noinput -v 2 > "$LOGDIR/normal.log" 2>&1
NORMAL=$?
cat "$LOGDIR/normal.log"

echo "=== [$CELL] makemigrations raster --check --dry-run"
python -m django makemigrations raster --check --dry-run -v 2
MIGRC=$?

STRICTSUM="skipped"
STRICTRC=0
if [ "$STRICT" = "1" ]; then
    echo "=== [$CELL] test suite, -W error::DeprecationWarning -W error::FutureWarning"
    python -W error::DeprecationWarning -W error::FutureWarning \
        -m django test tests --noinput -v 2 > "$LOGDIR/strict.log" 2>&1
    STRICTRC=$?
    cat "$LOGDIR/strict.log"
    STRICTSUM="$(summarize "$LOGDIR/strict.log") rc=$STRICTRC"
fi

echo
echo "HARNESS SUMMARY cell=$CELL pipcheck=$PIPCHECK env=$ENVRC normal=[$(summarize "$LOGDIR/normal.log") rc=$NORMAL] makemigrations_check=$MIGRC strict=[$STRICTSUM]"
[ "$PIPCHECK" = 0 ] && [ "$ENVRC" = 0 ] && [ "$NORMAL" = 0 ] && [ "$MIGRC" = 0 ] && [ "$STRICTRC" = 0 ]
