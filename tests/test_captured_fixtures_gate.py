"""D7 captured fixture manifest & directory-wide redaction gate (core-only safe)."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from cacherift.cli import DiagnosisSession, main
from cacherift.io.capture import load_capture_records
from cacherift.io.redact import REDACTED, is_sensitive_header

CAPTURED_DIR = Path(__file__).resolve().parent / "fixtures" / "captured"

ALLOWED_PROVENANCES = frozenset({"live_proxy", "live_probe", "bootstrap_example"})
ALLOWED_TRANSPORTS = frozenset({"sse", "json"})
ALLOWED_REDACTION_MODES = frozenset(
    {"unmodified_wire", "structural_placeholder", "sanitized_example"}
)
LEGACY_BOOTSTRAP_FILES = frozenset(
    {"openai_responses_turns.jsonl", "anthropic_messages_turns.jsonl"}
)
REQUIRED_MANIFEST_FIELDS = (
    "file",
    "provenance",
    "captured_date",
    "dialect",
    "transport",
    "redaction_mode",
    "redaction_note",
)

BANNED_HEADER_EXACT = frozenset(
    {
        "session-id",
        "thread-id",
        "x-client-request-id",
        "x-openai-organization",
        "x-openai-project",
        "anthropic-organization-id",
    }
)
BANNED_HEADER_PREFIXES = ("x-deepseek-harness-", "x-codex-")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "local_path",
        re.compile(r"(/home/|/Users/|C:\\Users\\|/root/|/tmp/cacherift-dogfood)", re.I),
    ),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("sk_token", re.compile(r"sk-[A-Za-z0-9]{6,}")),
    ("jwt_token", re.compile(r"eyJ[A-Za-z0-9_-]{8,}")),
    ("unredacted_bearer", re.compile(r"Bearer\s+(?!\[REDACTED\])", re.I)),
)


def validate_captured_manifest(captured_dir: Path) -> list[dict[str, Any]]:
    """Validate ``manifest.toml`` against all ``*.jsonl`` files in ``captured_dir``."""
    manifest_path = captured_dir / "manifest.toml"
    if not manifest_path.is_file():
        raise AssertionError(f"missing manifest.toml in {captured_dir}")

    doc = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    entries = doc.get("fixtures")
    if not isinstance(entries, list) or not entries:
        raise AssertionError("manifest.toml must declare non-empty [[fixtures]] entries")

    seen_files: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise AssertionError("each [[fixtures]] entry must be a TOML table")
        for field in REQUIRED_MANIFEST_FIELDS:
            val = entry.get(field)
            if not isinstance(val, str) or not val.strip():
                raise AssertionError(f"manifest entry missing non-empty {field!r}: {entry}")

        name = entry["file"]
        if "/" in name or "\\" in name or ".." in name or not name.endswith(".jsonl"):
            raise AssertionError(
                f"manifest file must be a single-segment .jsonl basename: {name!r}"
            )
        if name in seen_files:
            raise AssertionError(f"duplicate manifest entry for {name!r}")
        seen_files.append(name)

        if entry["provenance"] not in ALLOWED_PROVENANCES:
            raise AssertionError(f"invalid provenance for {name}: {entry['provenance']!r}")
        if entry["provenance"] == "bootstrap_example" and name not in LEGACY_BOOTSTRAP_FILES:
            raise AssertionError(
                f"new bootstrap_example fixture forbidden in captured/: {name!r}"
            )
        if not DATE_RE.fullmatch(entry["captured_date"]):
            raise AssertionError(f"invalid captured_date for {name}: {entry['captured_date']!r}")
        if entry["transport"] not in ALLOWED_TRANSPORTS:
            raise AssertionError(f"invalid transport for {name}: {entry['transport']!r}")
        if entry["redaction_mode"] not in ALLOWED_REDACTION_MODES:
            raise AssertionError(f"invalid redaction_mode for {name}: {entry['redaction_mode']!r}")

    disk_files = sorted(p.name for p in captured_dir.glob("*.jsonl"))
    manifest_files = sorted(seen_files)
    if disk_files != manifest_files:
        raise AssertionError(
            f"manifest.toml / disk mismatch: disk={disk_files} vs manifest={manifest_files}"
        )
    return entries


def validate_captured_jsonl(path: Path) -> list[str]:
    """Return all redaction, header, query, or loadability violations in ``path``."""
    violations: list[str] = []
    text = path.read_text(encoding="utf-8")
    for label, pattern in FORBIDDEN_PATTERNS:
        if pattern.search(text):
            violations.append(f"{path.name}: matched forbidden pattern {label}")

    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        violations.append(f"{path.name}: empty jsonl file")
        return violations

    for line_no, raw_line in enumerate(lines, start=1):
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            violations.append(f"{path.name}:{line_no}: invalid JSON ({exc})")
            continue
        if not isinstance(obj, dict):
            violations.append(f"{path.name}:{line_no}: line must be a JSON object")
            continue

        identity = obj.get("identity")
        if isinstance(identity, dict):
            endpoint = str(identity.get("endpoint_path", ""))
            if "?" in endpoint or "#" in endpoint:
                violations.append(f"{path.name}:{line_no}: query or fragment in endpoint_path")

        headers = obj.get("request_headers")
        if isinstance(headers, dict):
            for header_name, header_val in headers.items():
                lowered = str(header_name).lower()
                if is_sensitive_header(lowered) and header_val != REDACTED:
                    violations.append(
                        f"{path.name}:{line_no}: unredacted sensitive header {header_name!r}"
                    )
                if lowered in BANNED_HEADER_EXACT or lowered.startswith(BANNED_HEADER_PREFIXES):
                    violations.append(
                        f"{path.name}:{line_no}: banned client/org header {header_name!r}"
                    )

    try:
        records = load_capture_records(path)
        diags = DiagnosisSession().diagnose_all(records)
        for diag in diags:
            for change in diag.observed_changes:
                if change.before_snippet is not None or change.after_snippet is not None:
                    violations.append(
                        f"{path.name}: non-null snippet on {diag.record_id} ({change.json_path})"
                    )
    except Exception as exc:
        violations.append(f"{path.name}: failed diagnosis ({type(exc).__name__}: {exc})")

    return violations


def test_d7_all_committed_captured_fixtures_pass_manifest_and_redaction_gate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    entries = validate_captured_manifest(CAPTURED_DIR)
    assert len(entries) >= 4
    for entry in entries:
        fixture = CAPTURED_DIR / entry["file"]
        assert validate_captured_jsonl(fixture) == []

        assert main(["analyze", str(fixture), "--format", "json"]) == 0
        analyzed = json.loads(capsys.readouterr().out)
        assert analyzed["include_snippets"] is False
        for turn in analyzed["turns"]:
            for change in turn["observed_changes"]:
                assert change["before_snippet"] is None
                assert change["after_snippet"] is None

        assert main(["check", str(fixture)]) in (0, 1)
        capsys.readouterr()


def _minimal_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "record_id": "sample-1",
        "timestamp": 100.0,
        "identity": {
            "dialect": "openai_responses",
            "provider": "openai",
            "model": "gpt-6.1",
            "endpoint_path": "/v1/responses",
        },
        "request_headers": {"content-type": "application/json", "authorization": REDACTED},
        "parsed_body": {"model": "gpt-6.1", "input": [{"role": "user", "content": "hi"}]},
        "response_complete": True,
    }
    record.update(overrides)
    return record


def test_d7_manifest_rejects_unregistered_files_and_new_bootstrap_examples(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "new_example.jsonl"
    sample.write_text(json.dumps(_minimal_record()) + "\n", encoding="utf-8")

    with pytest.raises(AssertionError, match="missing manifest.toml"):
        validate_captured_manifest(tmp_path)

    (tmp_path / "manifest.toml").write_text(
        '[[fixtures]]\n'
        'file = "new_example.jsonl"\n'
        'provenance = "bootstrap_example"\n'
        'captured_date = "2026-11-29"\n'
        'dialect = "openai_responses"\n'
        'transport = "json"\n'
        'redaction_mode = "sanitized_example"\n'
        'redaction_note = "test"\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="new bootstrap_example fixture forbidden"):
        validate_captured_manifest(tmp_path)

    # Also fail when a disk .jsonl is omitted from manifest.toml
    (tmp_path / "extra.jsonl").write_text(json.dumps(_minimal_record()) + "\n", encoding="utf-8")
    (tmp_path / "manifest.toml").write_text(
        '[[fixtures]]\n'
        'file = "new_example.jsonl"\n'
        'provenance = "live_proxy"\n'
        'captured_date = "2026-11-29"\n'
        'dialect = "openai_responses"\n'
        'transport = "json"\n'
        'redaction_mode = "structural_placeholder"\n'
        'redaction_note = "test"\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="mismatch"):
        validate_captured_manifest(tmp_path)


@pytest.mark.parametrize(
    ("label", "record_overrides", "expected_fragment"),
    [
        (
            "local_path",
            {"parsed_body": {"model": "gpt-6.1", "input": "/home/alice/secret/repo"}},
            "local_path",
        ),
        (
            "email",
            {"parsed_body": {"model": "gpt-6.1", "input": "user alice@example.com"}},
            "email",
        ),
        (
            "sk_token",
            {"parsed_body": {"model": "gpt-6.1", "input": "key sk-liveSecret12345"}},
            "sk_token",
        ),
        (
            "unredacted_auth_header",
            {"request_headers": {"authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.abc"}},
            "unredacted sensitive header",
        ),
        (
            "banned_client_header",
            {"request_headers": {"x-codex-turn-metadata": "opaque-id"}},
            "banned client/org header",
        ),
        (
            "query_string_endpoint",
            {
                "identity": {
                    "dialect": "gemini_generate_content",
                    "provider": "gemini",
                    "model": "gemini-2.5-pro",
                    "endpoint_path": "/v1beta/models/gemini-2.5-pro:generateContent?key=secret",
                }
            },
            "query or fragment",
        ),
    ],
)
def test_d7_redaction_gate_rejects_all_six_violation_classes(
    tmp_path: Path,
    label: str,
    record_overrides: dict[str, Any],
    expected_fragment: str,
) -> None:
    bad_file = tmp_path / f"{label}.jsonl"
    bad_file.write_text(json.dumps(_minimal_record(**record_overrides)) + "\n", encoding="utf-8")

    violations = validate_captured_jsonl(bad_file)
    assert any(expected_fragment in item for item in violations), violations
