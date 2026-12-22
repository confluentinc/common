#!/usr/bin/env bash
# Fails if the Checkstyle/SpotBugs versions locked for `bazel lint` differ
# from the ones pom.xml gives the Maven plugins.
# Usage: test_lint_versions.sh pom.xml checkstyle_lock.json spotbugs_lock.json
set -euo pipefail
POM=$1 CHECKSTYLE_LOCK=$2 SPOTBUGS_LOCK=$3

# First pom <version> or lockfile "version" after the line containing $2.
version_after() {
  awk -v m="$2" '
    f && /<version>|"version":/ {
      sub(/.*<version>/, ""); sub(/<\/version>.*/, "")
      sub(/.*"version": *"/, ""); sub(/".*/, "")
      print; exit
    }
    index($0, m) { f = 1 }' "$1"
}

status=0
check() { # name, pom version, lockfile, lockfile coordinate
  local locked
  locked=$(version_after "$3" "\"$4\": {")
  if [ -z "$2" ] || [ -z "$locked" ]; then
    echo "FAIL: $1 version not found (pom.xml: '$2', $(basename "$3"): '$locked')"
    status=1
  elif [ "$2" != "$locked" ]; then
    echo "FAIL: $1 is $2 in pom.xml but $locked in $(basename "$3"); update maven.MODULE.bazel and repin"
    status=1
  else
    echo "OK: $1 $2"
  fi
}

check checkstyle "$(sed -n 's:.*<checkstyle.version>\(.*\)</checkstyle.version>.*:\1:p' "$POM")" \
  "$CHECKSTYLE_LOCK" com.puppycrawl.tools:checkstyle
check spotbugs "$(version_after "$POM" '<artifactId>spotbugs</artifactId>')" \
  "$SPOTBUGS_LOCK" com.github.spotbugs:spotbugs
exit $status
