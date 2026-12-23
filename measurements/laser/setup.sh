# Source this before running anything here: source setup.sh
# The laser tests use the tamalero library and settings of the module_test_sw submodule.
export LASER_BASE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
export TAMALERO_BASE="$(cd "$LASER_BASE/../../module_test_sw" && pwd)"
if [ ! -d "$TAMALERO_BASE/tamalero" ]; then
    echo "module_test_sw is empty. Run: git submodule update --init --recursive"
fi
export LD_LIBRARY_PATH=/opt/cactus/lib:$LD_LIBRARY_PATH
export PYTHONPATH="$LASER_BASE:$TAMALERO_BASE:$PYTHONPATH"
export PYTHONIOENCODING=utf8
