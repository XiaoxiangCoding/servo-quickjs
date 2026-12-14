import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "analyze_commits.py"
AUTHOR = ("Ada Author", "ada@example.org")
SIGNOFF = "Signed-off-by: Ada Author <ada@example.org>"
DESIGN_TABLE = ("# Design\n\n| Q9 | Not a patch row |\n\n## QuickJS patches\n\n"
                "| # | Patch | Size |\n|---|---|---|\n| Q1 | First patch | small |\n")


def git_env(author=AUTHOR):
    return {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": author[0],
        "GIT_AUTHOR_EMAIL": author[1],
        "GIT_COMMITTER_NAME": author[0],
        "GIT_COMMITTER_EMAIL": author[1],
    }


class Repo:
    def __init__(self, path):
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.commit(f"init\n\n{SIGNOFF}", {
            "docs/design.md": DESIGN_TABLE,
            "servo-quickjs/quickjs/quickjs.c": "int x;\n",
            "servo-quickjs/quickjs/quickjs.h": "int y;\n",
            "mozjs/src/lib.rs": "\n",
        })

    def git(self, *args, input=None, author=AUTHOR):
        return subprocess.run(("git", *args), cwd=self.path, input=input, env=git_env(author),
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, files, author=AUTHOR):
        for name, content in files.items():
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            self.git("add", name)
        self.git("commit", "-q", "--allow-empty", "--cleanup=verbatim", "-F", "-",
                 input=message, author=author)
        return self.git("rev-parse", "HEAD")

    def change(self, subject, *, body="", trailers=SIGNOFF, files=None, author=AUTHOR):
        files = files or {"servo-quickjs/quickjs/quickjs.c": f"int x; /* {subject} */\n"}
        message = "\n\n".join(part for part in (subject, body, trailers) if part) + "\n"
        return self.commit(message, files, author)

    def run(self, *args):
        return subprocess.run((sys.executable, "-I", str(SCRIPT), *args), cwd=self.path,
                              env=git_env(), capture_output=True, text=True)

    def report(self, commit):
        output = self.run("--commit", commit, "--format", "json")
        return output.returncode, json.loads(output.stdout)


class AnalyzeCommitsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def results(self, commit):
        returncode, report = self.repo.report(commit)
        self.assertEqual(report["errors"], [])
        findings = report["commits"][0]["findings"]
        self.assertEqual(returncode, int(any(f["status"] == "fail" for f in findings)))
        return {finding["rule"]: finding for finding in findings}

    def status(self, commit):
        return {rule: result["status"] for rule, result in self.results(commit).items()}

    def test_follow_up_to_an_existing_patch_passes(self):
        commit = self.repo.change("quickjs: fix the first patch (Q1)")
        status = self.status(commit)
        self.assertEqual(status["patch-id"], "pass")
        self.assertEqual(status["patch-files"], "pass")

    def test_rows_of_other_patches_are_reviewed(self):
        commit = self.repo.change("quickjs: fix the first patch (Q1)", files={
            "servo-quickjs/quickjs/quickjs.c": "int w;\n",
            "docs/design.md": DESIGN_TABLE + "| Q2 | Second patch | small |\n",
        })
        result = self.results(commit)["patch-files"]
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["evidence"]["other_patch_rows"], ["Q2"])

    def test_new_patch_needs_its_row(self):
        commit = self.repo.change("quickjs: a second patch (Q2)")
        self.assertEqual(self.status(commit)["patch-files"], "fail")
        commit = self.repo.change("quickjs: a row outside the patch table (Q9)")
        self.assertEqual(self.status(commit)["patch-files"], "fail")
        commit = self.repo.change("quickjs: a third patch (Q3)", files={
            "servo-quickjs/quickjs/quickjs.c": "int z;\n",
            "docs/design.md": DESIGN_TABLE + "| Q3 | Third patch | small |\n",
        })
        result = self.results(commit)["patch-files"]
        self.assertEqual(result["status"], "pass")
        self.assertTrue(result["evidence"]["new_patch"])

    def test_subject_names_exactly_one_patch(self):
        for subject in ("quickjs: two patches (Q1, Q2)", "quickjs: fix Q1 and the other (Q2)"):
            with self.subTest(subject=subject):
                self.assertEqual(self.status(self.repo.change(subject))["patch-id"], "fail")
        result = self.results(self.repo.change("quickjs: no patch"))["patch-id"]
        self.assertEqual(result["status"], "fail")
        self.assertIn("(Q2)", result["message"])

    def test_upstream_code_is_reviewed(self):
        cases = {
            "quickjs: update to Bellard QuickJS 1febd3c": "review",
            "quickjs: run-test262.c from Bellard QuickJS 535a7c2": "review",
            "quickjs: adjust after syncing with Bellard QuickJS 1febd3c": "fail",
        }
        for subject, expected in cases.items():
            with self.subTest(subject=subject):
                self.assertEqual(self.status(self.repo.change(subject))["patch-id"], expected)

    def test_quickjs_change_under_another_prefix_fails(self):
        self.assertEqual(self.status(self.repo.change("mozjs: a shim change"))["scope"], "fail")

    def test_other_prefixes_without_quickjs_changes_have_no_patch_checks(self):
        status = self.status(self.repo.change("docs: notes", files={"docs/notes.md": "x\n"}))
        self.assertNotIn("scope", status)
        self.assertNotIn("patch-id", status)

    def test_shim_change_without_a_prefix_is_reviewed(self):
        commit = self.repo.change("Fix the shim", files={"mozjs/src/lib.rs": "// fix\n"})
        self.assertEqual(self.status(commit)["scope"], "review")

    def test_shim_tests_are_not_shim_code(self):
        commit = self.repo.change("quickjs: patch with a test (Q1)", files={
            "servo-quickjs/quickjs/quickjs.c": "int t;\n",
            "mozjs/tests/qjs_area.rs": "\n",
        })
        self.assertEqual(self.status(commit)["scope"], "pass")
        commit = self.repo.change("quickjs: patch with its shim use (Q1)", files={
            "servo-quickjs/quickjs/quickjs.c": "int u;\n",
            "mozjs/src/lib.rs": "// use\n",
        })
        self.assertEqual(self.status(commit)["scope"], "review")

    def test_header_without_bindings_is_reviewed(self):
        commit = self.repo.change("quickjs: new declaration (Q1)", files={
            "servo-quickjs/quickjs/quickjs.h": "int v;\n",
        })
        self.assertEqual(self.status(commit)["patch-files"], "review")

    def test_divider_in_the_body_keeps_the_trailers(self):
        commit = self.repo.change(
            "docs: a rule", body="Text.\n\n---\n\nMore text.",
            trailers=f"AI-assisted: Yes (agent session; test)\n{SIGNOFF}",
            files={"docs/notes.md": "y\n"})
        status = self.status(commit)
        self.assertEqual(status["sign-off"], "pass")
        self.assertEqual(status["ai-assisted"], "pass")

    def test_sign_off_by_someone_else_fails(self):
        commit = self.repo.change("docs: x", files={"docs/notes.md": "z\n"},
                                  author=("Other", "other@example.org"))
        self.assertEqual(self.status(commit)["sign-off"], "fail")

    def test_co_author_signs_off_too(self):
        human = ("Co-authored-by: Bo Helper <bo@example.org>\n"
                 f"{SIGNOFF}\nSigned-off-by: Bo Helper <bo@example.org>")
        commit = self.repo.change("docs: shared", trailers=human, files={"docs/a.md": "1\n"})
        self.assertEqual(self.status(commit)["co-author"], "pass")
        agent = f"Co-authored-by: Some Agent <noreply@example.com>\n{SIGNOFF}"
        commit = self.repo.change("docs: agent", trailers=agent, files={"docs/b.md": "2\n"})
        self.assertEqual(self.status(commit)["co-author"], "fail")

    def test_ai_assisted_trailer(self):
        cases = {
            f"AI-assisted:\n{SIGNOFF}": "fail",
            f"{SIGNOFF}\nAI-assisted: Yes (agent session; test)": "fail",
            f"AI-assisted: Yes (one)\nAI-assisted: Yes (two)\n{SIGNOFF}": "fail",
            f"AI-assisted: Yes (agent session; test)\n{SIGNOFF}": "pass",
            f"AI-assisted: Yes (one\u2028AI-assisted: line)\n{SIGNOFF}": "pass",
            SIGNOFF: "pass",
        }
        for index, (trailers, expected) in enumerate(cases.items()):
            commit = self.repo.change(f"docs: case {index}", trailers=trailers,
                                      files={"docs/c.md": f"{index}\n"})
            with self.subTest(trailers=trailers):
                self.assertEqual(self.status(commit)["ai-assisted"], expected)

    def test_log_output_encoding_is_ignored(self):
        self.repo.git("config", "i18n.logOutputEncoding", "UTF-16")
        commit = self.repo.change("docs: encoded", files={"docs/e.md": "e\n"})
        self.assertEqual(self.status(commit)["sign-off"], "pass")

    def test_merge_commit_fails(self):
        self.repo.git("checkout", "-q", "-b", "topic")
        self.repo.change("docs: topic", files={"docs/t.md": "t\n"})
        self.repo.git("checkout", "-q", "main")
        self.repo.change("docs: main", files={"docs/m.md": "m\n"})
        self.repo.git("merge", "-q", "--no-ff", "-m", f"Merge topic\n\n{SIGNOFF}", "topic")
        self.assertEqual(self.status(self.repo.git("rev-parse", "HEAD"))["linear"], "fail")

    def test_github_format_annotates_failures_and_reviews(self):
        base = self.repo.git("rev-parse", "HEAD")
        self.repo.change("quickjs: update to Bellard QuickJS 1febd3c")
        self.repo.change("docs: unsigned", trailers="", files={"docs/u.md": "u\n"})
        output = self.repo.run("--base", base, "--head", "HEAD", "--format", "github")
        self.assertEqual(output.returncode, 1)
        annotations = [line.split("::")[1] for line in output.stdout.splitlines()
                       if line.startswith("::")]
        self.assertEqual(annotations, ["warning title=Commit policy%3A patch-id",
                                       "error title=Commit policy%3A sign-off"])


if __name__ == "__main__":
    unittest.main()
