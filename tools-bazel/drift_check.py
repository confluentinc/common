#!/usr/bin/env python3
"""Fails when the versions Maven resolves from the poms disagree with the Bazel lockfiles.

Maven's version ranges would resolve to the newest upstream build, so they are
pinned to the versions Bazel locks (tools-bazel/drift.json): only a pom or
lockfile change can fail the check, not an upstream publish. A pinned item the
poms declare as a range fails when Bazel's version is outside it (Maven's own
range semantics); one they declare as a fixed version isn't overridden, so
Maven resolves it and the lockfile comparison catches a mismatch. Maven only
collects the graph (dependency:tree), so nothing is compiled or downloaded
beyond POMs. POM-only modules are skipped: Bazel builds nothing from them, and
the jar modules' own trees cover their dependencies.

    tools-bazel/drift_check.py [--mvn ./mvnw] [--config tools-bazel/drift.json] [--update-baseline]

With "baseline" set in drift.json, differences listed in that file are known
and only new ones fail. "module_lockfiles" maps module directories to the
lockfiles of the hubs they build with ("*" is the default); without it, every
module is checked against all lockfiles.
"""

import argparse
import glob
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

TREE_PLUGIN = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:tree"
EFFECTIVE_POM = "org.apache.maven.plugins:maven-help-plugin:3.5.1:effective-pom"
POM_NS = "{http://maven.apache.org/POM/4.0.0}"
SKIP_SCOPES = {"system", "import"}
PARENT_VERSION = re.compile(r"(<parent>.*?<version>)([^<]*)(</version>)", re.S)


def load_lock(paths):
    """lockfile -> g:a -> set of versions."""
    locks = {}
    for path in paths:
        with open(path) as f:
            artifacts = json.load(f)["artifacts"]
        versions = locks[path] = {}
        for key, entry in artifacts.items():
            ga = ":".join(key.split(":")[:2])
            versions.setdefault(ga, set()).add(entry["version"])
    return locks


def merge(locks, paths):
    """g:a -> set of versions, across the given lockfiles."""
    versions = {}
    for path in paths:
        for ga, vs in locks[path].items():
            versions.setdefault(ga, set()).update(vs)
    return versions


def module_lockfiles(cfg, modules):
    """Module directory -> the lockfiles it is checked against."""
    mapping = cfg.get("module_lockfiles")
    if mapping is None:
        return {m: tuple(cfg["lockfiles"]) for m in modules}
    if "*" not in mapping:
        sys.exit('drift.json "module_lockfiles" needs a "*" default')
    for key, paths in mapping.items():
        if key != "*" and key not in modules:
            sys.exit(f'drift.json "module_lockfiles" names {key}, which is not a module directory')
        if not paths or not set(paths) <= set(cfg["lockfiles"]):
            sys.exit(f'drift.json "module_lockfiles" maps {key} to {paths}, not to entries of "lockfiles"')
    return {m: tuple(mapping.get(m, mapping["*"])) for m in modules}


def repin_command(lockfile):
    # rules_jvm_external names a hub's lockfile <hub>_install.json.
    return f"REPIN=1 bazel run @{os.path.basename(lockfile).removesuffix('_install.json')}//:pin"


def locked(versions, ga):
    found = versions.get(ga, set())
    if len(found) != 1:
        sys.exit(f"drift.json pins from {ga}, but the lockfiles have {sorted(found) or 'no version'}")
    return next(iter(found))


def parse_tree(text):
    """((g:a, packaging, version), [(g:a, version, scope)]) from a dependency:tree text file."""
    lines = [l for l in text.splitlines() if l.strip()]
    root = lines[0].split(":")
    project = (f"{root[0]}:{root[1]}", root[2], root[-1])
    deps = []
    for line in lines[1:]:
        coords = re.sub(r"^[|+\\\- ]+", "", line).split(" ")[0].split(":")
        # g:a:type[:classifier]:version:scope
        deps.append((f"{coords[0]}:{coords[1]}", coords[-2], coords[-1]))
    return project, deps


