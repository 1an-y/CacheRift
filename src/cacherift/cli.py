"""CLI entrypoint (`cacherift <command>`) and the offline diagnosis pipeline."""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, cast

from rich.console import Console
from rich.table import Table

from cacherift import __version__
from cacherift.capabilities.aliases import (
    AliasConfigError,
    add_capability_alias_argument,
    resolve_capability_aliases,
    validate_capability_aliases,
)
from cacherift.capabilities.registry import CapabilityRegistry, PricingRegistry
from cacherift.core.diagnoser import diagnose_turn
from cacherift.core.diff import compare_turns
from cacherift.core.lineage import LineageResolver
from cacherift.core.models import (
    CacheConfigFingerprint,
    CaptureRecord,
    EndpointIdentity,
    ObservedChange,
    OrderedUnit,
    TurnDiagnosis,
    UsageObservation,
)
from cacherift.core.pricing import PricingTable, estimate_cost
from cacherift.dialects.base import get_dialect_adapter, invalid_usage
from cacherift.io.capture import load_capture_records

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2


class SubcommandModule(Protocol):
    """Contract every `cacherift.<command>.cli` module implements."""

    @staticmethod
    def register_parser(
        subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    ) -> argparse.ArgumentParser: ...

    @staticmethod
    def run_command(args: argparse.Namespace) -> int: ...


# Imported lazily by main() so `cacherift --help` never requires an optional extra.
_SUBCOMMAND_MODULES: tuple[str, ...] = (
    "cacherift.probe.cli",
    "cacherift.proxy.cli",
    "cacherift.check.cli",
    "cacherift.repair.cli",
)


class MissingDependencyError(RuntimeError):
    """An optional extra required by a subcommand is not installed."""


def require_modules(command: str, install_extra: str, *modules: str) -> None:
    """Raise MissingDependencyError unless every ``modules`` name is importable."""
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    if missing:
        raise MissingDependencyError(
            f"cacherift {command} needs the optional dependency '{missing[0]}'; "
            f"install it with: pip install 'cacherift[{install_extra}]'"
        )


