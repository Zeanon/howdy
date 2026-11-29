#!/bin/bash
# Test of how the config file is read, without a camera or a bus. See common.sh
# for the environment variables.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

link "$WORK_DIR/config_test" "${BASE_SOURCES[@]}" "$SRC_DIR/core/config.cc" "$TEST_DIR/config_test.cc"
"$WORK_DIR/config_test"
