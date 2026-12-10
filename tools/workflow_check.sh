#!/usr/bin/env bash
# Things about the workflows that only GitHub finds out, and finds out late.
#
# actionlint reads one file at a time. It cannot see that a reusable workflow
# asks for a permission its caller does not grant, and GitHub answers that with
# a startup_failure: the run appears with ZERO jobs, no logs, and the message
# "Error calling workflow". Nothing local reproduces it and the matrix is gone.
#
# It cost exactly one round: _itch.yml moved into the build image for butler,
# which needs `packages: read`, and the `itch` job in ci.yml did not grant it.
#
# Usage: tools/workflow_check.sh [root]   (from the repo root)
#
# `root` is a directory holding a .github/workflows/ to check instead of this
# one. It exists so tests/configure_test.py can point this at a fixture with a
# caller that forgets `secrets: inherit` and WATCH IT GO RED -- a checker
# nobody has seen fail is a hope with a name, and this one had a branch that
# could not fail at all (see the PyYAML note below).

set -uo pipefail
cd "${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}" || exit 1

python3 - <<'PY'
import os, pathlib, re, sys

# A gate that cannot fail is not a gate. This check ran green in CI for months
# having done NOTHING: the build image had no PyYAML, so it took the skip
# branch below and printed a line that reads like a pass. Inside the image --
# which is exactly where it matters, because the failure it catches is a
# startup_failure with zero jobs and no logs -- a missing PyYAML is now the
# error, not an excuse. The image ships python3-yaml.
#
# On a laptop without it, it stays a skip: this has to be installable-free for
# somebody who has just cloned the repository.
IN_IMAGE = pathlib.Path("/etc/rmp-image-build.json").is_file()

try:
    import yaml
except ImportError:
    if IN_IMAGE:
        print("FAIL: PyYAML is missing INSIDE the build image, so this check cannot run.")
        print("      It is the only thing that catches a reusable workflow asking for a")
        print("      permission its caller does not grant -- which GitHub answers with a")
        print("      run that has zero jobs and no logs. Add python3-yaml to the image.")
        sys.exit(1)
    print("  skip  PyYAML not installed (install it, or run this inside the build image)")
    sys.exit(0)

# contents and metadata are granted by default, so a caller that says nothing
# still has them. Everything else has to be asked for explicitly, and that is
# the whole failure mode: the callee asks, the caller never granted, GitHub
# refuses to start the run.
DEFAULTED = {"contents", "metadata"}

# A permission is a LEVEL, and GitHub refuses a called workflow that asks for
# more than its caller allows: `packages: write` under a caller's `packages:
# read` is the same startup failure as no `packages` at all -- and the names
# of the scopes alone could not see it. `permissions:` is a map, or one of the
# two strings read-all and write-all (a traceback here before), and a job that
# says nothing has its workflow's.
LEVELS = {"none": 0, "read": 1, "write": 2}
WORD = {0: "none", 1: "read", 2: "write"}
ALL = {"read-all": 1, "write-all": 2}


def declared(job, workflow):
    """The permissions a caller's job runs with: its own, else its workflow's,
    else None -- nothing declared, and the repository's default applies."""
    if "permissions" in job:
        return job["permissions"]
    return workflow.get("permissions")


def level(permissions, scope):
    """What `permissions` lets `scope` do, 0 to 2."""
    if permissions is None:
        return 1 if scope in DEFAULTED else 0
    if isinstance(permissions, str):
        return ALL.get(permissions, 0)
    if not isinstance(permissions, dict):
        return 0
    if scope == "metadata":
        return max(1, LEVELS.get(str(permissions.get(scope)), 0))
    return LEVELS.get(str(permissions.get(scope)), 0)


def asked(permissions, into):
    """Add what `permissions` asks for to `into`, scope -> level; a string
    asks for every scope, as "*"."""
    if isinstance(permissions, str):
        into["*"] = max(into.get("*", 0), ALL.get(permissions, 0))
    elif isinstance(permissions, dict):
        for scope, value in permissions.items():
            into[scope] = max(into.get(scope, 0), LEVELS.get(str(value), 0))


