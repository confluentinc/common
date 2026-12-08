#!/usr/bin/env python3
"""Fails when the versions Maven resolves from the poms disagree with the Bazel lockfiles.

Maven's version ranges would resolve to the newest upstream build, so they are
pinned to the versions Bazel locks (tools-bazel/drift.json): only a pom or
lockfile change can fail the check, not an upstream publish. Maven only
collects the graph (dependency:tree), so nothing is compiled or downloaded
beyond POMs.

    tools-bazel/drift_check.py [--mvn ./mvnw] [--config tools-bazel/drift.json]
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

TREE_PLUGIN = "org.apache.maven.plugins:maven-dependency-plugin:3.8.1:tree"
SKIP_SCOPES = {"system", "import"}
PARENT_VERSION = re.compile(r"(<parent>.*?<version>)([^<]*)(</version>)", re.S)


def load_lock(paths):
    """g:a -> set of versions, across all lockfiles."""
    versions = {}
    for path in paths:
        with open(path) as f:
            artifacts = json.load(f)["artifacts"]
        for key, entry in artifacts.items():
            ga = ":".join(key.split(":")[:2])
            versions.setdefault(ga, set()).add(entry["version"])
    return versions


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


def run_maven(mvn, args, out_name):
    cmd = [*mvn.split(), "-B", "-q", TREE_PLUGIN, f"-DoutputFile={out_name}", "-DoutputType=text", *args]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def collect_trees(out_name):
    trees = []
    for dirpath, dirnames, filenames in os.walk("."):
        dirnames[:] = [d for d in dirnames if not d.startswith(("bazel-", "."))]
        if out_name in filenames:
            path = os.path.join(dirpath, out_name)
            with open(path) as f:
                trees.append(parse_tree(f.read()))
            os.remove(path)
    return trees


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="tools-bazel/drift.json")
    ap.add_argument("--mvn", default="mvn")
    args = ap.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    versions = load_lock(cfg["lockfiles"])
    allow = cfg.get("allow", {})

    mvn_args = list(cfg.get("maven_args", []))
    pins = {prop: locked(versions, ga) for prop, ga in cfg.get("pin_properties", {}).items()}
    mvn_args += [f"-D{prop}={v}" for prop, v in pins.items()]

    # A parent version can't be overridden with -D, so the root pom's parent
    # range is rewritten for the run and restored after.
    original_pom = None
    if "pin_parent" in cfg:
        with open("pom.xml") as f:
            original_pom = f.read()
        parent = locked(versions, cfg["pin_parent"])
        pins["<parent>"] = parent
        with open("pom.xml", "w") as f:
            f.write(PARENT_VERSION.sub(lambda m: m.group(1) + parent + m.group(3), original_pom, count=1))

    out_name = f"drift-tree-{os.getpid()}.txt"
    try:
        run_maven(args.mvn, mvn_args, out_name)
    finally:
        if original_pom is not None:
            with open("pom.xml", "w") as f:
                f.write(original_pom)
    trees = collect_trees(out_name)
    if not trees:
        sys.exit("Maven wrote no dependency trees")

    reactor = {project[0] for project, _ in trees}
    release = re.match(r"\d+\.\d+\.\d+", next(v for (ga, v), _ in trees if ga == cfg["root"])).group()
    problems = []
    for prop, v in sorted(pins.items()):
        if not v.startswith(release + "-"):
            problems.append(f"{prop}: Bazel pins {v}, outside this branch's {release} release line")

    for (module, _), deps in sorted(trees):
        for ga, v, scope in deps:
            if ga in reactor or scope in SKIP_SCOPES or ga in allow:
                continue
            if ga not in versions:
                problems.append(f"{module}: {ga}:{v} ({scope}) is not in the Bazel lockfiles")
            elif v not in versions[ga]:
                problems.append(f"{module}: {ga} is {v} in Maven ({scope}), {'/'.join(sorted(versions[ga]))} in Bazel")

    pinned = ", ".join(f"{k}={v}" for k, v in sorted(pins.items()))
    print(f"Checked {len(trees)} modules against {', '.join(cfg['lockfiles'])} ({pinned}).")
    if problems:
        print(f"\n{len(problems)} drift finding(s):")
        for p in sorted(set(problems)):
            print("  " + p)
        print("\nRepin Bazel (REPIN=1 bazel run @maven//:pin) or fix the pom. For an intended")
        print('difference, add the artifact to "allow" in ' + args.config + " with the reason.")
        return 1
    print("No drift.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