BASELINE_HEADER = """\
# Known Maven/Bazel version differences, one artifact per line. drift_check.py
# fails only on differences not listed here, and on entries that changed.
# Regenerate with: tools-bazel/drift_check.py --update-baseline
"""


def allowed(allow, ga, version, hub):
    """drift.json "allow": a reason string allows any version of the artifact;
    {"versions": [...], "reason": ...} allows only those Maven versions, and
    only while the hub still locks the artifact."""
    entry = allow.get(ga)
    if entry is None:
        return False
    if isinstance(entry, str):
        return True
    return version in entry["versions"] and ga in hub


def load_baseline(path):
    known = {}
    with open(path) as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                ga, mv, bazel = line.split()
                known[ga] = (set(mv.removeprefix("maven=").split(",")), bazel.removeprefix("bazel="))
    return known


def is_range(spec):
    # How VersionRange.createFromVersionSpec tells a range from a version.
    return spec.startswith(("[", "("))


def declared_properties(mvn, args, props, tmp):
    """(Maven home, java, {property: {values in the reactor's effective poms}})."""
    out = os.path.join(tmp, "effective-pom.xml")
    cmd = [*mvn.split(), "-V", "-B", "-q", EFFECTIVE_POM, f"-Doutput={out}", *args]
    print("+", " ".join(cmd), flush=True)
    run = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
    print(run.stdout, end="", flush=True)
    run.check_returncode()
    home = re.search(r"^Maven home: (.+)$", run.stdout, re.M).group(1)
    java = os.path.join(re.search(r"runtime: (.+)$", run.stdout, re.M).group(1), "bin", "java")
    root = ET.parse(out).getroot()
    values = {p: set() for p in props}
    for project in [root] if root.tag == POM_NS + "project" else root.findall(POM_NS + "project"):
        for e in project.findall(POM_NS + "properties/*"):
            if e.tag.removeprefix(POM_NS) in values:
                values[e.tag.removeprefix(POM_NS)].add((e.text or "").strip())
    return home, java, values


RANGE_CHECK = """\
import org.apache.maven.artifact.versioning.DefaultArtifactVersion;
import org.apache.maven.artifact.versioning.VersionRange;

class RangeCheck {
    public static void main(String[] args) throws Exception {
        for (int i = 0; i < args.length; i += 2)
            System.out.println(VersionRange.createFromVersionSpec(args[i]).containsVersion(new DefaultArtifactVersion(args[i + 1])));
    }
}
"""


def in_range(java, maven_home, pairs, tmp):
    """[range contains version] for (range, version) pairs, by Maven's VersionRange, in one JVM."""
    jars = glob.glob(os.path.join(maven_home, "lib", "maven-artifact-*.jar"))
    if len(jars) != 1:
        sys.exit(f"Expected one maven-artifact jar in {maven_home}/lib, found {jars}")
    src = os.path.join(tmp, "RangeCheck.java")
    with open(src, "w") as f:
        f.write(RANGE_CHECK)
    args = [s for pair in pairs for s in pair]
    # All of Maven's lib: maven-artifact's own deps vary by Maven version (3.9.4 needs commons-lang3).
    classpath = os.path.join(maven_home, "lib", "*")
    out = subprocess.run([java, "-cp", classpath, src, *args], check=True, stdout=subprocess.PIPE, text=True).stdout
    inside = [line == "true" for line in out.split()]
    if len(inside) != len(pairs):
        sys.exit(f"RangeCheck printed {out!r} for {pairs}")
    return inside


def run_maven(mvn, args, out_name):
    cmd = [*mvn.split(), "-B", "-q", TREE_PLUGIN, f"-DoutputFile={out_name}", "-DoutputType=text", *args]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def tree_files(out_name):
    for dirpath, dirnames, filenames in os.walk("."):
        dirnames[:] = [d for d in dirnames if not d.startswith(("bazel-", "."))]
        if out_name in filenames:
            yield os.path.join(dirpath, out_name)


