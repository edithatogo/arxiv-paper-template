"""Validate and normalize authored Python-tool Cobertura measurements.

Validation reads source without executing it. The workflow separately binds
successful test execution and the tested commit; provider ingestion is external.
"""
from __future__ import annotations
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tokenize
import types
import xml.etree.ElementTree as ET

MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
INTEGER = re.compile(r"0|[1-9][0-9]*")
CONDITION = re.compile(r"([0-9]+(?:\.[0-9]+)?)% \(([0-9]+)/([0-9]+)\)")
FORBIDDEN = {"test", "tests", "fixture", "fixtures", ".generated"}


def _read_regular(path: Path, limit: int) -> bytes:
    path = Path(os.path.abspath(path))
    if path.resolve(strict=True) != path:
        raise ValueError("linked_input")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 <= before.st_size <= limit:
            raise ValueError("invalid_input_size_or_type")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (len(raw) != before.st_size or before.st_size != after.st_size or
            before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
        raise ValueError("input_changed")
    return raw


def _integer(value: str | None) -> int:
    if value is None or len(value) > 18 or INTEGER.fullmatch(value) is None:
        raise ValueError("invalid_count")
    return int(value)


def _source_roots(document: ET.Element, root: Path) -> list[Path]:
    result = {root}
    for node in document.findall("./sources/source"):
        raw = (node.text or "").strip()
        if not raw or any(ord(char) < 32 for char in raw) or "\\" in raw:
            raise ValueError("invalid_source_root")
        path = Path(raw)
        if ".." in path.parts:
            raise ValueError("source_root_escape")
        path = path if path.is_absolute() else root / path
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or resolved != path or not resolved.is_dir():
            raise ValueError("source_root_escape")
        result.add(resolved)
    return sorted(result)


def _source_file(filename: str | None, roots: list[Path], root: Path) -> tuple[Path, str]:
    if (not filename or "\\" in filename or ":" in filename or
            any(ord(char) < 32 for char in filename) or PurePosixPath(filename).is_absolute() or
            any(part in {"", ".", ".."} for part in filename.split("/"))):
        raise ValueError("invalid_source_path")
    candidates = set()
    for base in roots:
        candidate = base / filename
        if not candidate.exists() and not candidate.is_symlink():
            continue
        resolved = candidate.resolve(strict=True)
        if resolved != candidate or not resolved.is_relative_to(root):
            raise ValueError("linked_or_escaping_source")
        if resolved.is_file():
            candidates.add(resolved)
    if len(candidates) != 1:
        raise ValueError("missing_or_ambiguous_source")
    path = candidates.pop()
    relative = path.relative_to(root)
    if (relative.parts[0] != "scripts" or path.suffix != ".py" or
            any(part in FORBIDDEN for part in relative.parts) or path.name == "test.py" or
            path.name.startswith("test_") or path.name.endswith("_test.py")):
        raise ValueError("non_tool_or_test_source")
    return path, relative.as_posix()


def _executable_lines(raw: bytes, filename: str) -> set[int]:
    # Compilation inspects bytecode line tables and never executes the source.
    pending = [compile(raw, filename, "exec", dont_inherit=True, optimize=0)]
    result = set()
    while pending:
        code = pending.pop()
        result.update(line for _, _, line in code.co_lines() if line and line > 0)
        pending.extend(value for value in code.co_consts if isinstance(value, types.CodeType))

    # Coverage reports use logical statement starts. CPython can instead attach
    # the bytecode for a multiline condition to its continued expression, omitting
    # the opening "if (" line entirely. Map only lines with real bytecode to their
    # statement start; comments, blank lines and other continuation lines do not
    # become independently valid measurements.
    starts = {}
    statement_start = None
    ignored = {
        tokenize.ENCODING, tokenize.ENDMARKER, tokenize.INDENT, tokenize.DEDENT,
        tokenize.NL, tokenize.COMMENT,
    }
    for token in tokenize.tokenize(io.BytesIO(raw).readline):
        if token.type == tokenize.NEWLINE:
            if statement_start is not None:
                starts.update((line, statement_start)
                              for line in range(statement_start, token.end[0] + 1))
            statement_start = None
        elif token.type not in ignored and statement_start is None:
            statement_start = token.start[0]
    return {starts.get(line, line) for line in result}


def _source_tree(root: Path, source_sha: str) -> dict[str, str]:
    """Read the selected commit's regular-file inventory without executing source."""
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
         "-C", str(root), "ls-tree", "-rz", "--full-tree", source_sha, "--", "scripts"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=False,
    )
    if result.returncode != 0 or len(result.stdout) > MAX_REPORT_BYTES:
        raise ValueError("unreadable_tested_commit_tree")
    files = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, kind, object_id = metadata.decode("ascii").split(" ")
        path = raw_path.decode("utf-8")
        if mode in {"100644", "100755"} and kind == "blob":
            if path in files or re.fullmatch(r"[0-9a-f]{40}", object_id) is None:
                raise ValueError("invalid_tested_commit_tree")
            files[path] = object_id
    if not files:
        raise ValueError("empty_tested_commit_tree")
    return files


