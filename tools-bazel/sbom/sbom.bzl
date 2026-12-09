"""CycloneDX SBOM for a java_export, standing in for cyclonedx-maven-plugin.

An aspect walks deps, runtime_deps, exports and maven_project_jar's target and
records every target tagged `maven_coordinates=` (the @maven jvm_imports and
this repo's java_exports), the jar it provides, and the edges between them.
Like the Maven plugin (includeTestScope=true), the test deps are included.
"""

load("@rules_java//java:defs.bzl", "JavaInfo")

_SbomInfo = provider(
    doc = "Maven coordinates reachable from a target.",
    fields = {
        "nearest": "depset of the nearest coordinates at or below this target",
        "components": "depset of (coordinate, jar File)",
        "edges": "depset of (from, to) coordinates",
    },
)

_ATTRS = ["deps", "runtime_deps", "exports", "target"]
_PREFIX = "maven_coordinates="

def _coordinate(ctx):
    for tag in ctx.rule.attr.tags:
        if tag.startswith(_PREFIX):
            return tag[len(_PREFIX):].replace("$(maven_version)", ctx.var.get("maven_version", "0.0.0"))
    return None

def _children(ctx):
    out = []
    for name in _ATTRS:
        value = getattr(ctx.rule.attr, name, None)
        if value == None:
            continue
        for dep in (value if type(value) == "list" else [value]):
            if _SbomInfo in dep:
                out.append(dep[_SbomInfo])
    return out

def _jar(target, ctx):
    if ctx.rule.kind == "jvm_import":
        return ctx.rule.file.jar
    if ctx.rule.kind == "maven_project_jar":
        return target[DefaultInfo].files.to_list()[0]

    # Returning None would silently drop this jar and its edges.
    if target.label.workspace_name and JavaInfo in target and target[JavaInfo].runtime_output_jars:
        fail("%s: unsupported kind %s for a maven_coordinates SBOM component" % (target.label, ctx.rule.kind))

    # A java_export's java_library: its maven_project_jar is the component.
    return None

def _sbom_aspect_impl(target, ctx):
    children = _children(ctx)
    coord = _coordinate(ctx)
    components = [c.components for c in children]
    edges = [c.edges for c in children]
    if not coord:
        return [_SbomInfo(
            nearest = depset(transitive = [c.nearest for c in children]),
            components = depset(transitive = components),
            edges = depset(transitive = edges),
        )]
    jar = _jar(target, ctx)
    direct_edges = [
        (coord, n)
        for c in children
        for n in c.nearest.to_list()
        if n != coord
    ]
    return [_SbomInfo(
        nearest = depset([coord]),
        components = depset([(coord, jar)] if jar else [], transitive = components),
        edges = depset(direct_edges, transitive = edges),
    )]

_sbom_aspect = aspect(
    implementation = _sbom_aspect_impl,
    attr_aspects = _ATTRS,
)

def _cyclonedx_sbom_impl(ctx):
    root = ctx.attr.target[_SbomInfo]
    root_coord = ctx.attr.maven_coordinates.replace("$(maven_version)", ctx.var.get("maven_version", "0.0.0"))
    tests = [t[_SbomInfo] for t in ctx.attr.test_deps]
    components = depset(transitive = [root.components] + [t.components for t in tests]).to_list()
    edges = depset(
        [(root_coord, n) for t in tests for n in t.nearest.to_list() if n != root_coord],
        transitive = [root.edges] + [t.edges for t in tests],
    ).to_list()

    lines = ["M\t" + root_coord]
    jars = []
    for coord, jar in components:
        lines.append("C\t%s\t%s" % (coord, jar.path))
        jars.append(jar)
    for frm, to in edges:
        lines.append("D\t%s\t%s" % (frm, to))
    manifest = ctx.actions.declare_file(ctx.label.name + ".sbom.tsv")
    ctx.actions.write(manifest, "\n".join(lines) + "\n")

    out = ctx.actions.declare_file(ctx.label.name + ".json")
    ctx.actions.run(
        executable = ctx.executable._tool,
        arguments = [manifest.path, out.path],
        inputs = [manifest] + jars,
        outputs = [out],
        mnemonic = "CycloneDxSbom",
        progress_message = "Writing CycloneDX SBOM %{label}",
    )
    return [DefaultInfo(files = depset([out]))]

cyclonedx_sbom = rule(
    implementation = _cyclonedx_sbom_impl,
    doc = "Writes <name>.json, a CycloneDX 1.5 SBOM for a java_export.",
    attrs = {
        "target": attr.label(mandatory = True, aspects = [_sbom_aspect], doc = "The java_export."),
        "maven_coordinates": attr.string(mandatory = True),
        "test_deps": attr.label_list(aspects = [_sbom_aspect], doc = "The module's test deps."),
        "_tool": attr.label(default = "//tools-bazel/sbom:cyclonedx_sbom", executable = True, cfg = "exec"),
    },
)
