#!/usr/bin/env bash
# Usage: set_pom_version.sh ROOT_POM POM ARTIFACT_ID VERSION PROPERTY > OUT
#
# Prints POM with the repo version set to VERSION, as `ci-tools ci-update-version`
# does: the project <version> and the <parent> <version> (not ROOT_POM's, which
# is external) where they equal the root pom's version, plus the <PROPERTY>
# property. In CI the poms already carry VERSION, so this is a no-op there. Fails
# if POM's artifactId isn't ARTIFACT_ID, or if POM is ROOT_POM and has no <PROPERTY>.
set -euo pipefail
export LC_ALL=C  # byte semantics; some gawk builds misparse regexes in other locales

root_pom="$1" pom="$2" artifact_id="$3" version="$4" property="$5"
is_root=0
[ "$pom" -ef "$root_pom" ] && is_root=1

# First <tag>value</tag> outside <parent>.
first_outside_parent() {
  awk -v tag="$1" '
    /<parent>/ { p = 1 }
    !p && (i = index($0, "<" tag ">")) && (j = index($0, "</" tag ">")) > i {
      print substr($0, i + length(tag) + 2, j - i - length(tag) - 2); exit
    }
    /<\/parent>/ { p = 0 }
  ' "$2"
}

old="$(first_outside_parent version "$root_pom")"
[ -n "$old" ] || { echo "set_pom_version: no <version> in $root_pom" >&2; exit 1; }
found="$(first_outside_parent artifactId "$pom")"
[ "$found" = "$artifact_id" ] || {
  echo "set_pom_version: $pom has artifactId '$found', expected '$artifact_id'" >&2; exit 1; }

awk -v old="$old" -v new="$version" -v prop="$property" -v src="$pom" -v is_root="$is_root" '
  function setver(s,   i, j) {
    i = index(s, "<version>"); j = index(s, "</version>")
    if (i && j > i && substr(s, i + 9, j - i - 9) == old) { s = substr(s, 1, i + 8) new substr(s, j); n++ }
    return s
  }
  /<parent>/ { p = 1 }
  p && !is_root && index($0, "<version>") { $0 = setver($0) }
  !p && !seen && index($0, "<version>") { seen = 1; $0 = setver($0) }
  /<\/parent>/ { p = 0 }
  (i = index($0, "<" prop ">")) && (j = index($0, "</" prop ">")) > i {
    $0 = substr($0, 1, i + length(prop) + 1) new substr($0, j); r++
  }
  { print }
  END {
    if (!n) { print "set_pom_version: no <version>" old "</version> in " src > "/dev/stderr"; exit 1 }
    if (is_root && !r) { print "set_pom_version: no <" prop "> in " src > "/dev/stderr"; exit 1 }
  }
' "$pom"
