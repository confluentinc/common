#!/usr/bin/env bash
# Test for set_pom_version.sh on the repo's poms: only the repo-version lines
# change (never the root pom's external <parent>), and a wrong artifactId or a
# root pom without the property fails.
set -euo pipefail
SCRIPT=tools-bazel/set_pom_version.sh
PROP=io.confluent.common.version
NEW=8.5.0-990006
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
fail() { echo "FAIL: $*"; exit 1; }

! grep -qF -- "$NEW" pom.xml parent/pom.xml package/pom.xml assembly-plugin-boilerplate/pom.xml ||
  fail "a pom already carries $NEW"

# Line number of the first <version> at or after the first line containing $1.
version_line() { awk -v s="$1" 'index($0, s) { f = 1 } f && /<version>/ { print NR; exit }' "$2"; }

OLD_LINE="$(version_line '<artifactId>common-parent</artifactId>' pom.xml)"
OLD="$(sed -n "${OLD_LINE}s|.*<version>\(.*\)</version>.*|\1|p" pom.xml)"
[ -n "$OLD" ] || fail "no project <version> in pom.xml"

# check POM ARTIFACT_ID LINE...: the output differs from POM only on LINE...,
# each with >$OLD< replaced by >$NEW<. ROOT_POM overrides the root pom (not ROOT:
# bazel coverage exports that).
check() {
  local pom="$1" aid="$2" out="$TMP/out.xml" want="" n line from=">$OLD<" to=">$NEW<"
  shift 2
  bash "$SCRIPT" "${ROOT_POM:-pom.xml}" "$pom" "$aid" "$NEW" "$PROP" > "$out" || fail "$pom: exit $?"
  for n in "$@"; do want="$want${n}c${n}"$'\n'; done
  [ "$(diff "$pom" "$out" | grep '^[0-9]')"$'\n' = "$want" ] ||
    { diff "$pom" "$out" || true; fail "$pom: expected changes on lines $*"; }
  for n in "$@"; do
    line="$(sed -n "${n}p" "$pom")"
    [ "$(sed -n "${n}p" "$out")" = "${line/"$from"/$to}" ] || fail "$pom:$n: $(sed -n "${n}p" "$out")"
  done
}

check pom.xml common-parent "$OLD_LINE" "$(grep -n "<$PROP>" pom.xml | cut -d: -f1)"
# A root <parent> is external: kept even when its <version> equals the repo's.
awk -v v="$OLD" '1; /<modelVersion>/ && !d { d = 1
  print "    <parent>\n        <groupId>io.confluent</groupId>\n        <artifactId>external-parent</artifactId>"
  print "        <version>" v "</version>\n    </parent>" }' pom.xml > "$TMP/root.xml"
ROOT_POM="$TMP/root.xml" check "$TMP/root.xml" common-parent \
  "$(version_line '<artifactId>common-parent</artifactId>' "$TMP/root.xml")" \
  "$(grep -n "<$PROP>" "$TMP/root.xml" | cut -d: -f1)"
check parent/pom.xml common "$(version_line '<parent>' parent/pom.xml)"
check package/pom.xml common-package "$(version_line '<parent>' package/pom.xml)"
# No <parent>: its own <version> carries the repo version.
check assembly-plugin-boilerplate/pom.xml assembly-plugin-boilerplate \
  "$(version_line '<artifactId>assembly-plugin-boilerplate</artifactId>' assembly-plugin-boilerplate/pom.xml)"

# common-parent is parent/pom.xml's <parent> artifactId, not its own.
if bash "$SCRIPT" pom.xml parent/pom.xml common-parent "$NEW" "$PROP" > /dev/null 2> "$TMP/err"; then
  fail "wrong artifactId exited 0"
fi
grep -q artifactId "$TMP/err" || fail "wrong artifactId: $(cat "$TMP/err")"

grep -vF "<$PROP>" pom.xml > "$TMP/pom.xml"
if bash "$SCRIPT" "$TMP/pom.xml" "$TMP/pom.xml" common-parent "$NEW" "$PROP" > /dev/null 2> "$TMP/err"; then
  fail "root pom without <$PROP> exited 0"
fi
grep -qF "<$PROP>" "$TMP/err" || fail "missing property: $(cat "$TMP/err")"

echo "PASS"
