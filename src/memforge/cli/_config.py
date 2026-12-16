# Shared config loader for `.memforge/config.yaml`.
#
# Spec ref: §"Config file (`.memforge/config.yaml`)" and §"Sensitivity
# enforcement (v0.4.0+)". The file is optional; defaults below match the spec.

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Optional

from memforge._terminal import visible
from memforge.discovery import access_error

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore


TIER_ORDER = ["public", "internal", "restricted", "privileged"]


def _default_spec_version() -> str:
    """Default value for the config ``spec_version`` field.

    Reports the installed PACKAGE version (importlib.metadata), with a literal
    fallback for an uninstalled source tree. The package and the spec version
    are released on independent SemVer tracks (package 0.7.0 ships the spec-0.6.1
    surface this cycle), so this reports the package the operator is running.

    Caveat (config-01): this is the PACKAGE version, not a value read from
    ``spec/VERSION`` -- the spec directory is not shipped as wheel package-data,
    so it cannot be read at runtime from an installed deploy. On a package-only
    patch release (e.g. 0.6.2 with no spec change) this default would report the
    package version, which may be one patch ahead of the unchanged spec. The
    field name is retained for config-schema stability; the value tracks the
    package, which is the only version reliably available at runtime. Sourced
    from the package (not a hardcoded literal) so the default cannot drift
    STALE behind the shipping package (closes config-03).
    """
    fallback = "2.0.2"
    try:
        from importlib.metadata import PackageNotFoundError, version as _pkg_version

        try:
            return _pkg_version("ildan-memforge")
        except PackageNotFoundError:
            return fallback
    except Exception:  # pragma: no cover - importlib always present on 3.8+
        return fallback


def tier_rank(tier: Optional[str]) -> int:
    if tier is None:
        return TIER_ORDER.index("internal")
    try:
        return TIER_ORDER.index(tier)
    except ValueError:
        return -1


# Sub-keys whose explicit ``null`` in config.yaml must be PRESERVED rather than
# dropped back to the DEFAULTS value. For these, ``null`` is a meaningful state
# (e.g. default_export_tier: null == "no export-tier gate"). Every OTHER sub-key
# set to null reverts to its default (fail-safe for the security flags, which
# default True). Named + commented here so the null-preservation contract is
# discoverable and extensible, not buried as a magic string in the merge
# comprehension (config-merge-01).
NULLABLE_KEYS: frozenset[str] = frozenset({"default_export_tier"})


DEFAULTS: dict[str, Any] = {
    "spec_version": _default_spec_version(),
    "audit": {
        "stale_collision_days": 7,
        "snooze_horizon_days": 14,
        "snooze_cap_per_author": 10,
        "decision_bearing_tags": [],
        "audit_window_days": 30,
        "default_export_tier": None,
        "enforce_sensitivity_export_gate": True,
    },
    "recall": {
        # Default ceiling for the recall CLI on a 2.0 folder (a 1.x folder has none).
        "sensitivity_max": "internal",
        # Advisory always-set budget (v0.6.1). The always-set is the per-query
        # recall cost paid on every query, so the spec asks operators to keep it
        # small and bounded (§"Recall operation"). These are WARN thresholds,
        # never BLOCKERs: an existing repo over budget must not fail on upgrade.
        "max_always_count": 8,
        "max_always_description_chars": 600,
    },
    "index": {
        # Default ceiling for MEMORY.md pointers on a 2.0 folder (a 1.x folder has none).
        "sensitivity_max": "internal",
    },
    "dlp": {
        "enforce_sensitivity_cross_check": True,
    },
    "conformance": {
        "enforce_sensitivity_fixtures": True,
    },
}


