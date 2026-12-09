#!/usr/bin/env python3
"""Fails when the versions Maven resolves from the poms disagree with the Bazel lockfiles.

Maven's version ranges would resolve to the newest upstream build, so they are
pinned to the versions Bazel locks (tools-bazel/drift.json): only a pom or
lockfile change can fail the check, not an upstream publish. Maven only
collects the graph (dependency:tree), so nothing is compiled or downloaded
beyond POMs.

    tools-bazel/drift_check.py [--mvn ./mvnw] [--config tools-bazel/drift.json] [--update-baseline]

With "baseline" set in drift.json, differences listed in that file are known
and only new ones fail. "module_lockfiles" maps module directories to the
lockfiles of the hubs they build with ("*" is the default); without it, every
module is checked against all lockfiles.
"""

import argparse
import json
import os
import re
import subprocess
import sys

TREE_PLUGIN = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:tree"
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
    """(project g:a:v, [(g:a, version, scope)]) from a dependency:tree text file."""
    lines = [l for l in text.splitlines() if l.strip()]
    root = lines[0].split(":")
    project = (f"{root[0]}:{root[1]}", root[-1])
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


def load_baseline(path):
    known = {}
    with open(path) as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                ga, mv, bazel = line.split()
                known[ga] = (set(mv.removeprefix("maven=").split(",")), bazel.removeprefix("bazel="))
    return known


def run_maven(mvn, args, out_name):
    cmd = [*mvn.split(), "-B", "-q", TREE_PLUGIN, f"-DoutputFile={out_name}", "-DoutputType=text", *args]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def collect_trees(out_name):
    """[(module directory, project, deps)]"""
    trees = []
    for dirpath, dirnames, filenames in os.walk("."):
        dirnames[:] = [d for d in dirnames if not d.startswith(("bazel-", "."))]
        if out_name in filenames:
            path = os.path.join(dirpath, out_name)
            with open(path) as f:
                trees.append((os.path.relpath(dirpath), *parse_tree(f.read())))
            os.remove(path)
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
    versions = merge(locks, cfg["lockfiles"])
    allow = cfg.get("allow", {})

    mvn_args = list(cfg.get("maven_args", []))
    pins = {prop: locked(versions, ga) for prop, ga in cfg.get("pin_properties", {}).items()}
    mvn_args += [f"-D{prop}={v}" for prop, v in pins.items()]
    release_pins = dict(pins)

    # Parent and dependency versions written as ranges can't be overridden
    # with -D, so the poms are rewritten for the run and restored after.
    rewrites = {}
    if "pin_parent" in cfg:
        pins["<parent>"] = release_pins["<parent>"] = parent = locked(versions, cfg["pin_parent"])
        rewrites.setdefault("pom.xml", []).append((PARENT_VERSION, parent))
    for pom, gas in cfg.get("pin_dependencies", {}).items():
        for ga in gas:
            g, a = ga.split(":")
            pins[ga] = v = locked(versions, ga)
            pattern = re.compile(rf"(<groupId>{re.escape(g)}</groupId>\s*<artifactId>{re.escape(a)}</artifactId>\s*<version>)([^<]*)(</version>)")
            rewrites.setdefault(pom, []).append((pattern, v))
    out_name = f"drift-tree-{os.getpid()}.txt"
    originals = {}
    try:
        for pom, subs in rewrites.items():
            with open(pom) as f:
                originals[pom] = text = f.read()
            for pattern, v in subs:
                text, n = pattern.subn(lambda m, v=v: m.group(1) + v + m.group(3), text, count=1)
                if not n:
                    sys.exit(f"drift.json pins a version in {pom} that isn't there: {pattern.pattern}")
            with open(pom, "w") as f:
                f.write(text)
        run_maven(args.mvn, mvn_args, out_name)
    finally:
        for pom, text in originals.items():
            with open(pom, "w") as f:
                f.write(text)
    trees = collect_trees(out_name)
    if not trees:
        sys.exit("Maven wrote no dependency trees")

    reactor = {project[0] for _, project, _ in trees}
    release = re.match(r"\d+\.\d+\.\d+", next(v for _, (ga, v), _ in trees if ga == cfg["root"])).group()
    problems = []
    for prop, v in sorted(release_pins.items()):
        if not v.startswith(release + "-"):
            problems.append(f"{prop}: Bazel pins {v}, outside this branch's {release} release line")

    # Each module is checked against its own hubs' lockfiles. g:a -> ({Maven
    # versions}, {versions in the drifting modules' hubs, or "missing"}).
    lockfiles_of = module_lockfiles(cfg, {d for d, _, _ in trees})
    hubs = {files: merge(locks, files) for files in set(lockfiles_of.values())}
    drift, findings, sources = {}, {}, {}
    for moddir, (module, _), deps in sorted(trees):
        files = lockfiles_of[moddir]
        hub, where = hubs[files], ", ".join(files)
        for ga, v, scope in deps:
            if ga in reactor or scope in SKIP_SCOPES or ga in allow:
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

    pinned = ", ".join(f"{k}={v}" for k, v in sorted(pins.items()))
    print(f"Checked {len(trees)} modules against {', '.join(cfg['lockfiles'])} ({pinned}).")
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
