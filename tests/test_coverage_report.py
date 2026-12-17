"""Behavioral validation of Python-tool coverage and its upload boundary."""
from __future__ import annotations

import contextlib
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "coverage_report", ROOT / ".github/scripts/coverage_report.py",
)
coverage_report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(coverage_report)
SOURCE = b"VALUE = 1\n\ndef decide(flag):\n    if flag:\n        return VALUE\n    return 0\n"
MULTILINE_SOURCE = b'''def decide(value):
    if (
        # This comment is not an executable statement.
        value
        and value > 1
    ):
        return "many"
    elif (
        value == 1
    ):
        return "one"
    return "none"

decide(0)
decide(1)
decide(2)
'''
# Captured from coverage.py 7.18.0 with branch=True for MULTILINE_SOURCE.
# Keep the producer's measurements in this stdlib regression; the temporary
# source root is supplied by document().
MULTILINE_MEASUREMENTS = b'''<lines>
    <line number="1" hits="1" />
    <line number="2" hits="1" branch="true" condition-coverage="100% (2/2)" />
    <line number="7" hits="1" />
    <line number="8" hits="1" branch="true" condition-coverage="100% (2/2)" />
    <line number="11" hits="1" />
    <line number="12" hits="1" />
    <line number="14" hits="1" />
    <line number="15" hits="1" />
    <line number="16" hits="1" />
</lines>'''


class CoverageReportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="arxiv-coverage-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "repository"
        self.scripts = self.root / "scripts"
        self.scripts.mkdir(parents=True)
        self.source = self.scripts / "policy.py"
        self.source.write_bytes(SOURCE)
        self.report = self.base / "raw.xml"

    def document(self, *, filename="policy.py", source_root=None, hits="1"):
        document = ET.Element("coverage", {
            "lines-valid": "1", "lines-covered": str(int(int(hits) > 0)),
            "branches-valid": "0", "branches-covered": "0",
            "line-rate": "1", "branch-rate": "1",
        })
        ET.SubElement(ET.SubElement(document, "sources"), "source").text = (
            str(self.scripts) if source_root is None else source_root
        )
        package = ET.SubElement(ET.SubElement(document, "packages"), "package")
        item = ET.SubElement(ET.SubElement(package, "classes"), "class", {
            "filename": filename, "name": "untrusted-class-name",
        })
        ET.SubElement(ET.SubElement(item, "lines"), "line", {"number": "1", "hits": hits})
        return document

    def write(self, document):
        self.report.write_bytes(ET.tostring(document, encoding="utf-8"))

    def validate(self, document, **kwargs):
        self.write(document)
        return coverage_report.validate_report(self.report, self.root, **kwargs)

    def reject(self, document, reason):
        with self.assertRaisesRegex(ValueError, reason):
            self.validate(document)

    def test_normalizes_real_source_and_reports_digests_without_provider_claim(self):
        exported, receipt = self.validate(
            self.document(), required_covered_files=("scripts/policy.py",),
        )
        document = ET.fromstring(exported)
        self.assertEqual(document.find("./sources/source").text, ".")
        self.assertEqual(document.find(".//class").get("filename"), "scripts/policy.py")
        self.assertNotIn(str(self.root).encode(), exported)
        self.assertNotIn(b"untrusted-class-name", exported)
        self.assertEqual(receipt["files"][0]["sha256"], hashlib.sha256(SOURCE).hexdigest())
        self.assertEqual(receipt["coverage_sha256"], hashlib.sha256(exported).hexdigest())
        self.assertEqual(receipt["raw_report_sha256"],
                         hashlib.sha256(self.report.read_bytes()).hexdigest())
        self.assertEqual(receipt["coverage_bytes"], len(exported))
        self.assertEqual(receipt["file_count"], 1)
        self.assertEqual(receipt["lines_valid"], 1)
        self.assertEqual(receipt["lines_covered"], 1)
        self.assertIs(receipt["provider_ingestion_verified"], False)
        self.report.write_bytes(exported)
        second, second_receipt = coverage_report.validate_report(self.report, self.root)
        self.assertEqual(second, exported)
        self.assertEqual(second_receipt["files"], receipt["files"])

    def test_accepts_and_preserves_measured_branch_counts(self):
        document = self.document()
        line = document.find(".//line")
        line.set("branch", "true")
        line.set("condition-coverage", "50% (1/2)")
        document.set("branches-valid", "2")
        document.set("branches-covered", "1")
        exported, receipt = self.validate(document)
        self.assertEqual(receipt["branches_valid"], 2)
        self.assertEqual(receipt["branches_covered"], 1)
        self.assertEqual(ET.fromstring(exported).find(".//line").get("condition-coverage"),
                         "50% (1/2)")

    def multiline_document(self):
        self.source.write_bytes(MULTILINE_SOURCE)
        document = self.document()
        document.attrib.update({
            "lines-valid": "9", "lines-covered": "9",
            "branches-valid": "4", "branches-covered": "4",
        })
        lines = document.find(".//lines")
        lines.clear()
        lines.extend(ET.fromstring(MULTILINE_MEASUREMENTS))
        return document

    def test_accepts_coveragepy_multiline_statement_starts(self):
        document = self.multiline_document()
        source_sha = self.commit_source()
        exported, receipt = self.validate(
            document, source_tree=coverage_report._source_tree(self.root, source_sha),
            required_covered_files=("scripts/policy.py",),
        )
        self.assertEqual(receipt["lines_valid"], 9)
        self.assertEqual(receipt["lines_covered"], 9)
        self.assertEqual(receipt["branches_valid"], 4)
        self.assertEqual(receipt["branches_covered"], 4)
        self.assertIs(receipt["tested_commit_tree_verified"], True)
        actual = [line.attrib for line in ET.fromstring(exported).findall(".//line")]
        expected = [line.attrib for line in ET.fromstring(MULTILINE_MEASUREMENTS)]
        self.assertEqual(actual, expected)

    def test_rejects_nonstatement_and_duplicate_multiline_measurements(self):
        for number in ("3", "4", "5", "6", "9", "10", "13", "17"):
            with self.subTest(number=number):
                document = self.multiline_document()
                document.find(".//lines")[1].set("number", number)
                self.reject(document, "invalid_or_duplicate_executable_line")
        document = self.multiline_document()
        document.find(".//lines")[1].set("number", "1")
        self.reject(document, "invalid_or_duplicate_executable_line")

    def test_rejects_empty_malformed_non_cobertura_and_entity_documents(self):
        for raw in (
            b"", b" \n", b"<coverage>", b"<report/>", b"\0",
            b'<!DOCTYPE coverage [<!ENTITY x "value">]><coverage/>',
        ):
            with self.subTest(raw=raw):
                self.report.write_bytes(raw)
                with self.assertRaises((ValueError, ET.ParseError)):
                    coverage_report.validate_report(self.report, self.root)

    def test_rejects_report_without_source_classes_or_executed_lines(self):
        document = self.document()
        document.find(".//classes").clear()
        self.reject(document, "no_source_classes")
        self.reject(self.document(hits="0"), "no_executed_tool_lines")
        document = self.document()
        document.find(".//lines").clear()
        document.set("lines-valid", "0")
        document.set("lines-covered", "0")
        self.reject(document, "no_executed_tool_lines")

    def test_rejects_test_only_generated_and_non_python_sources(self):
        for filename in (
            "tests/test_policy.py", "scripts/test_policy.py", "scripts/policy_test.py",
            "scripts/test.py", "scripts/tests/policy.py", "scripts/fixtures/policy.py",
            ".generated/policy.py", "scripts/policy.txt",
        ):
            with self.subTest(filename=filename):
                path = self.root / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(SOURCE)
                self.reject(self.document(filename=filename, source_root="."),
                            "non_tool_or_test_source")

    def test_rejects_missing_ambiguous_and_escaping_source_paths(self):
        for filename in (
            "missing.py", "../policy.py", "/tmp/policy.py", "scripts//policy.py",
            "scripts/./policy.py", r"scripts\policy.py", "C:/policy.py",
        ):
            with self.subTest(filename=filename):
                self.reject(self.document(filename=filename),
                            "invalid_source_path|missing_or_ambiguous_source")
        (self.root / "policy.py").write_bytes(SOURCE)
        self.reject(self.document(), "missing_or_ambiguous_source")
        (self.root / "policy.py").unlink()
        for source_root in ("..", str(self.base), "../repository/scripts", ""):
            with self.subTest(source_root=source_root):
                self.reject(self.document(source_root=source_root),
                            "source_root_escape|invalid_source_root")

    def test_rejects_source_and_report_symlinks(self):
        linked = self.scripts / "linked.py"
        linked.symlink_to(self.source)
        self.reject(self.document(filename="linked.py"), "linked_or_escaping_source")
        outside = self.base / "outside.py"
        outside.write_bytes(SOURCE)
        linked.unlink()
        linked.symlink_to(outside)
        self.reject(self.document(filename="linked.py"), "linked_or_escaping_source")
        self.write(self.document())
        alias = self.base / "linked.xml"
        alias.symlink_to(self.report)
        with self.assertRaisesRegex(ValueError, "linked_input"):
            coverage_report.validate_report(alias, self.root)

    def test_rejects_duplicate_sources_and_line_numbers(self):
        document = self.document()
        classes = document.find(".//classes")
        classes.append(ET.fromstring(ET.tostring(classes[0])))
        self.reject(document, "duplicate_source")
        document = self.document()
        lines = document.find(".//lines")
        lines.append(ET.fromstring(ET.tostring(lines[0])))
        self.reject(document, "invalid_or_duplicate_executable_line")

    def test_rejects_out_of_range_blank_and_comment_only_lines(self):
        self.source.write_bytes(b"# comment\n\nVALUE = 1\n")
        for number in ("0", "1", "2", "4", "999999"):
            with self.subTest(number=number):
                document = self.document()
                document.find(".//line").set("number", number)
                self.reject(document, "invalid_or_duplicate_executable_line")

    def test_rejects_invalid_counts_and_inconsistent_report_totals(self):
        for field in ("number", "hits"):
            for value in ("-1", "1.5", "nan", "", "01", "9" * 19):
                with self.subTest(field=field, value=value):
                    document = self.document()
                    document.find(".//line").set(field, value)
                    self.reject(document, "invalid_count")
        for field in ("lines-valid", "lines-covered", "branches-valid", "branches-covered"):
            with self.subTest(field=field):
                document = self.document()
                document.set(field, "99")
                self.reject(document, "inconsistent_report_totals")

    def test_rejects_malformed_or_inconsistent_branch_evidence(self):
        for condition in (None, "100", "100% (0/2)", "50% (3/2)", "0% (0/0)"):
            with self.subTest(condition=condition):
                document = self.document()
                line = document.find(".//line")
                line.set("branch", "true")
                if condition is not None:
                    line.set("condition-coverage", condition)
                self.reject(document, "branch_counts|branch_percentage")
        document = self.document()
        document.find(".//line").set("condition-coverage", "100% (2/2)")
        self.reject(document, "unexpected_branch_counts")

    def test_requires_selected_worker_measured_source_with_positive_hits(self):
        with self.assertRaisesRegex(ValueError, "required_source_not_covered"):
            self.validate(self.document(),
                          required_covered_files=("scripts/never_measured.py",))

    def test_inspection_does_not_execute_source(self):
        marker = self.base / "must-not-exist"
        self.source.write_text(f"open({str(marker)!r}, 'w').write('executed')\n", encoding="utf-8")
        self.validate(self.document())
        self.assertFalse(marker.exists())

    def test_rejects_oversized_input_and_invalid_source_syntax(self):
        with mock.patch.object(coverage_report, "MAX_REPORT_BYTES", 1):
            self.reject(self.document(), "invalid_input_size_or_type")
        self.source.write_text("def broken(:\n", encoding="utf-8")
        with self.assertRaises(SyntaxError):
            self.validate(self.document())

    def commit_source(self):
        if hasattr(self, "source_sha"):
            return self.source_sha
        command = ["git", "-c", "user.name=Coverage Test",
                   "-c", "user.email=coverage-test@example.invalid",
                   "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                   "-C", str(self.root)]
        for args in (["init", "--quiet"], ["add", "scripts"],
                     ["commit", "--quiet", "-m", "Fixture policy source"]):
            subprocess.run([*command, *args], check=True, capture_output=True, timeout=15)
        self.source_sha = subprocess.run(
            [*command, "rev-parse", "HEAD"], check=True, capture_output=True,
            text=True, timeout=15,
        ).stdout.strip()
        return self.source_sha

    def test_tested_commit_rejects_untracked_and_changed_source_bytes(self):
        selected = self.commit_source()
        tree = coverage_report._source_tree(self.root, selected)
        _, receipt = self.validate(self.document(), source_tree=tree)
        self.assertIs(receipt["tested_commit_tree_verified"], True)
        self.assertEqual(receipt["files"][0]["git_blob_sha1"], tree["scripts/policy.py"])
        (self.scripts / "untracked.py").write_bytes(SOURCE)
        with self.assertRaisesRegex(ValueError, "source_absent_from_tested_commit"):
            self.validate(self.document(filename="untracked.py"), source_tree=tree)
        self.source.write_bytes(SOURCE.replace(b"VALUE = 1", b"VALUE = 2"))
        with self.assertRaisesRegex(ValueError, "source_changed_since_tested_commit"):
            self.validate(self.document(), source_tree=tree)

    def test_rejects_omitted_tracked_tools_from_the_denominator(self):
        (self.scripts / "unexecuted.py").write_bytes(b"VALUE = 2\n")
        tree = coverage_report._source_tree(self.root, self.commit_source())
        with self.assertRaisesRegex(ValueError, "incomplete_tested_source_inventory"):
            self.validate(self.document(), source_tree=tree)

    def test_preserves_unexecuted_tracked_tools_and_requires_real_child_hits(self):
        (self.scripts / "unexecuted.py").write_bytes(b"VALUE = 2\n")
        tree = coverage_report._source_tree(self.root, self.commit_source())
        document = self.document()
        document.set("lines-valid", "2")
        item = ET.SubElement(document.find(".//classes"), "class", {
            "filename": "unexecuted.py",
        })
        ET.SubElement(ET.SubElement(item, "lines"), "line", {"number": "1", "hits": "0"})
        exported, receipt = self.validate(document, source_tree=tree)
        self.assertEqual(receipt["file_count"], 2)
        self.assertEqual(receipt["lines_valid"], 2)
        self.assertEqual(receipt["lines_covered"], 1)
        self.assertIs(receipt["complete_tested_source_inventory"], True)
        unexecuted = ET.fromstring(exported).find(".//class[@filename='scripts/unexecuted.py']")
        self.assertEqual(unexecuted.find(".//line").get("hits"), "0")
        with self.assertRaisesRegex(ValueError, "required_source_not_covered"):
            self.validate(document, source_tree=tree,
                          required_covered_files=("scripts/unexecuted.py",))

    def test_cli_rejects_unreadable_tested_commit_without_exporting_artifacts(self):
        result, output, receipt, _, stderr = self.invoke(source_sha="a" * 40)
        self.assertEqual(result, 2, stderr)
        self.assertIn("unreadable_tested_commit_tree", stderr)
        self.assertFalse(output.exists())
        self.assertFalse(receipt.exists())

    def invoke(self, *, output=None, receipt=None, source_sha=None):
        self.write(self.document())
        if source_sha is None:
            source_sha = self.commit_source()
        output = output or self.base / "coverage.xml"
        receipt = receipt or self.base / "coverage-validation.json"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = coverage_report.main([
                "--input", str(self.report), "--root", str(self.root),
                "--output", str(output), "--receipt", str(receipt),
                "--source-sha", source_sha,
                "--required-covered-file", "scripts/policy.py",
            ])
        return result, output, receipt, stdout.getvalue(), stderr.getvalue()

    def test_cli_binds_tested_sha_and_writes_only_new_external_outputs(self):
        result, output, receipt, stdout, stderr = self.invoke()
        self.assertEqual(result, 0, stderr)
        self.assertEqual(json.loads(stdout)["source_sha"], self.source_sha)
        saved = json.loads(receipt.read_text())
        self.assertEqual(saved["source_sha"], self.source_sha)
        self.assertIs(saved["tested_commit_tree_verified"], True)
        self.assertEqual(saved["coverage_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
        original = output.read_bytes()
        again = self.invoke()
        self.assertEqual(again[0], 2)
        self.assertEqual(output.read_bytes(), original)

    def test_cli_rejects_output_in_repository_duplicate_outputs_and_invalid_sha(self):
        for options in (
            {"output": self.root / "coverage.xml"},
            {"output": self.base / "same", "receipt": self.base / "same"},
            {"source_sha": "refs/pull/3/merge"},
        ):
            with self.subTest(options=options):
                result, output, receipt, _, stderr = self.invoke(**options)
                self.assertEqual(result, 2, stderr)
                self.assertFalse(output.exists())
                self.assertFalse(receipt.exists())


class CoverageWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (ROOT / ".github/workflows/readiness.yml").read_text()
        cls.producer = cls.workflow.split("\n  python-coverage:\n", 1)[1].split(
            "\n  publish-python-coverage:\n", 1,
        )[0]
        cls.publisher = cls.workflow.split("\n  publish-python-coverage:\n", 1)[1]
        scripts = re.findall(r"python3 - <<'PY'\n(.*?)\n          PY\n", cls.publisher, re.S)
        if len(scripts) != 1:
            raise AssertionError("publisher must use its single inline artifact verifier")
        cls.verifier = compile(textwrap.dedent(scripts[0]), "artifact-verifier", "exec")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="arxiv-upload-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.report = b'<coverage lines-valid="1" lines-covered="1"/>\n'
        self.receipt = {
            "status": "validated", "source_sha": "a" * 40,
            "tested_commit_tree_verified": True, "complete_tested_source_inventory": True,
            "coverage_sha256": hashlib.sha256(self.report).hexdigest(),
            "coverage_bytes": len(self.report),
            "file_count": 1, "lines_valid": 1, "lines_covered": 1,
        }
        (self.root / "coverage.xml").write_bytes(self.report)
        self.write_receipt()

    def write_receipt(self):
        (self.root / "coverage-validation.json").write_text(json.dumps(self.receipt))

    def verify(self, *, root=None, source_sha=None):
        with mock.patch.dict(os.environ, {
            "COVERAGE_UPLOAD_DIR": str(root or self.root),
            "COVERAGE_SOURCE_SHA": source_sha or "a" * 40,
        }):
            exec(self.verifier, {})

    def test_inline_artifact_verifier_accepts_the_bound_report(self):
        self.verify()

    def test_inline_artifact_verifier_rejects_modified_or_relabelled_reports(self):
        for field, value in (
            ("source_sha", "b" * 40), ("coverage_sha256", "0" * 64),
            ("coverage_bytes", len(self.report) + 1), ("status", "uploaded"),
            ("tested_commit_tree_verified", False), ("complete_tested_source_inventory", False),
            ("lines_covered", 0), ("lines_valid", True), ("file_count", "1"),
        ):
            with self.subTest(field=field):
                previous = self.receipt[field]
                self.receipt[field] = value
                self.write_receipt()
                with self.assertRaises(ValueError):
                    self.verify()
                self.receipt[field] = previous
        self.write_receipt()
        (self.root / "coverage.xml").write_bytes(self.report + b"<!-- altered -->")
        with self.assertRaises(ValueError):
            self.verify()

    def test_inline_artifact_verifier_rejects_unexpected_empty_and_linked_files(self):
        extra = self.root / "untrusted.py"
        extra.write_text("raise RuntimeError('must not execute')\n")
        with self.assertRaisesRegex(ValueError, "unexpected artifact contents"):
            self.verify()
        extra.unlink()
        report = self.root / "coverage.xml"
        report.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "invalid artifact file"):
            self.verify()
        report.unlink()
        report.symlink_to(self.root / "coverage-validation.json")
        with self.assertRaises(OSError):
            self.verify()
        with self.assertRaisesRegex(ValueError, "invalid measured commit"):
            self.verify(source_sha="refs/pull/3/merge")

    def test_publication_waits_for_native_gates_and_uses_only_the_bound_artifact(self):
        self.assertIn("needs: [python-coverage, arxiv-texlive-matrix, readiness, semantic-html]",
                      self.publisher)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository",
                      self.publisher)
        self.assertNotIn("actions/checkout@", self.publisher)
        self.assertNotIn("uses: ./", self.publisher)
        self.assertNotIn("pip install", self.publisher)
        self.assertNotIn("continue-on-error", self.producer + self.publisher)
        self.assertEqual(self.publisher.count("run: |"), 1)
        self.assertNotIn("id-token:", self.producer)
        self.assertIn("id-token: write", self.publisher)
        self.assertIn("artifact-ids: ${{ needs.python-coverage.outputs.coverage-artifact-id || '0' }}",
                      self.publisher)
        self.assertIn("digest-mismatch: error", self.publisher)
        self.assertIn("override_commit: ${{ needs.python-coverage.outputs.coverage-source-sha }}",
                      self.publisher)
        self.assertIn("COVERAGE_SOURCE_SHA: ${{ needs.python-coverage.outputs.coverage-source-sha }}",
                      self.publisher)
        self.assertIn("files: ${{ runner.temp }}/arxiv-python-coverage/coverage.xml", self.publisher)
        self.assertIn("version: v11.3.2", self.publisher)
        for field in ("use_oidc", "disable_search", "disable_file_fixes", "fail_ci_if_error"):
            self.assertIn(f"{field}: true", self.publisher)
        self.assertIn("plugins: noop", self.publisher)
        self.assertNotRegex(self.publisher, r"(?m)^\s+token:")
        for action in re.findall(r"uses: ([^\s]+)", self.producer + self.publisher):
            self.assertRegex(action, r"^[A-Za-z0-9_./-]+@[0-9a-f]{40}$")

    def test_producer_measures_children_without_relabelling_the_tested_merge(self):
        self.assertIn(".venv-arxiv/bin/python -m unittest discover -s tests -v", self.producer)
        self.assertIn("COVERAGE_PROCESS_START: ${{ github.workspace }}/.coveragerc", self.producer)
        self.assertIn("process_startup()", self.producer)
        self.assertIn("--require-hashes -r tooling/coverage-requirements.txt", self.producer)
        self.assertIn('test "$tested_sha" = "$GITHUB_SHA"', self.producer)
        self.assertIn('tested_sha=$(git rev-parse HEAD)', self.producer)
        self.assertIn('--source-sha "$tested_sha"', self.producer)
        self.assertIn("--required-covered-file scripts/validate_arxiv.py", self.producer)
        self.assertNotIn("pull_request.head.sha", self.producer)
        self.assertIn("if-no-files-found: error", self.producer)

    def test_runner_paths_are_initialized_after_job_start(self):
        # GitHub validates job-level env before assigning a runner. This caught
        # the actual zero-job workflow failure even though YAML parsing passed.
        job_env = r"(?m)^    env:\n((?: {6}[^\n]*\n| *\n)+)"
        runner_expression = r"\$\{\{[^}]*\brunner(?:\.|\[)"
        invalid = "    env:\n      ARXIV_COVERAGE_DATA: ${{ runner.temp }}/.coverage\n"
        self.assertRegex(re.findall(job_env, invalid)[0], runner_expression)
        for block in re.findall(job_env, self.workflow):
            self.assertNotRegex(block, runner_expression)
        initializer = self.producer.split(
            "- name: Initialize coverage runtime paths\n", 1,
        )[1].split("\n      - ", 1)[0]
        self.assertIn('"$RUNNER_TEMP" >> "$GITHUB_ENV"', initializer)
        self.assertIn('"$GITHUB_WORKSPACE" >> "$GITHUB_ENV"', initializer)
        self.assertIn("ARXIV_COVERAGE_SOURCE=%s/scripts\\n", initializer)
        self.assertIn("ARXIV_COVERAGE_DATA=%s/arxiv-python-measurement/.coverage\\n", initializer)
        self.assertLess(self.producer.index("Initialize coverage runtime paths"),
                        self.producer.index("Install isolated coverage tooling"))
        output = self.root / "github-env"
        output.write_text("EXISTING=kept\n")
        workspace, temporary = self.root / "source with spaces", self.root / "runner temp"
        subprocess.run(
            ["bash", "-e", "-c", textwrap.dedent(initializer.split("run: |\n", 1)[1])],
            check=True, capture_output=True, env={**os.environ, "GITHUB_ENV": str(output),
                "GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(temporary)},
        )
        self.assertEqual(output.read_text().splitlines(), [
            "EXISTING=kept", f"ARXIV_COVERAGE_SOURCE={workspace}/scripts",
            f"ARXIV_COVERAGE_DATA={temporary}/arxiv-python-measurement/.coverage",
        ])


if __name__ == "__main__":
    unittest.main()