def _git_blob_id(source: bytes) -> str:
    header = f"blob {len(source)}\0".encode("ascii")
    return hashlib.sha1(header + source, usedforsecurity=False).hexdigest()


def _rate(covered: int, valid: int) -> str:
    return format(covered / valid if valid else 1.0, ".12g")


def validate_report(
    report: Path, root: Path, *, required_covered_files: tuple[str, ...] = (),
    source_tree: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, object]]:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("invalid_repository_root")
    raw = _read_regular(report, MAX_REPORT_BYTES)
    if not raw or b"\0" in raw:
        raise ValueError("empty_or_invalid_xml")
    text = raw.decode("utf-8")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("xml_declaration_forbidden")
    document = ET.fromstring(text)
    if document.tag != "coverage":
        raise ValueError("not_cobertura")
    roots = _source_roots(document, root)
    classes = document.findall("./packages/package/classes/class")
    if not classes:
        raise ValueError("no_source_classes")
    files = {}
    totals = {"lines_valid": 0, "lines_covered": 0, "branches_valid": 0, "branches_covered": 0}
    for item in classes:
        path, relative = _source_file(item.get("filename"), roots, root)
        if relative in files:
            raise ValueError("duplicate_source")
        source = _read_regular(path, MAX_SOURCE_BYTES)
        blob_id = _git_blob_id(source)
        if source_tree is not None:
            if relative not in source_tree:
                raise ValueError("source_absent_from_tested_commit")
            if blob_id != source_tree[relative]:
                raise ValueError("source_changed_since_tested_commit")
        executable = _executable_lines(source, relative)
        measured, seen_lines = [], set()
        counts = dict.fromkeys(totals, 0)
        line_nodes = item.find("lines")
        if line_nodes is None:
            raise ValueError("missing_lines")
        for line in line_nodes:
            if line.tag != "line":
                raise ValueError("unexpected_line_element")
            number, hits = _integer(line.get("number")), _integer(line.get("hits"))
            if number not in executable or number in seen_lines:
                raise ValueError("invalid_or_duplicate_executable_line")
            seen_lines.add(number)
            counts["lines_valid"] += 1
            counts["lines_covered"] += int(hits > 0)
            attributes = {"number": str(number), "hits": str(hits)}
            branch, condition = line.get("branch", "false"), line.get("condition-coverage")
            if branch not in {"true", "false"}:
                raise ValueError("invalid_branch")
            if branch == "true":
                match = CONDITION.fullmatch(condition or "")
                if match is None:
                    raise ValueError("missing_branch_counts")
                percentage, covered, valid = float(match[1]), int(match[2]), int(match[3])
                if not 0 < valid <= 1_000_000 or not 0 <= covered <= valid:
                    raise ValueError("invalid_branch_counts")
                if abs(percentage - 100 * covered / valid) >= 1:
                    raise ValueError("inconsistent_branch_percentage")
                counts["branches_valid"] += valid
                counts["branches_covered"] += covered
                attributes.update({
                    "branch": "true",
                    "condition-coverage": f"{100 * covered / valid:g}% ({covered}/{valid})",
                })
            elif condition is not None:
                raise ValueError("unexpected_branch_counts")
            measured.append(attributes)
        for name, value in counts.items():
            totals[name] += value
        files[relative] = {
            "path": relative, "sha256": hashlib.sha256(source).hexdigest(),
            "git_blob_sha1": blob_id, **counts,
            "measurements": sorted(measured, key=lambda row: int(row["number"])),
        }
    if source_tree is not None:
        expected = {
            path for path in source_tree
            if path.endswith(".py") and not any(
                part in FORBIDDEN for part in PurePosixPath(path).parts
            ) and PurePosixPath(path).name != "test.py"
            and not PurePosixPath(path).name.startswith("test_")
            and not PurePosixPath(path).name.endswith("_test.py")
        }
        if set(files) != expected:
            raise ValueError("incomplete_tested_source_inventory")
    if not totals["lines_valid"] or not totals["lines_covered"]:
        raise ValueError("no_executed_tool_lines")
    for name, value in totals.items():
        if _integer(document.get(name.replace("_", "-"))) != value:
            raise ValueError("inconsistent_report_totals")
    for required in required_covered_files:
        if required not in files or not files[required]["lines_covered"]:
            raise ValueError("required_source_not_covered")

    normalized = ET.Element("coverage", {
        **{name.replace("_", "-"): str(value) for name, value in totals.items()},
        "line-rate": _rate(totals["lines_covered"], totals["lines_valid"]),
        "branch-rate": _rate(totals["branches_covered"], totals["branches_valid"]),
        "version": "normalized-cobertura-1",
    })
    ET.SubElement(ET.SubElement(normalized, "sources"), "source").text = "."
    package = ET.SubElement(ET.SubElement(normalized, "packages"), "package", {
        "name": "python-tools", "line-rate": normalized.get("line-rate"),
        "branch-rate": normalized.get("branch-rate"),
    })
    output_classes, public_files = ET.SubElement(package, "classes"), []
    for relative, row in sorted(files.items()):
        output_class = ET.SubElement(output_classes, "class", {
            "name": relative, "filename": relative,
            "line-rate": _rate(row["lines_covered"], row["lines_valid"]),
            "branch-rate": _rate(row["branches_covered"], row["branches_valid"]),
        })
        ET.SubElement(output_class, "methods")
        output_lines = ET.SubElement(output_class, "lines")
        for attributes in row["measurements"]:
            ET.SubElement(output_lines, "line", attributes)
        public_files.append({key: value for key, value in row.items() if key != "measurements"})
    ET.indent(normalized)
    exported = ET.tostring(normalized, encoding="utf-8", xml_declaration=True) + b"\n"
    summary = {
        "schema_version": 1, "status": "validated",
        "scope": "Authored Python preparation tools under scripts/ only",
        "raw_report_sha256": hashlib.sha256(raw).hexdigest(),
        "coverage_sha256": hashlib.sha256(exported).hexdigest(), "coverage_bytes": len(exported),
        "file_count": len(files), **totals, "files": public_files,
        "tested_commit_tree_verified": source_tree is not None,
        "complete_tested_source_inventory": source_tree is not None,
        "provider_ingestion_verified": False,
    }
    return exported, summary


def _output_path(raw: str, root: Path) -> Path:
    path = Path(os.path.abspath(raw))
    if path.is_relative_to(root) or path.parent.resolve(strict=True) != path.parent:
        raise ValueError("output_must_be_outside_source_and_unlinked")
    if path.exists() or path.is_symlink():
        raise ValueError("output_already_exists")
    return path


def _write_new(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--required-covered-file", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        if re.fullmatch(r"[0-9a-f]{40}", args.source_sha) is None:
            raise ValueError("invalid_source_sha")
        root = args.root.resolve(strict=True)
        output, receipt = _output_path(args.output, root), _output_path(args.receipt, root)
        if output == receipt:
            raise ValueError("duplicate_outputs")
        exported, summary = validate_report(
            args.input, root, required_covered_files=tuple(args.required_covered_file),
            source_tree=_source_tree(root, args.source_sha),
        )
        summary["source_sha"] = args.source_sha
        _write_new(output, exported)
        _write_new(receipt, (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except (OSError, ValueError, SyntaxError, UnicodeError, ET.ParseError,
            subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "invalid", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps({
        key: summary[key] for key in ("status", "source_sha", "coverage_sha256",
                                    "file_count", "lines_valid", "lines_covered")
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