def short_of(granted, wanted):
    """(scope, level) for each scope the caller grants less of than asked."""
    out = []
    for scope, want in sorted(wanted.items()):
        if scope == "*":
            # Every scope: only the same string, or more, grants that.
            have = ALL.get(granted, 0) if isinstance(granted, str) else 0
        else:
            have = level(granted, scope)
        if have < want:
            out.append((scope, want))
    return out


def workflow_call(callee):
    """The callee's `on: workflow_call:` block, {} when it has nothing under
    it -- which is a reusable workflow GitHub runs, and was a traceback here."""
    on = callee.get("on") or callee.get(True) or {}
    if not isinstance(on, dict):
        return {}
    return on.get("workflow_call") or {}

fails = 0
checked = 0
for caller_path in sorted(pathlib.Path(".github/workflows").glob("*.yml")):
    caller = yaml.safe_load(caller_path.read_text(encoding="utf-8")) or {}
    for job_name, job in (caller.get("jobs") or {}).items():
        uses = job.get("uses")
        if not uses or not uses.startswith("./"):
            continue
        callee_path = pathlib.Path(uses[2:])
        if not callee_path.is_file():
            print(f"  FAIL  {caller_path.name}: {job_name} calls {uses}, which does not exist")
            fails += 1
            continue
        callee = yaml.safe_load(callee_path.read_text(encoding="utf-8")) or {}

        wanted: dict = {}
        asked(callee.get("permissions"), wanted)
        for sub in (callee.get("jobs") or {}).values():
            asked(sub.get("permissions"), wanted)
        granted = declared(job, caller)
        missing = short_of(granted, wanted)
        checked += 1
        if missing:
            said = sorted(f"{WORD[want]}-all" if scope == "*" else f"{scope}: {WORD[want]}"
                          for scope, want in missing)
            print(f"  FAIL  {caller_path.name}: job '{job_name}' calls {callee_path.name}, "
                  f"which asks for {said} and is not granted it")
            fix = {scope: want for scope, want in wanted.items() if scope != "*"}
            for scope in (granted if isinstance(granted, dict) else {}):
                fix[scope] = max(fix.get(scope, 0), level(granted, scope))
            if "*" in wanted:
                print(f"        give that job:  permissions: {WORD[wanted['*']]}-all")
            else:
                print("        give that job:  permissions:\n                          "
                      + "\n                          ".join(f"{k}: {WORD[v]}"
                                                           for k, v in sorted(fix.items())))
            fails += 1

        # And the inputs, which actionlint does check but only sometimes.
        inputs = workflow_call(callee).get("inputs") or {}
        names = set(inputs)
        required = {k for k, v in inputs.items() if isinstance(v, dict) and v.get("required")}
        passed = set((job.get("with") or {}).keys())
        unknown = passed - names
        absent = required - passed
        if unknown:
            print(f"  FAIL  {caller_path.name}: job '{job_name}' passes {sorted(unknown)} "
                  f"to {callee_path.name}, which does not declare it")
            fails += 1
        if absent:
            print(f"  FAIL  {caller_path.name}: job '{job_name}' does not pass "
                  f"{sorted(absent)}, which {callee_path.name} requires")
            fails += 1

        # And the secrets, which is failure mode #2 in ci.yml's own header:
        # "Called workflows get no secrets unless you say `secrets: inherit`.
        # Miss it and the signing / butler / GCP steps all quietly take their
        # 'not configured, skipping' branch and the pipeline looks green."
        # Nothing checked it. A silent skip is the worst outcome available --
        # it is not even a red run to go and read.
        callee_text = callee_path.read_text(encoding="utf-8")
        used = sorted({m for m in re.findall(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)", callee_text)
                       if m != "GITHUB_TOKEN"})  # always present, never inherited
        declared_secrets = set(workflow_call(callee).get("secrets") or {})
        needed = sorted(set(used) | declared_secrets)
        if needed:
            given = job.get("secrets")
            if given == "inherit":
                pass
            elif isinstance(given, dict):
                still = [s for s in needed if s not in given]
                if still:
                    print(f"  FAIL  {caller_path.name}: job '{job_name}' passes an explicit "
                          f"secrets map to {callee_path.name}, which also reads {still}")
                    fails += 1
            else:
                print(f"  FAIL  {caller_path.name}: job '{job_name}' calls {callee_path.name}, "
                      f"which reads {needed}, without `secrets: inherit`")
                print("        Those steps will silently take their "
                      "'not configured, skipping' branch and the run will be green.")
                fails += 1

