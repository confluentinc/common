"""Runtime jars of java_export targets under their Maven file names.

The Bazel side of a maven-assembly-plugin runtime `dependencySet`: our modules'
published jars as `<artifactId>-$(maven_version).jar`, third-party jars as
downloaded (not RJE's manifest-stamped copies).
"""

load("@rules_java//java/common:java_info.bzl", "JavaInfo")

_JarsInfo = provider("Runtime jars to package.", fields = {"jars": "depset of (file name, File)"})

_ATTRS = ["deps", "exports", "runtime_deps", "target"]

def _jars_aspect_impl(target, ctx):
    if getattr(ctx.rule.attr, "neverlink", False):
        return [_JarsInfo(jars = depset())]

    direct = []
    kind = ctx.rule.kind
    if kind == "jvm_import":
        direct = [(f.basename, f) for f in ctx.rule.files.jar + ctx.rule.files.jars]
    elif kind == "maven_project_jar":
        coords = ctx.rule.attr.maven_coordinates.replace("$(maven_version)", ctx.var["maven_version"])
        parts = coords.split(":")
        direct = [("%s-%s.jar" % (parts[1], parts[-1]), target[DefaultInfo].files.to_list()[0])]
    elif kind == "java_import" or target.label.workspace_name:
        # Main-repo java_library jars are inside their java_export's jar.
        if JavaInfo in target and target[JavaInfo].runtime_output_jars:
            fail("maven_runtime_jars: %s (%s) has runtime jars, but only jvm_import and java_export are packaged" % (target.label, kind))

    transitive = []
    for attr in _ATTRS:
        value = getattr(ctx.rule.attr, attr, None)
        for dep in (value if type(value) == "list" else [value] if value else []):
            if _JarsInfo in dep:
                transitive.append(dep[_JarsInfo].jars)
    return [_JarsInfo(jars = depset(direct, transitive = transitive))]

_jars_aspect = aspect(implementation = _jars_aspect_impl, attr_aspects = _ATTRS)

def _maven_runtime_jars_impl(ctx):
    jars = {}
    for dep in ctx.attr.deps:
        for name, f in dep[_JarsInfo].jars.to_list():
            if jars.get(name, f) != f:
                fail("two jars named %s: %s, %s" % (name, jars[name].path, f.path))
            jars[name] = f

    outs = []
    for name, f in sorted(jars.items()):
        out = ctx.actions.declare_file("%s/%s" % (ctx.label.name, name))
        ctx.actions.symlink(output = out, target_file = f)
        outs.append(out)
    return [DefaultInfo(files = depset(outs))]

maven_runtime_jars = rule(
    implementation = _maven_runtime_jars_impl,
    doc = "`deps` (java_export targets) and their runtime closure, one file per jar.",
    attrs = {
        "deps": attr.label_list(aspects = [_jars_aspect], mandatory = True),
    },
)