def to_json_safe(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_json_safe(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, MappingProxyType):
        return {k: to_json_safe(v) for k, v in value.items()}
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_json_safe(item) for item in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def emit_json(payload: Any) -> None:
    """Write a pretty JSON document to stdout (shared by every `--format json` subcommand)."""
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


class DiagnosisSession:
    """Stateful offline pipeline: feed capture records in order and get one diagnosis each.

    Keeps lineage, unit and config state alive between turns, so callers that capture
    incrementally (the proxy) pay one analysis per record instead of re-running the batch.
    """

    def __init__(
        self,
        *,
        capability_registry: CapabilityRegistry | None = None,
        pricing_registry: PricingRegistry | None = None,
        pricing_table_id: str | None = None,
        include_snippets: bool = False,
        capability_aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._cap_reg = capability_registry or CapabilityRegistry.load_default()
        self._price_reg = pricing_registry or PricingRegistry.load_default()
        self._pricing_table_id = pricing_table_id
        self._include_snippets = include_snippets
        self._capability_aliases = (
            validate_capability_aliases(capability_aliases, self._cap_reg)
            if capability_aliases
            else {}
        )
        self._resolver = LineageResolver()
        self._units_by_id: dict[str, tuple[OrderedUnit, ...]] = {}
        self._cfg_by_id: dict[str, CacheConfigFingerprint] = {}
        self._usage_by_id: dict[str, UsageObservation] = {}

    def feed(self, rec: CaptureRecord) -> TurnDiagnosis:
        """Diagnose one record against every record fed before it."""
        alias_target = self._capability_aliases.get(rec.identity.model)
        if alias_target is not None:
            cap = self._cap_reg.lookup(
                rec.identity.dialect,
                rec.identity.provider,
                alias_target,
                rec.identity.gateway_profile,
            )
            if cap.support_level == "unknown":
                raise AliasConfigError(
                    f"capability alias target {alias_target!r} (for {rec.identity.model!r}) "
                    f"matched no registered capability for "
                    f"({rec.identity.dialect}, {rec.identity.provider})"
                )
            cap = replace(cap, resolved_model_alias=alias_target)
        else:
            cap = self._cap_reg.lookup(
                rec.identity.dialect,
                rec.identity.provider,
                rec.identity.model,
                rec.identity.gateway_profile,
            )
        adapter = get_dialect_adapter(rec.identity.dialect)
        units, cfg = adapter.extract_ordered_units(rec, cap)
        prev_ref = adapter.extract_previous_response_ref(rec)
        # Anything that can raise on odd provider data runs before the resolver is touched, and
        # the turn's derived state is stored the moment it is registered: a failure further down
        # must never leave a half-registered record for later turns to trip over.
        try:
            usage = adapter.extract_usage(rec)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            # Odd provider data surfaces as an INVALID observation, never as a crash.
            usage = invalid_usage({}, f"usage_not_parseable: {type(exc).__name__}")
        provider_diag = adapter.extract_provider_diagnostics(rec)
        lineage, parent = self._resolver.resolve_and_register(rec, units, prev_ref)
        self._units_by_id[rec.record_id] = units
        self._cfg_by_id[rec.record_id] = cfg
        self._usage_by_id[rec.record_id] = usage

        changes: tuple[ObservedChange, ...] = ()
        parent_usage: UsageObservation | None = None
        if parent is not None:
            changes = compare_turns(
                parent,
                rec,
                self._units_by_id[parent.record_id],
                units,
                self._cfg_by_id[parent.record_id],
                cfg,
                include_snippets=self._include_snippets,
            )
            parent_usage = self._usage_by_id[parent.record_id]

        effective_table_id = self._pricing_table_id or rec.identity.pricing_table_id
        table: PricingTable | None = (
            self._price_reg.get_table(effective_table_id)
            if effective_table_id is not None
            else None
        )
        effective_identity = (
            EndpointIdentity(
                dialect=rec.identity.dialect,
                provider=rec.identity.provider,
                model=rec.identity.model,
                endpoint_path=rec.identity.endpoint_path,
                gateway_profile=rec.identity.gateway_profile,
                pricing_table_id=effective_table_id,
            )
            if effective_table_id != rec.identity.pricing_table_id
            else rec.identity
        )
        cost = estimate_cost(effective_identity, usage, table)

        diag = diagnose_turn(
            rec,
            lineage,
            parent,
            changes,
            usage,
            provider_diag,
            cap,
            cost,
            parent_usage=parent_usage,
            current_units=units,
        )
        return diag

    def diagnose_all(self, records: Sequence[CaptureRecord]) -> list[TurnDiagnosis]:
        return [self.feed(rec) for rec in records]


def analyze_records(
    records: Sequence[CaptureRecord],
    *,
    capability_registry: CapabilityRegistry | None = None,
    pricing_registry: PricingRegistry | None = None,
    pricing_table_id: str | None = None,
    include_snippets: bool = False,
    capability_aliases: Mapping[str, str] | None = None,
) -> list[TurnDiagnosis]:
    """Run the full offline CacheRift diagnostic pipeline across a sequence of records."""
    return DiagnosisSession(
        capability_registry=capability_registry,
        pricing_registry=pricing_registry,
        pricing_table_id=pricing_table_id,
        include_snippets=include_snippets,
        capability_aliases=capability_aliases,
    ).diagnose_all(records)


def render_diagnosis_table(diagnoses: Sequence[TurnDiagnosis], console: Console) -> None:
    """Print one row per turn: lineage, usage, observed changes, graded causes (zero body text)."""
    table = Table(title="CacheRift Offline Diagnosis", show_lines=True)
    table.add_column("Record", style="bold")
    table.add_column("Dialect / Model")
    table.add_column("Lineage")
    table.add_column("Usage / Hit")
    table.add_column("Observed Changes")
    table.add_column("Candidate Causes / Unresolved")

    for d in diagnoses:
        lineage_txt = d.lineage.status.value
        if d.lineage.parent_record_id:
            lineage_txt += f"\n<- {d.lineage.parent_record_id} ({d.lineage.match_basis})"
        elif d.lineage.candidate_parent_ids:
            lineage_txt += "\n[" + ", ".join(d.lineage.candidate_parent_ids) + "]"

        if d.usage.buckets is not None:
            b = d.usage.buckets
            usage_txt = (
                f"{b.reported_hit_ratio * 100:.1f}%\n"
                f"read={b.cache_read} / total={b.total_input}\n"
                f"uncached={b.uncached_input} out={b.output}"
            )
        else:
            usage_txt = f"{d.usage.state.value}\n({', '.join(d.usage.notes)})"

        if d.cost_estimate is not None:
            usage_txt += f"\nest=${d.cost_estimate.estimated_total_cost_usd:.6f}"

        if d.observed_changes:
            chg_lines = []
            for ch in d.observed_changes:
                span_txt = (
                    f"{ch.span.space.value}[{ch.span.start}:{ch.span.end}]"
                    if ch.span is not None
                    else "none"
                )
                line = f"{ch.change_kind.value} {ch.json_path} ({span_txt})"
                if ch.before_snippet is not None or ch.after_snippet is not None:
                    line += f"\n  - {ch.before_snippet!r} -> {ch.after_snippet!r}"
                chg_lines.append(line)
            changes_txt = "\n".join(chg_lines)
        else:
            changes_txt = "-"

        cause_lines = [f"[{c.grade.value}] {c.code}" for c in d.candidate_causes]
        for item in d.unresolved:
            cause_lines.append(f"[unresolved] {item}")
        causes_txt = "\n".join(cause_lines) if cause_lines else "-"

        model_label = (
            f"{d.identity.model} -> {d.capability.resolved_model_alias}"
            if d.capability.resolved_model_alias is not None
            else d.identity.model
        )
        table.add_row(
            d.record_id,
            f"{d.identity.dialect}\n{model_label} ({d.capability.support_level})",
            lineage_txt,
            usage_txt,
            changes_txt,
            causes_txt,
        )

    console.print(table)


def _register_analyze(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    analyze_p = subparsers.add_parser(
        "analyze", help="Diagnose prompt cache behavior from a JSONL capture file."
    )
    analyze_p.add_argument("capture_path", type=Path, help="Path to JSONL capture file.")
    analyze_p.add_argument(
        "--format",
        choices=("table", "json"),
        default="table",
        help="Output format (default: table).",
    )
    analyze_p.add_argument(
        "--pricing-table",
        default=None,
        help="Optional versioned pricing table ID (e.g. default-2026-11).",
    )
    analyze_p.add_argument(
        "--include-snippets",
        action="store_true",
        help="Include truncated prompt/unit snippets in output (disabled by default).",
    )
    add_capability_alias_argument(analyze_p)
    return analyze_p


def _run_analyze(args: argparse.Namespace) -> int:
    capture_path: Path = args.capture_path
    cap_reg = CapabilityRegistry.load_default()
    try:
        aliases = resolve_capability_aliases(args.capability_alias, registry=cap_reg)
    except AliasConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return EXIT_CONFIG

    if not capture_path.is_file():
        sys.stderr.write(f"Capture file not found: {capture_path}\n")
        return EXIT_FAILURE

    price_reg = PricingRegistry.load_default()
    if args.pricing_table is not None and price_reg.get_table(args.pricing_table) is None:
        sys.stderr.write(f"Unknown pricing table id: {args.pricing_table}\n")
        return EXIT_FAILURE

    try:
        records = load_capture_records(capture_path)
    except (ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(f"cannot read capture {capture_path}: {exc!r}\n")
        return EXIT_FAILURE
    try:
        diagnoses = analyze_records(
            records,
            capability_registry=cap_reg,
            pricing_registry=price_reg,
            pricing_table_id=args.pricing_table,
            include_snippets=bool(args.include_snippets),
            capability_aliases=aliases,
        )
    except AliasConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return EXIT_CONFIG

    if args.format == "json":
        emit_json(
            {
                "cacherift_version": __version__,
                "include_snippets": bool(args.include_snippets),
                "turns": [to_json_safe(d) for d in diagnoses],
            }
        )
        return EXIT_OK

    console = Console(file=sys.stdout, width=140, markup=False)
    render_diagnosis_table(diagnoses, console)
    return EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cacherift",
        description="CacheRift: Prompt Cache Reliability for AI Agents.",
    )
    parser.add_argument("--version", action="store_true", help="Show version and exit.")
    sub = parser.add_subparsers(dest="command")

    _register_analyze(sub)
    for module_name in _SUBCOMMAND_MODULES:
        module = cast(SubcommandModule, importlib.import_module(module_name))
        module.register_parser(sub).set_defaults(module=module_name)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.version:
        sys.stdout.write(f"cacherift {__version__}\n")
        return EXIT_OK

    command: str | None = args.command
    if command is None:
        parser.print_help()
        return EXIT_CONFIG

    try:
        if command == "analyze":
            return _run_analyze(args)
        module = cast(SubcommandModule, importlib.import_module(args.module))
        return module.run_command(args)
    except MissingDependencyError as exc:
        sys.stderr.write(f"{exc}\n")
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
