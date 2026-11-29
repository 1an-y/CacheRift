"""Explicit, single-hop capability model aliases for gateway-prefixed model names."""

from __future__ import annotations

import argparse
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cacherift.capabilities.registry import CapabilityRegistry


class AliasConfigError(ValueError):
    """Invalid or unregistered capability alias configuration; reported with exit code 2."""


def add_capability_alias_argument(parser: argparse.ArgumentParser) -> None:
    """Register the repeatable ``--capability-alias SRC=DST`` option on a CLI subparser."""
    parser.add_argument(
        "--capability-alias",
        action="append",
        default=None,
        metavar="SRC=DST",
        help=(
            "Single-hop capability alias mapping a gateway-prefixed model name to a registered "
            "capability target (repeatable; never affects pricing or probe)."
        ),
    )


def parse_cli_aliases(raw: Sequence[str] | None) -> dict[str, str]:
    """Parse repeatable ``SRC=DST`` CLI alias arguments into a single-hop map."""
    if not raw:
        return {}
    aliases: dict[str, str] = {}
    for item in raw:
        if "=" not in item:
            raise AliasConfigError(
                f"invalid --capability-alias {item!r}: expected SRC=DST"
            )
        src_raw, dst_raw = item.split("=", 1)
        src = src_raw.strip()
        dst = dst_raw.strip()
        if not src or not dst:
            raise AliasConfigError(
                f"invalid --capability-alias {item!r}: both SRC and DST must be non-empty"
            )
        aliases[src] = dst
    return aliases


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AliasConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise AliasConfigError(f"invalid TOML in {path}: {exc}") from exc


def _extract_alias_table(document: Mapping[str, Any]) -> dict[str, str] | None:
    """Read `[tool.cacherift.models.capability_aliases]` or `[models.capability_aliases]`."""
    raw: Any = None
    tool = document.get("tool")
    if isinstance(tool, Mapping):
        cacherift = tool.get("cacherift")
        if isinstance(cacherift, Mapping):
            models = cacherift.get("models")
            if isinstance(models, Mapping) and "capability_aliases" in models:
                raw = models.get("capability_aliases")
    if raw is None:
        models = document.get("models")
        if isinstance(models, Mapping) and "capability_aliases" in models:
            raw = models.get("capability_aliases")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise AliasConfigError(
            "models.capability_aliases must be a TOML table of SRC = DST strings"
        )
    aliases: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise AliasConfigError(
                "models.capability_aliases entries must map string model names to string targets"
            )
        src = key.strip()
        dst = val.strip()
        if not src or not dst:
            raise AliasConfigError("models.capability_aliases keys and values must be non-empty")
        aliases[src] = dst
    return aliases


def load_config_aliases(
    config_path: Path | None = None,
    *,
    start: Path | None = None,
) -> dict[str, str]:
    """Load aliases from ``config_path``, else `cacherift.toml` or `pyproject.toml`."""
    if config_path is not None:
        return _extract_alias_table(_read_toml(config_path)) or {}
    root = start or Path.cwd()
    for name in ("cacherift.toml", "pyproject.toml"):
        candidate = root / name
        if candidate.is_file():
            found = _extract_alias_table(_read_toml(candidate))
            if found is not None:
                return found
    return {}


def validate_capability_aliases(
    aliases: Mapping[str, str],
    registry: CapabilityRegistry,
) -> dict[str, str]:
    """Validate single-hop alias keys/targets against ``registry``; fail on unknown targets."""
    validated: dict[str, str] = {}
    for raw_src, raw_dst in aliases.items():
        src = str(raw_src).strip()
        dst = str(raw_dst).strip()
        if not src or not dst:
            raise AliasConfigError("capability alias source and target must be non-empty")
        if not registry.has_registered_model(dst):
            raise AliasConfigError(
                f"capability alias target {dst!r} (for {src!r}) matched no registered capability"
            )
        validated[src] = dst
    return validated


def resolve_capability_aliases(
    cli_aliases: Sequence[str] | None,
    *,
    registry: CapabilityRegistry,
    config_path: Path | None = None,
    start: Path | None = None,
) -> dict[str, str]:
    """Load config aliases, override with CLI aliases, and validate every target."""
    merged = load_config_aliases(config_path, start=start)
    merged.update(parse_cli_aliases(cli_aliases))
    return validate_capability_aliases(merged, registry)
