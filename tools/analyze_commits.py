#!/usr/bin/env python3
"""Check topic commits against the "Commits" rules in HACKING.md."""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PATCH_ROOT = "servo-quickjs/quickjs/"
HEADER = PATCH_ROOT + "quickjs.h"
BINDINGS = "servo-quickjs/src/bindings.rs"
DESIGN = "docs/design.md"
SHIM_ROOT = "mozjs/"
SHIM_TESTS = ("mozjs/tests/", "mozjs/upstream-tests/")
QUICKJS_SCOPES = ("quickjs", "quickjs, mozjs")
UPSTREAM_SUBJECT = re.compile(r"quickjs: (?:update to|.+ from) Bellard QuickJS [0-9a-f]{7,40}")
IDENTITY = re.compile(r"[^<>]+\s+<([^<>\s@]+@[^<>\s@]+)>")
PATCH_ROW = re.compile(r"^\|\s*(Q[0-9]+)\s*\|.*$", re.MULTILINE)
BUILD_CHECKS = (
    ("build", ("cargo", "check", "-p", "mozjs", "--tests"), "."),
    ("format-workspace", ("cargo", "fmt", "--all", "--check"), "."),
    ("format-fuzz", ("cargo", "fmt", "--check"), "fuzz"),
    ("format-contract", ("engine-contract/tools/run.sh", "check-rustfmt"), "."),
)


def git(*args, cwd=None, input=None):
    return subprocess.run(
        ("git", *args), cwd=cwd, input=input, capture_output=True, check=True,
    ).stdout


def decode(data):
    return data.decode("utf-8", errors="replace")


