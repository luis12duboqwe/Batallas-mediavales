#!/usr/bin/env bash
# Install browser tooling outside the application dependency tree. npm install
# --no-save --package-lock=false in the app re-resolves the audited lock graph.
set -euo pipefail
test "${CI:-}" = true
test -n "${RUNNER_TEMP:-}"
test -f package-lock.json
test -d node_modules
test "$#" -gt 0
for browser in "$@"; do
  case "$browser" in chromium|firefox|webkit) ;; *) exit 2 ;; esac
done
before="$(sha256sum package.json package-lock.json)"
tool_root="$(mktemp -d "$RUNNER_TEMP/medievol-playwright.XXXXXX")"
npm install --prefix "$tool_root" --no-save --package-lock=false --ignore-scripts @playwright/test@1.55.0
test ! -e node_modules/@playwright/test
test ! -L node_modules/@playwright/test
mkdir -p node_modules/@playwright
ln -s "$tool_root/node_modules/@playwright/test" node_modules/@playwright/test
"$tool_root/node_modules/.bin/playwright" install --with-deps "$@"
test "$(sha256sum package.json package-lock.json)" = "$before"
node --input-type=module -e 'import { chromium } from "@playwright/test"; if (!chromium) process.exit(1)'