def collect_trees(out_name):
    """[(module directory, project, deps)]"""
    trees = []
    for path in tree_files(out_name):
        with open(path) as f:
            trees.append((os.path.relpath(os.path.dirname(path)), *parse_tree(f.read())))
    return trees


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="tools-bazel/drift.json")
    ap.add_argument("--mvn", default="mvn")
    ap.add_argument("--update-baseline", action="store_true", help="record today's differences as known")
    args = ap.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    locks = load_lock(cfg["lockfiles"])
    # Pins follow the default hub, which the root and most modules build with.
    versions = merge(locks, cfg.get("module_lockfiles", {}).get("*", cfg["lockfiles"]))
    allow = cfg.get("allow", {})

    mvn_args = list(cfg.get("maven_args", []))
    prop_pins = {prop: locked(versions, ga) for prop, ga in cfg.get("pin_properties", {}).items()}
    release_pins = dict(prop_pins)
    # Parent and dependency versions written as ranges can't be overridden
    # with -D, so the poms are rewritten for the run and restored after.
    pom_pins = []  # (name, pom, pattern, Bazel's version)
    if "pin_parent" in cfg:
        release_pins["<parent>"] = parent = locked(versions, cfg["pin_parent"])
        pom_pins.append(("<parent>", "pom.xml", PARENT_VERSION, parent))
    for pom, gas in cfg.get("pin_dependencies", {}).items():
        for ga in gas:
            g, a = ga.split(":")
            pattern = re.compile(rf"(<groupId>{re.escape(g)}</groupId>\s*<artifactId>{re.escape(a)}</artifactId>\s*<version>)([^<]*)(</version>)")
            pom_pins.append((ga, pom, pattern, locked(versions, ga)))

    out_name = f"drift-tree-{os.getpid()}.txt"
    overrides, fixed, ranges, problems = {}, {}, [], []
    originals = {}
    # Restore the poms on kill or hangup too; leave nohup's ignored SIGHUP alone.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) is not signal.SIG_IGN:
            signal.signal(sig, lambda signum, _: sys.exit(128 + signum))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            texts = {}
            for name, pom, pattern, v in pom_pins:
                if pom not in texts:
                    with open(pom) as f:
                        originals[pom] = texts[pom] = f.read()
                m = pattern.search(texts[pom])
                if not m:
                    sys.exit(f"drift.json pins a version in {pom} that isn't there: {pattern.pattern}")
                spec = m.group(2).strip()
                if is_range(spec):
                    overrides[name] = v
                    ranges.append((name, spec, v))
                    texts[pom] = texts[pom][:m.start(2)] + v + texts[pom][m.end(2):]
                else:
                    fixed[name] = spec
            for pom, text in texts.items():
                if text != originals[pom]:
                    with open(pom, "w") as f:
                        f.write(text)

            # Properties as Maven interpolates them (possibly from a parent),
            # before any -D override.
            home, java, declared = declared_properties(args.mvn, mvn_args, prop_pins, tmp)
            for prop, v in prop_pins.items():
                specs = declared[prop]
                if not specs:
                    sys.exit(f"drift.json pins {prop}, which no pom defines")
                if len({is_range(s) for s in specs}) > 1:
                    sys.exit(f"{prop} is a range in some modules and fixed in others: {sorted(specs)}")
                if is_range(next(iter(specs))):
                    overrides[prop] = v
                    ranges += [(prop, s, v) for s in sorted(specs)]
                else:
                    fixed[prop] = ",".join(sorted(specs))
            if ranges:
                inside = in_range(java, home, [(spec, v) for _, spec, v in ranges], tmp)
                for (name, spec, v), ok in zip(ranges, inside):
                    if not ok:
                        problems.append(f"{name}: Bazel pins {v}, outside the pom's {spec}")

        run_maven(args.mvn, mvn_args + [f"-D{p}={v}" for p, v in overrides.items() if p in prop_pins], out_name)
        trees = collect_trees(out_name)
    finally:
        for pom, text in originals.items():
            with open(pom, "w") as f:
                f.write(text)
        for path in tree_files(out_name):
            os.remove(path)
    if not trees:
        sys.exit("Maven wrote no dependency trees")

    reactor = {ga for _, (ga, _, _), _ in trees}
    release = re.match(r"\d+\.\d+\.\d+", next(v for _, (ga, _, v), _ in trees if ga == cfg["root"])).group()
    for name, v in sorted(release_pins.items()):
        if name not in fixed and not v.startswith(release + "-"):
            problems.append(f"{name}: Bazel pins {v}, outside this branch's {release} release line")
    lockfiles_of = module_lockfiles(cfg, {d for d, _, _ in trees})
    skipped = sorted(d for d, (_, packaging, _), _ in trees if packaging == "pom")
    trees = [t for t in trees if t[0] not in skipped]
    if not trees:
        sys.exit(f"No modules to check: all are POM-only ({', '.join(skipped)})")

    # Each module is checked against its own hubs' lockfiles. g:a -> ({Maven
    # versions}, {versions in the drifting modules' hubs, or "missing"}).
    hubs = {files: merge(locks, files) for files in set(lockfiles_of.values())}
    drift, findings, sources = {}, {}, {}
    for moddir, (module, _, _), deps in sorted(trees):
        files = lockfiles_of[moddir]
        hub, where = hubs[files], ", ".join(files)
        for ga, v, scope in deps:
            if ga in reactor or scope in SKIP_SCOPES or allowed(allow, ga, v, hub):
                continue
            if ga not in hub:
                bazel, msg = {"missing"}, f"{module}: {ga}:{v} ({scope}) is not in {where}"
            elif v not in hub[ga]:
                bazel = hub[ga]
                msg = f"{module}: {ga} is {v} in Maven ({scope}), {','.join(sorted(bazel))} in {where}"
            else:
                continue
            mv, bv = drift.setdefault(ga, (set(), set()))
            mv.add(v)
            bv.update(bazel)
            findings.setdefault((ga, v), []).append(msg)
            sources.setdefault((ga, v), set()).update(files)
    drift = {ga: (mv, ",".join(sorted(bv))) for ga, (mv, bv) in drift.items()}

    baseline_path = cfg.get("baseline")
    if args.update_baseline:
        if not baseline_path:
            sys.exit("drift.json has no baseline")
        with open(baseline_path, "w") as f:
            f.write(BASELINE_HEADER)
            for ga, (mv, bazel) in sorted(drift.items()):
                f.write(f"{ga} maven={','.join(sorted(mv))} bazel={bazel}\n")
        print(f"Wrote {len(drift)} known differences to {baseline_path}.")
        return 0

    known = load_baseline(baseline_path) if baseline_path else {}
    repin = set()
    for ga, (mv, bazel) in sorted(drift.items()):
        base_mv, base_bazel = known.get(ga, (set(), None))
        for v in sorted(mv):
            if v not in base_mv or bazel != base_bazel:
                problems += findings[(ga, v)]
                repin |= sources[(ga, v)]
    stale = [ga for ga, (mv, bazel) in known.items() if ga not in drift or drift[ga][0] != mv or drift[ga][1] != bazel]

    pinned = ", ".join(f"{k}={v}" for k, v in sorted(overrides.items()))
    print(f"Checked {len(trees)} modules against {', '.join(cfg['lockfiles'])}" + (f" ({pinned})." if pinned else "."))
    if skipped:
        print(f"Skipped POM-only modules: {', '.join(skipped)}.")
    if fixed:
        print("Fixed in the poms, not overridden: " + ", ".join(f"{k}={v}" for k, v in sorted(fixed.items())))
    if known:
        print(f"{len(known)} known differences in {baseline_path}.")
    if problems:
        print(f"\n{len(problems)} drift finding(s):")
        for p in sorted(set(problems)):
            print("  " + p)
        print("\nSet the version in maven.MODULE.bazel (or fix the pom), then repin the module's hub:")
        for p in sorted(repin or cfg["lockfiles"]):
            print("  " + repin_command(p))
        print(f'For an intended difference, add the artifact to "allow" in {args.config} with the reason.')
    if stale:
        print(f"\n{len(stale)} baseline entr{'y has' if len(stale) == 1 else 'ies have'} changed or gone: {', '.join(sorted(stale))}")
        print("Rerun with --update-baseline and commit the result.")
    if problems or stale:
        return 1
    print("No drift.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
