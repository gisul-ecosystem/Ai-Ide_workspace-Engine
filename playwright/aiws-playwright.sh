#!/bin/sh
# aiws-playwright [tests-folder]  (default hidden-tests)
# Runs the Playwright tests in the folder against $APP_URL and writes test-results/junit.xml.
set -e
dir="${1:-hidden-tests}"
# Test files import "@playwright/test"; resolve it from the copy in this image.
[ -e node_modules ] || ln -s /opt/aiws/pw/node_modules node_modules
mkdir -p test-results
export AIWS_TESTS_DIR="$PWD/$dir" AIWS_JUNIT="$PWD/test-results/junit.xml"
exec playwright test --config /opt/aiws/pw/playwright.config.mjs