# A pwsh step ENDS with the last native exit code: the runner appends
# `exit $LASTEXITCODE` to the script. So a step that runs a command expecting
# it to fail -- `rmp.ps1 no-such-command`, then `$LASTEXITCODE -ne 2` -- passes
# every check it makes, prints PASS, and fails. The Windows rmp job did exactly
# that. Such a step has to end with `exit 0`.
pwsh_steps = 0
for path in sorted(pathlib.Path(".github/workflows").glob("*.yml")):
    flow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    flow_shell = ((flow.get("defaults") or {}).get("run") or {}).get("shell", "")
    for job_name, job in (flow.get("jobs") or {}).items():
        job_shell = ((job.get("defaults") or {}).get("run") or {}).get("shell", flow_shell)
        for step in job.get("steps") or []:
            shell = str(step.get("shell", job_shell))
            run = str(step.get("run", ""))
            if not shell.startswith(("pwsh", "powershell")) or not run:
                continue
            if not re.search(r"\$LASTEXITCODE\s+-ne\s+[1-9]", run):
                continue
            pwsh_steps += 1
            code = [line.strip() for line in run.splitlines()
                    if line.strip() and not line.strip().startswith("#")]
            if code[-1] != "exit 0":
                print(f"  FAIL  {path.name}: {job_name} / {step.get('name', '?')} expects a "
                      "command to exit non-zero and does not end with `exit 0`")
                print("        The runner ends a pwsh step with the last native exit code,")
                print("        so the step prints its PASS and fails.")
                fails += 1

# A build's errors are on its STDOUT: ninja prints the failed command and what
# the compiler said there, and `cmake --build` passes it on. `> /dev/null`
# after one makes a file that does not compile a red step with nothing in its
# log -- the deep job's property_test build was written that way, and so were
# three of the lint job's. Keep the output, or send it to a log the step
# prints when the build fails. A command continued with `\` is read as the one
# command it is: its redirection on the last line is the build's.
SILENT_BUILD = re.compile(r"(?:\bcmake\s+--build\b|^\s*ninja\b)(?:(?!&&)[^|;\n])*?"
                          r"(?:&>|\b1>|(?<![0-9&])>)\s*/dev/null")
builds = 0
for path in sorted(pathlib.Path(".github/workflows").glob("*.yml")):
    flow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for job_name, job in (flow.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            script = re.sub(r"\\\n\s*", " ", str(step.get("run", "")))
            for line in script.splitlines():
                if re.search(r"\bcmake\s+--build\b|^\s*ninja\b", line):
                    builds += 1
                if SILENT_BUILD.search(line):
                    print(f"  FAIL  {path.name}: {job_name} / {step.get('name', '?')} sends a "
                          f"build's output to /dev/null: {line.strip()}")
                    print("        A compile error is printed on stdout; the step would fail "
                          "and say nothing.")
                    fails += 1

if fails:
    print()
    print(f"FAIL: {fails} problem(s), each one something GitHub reports late: a")
    print("      startup failure has zero jobs and no logs to read afterwards.")
    sys.exit(1)
print(f"  ok    {checked} reusable-workflow call(s): permissions, inputs and secrets agree")
print(f"  ok    {pwsh_steps} pwsh step(s) that expect a failure end with exit 0")
print(f"  ok    {builds} build command(s), none with its output thrown away")
PY
