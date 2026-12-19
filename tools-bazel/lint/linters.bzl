"""Checkstyle and SpotBugs lint aspects, matching common's Maven plugin runs.

Both check main code only, like the Maven plugins (checkstyle's
sourceDirectories and spotbugs' includeTests=false): a target is linted only if
it has sources under src/main/java. Checkstyle sees just those files; SpotBugs
analyzes the whole class jar, as Maven does with target/classes. Tag a target
`no-checkstyle` where the module's pom sets checkstyle `<skip>`.
"""

load("@aspect_rules_lint//lint:checkstyle.bzl", "checkstyle_action")
load("@aspect_rules_lint//lint/private:lint_aspect.bzl", "LintOptionsInfo", "noop_lint_action", "output_files", "should_visit")
load("@rules_java//java:defs.bzl", "JavaInfo")

_MAIN_SRCS = "/src/main/java/"

def _main_srcs(rule):
    if not hasattr(rule.attr, "srcs"):
        return []
    return [f for src in rule.attr.srcs for f in src.files.to_list() if f.is_source and _MAIN_SRCS in "/" + f.path]

def _checkstyle_impl(target, ctx):
    if not should_visit(ctx.rule, ["java_library"]) or "no-checkstyle" in ctx.rule.attr.tags:
        return []
    srcs = [f for f in _main_srcs(ctx.rule) if f.extension == "java"]
    if not srcs:
        return []
    outputs, info = output_files("AspectRulesLintCheckstyle", target, ctx)
    for out, fmt in [(outputs.human, "plain"), (outputs.machine, "sarif")]:
        checkstyle_action(ctx, ctx.executable._checkstyle, srcs, ctx.file._config, ctx.files._data, out.out, out.exit_code, ["-f", fmt])
    return [info]

checkstyle = aspect(
    implementation = _checkstyle_impl,
    attrs = {
        "_options": attr.label(default = "@aspect_rules_lint//lint:options", providers = [LintOptionsInfo]),
        "_checkstyle": attr.label(default = "//tools-bazel/lint:checkstyle", executable = True, cfg = "exec"),
        "_config": attr.label(default = "//tools-bazel/lint:checkstyle_config", allow_single_file = True),
        "_data": attr.label_list(default = ["//build-tools:src/main/resources/checkstyle/common-suppressions.xml"], allow_files = True),
    },
)

# The -Pjenkins spotbugs-maven-plugin settings: effort Max, threshold High.
# The plugin also passes -nested:false. No exclude filter.
_SPOTBUGS_FLAGS = ["-effort:max", "-high", "-nested:false", "-exitcode"]

def _spotbugs_action(ctx, jars, classpath, out, exit_code):
    cp_file = ctx.actions.declare_file("%s.%s.spotbugs_auxclasspath" % (ctx.label.name, out.basename))
    cp_args = ctx.actions.args().set_param_file_format("multiline").add_all(classpath, map_each = _path)
    ctx.actions.write(cp_file, cp_args)
    args = ctx.actions.args()
    args.add_all(_SPOTBUGS_FLAGS)
    args.add("-auxclasspathFromFile", cp_file)
    args.add_all(jars)

    # -exitcode ORs 1 (bugs), 2 (missing classes) and 4 (analysis error).
    # Keep bit 2: a missing class means the aux classpath is wrong.
    if exit_code:
        outputs = [out, exit_code]
        command = '"$1" "${@:2}" > %s 2>&1; echo $? > %s' % (out.path, exit_code.path)
    else:
        # fail_on_violation gives no exit-code file: fail the action instead, as rules_lint's checkstyle_action does.
        outputs = [out]
        command = '"$1" "${@:2}" && touch %s' % out.path
    ctx.actions.run_shell(
        inputs = depset(jars + [cp_file], transitive = [classpath]),
        outputs = outputs,
        command = command,
        arguments = [ctx.executable._spotbugs.path, args],
        tools = [ctx.executable._spotbugs],
        mnemonic = "AspectRulesLintSpotbugs",
        progress_message = "Linting %{label} with SpotBugs",
    )

def _path(f):
    return f.path

def _spotbugs_impl(target, ctx):
    if not should_visit(ctx.rule, ["java_library"]) or not _main_srcs(ctx.rule):
        return []
    jars = [j.class_jar for j in target[JavaInfo].outputs.jars]
    outputs, info = output_files("AspectRulesLintSpotbugs", target, ctx)
    if not jars:
        noop_lint_action(ctx, outputs)
        return [info]

    # Maven's compile classpath: full jars where there are any (header jars lack
    # method bodies), then header jars for neverlink (provided) deps.
    java_info = target[JavaInfo]
    classpath = depset(transitive = [java_info.transitive_runtime_jars, java_info.transitive_compile_time_jars], order = "preorder")
    for out in [outputs.human, outputs.machine]:
        _spotbugs_action(ctx, jars, classpath, out.out, out.exit_code)
    return [info]

spotbugs = aspect(
    implementation = _spotbugs_impl,
    attrs = {
        "_options": attr.label(default = "@aspect_rules_lint//lint:options", providers = [LintOptionsInfo]),
        "_spotbugs": attr.label(default = "//tools-bazel/lint:spotbugs", executable = True, cfg = "exec"),
    },
)
