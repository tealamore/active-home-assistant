#!/bin/bash
# Every test, three files at a time, with their coverage. This is what GitHub runs.
#   TEST_DATABASE_URL=postgresql://postgres:test@localhost:5432/test scripts/test.sh
# Each part has a database of its own (test1, test2, test3), which it makes itself.
set -u
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
for part in 1 2 3; do
  # The biggest files go first, and each part takes every third one.
  files=$(ls -S tests/test_*.py | awk "NR % 3 == $part % 3")
  TEST_DATABASE_URL="$TEST_DATABASE_URL$part" COVERAGE_FILE=".coverage.$part" \
    coverage run --branch --source=assistant,updater -m pytest -q -p no:cacheprovider $files > "$logs/$part" 2>&1 &
  started[$part]=$!
done
failed=0
for part in 1 2 3; do
  wait "${started[$part]}" || failed=1
  cat "$logs/$part"
done
coverage combine -q
exit $failed