def resolve(ref):
    return decode(git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")).strip()


def finding(rule, status, message, *, evidence=None):
    return {
        "rule": rule,
        "status": status,
        "message": message,
        "evidence": message if evidence is None else evidence,
    }


def parse_trailers(text):
    return [(key.strip().casefold(), value.strip())
            for key, separator, value in (line.partition(":") for line in text.split("\n"))
            if separator]


def identity_email(value):
    match = IDENTITY.fullmatch(value)
    return match[1].casefold() if match else None


def message_findings(trailers, author_email, expected_ai):
    signoffs = [(index, value) for index, (key, value) in enumerate(trailers)
                if key == "signed-off-by"]
    signers = {identity_email(value) for _, value in signoffs}
    if not signoffs:
        yield finding("sign-off", "fail",
                      "Add a Signed-off-by trailer with your name and email (git commit -s).")
    elif None in signers:
        yield finding("sign-off", "fail",
                      "Use the format Signed-off-by: Name <email> for each sign-off.")
    elif author_email.casefold() not in signers:
        yield finding("sign-off", "fail",
                      f"The author, {author_email}, has to sign off (git commit -s).",
                      evidence=[value for _, value in signoffs])
    else:
        yield finding("sign-off", "pass", "The author signed off.")

    unsigned = [value for key, value in trailers
                if key == "co-authored-by" and identity_email(value) not in signers - {None}]
    yield finding("co-author", "fail" if unsigned else "pass",
                  "Each co-author signs off too. An AI agent is no co-author: "
                  "use the AI-assisted trailer instead." if unsigned
                  else "Every co-author signed off.",
                  evidence=unsigned or None)

    ai = [(index, value) for index, (key, value) in enumerate(trailers)
          if key == "ai-assisted"]
    if not ai:
        yield finding("ai-assisted", "fail" if expected_ai else "pass",
                      "Add an AI-assisted trailer because this commit was selected with --ai-assisted."
                      if expected_ai else
                      "No AI-assisted trailer; only commits written with an AI agent need one.")
    elif len(ai) > 1:
        yield finding("ai-assisted", "fail",
                      f"Expected at most one AI-assisted trailer; found {len(ai)}.")
    else:
        index, value = ai[0]
        valid = bool(value) and (not signoffs or index < signoffs[0][0])
        yield finding("ai-assisted", "pass" if valid else "fail",
                      "AI-assisted trailer is present and ordered correctly." if valid
                      else "AI-assisted must be nonempty and precede the first sign-off.")


def design_text(commit):
    if not commit or not git("ls-tree", commit, "--", DESIGN):
        return ""
    return decode(git("show", f"{commit}:{DESIGN}"))


def patch_rows(commit):
    """Returns (patch ID, row) for each row of the patch table in the design doc."""
    text = design_text(commit)
    start = text.find("\n## QuickJS patches\n")
    section = text[start:].split("\n## ", 2)[1] if start >= 0 else ""
    return [(match[1], match[0]) for match in PATCH_ROW.finditer(section)]


def next_patch_id(commit):
    numbers = [int(patch_id[1:]) for patch_id, _ in patch_rows(commit)]
    return f"Q{max(numbers, default=0) + 1}"


def check_patch_files(commit, parent_commit, patch_id, paths, vendored):
    rows = patch_rows(commit)
    parent_rows = patch_rows(parent_commit)
    own_rows = [row for row_id, row in rows if row_id == patch_id]
    other_rows = sorted({row_id for row_id, _ in set(rows) ^ set(parent_rows)} - {patch_id})
    evidence = {
        "new_patch": all(row_id != patch_id for row_id, _ in parent_rows),
        "vendored_paths": vendored,
        "header_changed": HEADER in paths,
        "bindings_changed": BINDINGS in paths,
        "patch_rows": len(own_rows),
        "other_patch_rows": other_rows,
    }
    if len(own_rows) != 1:
        message = (f"Add a row for {patch_id} to the patch table in {DESIGN}." if not own_rows
                   else f"Expected one {patch_id} row in {DESIGN}, but found {len(own_rows)}.")
        return finding("patch-files", "fail", message, evidence=evidence)

    problems = []
    if other_rows:
        problems.append(f"The commit also changes the rows of {', '.join(other_rows)}.")
    if not vendored:
        problems.append(f"The commit names {patch_id} but changes nothing in {PATCH_ROOT}.")
    if evidence["header_changed"] and not evidence["bindings_changed"]:
        problems.append("quickjs.h changed. Check whether the generated bindings need an update.")
    if problems:
        return finding("patch-files", "review", " ".join(problems), evidence=evidence)
    action = "adds" if evidence["new_patch"] else "changes"
    return finding("patch-files", "pass",
                   f"The commit {action} patch {patch_id}, which has a row in {DESIGN}.",
                   evidence=evidence)


def changed_paths(commit):
    return {
        os.fsdecode(path) for path in git(
            "diff-tree", "--root", "--no-commit-id", "--no-renames",
            "--name-only", "-r", "-z", commit,
        ).split(b"\0") if path
    }


def patch_findings(commit, parent_commit, subject, paths):
    scope = subject.partition(":")[0] if ":" in subject else ""
    vendored = sorted(path for path in paths if path.startswith(PATCH_ROOT))
    shim = sorted(path for path in paths
                  if path.startswith(SHIM_ROOT) and not path.startswith(SHIM_TESTS))
    if scope not in QUICKJS_SCOPES:
        if vendored:
            yield finding("scope", "fail",
                          f"Commit changes to {PATCH_ROOT} separately, with a quickjs prefix.",
                          evidence=vendored)
        elif shim and not scope:
            yield finding("scope", "review",
                          "Name the part in the subject: 'mozjs:' for the shim.", evidence=shim)
        return

    if scope == "quickjs" and shim:
        yield finding("scope", "review",
                      "The commit also changes the shim: use the 'quickjs, mozjs' prefix.",
                      evidence=shim)
    elif scope == "quickjs, mozjs" and not shim:
        yield finding("scope", "review",
                      "The commit changes no shim code: use the 'quickjs' prefix.")
    else:
        yield finding("scope", "pass", f"The changed paths match the {scope!r} prefix.")

    named = re.findall(r"\bQ[0-9]+\b", subject)
    suffix = re.search(r"\((Q[0-9]+)\)$", subject)
    if suffix and named == [suffix[1]]:
        patch_id = suffix[1]
        yield finding("patch-id", "pass", f"The subject names patch {patch_id}.",
                      evidence=patch_id)
        yield check_patch_files(commit, parent_commit, patch_id, paths, vendored)
    elif not named and UPSTREAM_SUBJECT.fullmatch(subject):
        yield finding("patch-id", "review",
                      "Check that the commit only takes code from upstream QuickJS, "
                      "and that it updates UPSTREAM if it moves the pin.")
    elif len(named) > 1:
        yield finding("patch-id", "fail",
                      "Name one patch per commit: split a change to several patches.",
                      evidence=named)
    else:
        yield finding("patch-id", "fail",
                      f"End the subject with the patch it changes, such as "
                      f"({next_patch_id(commit)}) for a new one. Code taken from upstream is "
                      f"'quickjs: update to Bellard QuickJS <commit>' or "
                      f"'quickjs: ... from Bellard QuickJS <commit>'.")


def analyze(commit, expected_ai):
    # %P is the parent commit IDs, %ae the author email and %s the subject,
    # followed by the trailers, one "Key: value" per line. %x00 separates the fields.
    metadata = decode(git("show", "-s", "--encoding=UTF-8",
                          "--format=%P%x00%ae%x00%s%x00%(trailers:only,unfold)", commit))
    parent_commit_ids, author_email, subject, trailers = metadata.split("\0", 3)
    parent_commit_ids = parent_commit_ids.split()
    findings = list(message_findings(parse_trailers(trailers), author_email, expected_ai))
    if len(parent_commit_ids) > 1:
        findings.append(finding("linear", "fail",
                                "main is linear: rebase onto it instead of merging."))
    else:
        parent_commit = parent_commit_ids[0] if parent_commit_ids else None
        findings.extend(patch_findings(commit, parent_commit, subject, changed_paths(commit)))
    return {"sha": commit, "subject": subject, "findings": findings}


def run_check(rule, command, cwd, env):
    try:
        result = subprocess.run(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
    except OSError as error:
        return finding(rule, "error", f"Could not start {' '.join(command)}. {error}",
                       evidence={"command": command, "message": str(error)})
    output = decode(result.stdout)
    status = "pass" if result.returncode == 0 else "fail"
    if result.returncode and re.search(
        r"could not (download|resolve host)|failed to (download|fetch)|"
        r"no such command|not installed|was not found in the pkg-config",
        output, re.IGNORECASE,
    ):
        status = "error"
    if status == "pass":
        message = f"{' '.join(command)} completed successfully."
    else:
        message = f"{' '.join(command)} exited with code {result.returncode}."
        if status == "error":
            message += " Check the tools and dependencies listed below."
    return finding(rule, status, message, evidence={
        "command": command, "exit_code": result.returncode,
        "output": output if result.returncode else "",
    })


def check_snapshots(reports):
    if not reports:
        return
    # Keep a failed-to-remove worktree available for recovery.
    directory = Path(tempfile.mkdtemp(prefix="commit-policy-"))
    checkout = directory / "checkout"
    added = False
    try:
        git("worktree", "add", "--detach", str(checkout), reports[0]["sha"])
        added = True
        env = {**os.environ, "CARGO_TARGET_DIR": str(directory / "target")}
        for report in reports:
            git("checkout", "--detach", "--force", report["sha"], cwd=checkout)
            for rule, command, subdir in BUILD_CHECKS:
                report["findings"].append(run_check(rule, command, checkout / subdir, env))
    finally:
        if added:
            git("worktree", "remove", "--force", str(checkout))
        shutil.rmtree(directory)


def escape_data(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text):
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def print_github(reports, errors):
    """Prints GitHub Actions annotations: errors for failures, warnings for results to review."""
    levels = {"fail": "error", "error": "error", "review": "warning"}
    for report in reports:
        for result in report["findings"]:
            level = levels.get(result["status"])
            if not level:
                continue
            title = escape_property(f"Commit policy: {result['rule']}")
            text = f"{report['sha'][:12]} {report['subject']}: {result['message']}"
            print(f"::{level} title={title}::{escape_data(text)}")
            evidence = result["evidence"]
            if isinstance(evidence, dict) and evidence.get("output"):
                token = secrets.token_hex(16)
                print(f"::stop-commands::{token}")
                print(evidence["output"])
                print(f"::{token}::")
    for error in errors:
        print(f"::error title={escape_property('Commit policy')}::{escape_data(error)}")
    print(f"Checked {len(reports)} commits.")


def print_text(reports, errors, verbose):
    for report in reports:
        print(f"{report['sha']} {report['subject']}")
        for result in report["findings"]:
            if result["status"] == "pass" and not verbose:
                continue
            print(f"  {result['status']:7} {result['rule']}: {result['message']}")
            evidence = result["evidence"]
            if isinstance(evidence, dict) and evidence.get("output"):
                for line in evidence["output"].splitlines():
                    print(f"    {line}")
    for error in errors:
        print(error, file=sys.stderr)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="range base (default: origin/main)")
    parser.add_argument("--head", help="range head (default: HEAD)")
    parser.add_argument("--commit", help="analyze one commit")
    parser.add_argument("--ai-assisted", action="append", default=[], metavar="REF",
                        help="require an AI-assisted trailer for this commit (repeatable)")
    parser.add_argument("--format", choices=("text", "json", "github"), default="text",
                        help="github prints GitHub Actions annotations")
    parser.add_argument("--verbose", action="store_true",
                        help="also print the checks that pass (text format)")
    parser.add_argument("--check-build", action="store_true",
                        help="also build and check the formatting of each commit, which runs "
                             "its build scripts: only for commits you trust")
    args = parser.parse_args()
    if args.commit is not None and (args.base is not None or args.head is not None):
        parser.error("--commit cannot be combined with --base or --head")
    return parser, args


def main():
    parser, args = arguments()
    reports = []
    errors = []
    try:
        if decode(git("rev-parse", "--is-shallow-repository")).strip() == "true":
            parser.error("analysis requires complete history; unshallow the repository first")
        if args.commit is not None:
            commits = [resolve(args.commit)]
        else:
            base, head = resolve(args.base or "origin/main"), resolve(args.head or "HEAD")
            commits = decode(git("rev-list", "--topo-order", "--reverse",
                                 f"{base}..{head}")).splitlines()
        expected_ai = {resolve(ref) for ref in args.ai_assisted}
        if expected_ai.difference(commits):
            parser.error("--ai-assisted must identify a selected commit")
        for commit in commits:
            reports.append(analyze(commit, commit in expected_ai))
        if args.check_build:
            check_snapshots(reports)
    except subprocess.CalledProcessError as error:
        errors.append(decode(error.stderr or b"").strip() or str(error))
    except OSError as error:
        errors.append(str(error))

    if args.format == "json":
        print(json.dumps({"schema_version": 1, "commits": reports, "errors": errors}, indent=2))
    elif args.format == "github":
        print_github(reports, errors)
    else:
        print_text(reports, errors, args.verbose)
    statuses = {result["status"] for report in reports for result in report["findings"]}
    if errors or "error" in statuses:
        return 2
    return int("fail" in statuses)


if __name__ == "__main__":
    sys.exit(main())