def _merge_defaults(loaded: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in DEFAULTS.items():
        if isinstance(v, dict):
            sub = dict(v)
            loaded_raw = loaded.get(k)
            loaded_sub = loaded_raw or {}
            if isinstance(loaded_sub, dict):
                sub.update({
                    sk: sv
                    for sk, sv in loaded_sub.items()
                    if sv is not None or sk in NULLABLE_KEYS
                })
            elif k in loaded and loaded_raw is not None:
                # Operator set a dict-typed section (e.g. `audit:`) to a scalar
                # or list. The whole section silently reverts to defaults, which
                # is a foot-gun for the security-relevant flags it carries (e.g.
                # enforce_sensitivity_export_gate). Surface it so the operator
                # does not believe a mistyped flag is in effect (closes
                # config-02). load_config still never raises.
                import sys as _sys

                _sys.stderr.write(
                    f"warning: config section '{k}' is not a mapping "
                    f"(got {type(loaded_raw).__name__}); ignoring it and using "
                    f"defaults for that section\n"
                )
            out[k] = sub
        else:
            out[k] = loaded.get(k, v)
    for k, v in loaded.items():
        if k not in out:
            out[k] = v
    return out


def find_config_path(start: Optional[Path] = None) -> Optional[Path]:
    """Walk upward from `start` (or cwd) looking for `.memforge/config.yaml`.

    Returns the path if found, else None. A config that cannot be looked at
    is found: walking past it would apply a config further up instead.
    """
    here = (start or Path.cwd()).resolve()
    for directory in [here, *here.parents]:
        candidate = directory / ".memforge" / "config.yaml"
        # Any entry of that name is the store's config, whatever it is: a
        # folder, a link to nothing or a pipe is a config that cannot be used,
        # not a reason to apply the one in a folder above.
        if os.path.lexists(candidate) or access_error(candidate):
            return candidate
    return None


def _read_config(start: Optional[Path]) -> tuple[dict[str, Any], Optional[str]]:
    """The merged config for ``start`` and, when a config file is there but
    cannot be used, why. A problem always comes with the default config."""
    path = find_config_path(start)
    if path is None:
        return _merge_defaults({}), None
    if yaml is None:
        return _merge_defaults({}), f"cannot read {path}: PyYAML is not installed"
    # The bounded loader, as for frontmatter: the config lives in the store,
    # so a synced store can carry one built to stop the tools that read it.
    # One byte past the limit is enough to know a file is over it.
    from memforge.frontmatter import MAX_FRONTMATTER_BYTES, load_bounded

    try:
        # Opened without blocking and checked once opened, so a pipe put where
        # the config should be cannot hold the tool, whatever happens between
        # a check and the open.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return _merge_defaults({}), f"cannot read {path}: not a regular file"
            head = f.read(MAX_FRONTMATTER_BYTES + 1)
        if len(head) > MAX_FRONTMATTER_BYTES:
            raise yaml.YAMLError(f"over the {MAX_FRONTMATTER_BYTES}-byte limit")
        raw = load_bounded(head.decode("utf-8")) or {}
    except OSError as exc:
        return _merge_defaults({}), f"cannot read {path}: {exc.strerror or exc}"
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        return _merge_defaults({}), f"cannot parse {path}: {exc}"
    if not isinstance(raw, dict):
        return _merge_defaults({}), f"cannot parse {path}: not a mapping"
    return _merge_defaults(raw), None


def load_config(start: Optional[Path] = None) -> dict[str, Any]:
    """Load `.memforge/config.yaml` (auto-discovered) and merge with defaults.

    Returns the defaults verbatim when no config file is found or YAML
    parsing fails. Never raises.

    Note (sec-egress/config-01): SPEC §"Sensitivity enforcement" makes setting
    either ``enforce_sensitivity_export_gate`` or ``dlp.
    enforce_sensitivity_cross_check`` to ``false`` a BLOCKER WHEN a privileged-
    labeled memory is present (the floor takes precedence over the disable). The
    loader does NOT scan the folder, so it cannot perform that content-aware
    validation here; the privileged hard-floor is asserted at scan time
    (dlp_scan._privileged_floor_engaged). That floor is presently DORMANT because
    no DLP PATTERN implies the ``privileged`` tier (all are restricted/internal),
    so a config disable is honored today with no privileged content possible to
    protect. When a privileged-class pattern lands, the scan-time floor activates
    and re-enables the cross-check regardless of the config disable.
    """
    cfg, problem = _read_config(start)
    if problem is not None and yaml is not None:
        import sys as _sys

        _sys.stderr.write(f"warning: {problem}; using the default config\n")
    return cfg


def audit_limits(cfg: dict[str, Any]) -> tuple[int, int, Optional[str]]:
    """The recall limits the audit applies, from a merged config, and the
    problem with them if a value cannot be read as a whole number (8, 8.0 and
    "8" are read as 8; a list, a mapping or text that is not a number is not). With a problem the
    limits are the defaults, so one store's bad number is that store's
    violation and never stops the audit of the others."""
    defaults = _merge_defaults({}).get("recall", {})
    recall = cfg.get("recall", {})
    if not isinstance(recall, dict):
        recall = {}
    try:
        return (
            int(recall.get("max_always_count", defaults["max_always_count"])),
            int(recall.get("max_always_description_chars", defaults["max_always_description_chars"])),
            None,
        )
    except (TypeError, ValueError, OverflowError):
        return (
            int(defaults["max_always_count"]),
            int(defaults["max_always_description_chars"]),
            "recall.max_always_count and recall.max_always_description_chars must be whole numbers",
        )


def _major(version: object) -> Optional[int]:
    match = re.match(r"\s*(\d+)", str(version))
    return int(match.group(1)) if match else None


def load_store_config(start: Optional[Path] = None) -> tuple[dict[str, Any], Optional[str]]:
    """The config for the store at ``start`` and the problem with it, if any.

    A caller that gates on the config must not let a broken one weaken the
    gate. The problem is None for a missing config and for a usable one. It
    is a text for a config that cannot be read, cannot be parsed, is over the
    size limit, or names a ``spec_version`` newer than this tool understands.
    With a problem the config returned is the defaults, which keep every
    check on, never the values the broken file may have held.
    """
    cfg, problem = _read_config(start)
    if problem is not None:
        return cfg, problem
    path = find_config_path(start)
    if path is None:
        return cfg, None
    # Only a file that was found and parsed can name a version; the default
    # config carries this tool's own, which is never newer.
    seen, own = _major(cfg.get("spec_version")), _major(_default_spec_version())
    if seen is not None and own is not None and seen > own:
        defaults = _merge_defaults({})
        return defaults, (
            f"{path}: spec_version {cfg.get('spec_version')} is newer than this tool "
            f"({_default_spec_version()}); its settings are not applied"
        )
    return cfg, None


def default_sensitivity_ceiling(folder: Path, section: str) -> Optional[str]:
    """The default sensitivity ceiling for ``folder``, or None when it has none.

    A 2.0 folder defaults to ``internal``, configurable as
    ``<section>.sensitivity_max`` (``section`` is ``index`` or ``recall``). A
    folder whose marker says 1.x, or that has no marker, and that holds no
    2.0-form file has no default ceiling, so its output does not change. A
    folder whose marker is not 2.x but that holds a 2.0-form file keeps
    ``internal`` and ignores any configured value (the config is what was lost
    or rolled back). An unreadable, unparseable or looped config raises
    :class:`memforge.bundle_migrate.FolderFormatError`, which propagates so the
    caller refuses. A configured value that is not a tier name is not trusted:
    it warns on stderr and the ceiling falls back to ``internal``.
    """
    from memforge.bundle_view import folder_holds_2_0_form
    from memforge.discovery import folder_form

    if folder_form(folder) != "2.0":
        if not folder_holds_2_0_form(Path(folder)):
            return None
        import sys as _sys

        _sys.stderr.write(
            f"warning: {visible(folder)}: the version marker is not 2.x but the folder holds 2.0-form files; "
            f"applying the default {section} ceiling 'internal'\n"
        )
        return "internal"
    cfg = load_config(Path(folder))
    sub = cfg.get(section)
    value = sub.get("sensitivity_max") if isinstance(sub, dict) else None
    if isinstance(value, str) and value in TIER_ORDER:
        return value
    if value is not None:
        import sys as _sys

        _sys.stderr.write(
            f"warning: {section}.sensitivity_max must be one of "
            f"{', '.join(TIER_ORDER)}; using internal\n"
        )
    return "internal"


def parse_frontmatter_sensitivity(text: str) -> tuple[bool, str]:
    """Frontmatter parse for sensitivity-aware tooling (DLP cross-check).

    Returns ``(is_memforge_file, declared_sensitivity)``:

    - ``is_memforge_file`` is True when the file has YAML frontmatter
      containing both ``name`` and ``type`` keys (the MemForge minimum).
    - ``declared_sensitivity`` is the declared value when recognized, or
      ``"internal"`` when absent or unrecognized (matches §"Sensitivity
      classification" default).

    Uses the canonical ``memforge.frontmatter.parse`` (yaml.safe_load) so the
    DLP cross-check and the ``memory-audit`` export-tier gate read sensitivity
    through the SAME parser. A hand-rolled regex previously diverged from the
    canonical parser on flow-style (`{name: x, type: user}`) and quoted
    (`sensitivity: "restricted"`) frontmatter, opening a
    ``sensitivity_label_mismatch`` evasion (closes config-01).

    The parsed frontmatter is first resolved through ``memory_view``, so a
    2.0-form memory (prefixed ``x-memforge-name`` and
    ``x-memforge-sensitivity``) is classified like its 1.0 form, and a bare
    and a prefixed sensitivity that differ resolve to the higher one.
    """
    from memforge.frontmatter import parse as _mf_parse
    from memforge.bundle_view import memory_view as _memory_view

    fm, _ = _mf_parse(text)
    if not isinstance(fm, dict) or not fm:
        return (False, "internal")

    view = _memory_view(fm)
    resolved = view.fm

    is_memforge = ("name" in resolved) and ("type" in resolved)

    sens = "internal"
    declared = resolved.get("sensitivity")
    if isinstance(declared, str) and declared in TIER_ORDER:
        sens = declared
    return (is_memforge, sens)
