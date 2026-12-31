"""CLI entry point for intake: process, report, audit subcommands."""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import os
import shlex
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from intake.inbox_watch import InboxWatch

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DB = _REPO_ROOT / "data" / "intake.db"
_DEFAULT_REPORTS_DIR = _REPO_ROOT / "reports"
_SETTINGS_EXAMPLE = _REPO_ROOT / "config" / "settings.toml.example"
_SETTINGS_PATH = _REPO_ROOT / "config" / "settings.toml"
_SETTINGS_EXAMPLE_LABEL = "config/settings.toml.example"
_SETTINGS_PATH_LABEL = "config/settings.toml"
_CLOCKWORK_CONFIG_DIR = _REPO_ROOT / "config" / "clockwork"
_CLOCKWORK_SRC_DIR = _REPO_ROOT.parent / "clockwork" / "src"
_PROMOTED_TOP_LEVEL_SETTINGS = {
    "auto_pass_profile",
    "escalation_patterns",
    "fuzzy_threshold",
    "openai_api_key",
    "openai_api_key_entry",
    "openai_model_high",
    "openai_model_low",
    "openai_model_mid",
    "total_escalation_threshold",
    "translation_base_url",
    "translation_model",
    "translation_provider",
    "translation_timeout_seconds",
}


def _repo_relative_path(value: str | Path) -> Path:
    """Resolve a configured path relative to the repository root."""
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    return (_REPO_ROOT / path).resolve()


def _intake_receipt_files(receipt_dir: Path) -> list[Path]:
    """Return supported files waiting in the inbox."""
    from intake.inbox_paths import inbox_files

    return inbox_files(receipt_dir)


def _inbox_waits(settings: dict) -> tuple[float, float]:
    """``(settle, corrupt_after)`` seconds; exit before any upload is touched when unusable."""
    from intake import inbox_watch

    try:
        return inbox_watch.settle_seconds(settings), inbox_watch.broken_seconds(settings)
    except inbox_watch.InboxConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


def _require_inbox(receipt_dir: Path) -> None:
    """Exit when *receipt_dir* has no inbox folder."""
    from intake.inbox_paths import INBOX_DIRNAME, inbox_dirs

    if not inbox_dirs(receipt_dir):
        print(f"ERROR: inbox not found: {receipt_dir / INBOX_DIRNAME}", file=sys.stderr)
        sys.exit(1)


def _tracked_receipt_files(receipt_dir: Path) -> list[Path]:
    """Return supported tracked receipt files outside intake/exhaust."""
    from intake.inbox_paths import UNFILED_DIRNAMES
    from intake.media import rglob_supported_receipt_files

    return [
        path
        for path in rglob_supported_receipt_files(receipt_dir)
        if path.relative_to(receipt_dir).parts[0] not in UNFILED_DIRNAMES
        and len(path.relative_to(receipt_dir).parts) >= 2
    ]


def _normalise_settings_paths(settings: dict) -> None:
    """Convert repo-relative settings to absolute paths.

    The daemon is launched by systemd and should not depend on its cwd to find
    repo-local config, database, or reports paths.
    """
    for key in ("receipt_dir", "db_path", "reports_dir"):
        if settings.get(key):
            settings[key] = str(_repo_relative_path(settings[key]))

    email_cfg = settings.get("email")
    if isinstance(email_cfg, dict) and email_cfg.get("shock_relay_config"):
        email_cfg["shock_relay_config"] = str(_repo_relative_path(email_cfg["shock_relay_config"]))

    signal_cfg = settings.get("signal")
    if isinstance(signal_cfg, dict) and signal_cfg.get("shock_relay_config"):
        signal_cfg["shock_relay_config"] = str(
            _repo_relative_path(signal_cfg["shock_relay_config"])
        )

    gmail_cfg = settings.get("gmail")
    if isinstance(gmail_cfg, dict) and gmail_cfg.get("shock_relay_config"):
        gmail_cfg["shock_relay_config"] = str(_repo_relative_path(gmail_cfg["shock_relay_config"]))

    pf_cfg = settings.get("personal_finance")
    if isinstance(pf_cfg, dict):
        for key in ("repo_root", "event_dir"):
            if pf_cfg.get(key):
                pf_cfg[key] = str(_repo_relative_path(pf_cfg[key]))

    mail_cfg = settings.get("mail_index")
    if isinstance(mail_cfg, dict) and mail_cfg.get("path"):
        mail_cfg["path"] = str(_repo_relative_path(mail_cfg["path"]))

    career_cfg = settings.get("career")
    if isinstance(career_cfg, dict) and career_cfg.get("repo_root"):
        career_cfg["repo_root"] = str(_repo_relative_path(career_cfg["repo_root"]))


def _promote_misnested_top_level_settings(settings: dict) -> None:
    """Lift known top-level settings out of nested TOML tables.

    Users sometimes place settings after a table header like ``[web]`` while
    intending them to remain top-level. TOML scopes those keys into the active
    table, so promote the known intake-wide keys back to top-level before the
    rest of settings resolution runs.
    """
    for value in list(settings.values()):
        if not isinstance(value, dict):
            continue
        for key in tuple(value.keys()):
            if key not in _PROMOTED_TOP_LEVEL_SETTINGS:
                continue
            settings.setdefault(key, value.pop(key))


def _notify_processed_receipt(
    settings: dict,
    receipt,
    *,
    category: str,
    receipt_dir: str,
    filename: str,
    processed_by: str,
    prefix: str = "    ",
) -> None:
    """Send best-effort notifications for a newly processed receipt."""
    from intake.notify import send_processed_receipt_notifications

    sent, errors = send_processed_receipt_notifications(
        settings,
        receipt,
        category=category,
        receipt_dir=receipt_dir,
        filename=filename,
        processed_by=processed_by,
    )
    for channel, error in errors.items():
        print(f"{prefix}[{channel}] WARNING: {error}", file=sys.stderr)
    for channel, count in sent.items():
        print(f"{prefix}[{channel}] notified {count} recipient(s)")


def _trigger_personal_finance(
    settings: dict,
    receipt_events: list[dict],
    *,
    trigger: str,
    prefix: str = "",
) -> None:
    """Run the configured downstream finance trigger."""
    from intake.personal_finance import trigger_personal_finance

    try:
        json_path = trigger_personal_finance(settings, receipt_events, trigger=trigger)
    except Exception as exc:  # noqa: BLE001
        print(f"{prefix}[finance-trigger] WARNING: {exc}", file=sys.stderr)
        return

    if json_path is not None:
        print(f"{prefix}[finance-trigger] triggered via {json_path}")


def _personal_finance_event_dir(settings: dict) -> Path:
    pf_cfg = settings.get("personal_finance")
    if isinstance(pf_cfg, dict) and pf_cfg.get("event_dir"):
        return Path(str(pf_cfg["event_dir"])).expanduser()
    return _REPO_ROOT / "data" / "finance-events"


def _toml_string(value: str) -> str:
    """Render a string as a TOML-compatible basic string literal."""
    return json.dumps(value)


def _render_clockwork_template(template_name: str, replacements: dict[str, str]) -> str:
    """Render a tracked clockwork template with TOML-safe replacements."""
    template_path = _CLOCKWORK_CONFIG_DIR / template_name
    rendered = template_path.read_text(encoding="utf-8")
    for token, replacement in replacements.items():
        rendered = rendered.replace(token, replacement)
    return rendered


def _load_clockwork_main():
    """Return the clockwork CLI entry point from install or sibling repo."""
    try:
        return importlib.import_module("clockwork.cli").main
    except ModuleNotFoundError as exc:
        if exc.name != "clockwork":
            raise

    if not _CLOCKWORK_SRC_DIR.exists():
        raise RuntimeError(
            "clockwork is not installed and sibling repo was not found at "
            f"{_CLOCKWORK_SRC_DIR}. Install clockwork or clone ./util-repos/clockwork."
        )

    clockwork_src = str(_CLOCKWORK_SRC_DIR)
    if clockwork_src not in sys.path:
        sys.path.insert(0, clockwork_src)
    return importlib.import_module("clockwork.cli").main


def _install_clockwork_manifest(manifest_text: str, *, target: str) -> None:
    """Write scheduler units through the shared clockwork renderer."""
    clockwork_main = _load_clockwork_main()
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8") as handle:
        handle.write(manifest_text)
        manifest_path = Path(handle.name)
    try:
        exit_code = clockwork_main(
            [
                "install",
                "--manifest",
                str(manifest_path),
                "--target",
                target,
                "--unit-dir",
                str(unit_dir),
            ]
        )
    finally:
        manifest_path.unlink(missing_ok=True)

    if exit_code != 0:
        raise RuntimeError(f"clockwork install failed with exit code {exit_code}")


def _build_wait_exec_start(*, python_executable: str, ready_message: str, command: str) -> str:
    """Build the guarded shell wrapper used by intake's scheduled units."""
    python_q = shlex.quote(python_executable)
    repo_root = str(_REPO_ROOT).replace("\\", "\\\\").replace('"', '\\"')
    return (
        f'/bin/bash -lc \'export PYTHONPATH="{repo_root}${{PYTHONPATH:+:$PYTHONPATH}}"; '
        f'until {python_q} -c "import intake.cli" >/dev/null 2>&1; do '
        f'echo "{ready_message}"; '
        "sleep 30; "
        f"done; exec {python_q} -m intake.cli {command}'"
    )


def _build_daemon_manifest_text(python_executable: str) -> str:
    """Render the tracked clockwork manifest for intake-daemon.service."""
    exec_start = _build_wait_exec_start(
        python_executable=python_executable,
        ready_message="intake daemon: waiting for intake module path to become available",
        command="daemon",
    )
    return _render_clockwork_template(
        "intake-daemon.toml.template",
        {"__EXEC_START__": _toml_string(exec_start)},
    )


def _build_report_manifest_text(*, python_executable: str, on_calendar: str) -> str:
    """Render the tracked clockwork manifest for intake-report.{service,timer}."""
    exec_start = _build_wait_exec_start(
        python_executable=python_executable,
        ready_message="intake report timer: waiting for intake module path to become available",
        command="report",
    )
    return _render_clockwork_template(
        "intake-report.toml.template",
        {
            "__EXEC_START__": _toml_string(exec_start),
            "__ON_CALENDAR__": _toml_string(on_calendar),
        },
    )


def _build_library_manifest_text(*, python_executable: str, on_calendar: str) -> str:
    """Render the tracked clockwork manifest for intake-library.{service,timer}."""
    exec_start = _build_wait_exec_start(
        python_executable=python_executable,
        ready_message="intake library timer: waiting for intake module path to become available",
        command="library index",
    )
    return _render_clockwork_template(
        "intake-library.toml.template",
        {
            "__EXEC_START__": _toml_string(exec_start),
            "__ON_CALENDAR__": _toml_string(on_calendar),
        },
    )


def _build_newsletter_manifest_text(*, python_executable: str, on_calendar: str) -> str:
    """Render the tracked daily newsletter digest service and timer."""
    exec_start = _build_wait_exec_start(
        python_executable=python_executable,
        ready_message="intake newsletter timer: waiting for intake module path to become available",
        command="newsletter --send",
    )
    return _render_clockwork_template(
        "intake-newsletter.toml.template",
        {
            "__EXEC_START__": _toml_string(exec_start),
            "__ON_CALENDAR__": _toml_string(on_calendar),
        },
    )


def _build_promos_manifest_text(*, python_executable: str, on_calendar: str) -> str:
    """Render the tracked weekly promotions digest service and timer."""
    exec_start = _build_wait_exec_start(
        python_executable=python_executable,
        ready_message="intake promos timer: waiting for intake module path to become available",
        command="promos digest --send",
    )
    return _render_clockwork_template(
        "intake-promos.toml.template",
        {
            "__EXEC_START__": _toml_string(exec_start),
            "__ON_CALENDAR__": _toml_string(on_calendar),
        },
    )


def _build_web_manifest_text(*, python_executable: str) -> str:
    """Render the tracked clockwork manifest for intake-web.service."""
    exec_start = _build_wait_exec_start(
        python_executable=python_executable,
        ready_message="intake web: waiting for intake module path to become available",
        command="serve",
    )
    return _render_clockwork_template(
        "intake-web.toml.template",
        {"__EXEC_START__": _toml_string(exec_start)},
    )


def _load_settings() -> dict:
    settings_path = _SETTINGS_PATH
    if not settings_path.exists():
        return {}
    import toml

    settings = toml.load(settings_path)
    _promote_misnested_top_level_settings(settings)
    _normalise_settings_paths(settings)

    # Resolve the optional OpenAI API key through auto-pass when configured.
    if not settings.get("openai_api_key") and settings.get("openai_api_key_entry"):
        try:
            from pathlib import Path as _Path

            from auto_pass.envfile import load_config_environment
            from auto_pass.keepassxc import resolve_keepassxc_entry

            # auto-pass.env.local lives in the auto-pass sibling repo
            _ap_env = _Path(__file__).parent.parent.parent / "auto-pass/config/auto-pass.env.local"
            load_config_environment(
                path=_ap_env,
                profile=settings.get("auto_pass_profile") or None,
            )

            result = resolve_keepassxc_entry(
                settings["openai_api_key_entry"],
                attrs_map={"password": "password"},
            )
            key = result.get("password", "").strip()
            if key:
                settings["openai_api_key"] = key
        except Exception:  # noqa: BLE001
            pass

    return settings


def _require_receipt_dir(settings: dict, args_value: str | None) -> Path:
    val = args_value or settings.get("receipt_dir")
    if not val:
        print(
            "ERROR: receipt_dir is not set.\n"
            f"  Copy {_SETTINGS_EXAMPLE_LABEL} to {_SETTINGS_PATH_LABEL} and set receipt_dir.",
            file=sys.stderr,
        )
        sys.exit(1)
    p = Path(val)
    if not p.exists():
        print(f"ERROR: receipt_dir does not exist: {p}", file=sys.stderr)
        sys.exit(1)
    return p


def _sync_receipt_sidecar(receipt_root: Path, row: dict) -> Path | None:
    """Patch the companion sidecar to match the current DB row."""
    from intake.sidecar import read_sidecar, sidecar_path

    receipt_dir_rel = row.get("receipt_dir") or ""
    if not receipt_dir_rel:
        return None

    artifact = _receipt_artifact_for_row(receipt_root, row)
    if artifact is None or not artifact.exists() or artifact.is_dir():
        return None

    sc_path = sidecar_path(artifact)
    payload = read_sidecar(artifact) if sc_path.exists() else {}
    payload.update(
        {
            "filename": row["filename"],
            "scan_date": row["scan_date"],
            "merchant": row["merchant"],
            "total": row["total"],
            "category": row["category"],
            "receipt_dir": row["receipt_dir"],
            "file_hash": row.get("file_hash"),
            "processed_by": row["processed_by"],
            "purchaser": row.get("purchaser"),
            "card_last4": row.get("card_last4"),
            "currency": row.get("currency") or "USD",
            "language": row.get("language") or "und",
            "translated_text": row.get("translated_text"),
            "tax": row.get("tax"),
            "cash_tendered": row.get("cash_tendered"),
            "change_due": row.get("change_due"),
            "street": row.get("street"),
            "city": row.get("city"),
            "region": row.get("region"),
            "postal_code": row.get("postal_code"),
            "country": row.get("country"),
            "store_number": row.get("store_number"),
            "items": row.get("items"),
            "certifications": row.get("certifications"),
            "staff": row.get("staff"),
            "processed_at": row["processed_at"],
        }
    )
    sc_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return sc_path


def _receipt_artifact_for_row(receipt_root: Path, row: dict) -> Path | None:
    """Return the concrete receipt artifact path for a DB row, if inferable."""
    receipt_dir_rel = str(row.get("receipt_dir") or "")
    if not receipt_dir_rel:
        return None

    artifact = receipt_root / receipt_dir_rel
    filename = str(row.get("filename") or "")
    if artifact.exists() and artifact.is_dir() and filename:
        return artifact / filename
    return artifact


def _move_receipt_artifacts(
    receipt_root: Path,
    *,
    current_relpath: str,
    new_relpath: str,
) -> str:
    """Move or rename a receipt PDF and sidecar to a new relative path."""
    from intake.sidecar import ai_debug_path, ocr_debug_path, sidecar_path

    current_pdf = receipt_root / current_relpath
    if not current_pdf.exists():
        raise FileNotFoundError(f"receipt file not found: {current_pdf}")

    if new_relpath == current_relpath:
        return current_relpath

    new_pdf = receipt_root / new_relpath
    new_pdf.parent.mkdir(parents=True, exist_ok=True)
    if new_pdf.exists():
        raise FileExistsError(f"destination receipt already exists: {new_pdf}")

    current_sc = sidecar_path(current_pdf)
    new_sc = sidecar_path(new_pdf)
    current_ocr = ocr_debug_path(current_pdf)
    new_ocr = ocr_debug_path(new_pdf)
    current_ai = ai_debug_path(current_pdf)
    new_ai = ai_debug_path(new_pdf)

    shutil.move(str(current_pdf), str(new_pdf))
    if current_sc.exists():
        shutil.move(str(current_sc), str(new_sc))
    if current_ocr.exists():
        shutil.move(str(current_ocr), str(new_ocr))
    if current_ai.exists():
        shutil.move(str(current_ai), str(new_ai))
    return new_relpath


def _relocate_receipt_artifacts(
    receipt_root: Path,
    *,
    current_relpath: str,
    category: str,
    filename: str,
) -> str:
    """Move a receipt PDF and sidecar into a different category folder."""
    return _move_receipt_artifacts(
        receipt_root,
        current_relpath=current_relpath,
        new_relpath=str(Path(category) / filename),
    )


def _relocate_email_receipt_artifact(
    receipt_root: Path,
    *,
    current_relpath: str,
    new_category: str,
    filename: str,
    raw_text: str | None,
) -> str:
    """Move or create an inline email artifact for an email receipt row."""
    from intake.sidecar import ai_debug_path, ocr_debug_path, sidecar_path

    new_relpath = str(Path("email") / new_category)
    current_dir = receipt_root / current_relpath
    current_artifact = current_dir if current_dir.suffix else current_dir / filename
    new_artifact = receipt_root / new_relpath / filename

    if current_artifact.exists() and current_artifact.resolve() != new_artifact.resolve():
        new_artifact.parent.mkdir(parents=True, exist_ok=True)
        if new_artifact.exists():
            raise FileExistsError(f"destination receipt already exists: {new_artifact}")

        current_sc = sidecar_path(current_artifact)
        new_sc = sidecar_path(new_artifact)
        current_ocr = ocr_debug_path(current_artifact)
        new_ocr = ocr_debug_path(new_artifact)
        current_ai = ai_debug_path(current_artifact)
        new_ai = ai_debug_path(new_artifact)

        shutil.move(str(current_artifact), str(new_artifact))
        if current_sc.exists():
            shutil.move(str(current_sc), str(new_sc))
        if current_ocr.exists():
            shutil.move(str(current_ocr), str(new_ocr))
        if current_ai.exists():
            shutil.move(str(current_ai), str(new_ai))
    elif not new_artifact.exists() and raw_text:
        new_artifact.parent.mkdir(parents=True, exist_ok=True)
        new_artifact.write_text(raw_text, encoding="utf-8")

    return new_relpath


def _canonical_receipt_destination(
    dest_dir: Path,
    receipt,
    *,
    source_path: Path,
    reserved_paths: set[Path] | None = None,
) -> Path:
    """Return the canonical destination path for a receipt artifact."""
    from intake.naming import allocate_canonical_path, infer_artifact_datetime

    preferred_dt = infer_artifact_datetime(
        filename=source_path.name,
        path=source_path,
        default_date=receipt.receipt_date or receipt.scan_date,
        default_time=receipt.receipt_time,
    )
    return allocate_canonical_path(
        dest_dir,
        base_dt=preferred_dt,
        suffix=source_path.suffix or ".pdf",
        existing_path=source_path,
        reserved_paths=reserved_paths,
    )


def _canonical_document_destination(
    dest_dir: Path,
    *,
    source_path: Path,
    document_date,
    reserved_paths: set[Path] | None = None,
) -> Path:
    """Return the canonical destination path for any document artifact (letter, card)."""
    from intake.naming import allocate_canonical_path, infer_artifact_datetime

    preferred_dt = infer_artifact_datetime(
        filename=source_path.name,
        path=source_path,
        default_date=document_date,
        default_time=None,
    )
    return allocate_canonical_path(
        dest_dir,
        base_dt=preferred_dt,
        suffix=source_path.suffix or ".pdf",
        existing_path=source_path,
        reserved_paths=reserved_paths,
    )


def _canonical_existing_receipt_path(
    pdf: Path,
    *,
    scan_date: str | None = None,
    raw_text: str | None = None,
    reserved_paths: set[Path] | None = None,
) -> Path:
    """Return the canonical on-disk path for an existing receipt file."""
    return _canonical_receipt_artifact_path(
        pdf.parent,
        source_path=pdf,
        scan_date=scan_date,
        raw_text=raw_text,
        reserved_paths=reserved_paths,
    )


def _canonical_receipt_artifact_path(
    dest_dir: Path,
    *,
    source_path: Path,
    scan_date: str | None = None,
    raw_text: str | None = None,
    reserved_paths: set[Path] | None = None,
) -> Path:
    """Return the canonical path for an existing receipt artifact under *dest_dir*."""
    from datetime import date

    from intake.naming import allocate_canonical_path, infer_artifact_datetime, parse_name_date_time
    from intake.parse import _parse_receipt_datetime

    default_date = None
    if scan_date:
        try:
            default_date = date.fromisoformat(scan_date)
        except ValueError:
            default_date = None
    name_date, _name_time = parse_name_date_time(source_path.name)

    receipt_date = receipt_time = None
    if raw_text:
        receipt_date, receipt_time = _parse_receipt_datetime(raw_text)

    preferred_dt = infer_artifact_datetime(
        filename=source_path.name,
        path=source_path,
        default_date=receipt_date or name_date or default_date,
        default_time=receipt_time,
    )
    return allocate_canonical_path(
        dest_dir,
        base_dt=preferred_dt,
        suffix=source_path.suffix or ".pdf",
        existing_path=source_path if source_path.parent == dest_dir else None,
        reserved_paths=reserved_paths,
    )


def _file_hash(path: Path) -> str:
    """Return the SHA-256 fingerprint for *path*."""
    from intake.fingerprint import sha256_file

    return sha256_file(path)


def _backfill_purchaser_from_card(conn, receipt):
    """Fill a missing purchaser from the most recent known holder of the same card."""
    if receipt.purchaser or not receipt.card_last4:
        return receipt

    from dataclasses import replace

    from intake.db import infer_purchaser_from_card_last4

    inferred = infer_purchaser_from_card_last4(conn, receipt.card_last4)
    if not inferred:
        return receipt
    return replace(receipt, purchaser=inferred)


def _backfill_row_purchaser_from_card(conn, row: dict) -> dict:
    """Fill a missing purchaser on a serialized row using ``card_last4`` history."""
    if row.get("purchaser") or not row.get("card_last4"):
        return row

    from intake.db import infer_purchaser_from_card_last4

    inferred = infer_purchaser_from_card_last4(conn, row.get("card_last4"))
    if not inferred:
        return row

    updated = dict(row)
    updated["purchaser"] = inferred
    return updated


def _receipt_row_from_receipt(
    receipt,
    *,
    filename: str,
    category: str,
    receipt_dir: str,
    file_hash: str | None,
    processed_by: str,
    tier: str,
) -> dict:
    """Serialize a Receipt into the DB/sidecar row shape."""
    from intake.certification import receipt_certifications_to_dicts
    from intake.parse import receipt_items_to_dicts
    from intake.staff import receipt_staff_to_dicts

    return {
        "filename": filename,
        "scan_date": receipt.scan_date.isoformat(),
        "merchant": receipt.merchant,
        "total": receipt.total,
        "category": category,
        "receipt_dir": receipt_dir,
        "file_hash": file_hash,
        "raw_text": receipt.raw_text,
        "processed_by": processed_by,
        "purchaser": receipt.purchaser,
        "card_last4": receipt.card_last4,
        "currency": receipt.currency,
        "language": receipt.language,
        "translated_text": receipt.translated_text,
        "items": receipt_items_to_dicts(receipt.items),
        "certifications": receipt_certifications_to_dicts(receipt.certifications),
        "staff": receipt_staff_to_dicts(receipt.staff),
        "tax": receipt.tax,
        "cash_tendered": receipt.cash_tendered,
        "change_due": receipt.change_due,
        "street": receipt.street,
        "city": receipt.city,
        "region": receipt.region,
        "postal_code": receipt.postal_code,
        "country": receipt.country,
        "store_number": receipt.store_number,
        "tier": tier,
    }


def _letter_row_from_letter(
    letter,
    *,
    filename: str,
    category: str,
    receipt_dir: str,
    file_hash: str | None,
    processed_by: str,
) -> dict:
    """Serialize a Letter into the DB/sidecar row shape."""
    return {
        "filename": filename,
        "scan_date": letter.scan_date.isoformat(),
        "letter_date": letter.letter_date.isoformat() if letter.letter_date else None,
        "sender": letter.sender,
        "recipient": letter.recipient,
        "subject": letter.subject,
        "salutation": letter.salutation,
        "body_excerpt": letter.body_excerpt,
        "category": category,
        "receipt_dir": receipt_dir,
        "file_hash": file_hash,
        "raw_text": letter.raw_text,
        "processed_by": processed_by,
    }


def _identity_letter_row_from_receipt(
    receipt,
    *,
    filename: str,
    receipt_dir: str,
    file_hash: str | None,
    processed_by: str,
) -> dict:
    """Serialize an AI-identified identity document into the letters table."""
    from intake.parse_letter import parse_letter

    letter = parse_letter(filename, receipt.raw_text)
    body_excerpt = receipt.translated_text or letter.body_excerpt
    return {
        "filename": filename,
        "scan_date": receipt.scan_date.isoformat(),
        "letter_date": None,
        "sender": "Japan government",
        "recipient": receipt.purchaser,
        "subject": _identity_document_subject(receipt),
        "salutation": letter.salutation,
        "body_excerpt": body_excerpt[:500] if body_excerpt else None,
        "category": "letters/legal/identity",
        "receipt_dir": receipt_dir,
        "file_hash": file_hash,
        "raw_text": receipt.raw_text,
        "processed_by": processed_by,
    }


def _identity_document_subject(receipt) -> str:
    """Return a concise label for a Japanese identity/residence document."""
    text = " ".join(
        str(value or "")
        for value in (
            receipt.translated_text,
            receipt.raw_text,
            receipt.merchant,
        )
    ).lower()
    if "residence card" in text or "在留カード" in text:
        return "Japan residence card"
    if "my number" in text or "individual number" in text or "個人番号" in text:
        return "Japan My Number card"
    if "certificate of residence" in text or "resident record" in text or "住民票" in text:
        return "Japan certificate of residence"
    return "Japan identity document"


def _receipt_looks_like_identity_document(receipt) -> bool:
    """Return True when receipt extraction actually found an identity document."""
    from intake.document_type import is_identity_document_text

    certification_text = " ".join(
        (
            " ".join(str(value or "") for value in item.values())
            if isinstance(item, dict)
            else " ".join(
                str(getattr(item, attr, "") or "") for attr in ("issuer", "label", "source_text")
            )
        )
        for item in (getattr(receipt, "certifications", None) or [])
    )
    text = " ".join(
        str(value or "")
        for value in (
            receipt.raw_text,
            getattr(receipt, "translated_text", None),
            getattr(receipt, "merchant", None),
            certification_text,
        )
    )
    return is_identity_document_text(text)


def _reroute_identity_receipt(
    receipt,
    *,
    pdf: Path,
    receipt_dir: Path,
    conn,
    file_hash: str | None,
    processed_by: str,
    tier: str,
    reserved_paths: set[Path],
) -> tuple[str, Path, dict]:
    """Store an AI-extracted identity document as a legal letter."""
    from intake.db import upsert_letter
    from intake.sidecar import write_sidecar

    category = "letters/legal/identity"
    dest_dir = receipt_dir / category
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = _canonical_document_destination(
        dest_dir,
        source_path=pdf,
        document_date=receipt.scan_date,
        reserved_paths=reserved_paths,
    )
    shutil.move(str(pdf), dest)
    row = _identity_letter_row_from_receipt(
        receipt,
        filename=dest.name,
        receipt_dir=str(dest.relative_to(receipt_dir)),
        file_hash=file_hash,
        processed_by=processed_by,
    )
    upsert_letter(conn, row)
    write_sidecar(
        dest,
        {
            **{k: v for k, v in row.items() if k != "raw_text"},
            "document_type": "letter",
            "identity_document": True,
            "language": receipt.language,
            "translated_text": receipt.translated_text,
            "tier": tier,
        },
    )
    _write_receipt_debug_artifacts(dest, receipt, processed_by=processed_by, tier=tier)
    return category, dest, row


def _card_row_from_card(
    card,
    *,
    filename: str,
    category: str,
    receipt_dir: str,
    file_hash: str | None,
    processed_by: str,
) -> dict:
    """Serialize a Card into the DB/sidecar row shape."""
    return {
        "filename": filename,
        "scan_date": card.scan_date.isoformat(),
        "card_date": card.card_date.isoformat() if card.card_date else None,
        "occasion": card.occasion,
        "sender": card.sender,
        "recipient": card.recipient,
        "message_excerpt": card.message_excerpt,
        "category": category,
        "receipt_dir": receipt_dir,
        "file_hash": file_hash,
        "raw_text": card.raw_text,
        "processed_by": processed_by,
    }


def _payment_row_from_payment(
    payment,
    *,
    filename: str,
    category: str,
    receipt_dir: str,
    file_hash: str | None,
    processed_by: str,
) -> dict:
    """Serialize a Payment into the DB/sidecar row shape."""
    return {
        "filename": filename,
        "scan_date": payment.scan_date.isoformat(),
        "payment_date": payment.payment_date.isoformat() if payment.payment_date else None,
        "amount": payment.amount,
        "account_name": payment.account_name,
        "account_last4": payment.account_last4,
        "payment_type": payment.payment_type,
        "confirmation_number": payment.confirmation_number,
        "payer": payment.payer,
        "category": category,
        "receipt_dir": receipt_dir,
        "file_hash": file_hash,
        "raw_text": payment.raw_text,
        "processed_by": processed_by,
    }


def _receipt_event_from_row(row: dict, *, tier: str) -> dict:
    """Build a downstream finance event from a serialized row."""
    return {
        "filename": row["filename"],
        "receipt_dir": row["receipt_dir"],
        "scan_date": row["scan_date"],
        "receipt_date": None,
        "receipt_time": None,
        "merchant": row.get("merchant"),
        "total": row.get("total"),
        "currency": row.get("currency") or "USD",
        "category": row["category"],
        "processed_by": row.get("processed_by") or "tesseract",
        "tier": tier,
        "purchaser": row.get("purchaser"),
        "card_last4": row.get("card_last4"),
        "items": row.get("items") or [],
        "certifications": row.get("certifications") or [],
        "staff": row.get("staff") or [],
    }


def _debug_ai_attempts(receipt) -> list[dict]:
    attempts = getattr(receipt, "_debug_ai_attempts", [])
    return attempts if isinstance(attempts, list) else []


def _write_receipt_debug_artifacts(pdf: Path, receipt, *, processed_by: str, tier: str) -> None:
    from intake.sidecar import write_debug_artifacts

    write_debug_artifacts(
        pdf,
        raw_text=receipt.raw_text,
        processed_by=processed_by,
        tier=tier,
        language=receipt.language,
        translated_text=receipt.translated_text,
        ai_attempts=_debug_ai_attempts(receipt),
    )


def _preferred_live_photo_still(files: list[Path]) -> Path | None:
    """Return the preferred still image from a same-stem live-photo group."""
    from intake.media import is_image_receipt

    stills = [path for path in files if is_image_receipt(path)]
    if not stills:
        return None
    preferred_suffixes = {
        ".jpg": 0,
        ".jpeg": 1,
        ".png": 2,
        ".tif": 3,
        ".tiff": 4,
        ".bmp": 5,
        ".webp": 6,
    }
    return sorted(
        stills,
        key=lambda path: (preferred_suffixes.get(path.suffix.lower(), 99), path.name.lower()),
    )[0]


def _exhaust_live_photo_duplicate(
    receipt_root: Path,
    conn,
    *,
    duplicate: Path,
    keeper: Path,
    reserved_paths: set[Path] | None = None,
    source: str = "ingest-live-photo-duplicate",
) -> Path:
    """Move a same-stem live-photo companion file to exhaust with audit history."""
    from intake.db import record_receipt_update
    from intake.parse import _parse_scan_date
    from intake.sidecar import write_sidecar

    current_rel = str(duplicate.relative_to(receipt_root))
    dest_dir = receipt_root / "exhaust" / "duplicates" / "live-photo"
    dest = _canonical_receipt_artifact_path(
        dest_dir,
        source_path=duplicate,
        scan_date=None,
        raw_text=None,
        reserved_paths=reserved_paths,
    )
    dest_rel = str(dest.relative_to(receipt_root))
    duplicate_hash = _file_hash(duplicate)
    _move_receipt_artifacts(
        receipt_root,
        current_relpath=current_rel,
        new_relpath=dest_rel,
    )

    duplicate_scan_date = _parse_scan_date(dest.name, dest).isoformat()
    write_sidecar(
        dest,
        {
            "filename": dest.name,
            "scan_date": duplicate_scan_date,
            "merchant": None,
            "total": None,
            "category": "exhaust/duplicates/live-photo",
            "receipt_dir": dest_rel,
            "file_hash": duplicate_hash,
            "processed_by": "live-photo-skip",
            "purchaser": None,
            "card_last4": None,
            "items": [],
            "certifications": [],
            "status": "live-photo-duplicate-exhausted",
            "duplicate_of": keeper.name,
        },
    )

    changes = {
        "status": {"old": "intake-pending", "new": "live-photo-duplicate-exhausted"},
        "receipt_dir": {"old": current_rel, "new": dest_rel},
        "file_hash": {"old": None, "new": duplicate_hash},
        "duplicate_of": {"old": None, "new": keeper.name},
    }
    if dest.name != duplicate.name:
        changes["filename"] = {"old": duplicate.name, "new": dest.name}
    record_receipt_update(
        conn,
        dest.name,
        source=source,
        note=f"same-stem live-photo pair detected; kept still image {keeper.name}",
        changes=changes,
    )
    return dest


def _collapse_intake_live_photo_duplicates(
    receipt_root: Path,
    conn,
    receipt_files: list[Path],
    *,
    reserved_paths: set[Path] | None = None,
) -> tuple[list[Path], list[str]]:
    """Exhaust same-stem image/video live-photo duplicates before OCR."""
    from collections import defaultdict

    from intake.media import is_image_receipt, is_video_receipt

    stem_groups: dict[tuple[Path, str], list[Path]] = defaultdict(list)
    for path in receipt_files:
        stem_groups[path.parent, path.stem.lower()].append(path)

    kept: list[Path] = []
    messages: list[str] = []
    for paths in stem_groups.values():
        keeper = _preferred_live_photo_still(paths)
        if keeper is not None and any(is_video_receipt(path) for path in paths):
            kept.append(keeper)
            for duplicate in sorted(
                (
                    path
                    for path in paths
                    if path != keeper and is_video_receipt(path) and is_image_receipt(keeper)
                ),
                key=lambda path: path.name.lower(),
            ):
                dest = _exhaust_live_photo_duplicate(
                    receipt_root,
                    conn,
                    duplicate=duplicate,
                    keeper=keeper,
                    reserved_paths=reserved_paths,
                )
                messages.append(
                    f"  [live-photo] kept {keeper.name}, exhausted {duplicate.name} -> {dest.relative_to(receipt_root)}"
                )
            for other in paths:
                if other == keeper or is_video_receipt(other):
                    continue
                kept.append(other)
            continue
        kept.extend(paths)

    return sorted(set(kept)), messages


def _exhaust_hash_duplicate(
    receipt_root: Path,
    conn,
    *,
    pdf: Path,
    existing_row: dict,
    file_hash: str,
    reserved_paths: set[Path] | None = None,
    source: str = "ingest-hash-duplicate",
) -> Path:
    """Move an exact duplicate PDF to exhaust and record an audit event."""
    from intake.db import record_receipt_update
    from intake.parse import _parse_scan_date
    from intake.sidecar import write_sidecar

    current_rel = str(pdf.relative_to(receipt_root))
    category = str(existing_row.get("category") or "").strip().strip("/") or "general"
    dest_dir = receipt_root / "exhaust" / "duplicates" / category
    dest = _canonical_receipt_artifact_path(
        dest_dir,
        source_path=pdf,
        scan_date=None,
        raw_text=None,
        reserved_paths=reserved_paths,
    )
    dest_rel = str(dest.relative_to(receipt_root))
    _move_receipt_artifacts(
        receipt_root,
        current_relpath=current_rel,
        new_relpath=dest_rel,
    )

    duplicate_scan_date = _parse_scan_date(dest.name, dest).isoformat()
    write_sidecar(
        dest,
        {
            "filename": dest.name,
            "scan_date": duplicate_scan_date,
            "merchant": existing_row.get("merchant"),
            "total": existing_row.get("total"),
            "category": category,
            "receipt_dir": dest_rel,
            "file_hash": file_hash,
            "processed_by": existing_row.get("processed_by") or "tesseract",
            "purchaser": existing_row.get("purchaser"),
            "card_last4": existing_row.get("card_last4"),
            "items": existing_row.get("items"),
            "certifications": existing_row.get("certifications"),
            "status": "duplicate-exhausted",
            "duplicate_of": existing_row.get("filename"),
        },
    )

    changes = {
        "status": {"old": "intake-pending", "new": "duplicate-exhausted"},
        "receipt_dir": {"old": current_rel, "new": dest_rel},
        "file_hash": {"old": None, "new": file_hash},
        "duplicate_of": {"old": None, "new": existing_row.get("filename")},
    }
    if dest.name != pdf.name:
        changes["filename"] = {"old": pdf.name, "new": dest.name}
    record_receipt_update(
        conn,
        dest.name,
        source=source,
        note=f"file hash matched existing receipt {existing_row.get('filename')}",
        changes=changes,
    )
    return dest


def _hydrate_missing_file_hashes(
    conn,
    rows: list[dict],
    *,
    receipt_root: Path | None,
) -> list[dict]:
    """Populate missing DB file hashes from local PDFs when available."""
    if receipt_root is None:
        return rows

    from intake.db import update_receipt_fields

    hydrated: list[dict] = []
    for row in rows:
        if row.get("file_hash"):
            hydrated.append(row)
            continue

        rel = row.get("receipt_dir") or ""
        if not rel or rel.startswith("email/"):
            hydrated.append(row)
            continue

        pdf = receipt_root / rel
        if not pdf.exists():
            hydrated.append(row)
            continue

        file_hash = _file_hash(pdf)
        updated_row, _changes = update_receipt_fields(
            conn,
            row["filename"],
            {"file_hash": file_hash},
            source="file-hash-backfill",
            note="computed missing file hash during duplicate detection",
        )
        _sync_receipt_sidecar(receipt_root, updated_row)
        hydrated.append(dict(updated_row))
    return hydrated


def _get_extract_kwargs(settings: dict) -> dict:
    """Build keyword arguments for extract_receipt() from settings."""
    from intake.extract import DEFAULT_TOTAL_ESCALATION_THRESHOLD

    total_escalation_threshold = settings.get(
        "total_escalation_threshold", DEFAULT_TOTAL_ESCALATION_THRESHOLD
    )
    return {
        "openai_api_key": settings.get("openai_api_key") or None,
        "openai_model_low": (
            settings.get("openai_model_low") or settings.get("openai_model") or "gpt-4o-mini"
        ),
        "openai_model_mid": settings.get("openai_model_mid") or "gpt-4o",
        "openai_model_high": settings.get("openai_model_high") or "gpt-4.1",
        "translation_provider": settings.get("translation_provider") or "ollama",
        "translation_model": settings.get("translation_model") or "aya-expanse:8b",
        "translation_base_url": settings.get("translation_base_url") or "http://localhost:11434",
        "translation_timeout_seconds": int(settings.get("translation_timeout_seconds") or 60),
        "escalation_patterns": settings.get("escalation_patterns") or None,
        "fuzzy_threshold": float(settings.get("fuzzy_threshold", 0.82)),
        "total_escalation_threshold": (
            None if total_escalation_threshold is None else float(total_escalation_threshold)
        ),
    }


def _low_model(settings: dict) -> str:
    if not settings.get("openai_api_key"):
        from intake.extract import OCR_MODEL

        return OCR_MODEL
    return settings.get("openai_model_low") or settings.get("openai_model") or "gpt-4o-mini"


def _mid_model(settings: dict) -> str:
    if not settings.get("openai_api_key"):
        from intake.extract import OCR_MODEL

        return OCR_MODEL
    return settings.get("openai_model_mid") or "gpt-4o"


def _high_model(settings: dict) -> str:
    if not settings.get("openai_api_key"):
        from intake.extract import OCR_MODEL

        return OCR_MODEL
    return settings.get("openai_model_high") or "gpt-4.1"


def _stored_receipt_needs_refresh(sc: dict, row: dict | None, settings: dict) -> bool:
    """Return True when stored OCR/metadata says a skipped receipt should re-run.

    This catches historical rows that predate persisted language/translation
    fields. A sidecar may look current while the DB still has OCR text that now
    clearly identifies a non-English receipt worth re-parsing and translating.
    """
    if not row:
        return False

    from intake.language import detect_receipt_locale
    from intake.translation import needs_translation, translation_enabled

    raw_text = str(row.get("raw_text") or "").strip()
    stored_language = str(row.get("language") or sc.get("language") or "und").strip().lower()
    stored_translation = row.get("translated_text") or sc.get("translated_text")
    stored_currency = str(row.get("currency") or sc.get("currency") or "").strip().upper()

    if translation_enabled(settings.get("translation_provider")) and needs_translation(
        language=stored_language,
        translated_text=stored_translation,
        raw_text=raw_text,
    ):
        return True
    if stored_currency == "JPY" and stored_language in {"", "und"} and not stored_translation:
        return True

    if not raw_text:
        return False

    locale_hint = detect_receipt_locale(raw_text)
    if locale_hint.language not in {"", "und"} and stored_language in {"", "und"}:
        return True
    return bool(locale_hint.currency and locale_hint.currency != stored_currency)


def _resolved_translation_provider(settings: dict, requested: str | None) -> str:
    from intake.translation import normalize_translation_provider

    normalized_requested = str(requested or "").strip().lower()
    if normalized_requested and normalized_requested != "auto":
        return normalize_translation_provider(normalized_requested)
    return normalize_translation_provider(settings.get("translation_provider"))


def _resolved_translation_model(settings: dict, *, provider: str, requested: str | None) -> str:
    if requested:
        return requested
    if provider == "openai":
        return settings.get("openai_model_high") or "gpt-4.1"
    return settings.get("translation_model") or "aya-expanse:8b"


def _translation_command_kwargs(args: argparse.Namespace, settings: dict) -> dict:
    provider = _resolved_translation_provider(settings, getattr(args, "provider", None))
    if provider == "openai" and not (settings.get("openai_api_key") or None):
        print(
            "ERROR: translation provider 'openai' requires openai_api_key in settings.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return {
        "provider": provider,
        "model": _resolved_translation_model(
            settings,
            provider=provider,
            requested=getattr(args, "model", None),
        ),
        "base_url": getattr(args, "base_url", None)
        or settings.get("translation_base_url")
        or "http://localhost:11434",
        "timeout_seconds": int(
            getattr(args, "timeout_seconds", None)
            or settings.get("translation_timeout_seconds")
            or 60
        ),
        "openai_api_key": settings.get("openai_api_key") or None,
    }


def _print_translation_result(
    translation: str,
    metadata: dict | None,
    *,
    json_output: bool,
    source_language: str | None = None,
) -> None:
    if json_output:
        print(
            json.dumps(
                {
                    "translation": translation,
                    "metadata": metadata or {},
                    "source_language": source_language or "und",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    print(translation)


def _cmd_translate_text(args: argparse.Namespace, settings: dict) -> None:
    from intake.language import detect_receipt_locale
    from intake.translation import translate_receipt_text

    if args.text:
        raw_text = args.text
    else:
        raw_text = Path(args.text_file).read_text(encoding="utf-8", errors="replace")

    locale_hint = detect_receipt_locale(raw_text)
    language = args.language or locale_hint.language or "und"
    translate_kwargs = _translation_command_kwargs(args, settings)
    if translate_kwargs["provider"] == "none":
        print("ERROR: translate text requires a real provider, not 'none'.", file=sys.stderr)
        raise SystemExit(2)
    translated, metadata = translate_receipt_text(
        raw_text,
        language=language,
        **translate_kwargs,
    )
    if not translated:
        print("ERROR: translation failed or returned empty output.", file=sys.stderr)
        raise SystemExit(1)
    _print_translation_result(
        translated,
        metadata,
        json_output=args.json,
        source_language=language,
    )


def _cmd_translate_receipt(args: argparse.Namespace, settings: dict) -> None:
    from intake.language import detect_receipt_locale
    from intake.ocr import extract_text
    from intake.translation import translate_receipt_artifact

    receipt_path = Path(args.path).expanduser()
    raw_text = extract_text(receipt_path)
    locale_hint = detect_receipt_locale(raw_text)
    language = args.language or locale_hint.language or "und"
    translate_kwargs = _translation_command_kwargs(args, settings)
    if translate_kwargs["provider"] == "none":
        print("ERROR: translate receipt requires a real provider, not 'none'.", file=sys.stderr)
        raise SystemExit(2)
    translated, metadata = translate_receipt_artifact(
        receipt_path,
        raw_text=raw_text,
        language=language,
        **translate_kwargs,
    )
    if not translated:
        print("ERROR: translation failed or returned empty output.", file=sys.stderr)
        raise SystemExit(1)
    _print_translation_result(
        translated,
        metadata,
        json_output=args.json,
        source_language=language,
    )


def _cmd_translate_backfill(args: argparse.Namespace, settings: dict) -> None:
    from dataclasses import replace

    from intake.ai import extract_with_openai, merge_ai_result
    from intake.classify import load_merchant_aliases
    from intake.db import init_db, update_receipt_fields
    from intake.language import detect_receipt_locale
    from intake.merchant import consolidate_merchant
    from intake.ocr import extract_text
    from intake.parse import parse_receipt
    from intake.translation import translate_receipt_artifact, translate_receipt_text

    receipt_root = None
    if args.receipt_dir or settings.get("receipt_dir"):
        receipt_root = _require_receipt_dir(settings, args.receipt_dir)

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    row_cursor = conn.execute("""
        SELECT filename, scan_date, merchant, total, category, receipt_dir, raw_text,
               currency, language, translated_text, processed_by, processed_at,
               purchaser, card_last4, items_json, certifications_json, staff_json
        FROM receipts
        ORDER BY scan_date DESC, processed_at DESC, filename DESC
        """)
    rows = [dict(row) for row in row_cursor.fetchall()]

    if args.filename:
        wanted = {name for name in args.filename}
        rows = [row for row in rows if row["filename"] in wanted]
    else:
        candidate_settings = dict(settings)
        candidate_settings["translation_provider"] = _resolved_translation_provider(
            settings, args.provider
        )
        rows = [
            row
            for row in rows
            if args.force or _stored_receipt_needs_refresh({}, row, candidate_settings)
        ]

    if args.limit is not None:
        rows = rows[: args.limit]

    if not rows:
        print("No translation backfill candidates found.")
        conn.close()
        return

    merchant_aliases = load_merchant_aliases()
    translate_kwargs = _translation_command_kwargs(args, settings)
    provider = translate_kwargs["provider"]

    updated = skipped = failed = 0
    pf_events: list[dict] = []

    for row in rows:
        receipt_path = None
        receipt_dir_rel = str(row.get("receipt_dir") or "")
        if (
            receipt_root is not None
            and receipt_dir_rel
            and not receipt_dir_rel.startswith("email/")
        ):
            candidate = receipt_root / receipt_dir_rel
            if candidate.exists():
                receipt_path = candidate

        try:
            raw_text = str(row.get("raw_text") or "")
            note_parts: list[str] = []
            if raw_text:
                note_parts.append("stored OCR")
            elif receipt_path is not None:
                raw_text = extract_text(receipt_path)
                if raw_text:
                    note_parts.append("fresh OCR")

            locale_hint = detect_receipt_locale(raw_text)
            candidate_language = str(row.get("language") or "und").strip().lower() or "und"
            candidate_currency = str(row.get("currency") or "").strip().upper()
            translated_text = str(row.get("translated_text") or "").strip() or None

            receipt = parse_receipt(row["filename"], raw_text, pdf_path=receipt_path)
            receipt = replace(
                receipt,
                merchant=consolidate_merchant(receipt.merchant, merchant_aliases),
            )

            if (
                provider == "openai"
                and receipt_path is not None
                and translate_kwargs["openai_api_key"]
            ):
                ai_data = extract_with_openai(
                    receipt_path,
                    raw_text,
                    translate_kwargs["openai_api_key"],
                    translate_kwargs["model"],
                )
                receipt = merge_ai_result(receipt, ai_data)
                receipt = replace(
                    receipt,
                    merchant=consolidate_merchant(receipt.merchant, merchant_aliases),
                )
                note_parts.append(f"{translate_kwargs['model']} vision extract")

            if receipt.language not in {"", "und"}:
                candidate_language = receipt.language
            elif locale_hint.language not in {"", "und"}:
                candidate_language = locale_hint.language

            if receipt.currency:
                candidate_currency = receipt.currency
            elif locale_hint.currency:
                candidate_currency = locale_hint.currency

            if provider != "none" and (args.force or not translated_text):
                if receipt_path is not None:
                    translated_text, _metadata = translate_receipt_artifact(
                        receipt_path,
                        raw_text=raw_text,
                        language=candidate_language,
                        **translate_kwargs,
                    )
                elif raw_text:
                    translated_text, _metadata = translate_receipt_text(
                        raw_text,
                        language=candidate_language,
                        **translate_kwargs,
                    )
                if translated_text:
                    note_parts.append(f"{provider} translation")

            updates: dict[str, object | None] = {}
            current_language = str(row.get("language") or "und").strip().lower() or "und"
            current_currency = str(row.get("currency") or "").strip().upper()
            current_translation = str(row.get("translated_text") or "").strip() or None
            current_merchant = str(row.get("merchant") or "").strip()

            if candidate_language and candidate_language != current_language:
                updates["language"] = candidate_language
            if candidate_currency and candidate_currency != current_currency:
                updates["currency"] = candidate_currency
            if translated_text and (args.force or not current_translation):
                updates["translated_text"] = translated_text
            elif args.force and candidate_language == "en" and current_translation:
                updates["translated_text"] = None
            if not current_merchant and receipt.merchant:
                updates["merchant"] = consolidate_merchant(receipt.merchant, merchant_aliases)
            if row.get("total") is None and receipt.total is not None:
                updates["total"] = receipt.total

            if not updates:
                skipped += 1
                if args.dry_run:
                    print(f"  [dry-run] {row['filename']}: no changes")
                continue

            if args.dry_run:
                labels = ", ".join(f"{key}={updates[key]!r}" for key in sorted(updates))
                print(f"  [dry-run] {row['filename']}: {labels}")
                continue

            note = (
                "translation/locale backfill via " + " + ".join(note_parts)
                if note_parts
                else "translation/locale backfill"
            )
            updated_row, changes = update_receipt_fields(
                conn,
                row["filename"],
                updates,
                source="translate-backfill",
                note=note,
            )
            if not changes:
                skipped += 1
                continue

            if receipt_root is not None:
                _sync_receipt_sidecar(receipt_root, updated_row)
            updated += 1
            pf_events.append(_receipt_event_from_row(updated_row, tier="translate-backfill"))
            print(f"  Translated {row['filename']}: {', '.join(sorted(changes))}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR translating {row['filename']}: {exc}", file=sys.stderr)
            failed += 1

    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="translate")
    print(
        f"\nTranslation backfill complete: {updated} updated, {skipped} skipped, {failed} error(s)."
    )


def _skip_sidecar(sc: dict, settings: dict, pdf_path: Path | None = None) -> bool:
    """Return True if a sidecar indicates the receipt is already up-to-date.

    Uses tier-aware comparison so a receipt processed at the low-fidelity
    model level is only re-queued when a better *low* model is configured,
    and similarly for high-fidelity.  This prevents low-tier receipts from
    being endlessly re-queued just because a high model is also configured.

    Exception: a previously ``ok``-tier file whose filename matches the
    filename escalation patterns is re-queued for high-fidelity extraction.
    """
    from intake.extract import (
        DEFAULT_FILENAME_ESCALATION_PATTERNS,
        OCR_MODEL,
        _compile_patterns,
        _filename_escalates,
        model_rank,
    )
    from intake.translation import needs_translation, translation_enabled

    tier = sc.get("tier", "ok")
    sidecar_model = sc.get("processed_by", OCR_MODEL)
    if translation_enabled(settings.get("translation_provider")) and needs_translation(
        language=sc.get("language"),
        translated_text=sc.get("translated_text"),
        raw_text="present" if sc.get("language") else None,
    ):
        return False
    if tier == "ok":
        # Re-queue if filename now matches escalation and we have an AI key
        if pdf_path and settings.get("openai_api_key"):
            fname_patterns = _compile_patterns(DEFAULT_FILENAME_ESCALATION_PATTERNS)
            if _filename_escalates(pdf_path.name, fname_patterns):
                return model_rank(sidecar_model) >= model_rank(_high_model(settings))
        return True
    if tier == "low":
        return model_rank(sidecar_model) >= model_rank(_low_model(settings))
    if tier == "mid":
        return model_rank(sidecar_model) >= model_rank(_mid_model(settings))
    if tier == "high":
        return model_rank(sidecar_model) >= model_rank(_high_model(settings))
    return False


def _is_unreadable_receipt_image(path: Path) -> bool:
    """Return True when *path* is an image receipt that Pillow cannot decode.

    Image.open() only reads the file header and succeeds even for truncated
    images (e.g. incomplete Snowbridge uploads). img.load() forces a full pixel
    decode and raises for truncated files.
    """
    from intake import sandbox
    from intake.media import HEIC_RECEIPT_SUFFIXES, heic_decodable, is_image_receipt

    if not is_image_receipt(path):
        return False
    if path.suffix.lower() in HEIC_RECEIPT_SUFFIXES and not heic_decodable():
        # Unsupported on this machine is not the same as corrupt: no alert, and the file stays where it is.
        return False
    if sandbox.enabled():
        # Decoding an untrusted image is exactly what the sandbox is for: ask it, never decode here. An
        # unreachable sandbox does not make a file corrupt, so it is not reported as such (the cycle guard
        # in _process_inbox skips the whole cycle when the sandbox is down).
        try:
            return not sandbox.image_decodes(path)
        except sandbox.SandboxUnavailable:
            return False
        except sandbox.SandboxError:
            return True
    try:
        from PIL import Image

        if path.suffix.lower() in (".heic", ".heif"):
            from intake.ocr import register_heif

            register_heif()
        with Image.open(path) as img:
            img.load()
        return False
    except Exception:  # noqa: BLE001
        return True


def _cmd_process(args: argparse.Namespace, settings: dict) -> None:
    from intake.classify import load_merchant_aliases, load_rules
    from intake.db import init_db
    from intake.document_routing import route_inbox_document

    receipt_dir = _require_receipt_dir(settings, args.receipt_dir)
    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    _require_inbox(receipt_dir)

    receipt_files = _intake_receipt_files(receipt_dir)
    if not receipt_files:
        print("No files found in the inbox.")
        return

    from intake import inbox_watch

    watch = inbox_watch.AgeWatch()
    settle, broken_after = _inbox_waits(settings)
    receipt_files, waiting = inbox_watch.split_settled(receipt_files, watch, settle, broken_after)
    for p in waiting:
        print(f"  Waiting: {p.name} changed too recently; run again shortly.")

    corrupt_files = [
        p for p in receipt_files if p.stat().st_size == 0 or _is_unreadable_receipt_image(p)
    ]
    if corrupt_files:
        receipt_files = [p for p in receipt_files if p not in corrupt_files]
        for p in [p for p in corrupt_files if watch.quiet_seconds(p) < broken_after]:
            print(f"  Waiting: {p.name} is empty or unreadable, possibly still uploading.")
            corrupt_files.remove(p)
    if corrupt_files:
        names = [p.name for p in corrupt_files]
        for p in corrupt_files:
            reason = "zero-byte" if p.stat().st_size == 0 else "unreadable"
            print(f"  WARNING: skipping {reason} file (corrupt upload): {p.name}", file=sys.stderr)
        from intake.notify import send_corrupt_intake_notifications

        sent, errors = send_corrupt_intake_notifications(settings, names)
        for channel, error in errors.items():
            print(
                f"  [{channel}] WARNING: corrupt-file notification failed: {error}", file=sys.stderr
            )
        for channel, count in sent.items():
            print(f"  [{channel}] notified {count} recipient(s) about corrupt file(s)")
        if not receipt_files:
            print("No processable files remain after removing corrupt uploads.")
            return

    rules = load_rules()
    merchant_aliases = load_merchant_aliases()
    conn = init_db(db_path)
    pf_events: list[dict] = []
    reserved_paths: set[Path] = set()
    receipt_files, live_photo_messages = _collapse_intake_live_photo_duplicates(
        receipt_dir,
        conn,
        receipt_files,
        reserved_paths=reserved_paths,
    )
    for message in live_photo_messages:
        print(message)

    for pdf in receipt_files:
        print(f"  Processing: {pdf.name}")
        if args.dry_run:
            print("    [dry-run] skipping OCR and move")
            continue

        try:
            routed = route_inbox_document(
                pdf,
                settings=settings,
                receipt_dir=receipt_dir,
                conn=conn,
                rules=rules,
                merchant_aliases=merchant_aliases,
                reserved_paths=reserved_paths,
            )
            if routed.personal_finance_event is not None:
                pf_events.append(routed.personal_finance_event)
        except Exception as exc:  # noqa: BLE001
            print(f"    ERROR processing {pdf.name}: {exc}", file=sys.stderr)

    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="process")


def _cmd_report(args: argparse.Namespace, settings: dict) -> None:
    if getattr(args, "install_timer", False):
        _install_report_timer_units(on_calendar=args.on_calendar)
        return

    from intake.db import init_db
    from intake.report import generate_reports

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    output_dir = Path(args.output_dir or settings.get("reports_dir") or _DEFAULT_REPORTS_DIR)
    fmt = args.format or "both"
    report_links_cfg = settings.get("report_links", {})
    filebrowser_base_url = "https://files.snowbridge.internal"
    from intake.file_links import configured_filebrowser_receipt_root

    filebrowser_receipt_root = configured_filebrowser_receipt_root(settings)
    if isinstance(report_links_cfg, dict) and "filebrowser_base_url" in report_links_cfg:
        configured = str(report_links_cfg.get("filebrowser_base_url") or "").strip()
        filebrowser_base_url = configured or None

    conn = init_db(db_path)
    receipt_root = Path(settings["receipt_dir"]) if settings.get("receipt_dir") else None
    written = generate_reports(
        conn,
        output_dir,
        fmt=fmt,
        receipt_root=receipt_root,
        filebrowser_base_url=filebrowser_base_url,
        filebrowser_receipt_root=filebrowser_receipt_root,
    )
    conn.close()

    for p in written:
        print(f"  Report written: {p}")


def _web_host(settings: dict, args_value: str | None) -> str:
    web_cfg = settings.get("web", {})
    if args_value:
        return args_value
    if isinstance(web_cfg, dict) and web_cfg.get("host"):
        return str(web_cfg["host"])
    return "127.0.0.1"


def _web_port(settings: dict, args_value: int | None) -> int:
    web_cfg = settings.get("web", {})
    if args_value is not None:
        return int(args_value)
    if isinstance(web_cfg, dict) and web_cfg.get("port") is not None:
        return int(web_cfg["port"])
    return 5200


def _web_upload_dir(settings: dict) -> Path | None:
    """The intake folder the web page uploads into; None when unset or ``[web] uploads = false``."""
    web_cfg = settings.get("web", {})
    if isinstance(web_cfg, dict) and web_cfg.get("uploads") is False:
        return None
    return Path(settings["receipt_dir"]) if settings.get("receipt_dir") else None


def _cmd_serve(args: argparse.Namespace, settings: dict) -> None:
    """Serve the generated report directory over localhost HTTP."""
    if getattr(args, "install", False):
        _install_web_unit()
        return

    from intake.web import serve_reports

    output_dir = Path(args.output_dir or settings.get("reports_dir") or _DEFAULT_REPORTS_DIR)
    serve_reports(
        output_dir,
        host=_web_host(settings, getattr(args, "host", None)),
        port=_web_port(settings, getattr(args, "port", None)),
        mail_db=_mail_index_path(settings),
        mail_actions=_mail_actions(settings),
        upload_dir=_web_upload_dir(settings),
    )


def _cmd_backfill(args: argparse.Namespace, settings: dict) -> None:
    from datetime import date

    from intake.classify import load_merchant_aliases, load_rules
    from intake.db import get_receipt, init_db, update_receipt_fields, upsert_receipt
    from intake.extract import extract_receipt
    from intake.naming import allocate_canonical_path, infer_artifact_datetime
    from intake.personal_finance import build_receipt_event
    from intake.sidecar import read_sidecar, write_sidecar

    receipt_dir = _require_receipt_dir(settings, args.receipt_dir)
    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    rules = load_rules()
    merchant_aliases = load_merchant_aliases()
    extract_kwargs = _get_extract_kwargs(settings)

    all_pdfs = _tracked_receipt_files(receipt_dir)

    if not all_pdfs:
        print("No receipts found in category folders.")
        return

    # Open DB early so we can detect sidecared receipts that are absent from the DB.
    conn = init_db(db_path)
    db_rows_by_receipt_dir: dict[str, dict] = {}
    db_rows_by_filename: dict[str, dict] = {}
    for row in conn.execute("""
        SELECT filename, receipt_dir, raw_text, currency, language, translated_text
        FROM receipts
        """):
        decoded = dict(row)
        if decoded.get("receipt_dir"):
            db_rows_by_receipt_dir[str(decoded["receipt_dir"])] = decoded
        if decoded.get("filename"):
            db_rows_by_filename[str(decoded["filename"])] = decoded
    db_receipt_dirs = set(db_rows_by_receipt_dir)

    pending: list[Path] = []
    sidecar_only: list[Path] = []  # sidecar present + up-to-date, but not in DB
    skipped = 0
    for pdf in all_pdfs:
        sc = read_sidecar(pdf)
        rel = str(pdf.relative_to(receipt_dir))
        existing_row = db_rows_by_receipt_dir.get(rel) or db_rows_by_filename.get(pdf.name)
        if (
            sc is not None
            and _skip_sidecar(sc, settings, pdf_path=pdf)
            and not _stored_receipt_needs_refresh(sc, existing_row, settings)
        ):
            if rel not in db_receipt_dirs:
                sidecar_only.append(pdf)
            else:
                skipped += 1
            continue
        pending.append(pdf)

    print(
        f"Found {len(all_pdfs)} receipt(s); {skipped} up-to-date, "
        f"{len(sidecar_only)} sidecar-only (not in DB), {len(pending)} pending."
    )

    if not pending and not sidecar_only:
        print("Nothing to backfill.")
        return

    if args.dry_run:
        for pdf in sidecar_only:
            rel = pdf.relative_to(receipt_dir)
            sc = read_sidecar(pdf)
            print(f"  [dry-run] {rel}  (sidecar-only, would upsert from sidecar)")
        for pdf in pending:
            rel = pdf.relative_to(receipt_dir)
            sc = read_sidecar(pdf)
            prior_model = sc.get("processed_by", "none") if sc else "none"
            prior_tier = sc.get("tier", "—") if sc else "—"
            print(f"  [dry-run] {rel}  (prior: {prior_model}/{prior_tier})")
        return

    from intake.merchant import consolidate_merchant

    ok = failed = 0
    pf_events: list[dict] = []
    reserved_paths: set[Path] = set()

    # ── Sidecar-only: upsert from existing sidecar without re-OCR ────────────
    for pdf in sidecar_only:
        sc = read_sidecar(pdf)
        if sc is None:
            continue
        scan_date_raw = str(sc.get("scan_date") or "")
        scan_date = None
        try:
            scan_date = date.fromisoformat(scan_date_raw) if scan_date_raw else None
        except ValueError:
            scan_date = None
        canonical_pdf = allocate_canonical_path(
            pdf.parent,
            base_dt=infer_artifact_datetime(
                filename=pdf.name,
                path=pdf,
                default_date=scan_date,
            ),
            suffix=pdf.suffix or ".pdf",
            existing_path=pdf,
            reserved_paths=reserved_paths,
        )
        if canonical_pdf != pdf:
            _move_receipt_artifacts(
                receipt_dir,
                current_relpath=str(pdf.relative_to(receipt_dir)),
                new_relpath=str(canonical_pdf.relative_to(receipt_dir)),
            )
            pdf = canonical_pdf

        rel = pdf.relative_to(receipt_dir)

        # Guard: if this filename already maps to a *different* receipt_dir in the
        # DB, the file is a same-name copy of a different receipt.  Upserting would
        # silently overwrite the existing row — skip and warn instead.
        existing = conn.execute(
            "SELECT receipt_dir FROM receipts WHERE filename = ?", (pdf.name,)
        ).fetchone()
        if existing and existing["receipt_dir"] != str(rel):
            print(
                f"  SKIP (sidecar-only): {rel}  "
                f"— filename already tracked as {existing['receipt_dir']!r}"
            )
            continue

        print(f"  Upserting (sidecar-only): {rel}")
        merchant = consolidate_merchant(sc.get("merchant") or "", merchant_aliases)
        row = {
            "filename": pdf.name,
            "scan_date": sc.get("scan_date", ""),
            "merchant": merchant,
            "total": sc.get("total"),
            "category": sc.get("category", "/".join(rel.parts[:-1])),
            "receipt_dir": str(rel),
            "file_hash": _file_hash(pdf),
            "raw_text": None,
            "processed_by": sc.get("processed_by", "tesseract"),
            "purchaser": sc.get("purchaser"),
            "card_last4": sc.get("card_last4"),
            "currency": sc.get("currency", "USD"),
            "language": sc.get("language", "und"),
            "translated_text": sc.get("translated_text"),
            "items": sc.get("items"),
            "certifications": sc.get("certifications"),
            "staff": sc.get("staff"),
            "tax": sc.get("tax"),
            "cash_tendered": sc.get("cash_tendered"),
            "change_due": sc.get("change_due"),
            "street": sc.get("street"),
            "city": sc.get("city"),
            "region": sc.get("region"),
            "postal_code": sc.get("postal_code"),
            "country": sc.get("country"),
            "store_number": sc.get("store_number"),
            "tier": sc.get("tier", "ok"),
        }
        row = _backfill_row_purchaser_from_card(conn, row)
        try:
            upsert_receipt(conn, row)
            write_sidecar(pdf, {k: v for k, v in row.items() if k != "raw_text"})
            print(f"    -> merchant={merchant!r}, total={row['total']}")
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"    ERROR: {exc}", file=sys.stderr)
            failed += 1

    # ── Full re-extract pending receipts ─────────────────────────────────────

    for pdf in pending:
        rel = pdf.relative_to(receipt_dir)
        category = "/".join(rel.parts[:-1])
        original_filename = pdf.name
        print(f"  Backfilling: {rel}")
        try:
            existing_row = db_rows_by_receipt_dir.get(str(rel)) or db_rows_by_filename.get(pdf.name)
            receipt, model, tier = extract_receipt(
                pdf,
                raw_text=(existing_row or {}).get("raw_text") or None,
                **extract_kwargs,
                fuzzy_rules=rules,
                merchant_aliases=merchant_aliases,
            )
            receipt = _backfill_purchaser_from_card(conn, receipt)
            dest = _canonical_receipt_destination(
                pdf.parent,
                receipt,
                source_path=pdf,
                reserved_paths=reserved_paths,
            )
            renamed_pdf = dest != pdf
            if dest != pdf:
                _move_receipt_artifacts(
                    receipt_dir,
                    current_relpath=str(rel),
                    new_relpath=str(dest.relative_to(receipt_dir)),
                )
                pdf = dest
                rel = pdf.relative_to(receipt_dir)
                category = "/".join(rel.parts[:-1])

            row = _receipt_row_from_receipt(
                receipt,
                filename=pdf.name,
                category=category,
                receipt_dir=str(rel),
                file_hash=_file_hash(pdf),
                processed_by=model,
                tier=tier,
            )
            existing_old = get_receipt(conn, original_filename)
            if renamed_pdf and existing_old is not None:
                db_updates = {k: v for k, v in row.items() if k != "tier"}
                update_receipt_fields(
                    conn,
                    original_filename,
                    db_updates,
                    source="backfill-rename",
                    note="canonicalized filename during backfill",
                )
            else:
                upsert_receipt(conn, row)
            write_sidecar(pdf, {k: v for k, v in row.items() if k != "raw_text"})
            _write_receipt_debug_artifacts(pdf, receipt, processed_by=model, tier=tier)
            if getattr(args, "notify", False):
                _notify_processed_receipt(
                    settings,
                    receipt,
                    category=category,
                    receipt_dir=str(rel),
                    filename=pdf.name,
                    processed_by=model,
                )
            pf_events.append(
                build_receipt_event(
                    receipt,
                    category=category,
                    receipt_dir=str(rel),
                    filename=pdf.name,
                    processed_by=model,
                    tier=tier,
                )
            )
            print(
                f"    -> [{tier}] category={category!r}, merchant={receipt.merchant!r}, "
                f"total={receipt.total}, model={model}"
            )
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"    ERROR: {exc}", file=sys.stderr)
            failed += 1

    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="backfill")
    print(f"\nBackfill complete: {ok} ingested, {failed} error(s).")


def _cmd_itemize(args: argparse.Namespace, settings: dict) -> None:
    """Attempt an itemized breakdown for existing receipt rows."""
    from intake.classify import load_merchant_aliases, load_rules
    from intake.db import init_db, update_receipt_fields
    from intake.extract import extract_receipt
    from intake.parse import parse_receipt, receipt_items_to_dicts

    receipt_root = None
    if args.receipt_dir or settings.get("receipt_dir"):
        receipt_root = _require_receipt_dir(settings, args.receipt_dir)

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    row_cursor = conn.execute("""
            SELECT filename, scan_date, merchant, total, category, receipt_dir, raw_text,
                   items_json, processed_by, purchaser, card_last4, processed_at
            FROM receipts
            ORDER BY scan_date DESC, processed_at DESC, filename DESC
            """)
    rows = [dict(row) for row in row_cursor.fetchall()]
    if args.limit is not None:
        rows = rows[: args.limit]

    rules = load_rules()
    merchant_aliases = load_merchant_aliases()

    updated = skipped = failed = 0
    itemized = 0
    line_items = 0
    pf_events: list[dict] = []

    for row in rows:
        if row.get("items_json") is not None and not args.force:
            skipped += 1
            continue

        receipt_dir_rel = str(row.get("receipt_dir") or "")
        pdf = None
        if (
            receipt_root is not None
            and receipt_dir_rel
            and not receipt_dir_rel.startswith("email/")
        ):
            candidate = receipt_root / receipt_dir_rel
            if candidate.exists():
                pdf = candidate

        try:
            receipt = None
            processed_by = row.get("processed_by") or "tesseract"
            tier = "stored-ocr"
            note_parts: list[str] = []

            raw_text = row.get("raw_text") or ""
            if raw_text:
                receipt = parse_receipt(row["filename"], raw_text, pdf_path=pdf)
                note_parts.append("stored OCR")

            if pdf is not None and (args.force or receipt is None or not receipt.items):
                reextracted, processed_by, tier = extract_receipt(
                    pdf,
                    **_get_extract_kwargs(settings),
                    fuzzy_rules=rules,
                    merchant_aliases=merchant_aliases,
                )
                if receipt is None or reextracted.items or not raw_text:
                    receipt = reextracted
                note_parts.append("PDF re-extraction")

            items = receipt_items_to_dicts(receipt.items) if receipt is not None else []
            items_label = str(len(items))
            if items:
                preview = ", ".join(
                    item["description"] for item in items[:3] if item.get("description")
                )
                if len(items) > 3:
                    preview += ", ..."
                items_label = f"{len(items)} [{preview}]"

            if args.dry_run:
                print(f"  [dry-run] {row['filename']}: {items_label}")
                continue

            note = (
                "attempted itemized breakdown via " + " + ".join(note_parts)
                if note_parts
                else "attempted itemized breakdown with no OCR text or local PDF available"
            )
            updated_row, changes = update_receipt_fields(
                conn,
                row["filename"],
                {"items": items},
                source="itemize-backfill",
                note=note,
            )
            if not changes:
                skipped += 1
                continue

            if receipt_root is not None:
                _sync_receipt_sidecar(receipt_root, updated_row)
            if pdf is not None and receipt is not None:
                _write_receipt_debug_artifacts(
                    pdf,
                    receipt,
                    processed_by=processed_by,
                    tier=f"itemize-{tier}",
                )

            if updated_row.get("items"):
                itemized += 1
                line_items += len(updated_row["items"])
            pf_events.append(_receipt_event_from_row(updated_row, tier=f"itemize-{tier}"))
            updated += 1
            print(f"  Itemized {row['filename']}: {items_label}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR itemizing {row['filename']}: {exc}", file=sys.stderr)
            failed += 1

    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="itemize")
    print(
        f"\nItemization complete: {updated} updated, {skipped} skipped, {failed} error(s), "
        f"{itemized} with line items, {line_items} total line items."
    )


def _cmd_certify(args: argparse.Namespace, settings: dict) -> None:
    """Attempt structured certification extraction for existing receipt rows."""
    from intake.certification import receipt_certifications_to_dicts
    from intake.classify import load_merchant_aliases, load_rules
    from intake.db import init_db, update_receipt_fields
    from intake.extract import extract_receipt
    from intake.parse import parse_receipt

    receipt_root = None
    if args.receipt_dir or settings.get("receipt_dir"):
        receipt_root = _require_receipt_dir(settings, args.receipt_dir)

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    row_cursor = conn.execute("""
            SELECT filename, scan_date, merchant, total, category, receipt_dir, raw_text,
                   certifications_json, processed_by, purchaser, card_last4, processed_at
            FROM receipts
            ORDER BY scan_date DESC, processed_at DESC, filename DESC
            """)
    rows = [dict(row) for row in row_cursor.fetchall()]
    if args.limit is not None:
        rows = rows[: args.limit]

    rules = load_rules()
    merchant_aliases = load_merchant_aliases()

    updated = skipped = failed = 0
    certified = 0
    pf_events: list[dict] = []

    for row in rows:
        if row.get("certifications_json") is not None and not args.force:
            skipped += 1
            continue

        receipt_dir_rel = str(row.get("receipt_dir") or "")
        pdf = None
        if (
            receipt_root is not None
            and receipt_dir_rel
            and not receipt_dir_rel.startswith("email/")
        ):
            candidate = receipt_root / receipt_dir_rel
            if candidate.exists():
                pdf = candidate

        try:
            receipt = None
            processed_by = row.get("processed_by") or "tesseract"
            tier = "stored-ocr"
            note_parts: list[str] = []

            raw_text = row.get("raw_text") or ""
            if raw_text:
                receipt = parse_receipt(row["filename"], raw_text, pdf_path=pdf)
                note_parts.append("stored OCR")

            if pdf is not None and (receipt is None or (args.force and not receipt.certifications)):
                reextracted, processed_by, tier = extract_receipt(
                    pdf,
                    **_get_extract_kwargs(settings),
                    fuzzy_rules=rules,
                    merchant_aliases=merchant_aliases,
                )
                if receipt is None or reextracted.certifications or not raw_text:
                    receipt = reextracted
                note_parts.append("PDF re-extraction")

            certifications = (
                receipt_certifications_to_dicts(receipt.certifications)
                if receipt is not None
                else []
            )
            cert_labels = ", ".join(
                cert["label"] for cert in certifications if cert.get("label")
            ) or str(len(certifications))

            if args.dry_run:
                print(f"  [dry-run] {row['filename']}: {cert_labels}")
                continue

            note = (
                "attempted structured certification extraction via " + " + ".join(note_parts)
                if note_parts
                else "attempted structured certification extraction with no OCR text or local PDF available"
            )
            updated_row, changes = update_receipt_fields(
                conn,
                row["filename"],
                {"certifications": certifications},
                source="certify-backfill",
                note=note,
            )
            if not changes:
                skipped += 1
                continue

            if receipt_root is not None:
                _sync_receipt_sidecar(receipt_root, updated_row)
            if pdf is not None and receipt is not None:
                _write_receipt_debug_artifacts(
                    pdf,
                    receipt,
                    processed_by=processed_by,
                    tier=f"certify-{tier}",
                )

            if updated_row.get("certifications"):
                certified += 1
            pf_events.append(_receipt_event_from_row(updated_row, tier=f"certify-{tier}"))
            updated += 1
            print(f"  Certified {row['filename']}: {cert_labels}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR certifying {row['filename']}: {exc}", file=sys.stderr)
            failed += 1

    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="certify")
    print(
        f"\nCertification backfill complete: {updated} updated, {skipped} skipped, "
        f"{failed} error(s), {certified} with certifications."
    )


def _cmd_staff(args: argparse.Namespace, settings: dict) -> None:
    """Attempt staff/server/cashier extraction for existing receipt rows."""
    from intake.db import infer_purchaser_from_card_last4, init_db, update_receipt_fields
    from intake.sidecar import ocr_debug_path
    from intake.staff import extract_staff, receipt_staff_to_dicts

    receipt_root = None
    if args.receipt_dir or settings.get("receipt_dir"):
        receipt_root = _require_receipt_dir(settings, args.receipt_dir)

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    row_cursor = conn.execute("""
            SELECT filename, scan_date, merchant, total, category, receipt_dir, raw_text,
                   staff_json, processed_by, purchaser, card_last4, processed_at
            FROM receipts
            ORDER BY scan_date DESC, processed_at DESC, filename DESC
            """)
    rows = [dict(row) for row in row_cursor.fetchall()]
    if args.limit is not None:
        rows = rows[: args.limit]

    updated = skipped = failed = 0
    with_staff = 0
    purchaser_fixes = 0
    pf_events: list[dict] = []

    for row in rows:
        if row.get("staff_json") is not None and not args.force:
            skipped += 1
            continue

        receipt_dir_rel = str(row.get("receipt_dir") or "")
        receipt_path = None
        if (
            receipt_root is not None
            and receipt_dir_rel
            and not receipt_dir_rel.startswith("email/")
        ):
            candidate = receipt_root / receipt_dir_rel
            if candidate.exists():
                receipt_path = candidate

        try:
            raw_text = row.get("raw_text") or ""
            note_parts: list[str] = []
            if raw_text:
                note_parts.append("stored OCR")
            if not raw_text and receipt_path is not None:
                debug_path = ocr_debug_path(receipt_path)
                if debug_path.exists():
                    raw_text = debug_path.read_text(encoding="utf-8", errors="replace")
                    note_parts.append("OCR debug artifact")

            staff = receipt_staff_to_dicts(extract_staff(raw_text)) if raw_text else []
            labels = (
                ", ".join(f"{item['role']}: {item['name']}" for item in staff if item.get("name"))
                or "0"
            )

            updates: dict[str, object | None] = {"staff": staff}
            purchaser = str(row.get("purchaser") or "").strip().lower()
            staff_names = {str(item.get("name") or "").strip().lower() for item in staff}
            if purchaser and purchaser in staff_names:
                inferred = (
                    infer_purchaser_from_card_last4(
                        conn,
                        row.get("card_last4"),
                        exclude_filename=row["filename"],
                    )
                    if row.get("card_last4")
                    else None
                )
                updates["purchaser"] = inferred
                purchaser_fixes += 1

            if args.dry_run:
                extra = ""
                if "purchaser" in updates:
                    extra = f"; purchaser -> {updates['purchaser'] or 'cleared'}"
                print(f"  [dry-run] {row['filename']}: {labels}{extra}")
                continue

            note = (
                "attempted staff/service extraction via " + " + ".join(note_parts)
                if note_parts
                else "attempted staff/service extraction with no OCR text or debug artifact available"
            )
            updated_row, changes = update_receipt_fields(
                conn,
                row["filename"],
                updates,
                source="staff-backfill",
                note=note,
            )
            if not changes:
                skipped += 1
                continue

            if receipt_root is not None:
                _sync_receipt_sidecar(receipt_root, updated_row)
            if updated_row.get("staff"):
                with_staff += 1
            pf_events.append(_receipt_event_from_row(updated_row, tier="staff-backfill"))
            updated += 1
            print(f"  Staff {row['filename']}: {labels}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR extracting staff for {row['filename']}: {exc}", file=sys.stderr)
            failed += 1

    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="staff")
    print(
        f"\nStaff extraction complete: {updated} updated, {skipped} skipped, "
        f"{failed} error(s), {with_staff} with staff, {purchaser_fixes} purchaser fix(es)."
    )


def _cmd_normalize_purchasers(args: argparse.Namespace, settings: dict) -> None:
    """Normalize existing purchaser aliases through the audited update path."""
    from intake.db import init_db, update_receipt_fields
    from intake.purchaser import normalize_purchaser

    receipt_root = None
    if args.receipt_dir or settings.get("receipt_dir"):
        receipt_root = _require_receipt_dir(settings, args.receipt_dir)

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    purchaser_rows = conn.execute("""
            SELECT filename, purchaser
            FROM receipts
            WHERE purchaser IS NOT NULL AND TRIM(purchaser) != ''
            ORDER BY filename
            """).fetchall()
    rows = [dict(row) for row in purchaser_rows]

    updated = skipped = 0
    for row in rows:
        normalized = normalize_purchaser(row.get("purchaser"))
        if normalized == row.get("purchaser"):
            skipped += 1
            continue
        if args.dry_run:
            print(f"  [dry-run] {row['filename']}: {row['purchaser']!r} -> {normalized!r}")
            continue
        updated_row, changes = update_receipt_fields(
            conn,
            row["filename"],
            {"purchaser": normalized},
            source="purchaser-normalize",
            note="normalized purchaser alias",
        )
        if not changes:
            skipped += 1
            continue
        if receipt_root is not None:
            _sync_receipt_sidecar(receipt_root, updated_row)
        updated += 1
        print(f"  Purchaser {row['filename']}: {row['purchaser']!r} -> {normalized!r}")

    conn.close()
    if args.dry_run:
        print(f"\nPurchaser normalization dry-run complete: {len(rows) - skipped} change(s).")
    else:
        print(f"\nPurchaser normalization complete: {updated} updated, {skipped} skipped.")


# Keywords in merchant names that suggest product docs rather than receipts
_EXHAUST_MERCHANT_KEYWORDS = frozenset(
    [
        "product brief",
        "manual",
        "user guide",
        "datasheet",
        "specification",
        "quick start",
        "installation guide",
    ]
)
# Filename stem substrings that indicate product docs
_EXHAUST_FILENAME_KEYWORDS = frozenset(["manual", "datasheet", "spec", "guide", "brief", "readme"])


def _is_exhaust_candidate(pdf: Path, sidecar: dict | None) -> bool:
    """Return True if the PDF looks like a product doc rather than a receipt."""
    stem = pdf.stem.lower()
    if any(kw in stem for kw in _EXHAUST_FILENAME_KEYWORDS):
        return True
    if sidecar:
        merchant = (sidecar.get("merchant") or "").lower()
        if any(kw in merchant for kw in _EXHAUST_MERCHANT_KEYWORDS):
            return True
        # No total and merchant name looks non-transactional
        if sidecar.get("total") in (None, 0.0) and any(
            kw in merchant for kw in ("brief", "manual", "guide", "spec")
        ):
            return True
    return False


def _cmd_exhaust(args: argparse.Namespace, settings: dict) -> None:
    """Move product docs / non-receipt PDFs to the exhaust folder."""
    from intake.db import init_db
    from intake.sidecar import read_sidecar

    receipt_dir = _require_receipt_dir(settings, args.receipt_dir)
    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    exhaust_dir = receipt_dir / "exhaust"

    from intake.inbox_paths import UNFILED_DIRNAMES

    all_pdfs = [
        pdf
        for pdf in sorted(receipt_dir.rglob("*.pdf"))
        if pdf.relative_to(receipt_dir).parts[0] not in UNFILED_DIRNAMES
        and len(pdf.relative_to(receipt_dir).parts) >= 2
    ]

    candidates = [
        (pdf, read_sidecar(pdf))
        for pdf in all_pdfs
        if _is_exhaust_candidate(pdf, read_sidecar(pdf))
    ]

    if not candidates:
        print("No exhaust candidates found.")
        return

    print(f"Found {len(candidates)} exhaust candidate(s):")
    for pdf, sc in candidates:
        merchant = sc.get("merchant", "?") if sc else "?"
        total = sc.get("total", "?") if sc else "?"
        print(f"  {pdf.relative_to(receipt_dir)}  (merchant={merchant!r}, total={total})")

    if args.dry_run:
        return

    conn = init_db(db_path)
    moved = 0
    for pdf, _sc in candidates:
        rel = pdf.relative_to(receipt_dir)
        dest = exhaust_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        pdf.rename(dest)
        sc_src = pdf.with_suffix(".intake.json")
        if sc_src.exists():
            sc_src.rename(dest.with_suffix(".intake.json"))
        # Remove from DB — exhausted items are not receipts
        conn.execute("DELETE FROM receipts WHERE filename = ?", (pdf.name,))
        conn.commit()
        print(f"  moved → exhaust/{rel}  (removed from DB)")
        moved += 1

    conn.close()
    print(f"\nExhaust complete: {moved} file(s) moved.")


def _cmd_review(args: argparse.Namespace, settings: dict) -> None:
    """Print flagged receipts to the terminal and optionally write a Markdown file."""
    import textwrap

    from intake.db import init_db, query_flagged

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    include_suppressed = getattr(args, "show_suppressed", False)
    conn = init_db(db_path)
    flagged = query_flagged(conn, include_suppressed=include_suppressed)
    conn.close()

    if not flagged:
        msg = "No suspicious records found"
        msg += (
            " (suppressed records hidden — use --show-suppressed to see all)."
            if not include_suppressed
            else "."
        )
        print(msg)
        return

    # ── terminal summary ──────────────────────────────────────────────────────
    reason_width = max(42, *(len(row.get("review_reason_summary") or "") for row in flagged))
    col_w = {"#": 4, "file": 36, "merchant": 24, "total": 9, "model": 12, "reasons": reason_width}
    header = (
        f"{'#':<{col_w['#']}} "
        f"{'file':<{col_w['file']}} "
        f"{'merchant':<{col_w['merchant']}} "
        f"{'total':>{col_w['total']}} "
        f"{'model':<{col_w['model']}} "
        f"{'reasons':<{col_w['reasons']}}"
    )
    sep = "-" * len(header)

    print(f"\nFlagged receipts: {len(flagged)}")
    print(sep)
    print(header)
    print(sep)

    for i, row in enumerate(flagged, 1):
        merchant = (row["merchant"] or "—")[: col_w["merchant"]]
        filename = row["filename"][: col_w["file"]]
        total = f"{row['total']:.2f}" if row["total"] is not None else "—"
        model = (row["processed_by"] or "tesseract")[: col_w["model"]]
        reasons = row.get("review_reason_summary") or ""
        print(
            f"{i:<{col_w['#']}} "
            f"{filename:<{col_w['file']}} "
            f"{merchant:<{col_w['merchant']}} "
            f"{total:>{col_w['total']}} "
            f"{model:<{col_w['model']}} "
            f"{reasons:<{col_w['reasons']}}"
        )

    print(sep)
    print(
        "\nFlag reasons: missing/placeholder merchant · merchant_contains_email · "
        "short_merchant · missing/zero total · total_over_250/500/750/1000 · "
        "email_reply_request · "
        "recent new_merchant/new_card_last4/new_merchant_card_pair · "
        "amount_outlier_for_merchant"
    )

    # ── Markdown export ───────────────────────────────────────────────────────
    output_dir = Path(args.output_dir or settings.get("reports_dir") or _DEFAULT_REPORTS_DIR)
    output_dir.mkdir(parents=True, exist_ok=True)
    md_path = output_dir / "review.md"

    lines = [
        "# Intake Review — Flagged Receipts",
        "",
        f"**{len(flagged)} record(s)** flagged for manual review.",
        "Apply fixes with `intake correct FILENAME ...`, which patches the DB + sidecar and records an audit event.",
        "",
        "| # | file | receipt_dir | merchant | total | model | reasons | correction |",
        "|---|------|-------------|----------|-------|-------|---------|------------|",
    ]
    for i, row in enumerate(flagged, 1):
        merchant = (row["merchant"] or "—").replace("|", "\\|")
        filename = row["filename"].replace("|", "\\|")
        receipt_dir = (row["receipt_dir"] or "").replace("|", "\\|")
        total = f"{row['total']:.2f}" if row["total"] is not None else "—"
        model = row["processed_by"] or "tesseract"
        reasons = (row.get("review_reason_summary") or "—").replace("|", "\\|")
        lines.append(
            f"| {i} | `{filename}` | `{receipt_dir}` | {merchant} | {total} | {model} | {reasons} |  |"
        )

    lines += [
        "",
        "## Notes",
        "",
        textwrap.dedent("""\
            - To force re-extraction with GPT: delete the `.intake.json` sidecar
              next to the PDF and run `intake backfill`.
            - To move a non-receipt to exhaust: `intake exhaust` (auto-detects) or
              move manually then re-run `intake backfill`.
            - To correct a merchant name directly:
              `intake correct 20260409_1707.pdf --merchant kroger --note "manual fix"`
            - Total guard flags (`total_over_250`, `total_over_500`, `total_over_750`,
              `total_over_1000`) are explicit parser-review thresholds. They do not
              auto-rewrite totals; they force human eyes on expensive receipts.
            - `email_reply_request (...)` means intake recorded a reply email note or
              request for that receipt. Inspect it with `intake history FILENAME`.
            - Novelty and amount-outlier flags are only applied to recent receipts
              that already have a plausible merchant and total, so `intake review`
              stays operational instead of flooding on old or obviously broken rows.
            """),
    ]

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nReview file written → {md_path}")


def _cmd_suppress(args: argparse.Namespace, settings: dict) -> None:
    """Mark flagged receipts as reviewed so they no longer appear in 'intake review'."""
    from intake.db import init_db, query_flagged, suppress_receipts, unsuppress_receipts

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)

    if args.unsuppress:
        if args.filenames:
            n = unsuppress_receipts(conn, args.filenames)
            print(f"Unsuppressed {n} record(s).")
        else:
            print("ERROR: --unsuppress requires at least one filename.", file=sys.stderr)
            sys.exit(1)
        conn.close()
        return

    if args.all:
        # Suppress everything currently flagged
        flagged = query_flagged(conn, include_suppressed=False)
        if not flagged:
            print("Nothing to suppress — no unsuppressed flagged records.")
            conn.close()
            return
        filenames = [r["filename"] for r in flagged]
        n = suppress_receipts(conn, filenames)
        print(f"Suppressed {n} record(s):")
        for f in filenames:
            print(f"  {f}")
    elif args.filenames:
        n = suppress_receipts(conn, args.filenames)
        print(f"Suppressed {n} record(s).")
    else:
        print("ERROR: provide filename(s) or --all.", file=sys.stderr)
        sys.exit(1)

    conn.close()


def _cmd_amounts(args: argparse.Namespace, settings: dict) -> None:
    """Read tax, cash and change from stored receipt text and fix totals that took a cash figure."""
    from intake.amounts import cash_amounts, cash_mismatch, reconcile_total, tax_amount
    from intake.db import get_receipt, init_db, query_receipt_updates, update_receipt_fields

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    receipt_root = _require_receipt_dir(settings, args.receipt_dir) if args.apply else None
    conn = init_db(db_path)
    filled = fixed = 0
    mismatched: list[str] = []
    names = [r[0] for r in conn.execute("SELECT filename FROM receipts ORDER BY filename")]
    for name in names:
        row = get_receipt(conn, name)
        tendered, change = cash_amounts(row["raw_text"])
        found = {
            "tax": tax_amount(row["raw_text"], row["total"]),
            "cash_tendered": tendered,
            "change_due": change,
        }
        updates = {k: v for k, v in found.items() if v is not None and row[k] is None}
        total = row["total"]
        tendered = updates.get("cash_tendered", row["cash_tendered"])
        change = updates.get("change_due", row["change_due"])
        settled = reconcile_total(total, tendered, change)
        # A total someone typed in stands, whatever the text says.
        if settled != total and not any(
            "total" in event["changes"] and event["source"] != "amounts"
            for event in query_receipt_updates(conn, filename=name, limit=100)
        ):
            updates["total"] = total = settled
            fixed += 1
            print(f"  {name}  {row['merchant']}: total {row['total']} -> {settled}")
        if cash_mismatch(total, tendered, change):
            mismatched.append(
                f"  {name}  {row['merchant']}: total {total}, cash {tendered} - change {change}"
            )
        if not updates:
            continue
        filled += 1
        if args.apply:
            updated, _ = update_receipt_fields(
                conn, name, updates, source="amounts", note="read from receipt text"
            )
            _sync_receipt_sidecar(receipt_root, updated)
    conn.close()
    verb = "updated" if args.apply else "would update"
    print(f"{filled} receipt(s) {verb}, {fixed} total(s) corrected, of {len(names)}")
    if mismatched:
        print("Cash and total disagree (check with 'intake correct'):")
        print("\n".join(mismatched))
    if not args.apply:
        print("Plan only; run with --apply to save.")


def _cmd_locations(args: argparse.Namespace, settings: dict) -> None:
    """Read each scanned receipt's store address and number from its stored text."""
    from intake.db import get_receipt, init_db, query_receipt_updates, update_receipt_fields
    from intake.location import FIELDS, extract_location, has_location_source, settle_cities

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    receipt_root = _require_receipt_dir(settings, args.receipt_dir) if args.apply else None
    conn = init_db(db_path)
    names = [r[0] for r in conn.execute("SELECT filename FROM receipts ORDER BY filename")]
    rows = [get_receipt(conn, name) for name in names if has_location_source(name)]
    found = [
        # A location already stored counts towards the usual spelling of its city.
        (
            {k: row[k] for k in FIELDS}
            if any(row[k] for k in FIELDS)
            else extract_location(row["raw_text"])
        )
        for row in rows
    ]
    settle_cities(found)
    changed = 0
    for row, location in zip(rows, found, strict=True):
        if any(row[k] for k in FIELDS):
            continue
        updates = {k: v for k, v in location.items() if v}
        # What someone set or cleared by hand stands.
        if not updates or any(
            set(FIELDS) & set(event["changes"]) and event["source"] != "locations"
            for event in query_receipt_updates(conn, filename=row["filename"], limit=100)
        ):
            continue
        changed += 1
        print(f"  {row['filename']}  {row['merchant']}: {_location_text(updates)}")
        if args.apply:
            updated, _ = update_receipt_fields(
                conn, row["filename"], updates, source="locations", note="read from receipt text"
            )
            _sync_receipt_sidecar(receipt_root, updated)
    conn.close()
    verb = "updated" if args.apply else "would update"
    print(f"{changed} receipt(s) {verb}, of {len(rows)} scanned")
    if not args.apply:
        print("Plan only; run with --apply to save.")


def _location_text(location: dict) -> str:
    place = " ".join(filter(None, (location.get("region"), location.get("postal_code"))))
    text = ", ".join(filter(None, (location.get("street"), location.get("city"), place)))
    number = location.get("store_number")
    return f"{text} (store {number})".strip() if number else text


def _cmd_correct(args: argparse.Namespace, settings: dict) -> None:
    """Apply a manual correction, update the sidecar, and record an audit event."""
    from intake.certification import parse_manual_certification, receipt_certifications_to_dicts
    from intake.db import init_db, update_receipt_fields

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    receipt_root = _require_receipt_dir(settings, args.receipt_dir)

    updates: dict[str, object | None] = {}
    if args.merchant is not None:
        updates["merchant"] = args.merchant.strip().lower()
    if args.total is not None:
        updates["total"] = float(args.total)
    for name in ("tax", "cash_tendered", "change_due"):
        if getattr(args, name, None) is not None:
            updates[name] = float(getattr(args, name))
    for name in ("street", "city", "region", "postal_code", "country", "store_number"):
        value = getattr(args, name, None)
        if value is not None:
            updates[name] = value.strip() or None  # an empty value clears the field
    if args.category is not None:
        updates["category"] = args.category.strip().strip("/")
    if args.purchaser is not None:
        updates["purchaser"] = args.purchaser.strip() or None
    if args.clear_purchaser:
        updates["purchaser"] = None
    if args.card_last4 is not None:
        updates["card_last4"] = args.card_last4.strip() or None
    if args.clear_card_last4:
        updates["card_last4"] = None
    if args.certification:
        manual_certs = [parse_manual_certification(spec) for spec in args.certification]
        manual_certs = [cert for cert in manual_certs if cert is not None]
        updates["certifications"] = receipt_certifications_to_dicts(manual_certs)
    if args.clear_certifications:
        updates["certifications"] = []
    if getattr(args, "currency", None) is not None:
        updates["currency"] = args.currency.strip().upper()

    if not updates:
        print("ERROR: no changes requested. Pass at least one field to correct.", file=sys.stderr)
        sys.exit(1)

    conn = init_db(db_path)
    row = conn.execute(
        "SELECT * FROM receipts WHERE filename = ?",
        (args.filename,),
    ).fetchone()
    if row is None:
        print(f"ERROR: receipt not found in DB: {args.filename}", file=sys.stderr)
        conn.close()
        sys.exit(1)

    if "category" in updates:
        current_rel = row["receipt_dir"] or ""
        if current_rel.startswith("email/"):
            new_rel = _relocate_email_receipt_artifact(
                receipt_root,
                current_relpath=current_rel,
                new_category=str(updates["category"]),
                filename=args.filename,
                raw_text=row["raw_text"],
            )
        else:
            new_rel = _relocate_receipt_artifacts(
                receipt_root,
                current_relpath=current_rel,
                category=str(updates["category"]),
                filename=args.filename,
            )
        updates["receipt_dir"] = new_rel

    updated_row, changes = update_receipt_fields(
        conn,
        args.filename,
        updates,
        source="manual-correct",
        note=args.note,
    )
    conn.close()

    if not changes:
        sc_path = _sync_receipt_sidecar(receipt_root, updated_row)
        if sc_path is not None:
            print(f"No DB changes applied for {args.filename}; sidecar synced: {sc_path}")
        else:
            print(f"No changes applied for {args.filename}.")
        return

    sc_path = _sync_receipt_sidecar(receipt_root, updated_row)
    print(f"Updated {args.filename}:")
    for field, change in changes.items():
        if field == "processed_at":
            continue
        print(f"  {field}: {change['old']!r} -> {change['new']!r}")
    if args.note:
        print(f"  note: {args.note}")
    if sc_path is not None:
        print(f"  sidecar: {sc_path}")
    _trigger_personal_finance(
        settings,
        [_receipt_event_from_row(updated_row, tier="manual-correct")],
        trigger="correct",
        prefix="  ",
    )


def _cmd_history(args: argparse.Namespace, settings: dict) -> None:
    """Show recent audit events for a receipt."""
    from intake.db import init_db, query_receipt_updates

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    updates = query_receipt_updates(conn, filename=args.filename, limit=args.limit)
    conn.close()

    if not updates:
        print(f"No update history recorded for {args.filename}.")
        return

    for item in updates:
        print(f"{item['updated_at']}  {item['filename']}  [{item['source']}]")
        if item.get("note"):
            print(f"  note: {item['note']}")
        for field, change in item["changes"].items():
            print(f"  {field}: {change['old']!r} -> {change['new']!r}")


def _cmd_normalize_filenames(args: argparse.Namespace, settings: dict) -> None:
    """Rename tracked receipts to the canonical ``YYYYMMDD_HHMM.EXT`` format."""
    from intake.db import init_db, update_receipt_fields
    from intake.sidecar import SIDECAR_SUFFIX

    receipt_dir = _require_receipt_dir(settings, args.receipt_dir)
    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)
    rows = conn.execute("""
        SELECT filename, scan_date, receipt_dir, raw_text
        FROM receipts
        WHERE receipt_dir IS NOT NULL
          AND receipt_dir NOT LIKE 'email/%'
        ORDER BY receipt_dir
        """).fetchall()

    renamed = skipped = missing = 0
    reserved_paths: set[Path] = set()
    handled_sidecars: set[Path] = set()
    for row in rows:
        current_rel = row["receipt_dir"]
        if not current_rel:
            skipped += 1
            continue
        current_pdf = receipt_dir / current_rel
        handled_sidecars.add(current_pdf.with_suffix(SIDECAR_SUFFIX))
        if not current_pdf.exists():
            print(f"  MISSING: {current_rel}")
            missing += 1
            continue

        desired_pdf = _canonical_existing_receipt_path(
            current_pdf,
            scan_date=row["scan_date"],
            raw_text=row["raw_text"],
            reserved_paths=reserved_paths,
        )
        handled_sidecars.add(desired_pdf.with_suffix(SIDECAR_SUFFIX))
        if desired_pdf == current_pdf:
            skipped += 1
            continue

        desired_rel = str(desired_pdf.relative_to(receipt_dir))
        if args.dry_run:
            print(f"  [dry-run] {current_rel} -> {desired_rel}")
            renamed += 1
            continue

        _move_receipt_artifacts(
            receipt_dir,
            current_relpath=current_rel,
            new_relpath=desired_rel,
        )
        updated_row, _changes = update_receipt_fields(
            conn,
            row["filename"],
            {"filename": desired_pdf.name, "receipt_dir": desired_rel},
            source="normalize-filenames",
            note="normalized receipt filename to canonical timestamp format",
        )
        _sync_receipt_sidecar(receipt_dir, updated_row)
        print(f"  {current_rel} -> {desired_rel}")
        renamed += 1

    from intake.inbox_paths import UNFILED_DIRNAMES

    # Sweep orphaned sidecars that are not currently represented in the DB.
    for sc_path in sorted(receipt_dir.rglob(f"*{SIDECAR_SUFFIX}")):
        rel_sc = sc_path.relative_to(receipt_dir)
        if not rel_sc.parts or rel_sc.parts[0] in ("email", *UNFILED_DIRNAMES):
            continue
        if sc_path in handled_sidecars:
            continue

        try:
            payload = json.loads(sc_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            print(f"  WARNING: could not read orphan sidecar {rel_sc}", file=sys.stderr)
            continue

        current_pdf = sc_path.with_name(sc_path.name.removesuffix(SIDECAR_SUFFIX) + ".pdf")
        if not current_pdf.exists():
            print(f"  MISSING: {current_pdf.relative_to(receipt_dir)}")
            missing += 1
            continue

        desired_pdf = _canonical_existing_receipt_path(
            current_pdf,
            scan_date=str(payload.get("scan_date") or ""),
            raw_text=None,
            reserved_paths=reserved_paths,
        )
        if desired_pdf == current_pdf:
            skipped += 1
            continue

        current_rel = str(current_pdf.relative_to(receipt_dir))
        desired_rel = str(desired_pdf.relative_to(receipt_dir))
        if args.dry_run:
            print(f"  [dry-run] {current_rel} -> {desired_rel}")
            renamed += 1
            continue

        _move_receipt_artifacts(
            receipt_dir,
            current_relpath=current_rel,
            new_relpath=desired_rel,
        )
        payload["filename"] = desired_pdf.name
        payload["receipt_dir"] = desired_rel
        desired_sc = desired_pdf.with_suffix(SIDECAR_SUFFIX)
        desired_sc.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"  {current_rel} -> {desired_rel}")
        renamed += 1

    conn.close()
    suffix = " (dry-run)" if args.dry_run else ""
    print(
        f"\nFilename normalization: {renamed} rename(s), {skipped} already canonical, {missing} missing.{suffix}"
    )


def _cmd_audit(args: argparse.Namespace, settings: dict) -> None:
    receipt_dir = _require_receipt_dir(settings, args.receipt_dir)
    _require_inbox(receipt_dir)

    receipt_files = _intake_receipt_files(receipt_dir)
    if not receipt_files:
        print("The inbox is empty.")
        return

    print(f"Found {len(receipt_files)} file(s) in the inbox under {receipt_dir}:")
    for pdf in receipt_files:
        print(f"  {pdf.relative_to(receipt_dir)}")


def _parse_scan_datetime(pdf: Path):
    """Return a datetime from a YYYYMMDD_HHMM filename, or None."""
    import re
    from datetime import datetime

    m = re.match(r"(\d{8})_?(\d{4})?", pdf.stem)
    if m:
        try:
            return datetime.strptime(m.group(1) + (m.group(2) or "0000"), "%Y%m%d%H%M")
        except ValueError:
            pass
    return None


def _detect_merge_groups(receipt_dir: Path, window_minutes: int) -> list[list[Path]]:
    """Return groups of PDFs in the same folder whose scan times are within *window_minutes*."""
    from datetime import timedelta

    groups: list[list[Path]] = []

    from intake.inbox_paths import UNFILED_DIRNAMES

    for folder in sorted(p for p in receipt_dir.rglob("*") if p.is_dir()):
        if folder.relative_to(receipt_dir).parts[0] in UNFILED_DIRNAMES:
            continue
        pdfs = sorted(folder.glob("*.pdf"))
        if len(pdfs) < 2:
            continue

        timed = [(p, _parse_scan_datetime(p)) for p in pdfs]
        timed = [(p, t) for p, t in timed if t is not None]
        if len(timed) < 2:
            continue
        timed.sort(key=lambda x: x[1])

        current: list[Path] = [timed[0][0]]
        for pdf, dt in timed[1:]:
            prev_dt = _parse_scan_datetime(current[-1])
            if prev_dt and (dt - prev_dt) <= timedelta(minutes=window_minutes):
                current.append(pdf)
            else:
                if len(current) >= 2:
                    groups.append(current)
                current = [pdf]
        if len(current) >= 2:
            groups.append(current)

    return groups


def _cmd_merge(args: argparse.Namespace, settings: dict) -> None:
    from pypdf import PdfReader, PdfWriter

    from intake.classify import load_merchant_aliases, load_rules
    from intake.db import get_receipt, init_db, update_receipt_fields, upsert_receipt
    from intake.extract import extract_receipt
    from intake.sidecar import write_sidecar

    receipt_dir = _require_receipt_dir(settings, args.receipt_dir)
    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    window = int(args.window)

    groups = _detect_merge_groups(receipt_dir, window)
    if not groups:
        print("No multi-page groups detected.")
        return

    print(f"Found {len(groups)} merge group(s) (scan window: {window} min):")
    for i, group in enumerate(groups, 1):
        print(f"  Group {i}: {len(group)} page(s)")
        for pdf in group:
            print(f"    {pdf.relative_to(receipt_dir)}")

    if args.dry_run:
        return

    rules = load_rules()
    merchant_aliases = load_merchant_aliases()
    extract_kwargs = _get_extract_kwargs(settings)
    conn = init_db(db_path)
    ok = failed = 0
    reserved_paths: set[Path] = set()

    for group in groups:
        primary = group[0]
        secondaries = group[1:]
        rel = primary.relative_to(receipt_dir)
        category = "/".join(rel.parts[:-1])
        original_filename = primary.name
        print(f"\n  Merging {len(group)} pages → {rel}")
        try:
            # Merge all PDF pages into primary
            writer = PdfWriter()
            for pdf in group:
                for page in PdfReader(str(pdf)).pages:
                    writer.add_page(page)
            with open(primary, "wb") as f:
                writer.write(f)

            # Remove secondary files and their sidecars
            for sec in secondaries:
                sc_path = sec.with_suffix(".intake.json")
                if sc_path.exists():
                    sc_path.unlink()
                sec.unlink()
                print(f"    removed {sec.name}")

            # Re-extract merged PDF
            receipt, model, tier = extract_receipt(
                primary, **extract_kwargs, fuzzy_rules=rules, merchant_aliases=merchant_aliases
            )
            receipt = _backfill_purchaser_from_card(conn, receipt)
            dest = _canonical_receipt_destination(
                primary.parent,
                receipt,
                source_path=primary,
                reserved_paths=reserved_paths,
            )
            renamed_primary = dest != primary
            if dest != primary:
                _move_receipt_artifacts(
                    receipt_dir,
                    current_relpath=str(rel),
                    new_relpath=str(dest.relative_to(receipt_dir)),
                )
                primary = dest
                rel = primary.relative_to(receipt_dir)
                category = "/".join(rel.parts[:-1])
            row = _receipt_row_from_receipt(
                receipt,
                filename=primary.name,
                category=category,
                receipt_dir=str(rel),
                file_hash=_file_hash(primary),
                processed_by=model,
                tier=tier,
            )
            existing_old = get_receipt(conn, original_filename)
            if renamed_primary and existing_old is not None:
                db_updates = {k: v for k, v in row.items() if k != "tier"}
                update_receipt_fields(
                    conn,
                    original_filename,
                    db_updates,
                    source="merge-rename",
                    note="canonicalized filename during multi-page merge",
                )
            else:
                upsert_receipt(conn, row)
            write_sidecar(primary, {k: v for k, v in row.items() if k != "raw_text"})
            _write_receipt_debug_artifacts(primary, receipt, processed_by=model, tier=tier)
            print(f"    -> merchant={receipt.merchant!r}, total={receipt.total}, model={model}")
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"    ERROR: {exc}", file=sys.stderr)
            failed += 1

    conn.close()
    print(f"\nMerge complete: {ok} group(s) merged, {failed} error(s).")


def _cmd_email(args: argparse.Namespace, settings: dict) -> None:
    from intake.db import init_db, query_email_stats
    from intake.email import fetch_receipts, run_daemon

    db_path = Path(getattr(args, "db", None) or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)

    email_cfg = settings.setdefault("email", {})

    if args.email_command == "fetch":
        if hasattr(args, "since_days") and args.since_days is not None:
            email_cfg["since_days"] = args.since_days
        dry = getattr(args, "dry_run", False)
        print(f"Fetching receipt emails{'(dry run)' if dry else ''}…")
        result = fetch_receipts(settings, conn, dry_run=dry, verbose=True)
        print(
            f"\nFetch complete: {result.attachments_saved} PDF attachment(s) saved, "
            f"{result.html_processed} inline receipt(s) processed, "
            f"{result.skipped} skipped, {result.errors} error(s)."
        )
        if result.saved_files:
            print("Saved files:")
            for f in result.saved_files:
                print(f"  {f}")
            print("\nRun 'intake process' to OCR and classify the new attachments.")

    elif args.email_command == "daemon":
        if hasattr(args, "interval") and args.interval is not None:
            email_cfg["poll_interval_seconds"] = args.interval
        run_daemon(settings, conn, verbose=True)

    elif args.email_command == "status":
        stats = query_email_stats(conn)
        print(f"Email receipts processed : {stats['total_processed']}")
        print(f"Last run                 : {stats['last_run'] or 'never'}")
        if stats["by_status"]:
            print("By status:")
            for status_val, count in stats["by_status"].items():
                print(f"  {status_val:<20} {count}")

    elif args.email_command == "prune-nonreceipts":
        _cmd_email_prune_nonreceipts(args, settings, conn)

    elif args.email_command in {"triage", "sweep"}:
        _cmd_email_triage(args, settings, conn)

    conn.close()


def _cmd_email_triage(args: argparse.Namespace, settings: dict, conn) -> None:
    """Preview or run header-only triage of Inbox mail that receipt discovery never examines."""
    from intake.email import (
        _load_shock_relay,  # noqa: PLC0415
        _triage_state_path,  # noqa: PLC0415
    )
    from intake.inbox_triage import run_triage  # noqa: PLC0415

    path = settings.get("email", {}).get("shock_relay_config", "")
    if not path:
        raise SystemExit("Set [email] shock_relay_config in config/settings.toml")
    sr = _load_shock_relay(path)
    config = sr.load_config(path)
    sr.validate_imap(config)
    sweep = args.email_command == "sweep"
    if sweep and args.older_than_days < 1:
        raise SystemExit("--older-than-days must be at least 1")
    dry = not args.apply if sweep else bool(args.dry_run)
    result = run_triage(
        sr,
        config,
        settings,
        conn,
        dry_run=dry,
        verbose=True,
        since_days=None if sweep else args.since_days,
        state_path=_triage_state_path(settings),
        older_than_days=args.older_than_days if sweep else None,
        limit=args.limit if sweep else None,
    )
    verb = "would file" if dry else "filed"
    moved = sum(n for kind, n in result.by_kind.items() if kind != "keep")
    print(
        f"\nTriage {'(dry run) ' if dry else ''}examined {result.examined}: "
        f"{moved if dry else result.moved} {verb}, {result.by_kind.get('keep', 0)} kept "
        f"in the Inbox. {dict(result.by_kind)}"
    )
    if sweep and dry:
        print("Plan only; run with --apply to file these.")


def _cmd_ocr(args: argparse.Namespace, settings: dict) -> None:
    """Embed and search the OCR text already stored in the receipts database (local model)."""
    from intake import mailindex, semantic, semantic_all, semantic_ocr  # noqa: PLC0415
    from intake.db import init_db  # noqa: PLC0415

    conn = init_db(Path(settings.get("db_path") or _DEFAULT_DB))
    try:
        cfg = semantic.config_from(settings, _mail_index_path(settings))
        if args.ocr_command == "embed":
            index = mailindex.connect(_mail_index_path(settings))
            try:
                retired = mailindex.retired_ocr(index)
            finally:
                index.close()
            done = semantic_ocr.embed_ocr(
                conn,
                cfg,
                kinds=tuple(args.kind or semantic_ocr.KINDS),
                limit=args.limit,
                skip=retired,
                progress=lambda n, c: print(f"\r  {n} row(s), {c} chunk(s)", end="", flush=True),
            )
            print(
                f"\nOCR semantic index ({cfg.model}): {done.embedded} row(s) embedded, "
                f"{done.chunks} chunk(s), {done.unchanged} unchanged, "
                f"{done.removed} vector(s) removed"
            )
        else:
            hits = semantic_ocr.search_ocr(conn, cfg, args.query, limit=args.limit, kind=args.kind)
            for hit in hits:
                row = hit.row
                label = semantic_ocr.label_of(hit.kind, row)
                print(
                    f"{hit.score:.3f}  {hit.kind[:-1]:<8} {row['date'][:10]}  "
                    f"{label[:50]:<50} {row['filename']}"
                )
                if args.excerpt and row["raw_text"]:
                    print(f"        {semantic_all.snippet(row['raw_text'])}")
            print(f"\n{len(hits)} result(s)")
    except semantic.SemanticError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        conn.close()


def _cmd_library(args: argparse.Namespace, settings: dict) -> None:
    """Sort and index photos and documents intake did not file (read-only on the files)."""
    from intake import (  # noqa: PLC0415
        browse,
        file_links,
        fileops,
        library,
        library_job,
        semantic,
        thumbs,  # noqa: PLC0415
    )

    try:
        cfg = library.config_from(settings, Path(settings.get("db_path") or _DEFAULT_DB))
        if cfg.extractor:
            os.environ.setdefault("INTAKE_EXTRACTOR", cfg.extractor)
        if args.library_command == "browse":
            print(json.dumps(browse.listing(cfg, args.path, offset=args.offset)))
            return
        changes = {
            "mkdir": lambda: fileops.mkdir(cfg, args.path, args.name),
            "rename": lambda: fileops.rename(cfg, args.path, args.name),
            "move": lambda: fileops.move(cfg, args.path, args.folder),
            "put": lambda: fileops.put(cfg, args.source, args.path, args.name),
            "trash": lambda: fileops.trash(cfg, args.path),
            "restore": lambda: fileops.restore(cfg, args.id),
        }
        if args.library_command in changes:
            changes[args.library_command]()
            print(json.dumps({"ok": True}))
            return
        if args.library_command == "trashed":
            print(json.dumps({"items": fileops.trashed(cfg)}))
            return
        if args.library_command == "thumb":
            print(json.dumps({"thumb": str(thumbs.thumbnail(cfg, args.path))}))
            return
        if args.library_command == "schedule":
            _install_library_timer_units(on_calendar=args.on_calendar)
            print(f"Nightly indexing scheduled: {args.on_calendar}")
            return
        if args.library_command == "places":
            from intake import places  # noqa: PLC0415

            codes = [code.upper() for code in args.countries]
            print(f"Places known: {places.build(cfg.places_db, codes)}")
            return
        if args.library_command == "status":
            print(json.dumps(library_job.status(cfg)))
            return
        if args.library_command == "index":
            started = library_job.run(
                cfg,
                semantic.config_from(settings, _mail_index_path(settings)),
                receipt_root=file_links.configured_receipt_root(settings),
            )
            print("Indexed." if started else "Already running.")
            return
        if args.library_command == "mark":
            browse.set_mark(cfg, args.path, args.mark)
            cfg = library.config_from(settings, Path(settings.get("db_path") or _DEFAULT_DB))
            conn = library.connect(cfg.db_path)
            try:
                forgotten = browse.forget_unselected(conn, cfg.marks)
            finally:
                conn.close()
            print(json.dumps({"ok": True, "forgotten": forgotten}))
            return
        if args.library_command == "scan" and not (cfg.roots or cfg.marks):
            raise SystemExit("Choose folders on the Files page or set [library] roots")
        conn = library.connect(cfg.db_path)
        try:
            if args.library_command == "scan":
                done = library.scan(
                    conn,
                    cfg,
                    receipt_root=file_links.configured_receipt_root(settings),
                    limit=args.limit,
                    retry_errors=args.retry_errors,
                    progress=lambda n: print(f"\r  {n} file(s) read", end="", flush=True),
                )
                print(
                    f"\nLibrary: {done.read} read, {done.unchanged} unchanged, "
                    f"{done.removed} removed, {done.errors} unreadable, "
                    f"{done.caption_errors} not described"
                )
                for root in done.missing_roots:
                    print(f"(skipped missing or empty folder: {root})")
            elif args.library_command == "embed":
                embedded, removed = library.embed_library(
                    conn,
                    semantic.config_from(settings, _mail_index_path(settings)),
                    limit=args.limit,
                    progress=lambda n: print(f"\r  {n} file(s)", end="", flush=True),
                )
                print(f"\nLibrary index: {embedded} embedded, {removed} vector(s) removed")
            else:
                for row in library.summary(conn):
                    print(f"{row['n']:>6}  {row['kind']:<10} {row['topic']}")
        finally:
            conn.close()
    except (semantic.SemanticError, browse.BrowseError) as exc:
        raise SystemExit(str(exc)) from exc


def _cmd_career(args: argparse.Namespace, settings: dict) -> None:
    from intake.job_search_mail import fetch_actions

    if args.career_command == "fetch":
        saved = fetch_actions(settings, dry_run=args.dry_run, refile=getattr(args, "refile", False))
        print(f"Career follow-ups saved: {len(saved)}")
    elif args.career_command == "reclassify":
        from intake.job_search_mail import reclassify_saved

        print(f"Career records reclassified: {reclassify_saved(settings, dry_run=args.dry_run)}")
    elif args.career_command == "list":
        root = Path(settings.get("career", {}).get("repo_root") or "")
        if not root.is_dir():
            raise SystemExit("Set [career].repo_root in config/settings.toml")
        for path in sorted((root / "private" / "intake-email").glob("*.md")):
            print(path)


def _open_mailbox_bodies(settings: dict, hint: str):
    """Read-only access to message bodies in All Mail; exits with a hint when it is not set up."""
    from intake import semantic  # noqa: PLC0415
    from intake.email import _load_shock_relay  # noqa: PLC0415

    sr_path = settings.get("email", {}).get("shock_relay_config", "")
    if not sr_path:
        raise SystemExit(f"Set [email] shock_relay_config{', ' + hint if hint else ''}")
    sr = _load_shock_relay(sr_path)
    sr_config = sr.load_config(sr_path)
    sr.validate_imap(sr_config)
    return semantic.MailboxBodies(sr, sr_config)


def _cmd_search(args: argparse.Namespace, settings: dict) -> None:
    """One semantic query over indexed mail and OCR'd scans (local model, read-only)."""
    from intake import (  # noqa: PLC0415
        file_links,
        library,  # noqa: PLC0415
        mailindex,
        semantic,
        semantic_all,
    )
    from intake.db import init_db  # noqa: PLC0415

    lib_cfg = library.config_from(settings, Path(settings.get("db_path") or _DEFAULT_DB))
    # Files join the default search only once a library has been scanned.
    sources = tuple(
        args.source
        or (s for s in semantic_all.SOURCES if s != library.SOURCE or lib_cfg.db_path.exists())
    )
    lib_conn = library.connect(lib_cfg.db_path) if lib_cfg.db_path.exists() else None
    mail_conn = mailindex.connect(_mail_index_path(settings))
    ocr_conn = init_db(Path(settings.get("db_path") or _DEFAULT_DB))
    try:
        cfg = semantic.config_from(settings, _mail_index_path(settings))
        found = semantic_all.search_all(
            mail_conn,
            ocr_conn,
            cfg,
            args.query,
            limit=args.limit,
            sources=sources,
            live_only=args.live_only,
            receipt_base_url=file_links.configured_filebrowser_base_url(settings),
            receipt_root_path=file_links.configured_filebrowser_receipt_root(settings),
            library_conn=lib_conn,
            library_cfg=lib_cfg,
        )
    except semantic.SemanticError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        if lib_conn is not None:
            lib_conn.close()
        mail_conn.close()
        ocr_conn.close()
    if args.json:
        print(
            json.dumps(
                {
                    "query": args.query,
                    "results": [dataclasses.asdict(r) for r in found.results],
                    "skipped": found.skipped,
                }
            )
        )
        return
    for res in found.results:
        print(
            f"{res.score:.3f}  {res.source[:-1] if res.source != 'mail' else 'mail':<8} "
            f"{res.date:<10}  {res.label[:70]:<70} {res.where}" + ("  [gone]" if res.gone else "")
        )
        if res.url:
            print(f"        {res.url}")
        if args.excerpt and res.excerpt:
            print(f"        {res.excerpt}")
    for source, reason in found.skipped.items():
        print(f"(skipped {source}: {reason})")
    print(f"\n{len(found.results)} result(s)")


def _cmd_show(args: argparse.Namespace, settings: dict) -> None:
    """Print the full record behind one search hit (read-only; a mail's body is only peeked)."""
    from intake import file_links, mailindex, semantic, semantic_show  # noqa: PLC0415
    from intake.db import init_db  # noqa: PLC0415

    try:
        if args.source == "files":
            from intake import library  # noqa: PLC0415

            if not args.id.isdigit():
                raise semantic.SemanticError("A file id is a number")
            lib_cfg = library.config_from(settings, Path(settings.get("db_path") or _DEFAULT_DB))
            conn = library.connect(lib_cfg.db_path)
            try:
                record = library.show_file(
                    conn,
                    lib_cfg,
                    int(args.id),
                    base_url=file_links.configured_filebrowser_base_url(settings),
                )
            finally:
                conn.close()
        elif args.source == "mail":
            if not args.id.isdigit():
                raise semantic.SemanticError("A mail id is the numeric Gmail message id")
            conn = mailindex.connect(_mail_index_path(settings))
            mailbox = None
            wanted = (
                mailindex.get_body(conn, args.id) is None or mailindex.is_condensed(conn, args.id)
            ) and not args.no_mailbox
            if wanted and settings.get("email", {}).get("shock_relay_config"):
                try:
                    mailbox = _open_mailbox_bodies(settings, "")
                except (Exception, SystemExit):  # noqa: BLE001 - the saved text is the fallback
                    mailbox = None
            bodies = semantic.CachedBodies(conn, mailbox)
            try:
                record = semantic_show.show_mail(conn, args.id, bodies=bodies)
            finally:
                bodies.close()
                conn.close()
        else:
            if not args.id.isdigit():
                raise semantic.SemanticError("A scan id is a number")
            conn = init_db(Path(settings.get("db_path") or _DEFAULT_DB))
            try:
                record = semantic_show.show_scan(
                    conn,
                    args.source,
                    int(args.id),
                    base_url=file_links.configured_filebrowser_base_url(settings),
                    root_path=file_links.configured_filebrowser_receipt_root(settings),
                )
            finally:
                conn.close()
            index = mailindex.connect(_mail_index_path(settings))
            try:  # opening a scan counts as access, which retention reads
                mailindex.touch(index, "ocr", f"{args.source}:{args.id}")
            finally:
                index.close()
    except semantic.SemanticError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        print(json.dumps(record))
        return
    print(record["title"])
    for label, value in record["meta"]:
        print(f"  {label}: {value}")
    for note in record["notes"]:
        print(f"  ({note})")
    print(f"\n{record['text']}")
    if record["translation"]:
        print(f"\nTranslation:\n{record['translation']}")
    if record["url"]:
        print(f"\n{record['url']}")


def _mail_index_path(settings: dict) -> Path:
    from intake.mailindex import index_path  # noqa: PLC0415

    return index_path(settings)


def _mail_actions(settings: dict):
    """Mailbox actions for the review page; off with ``[mail_index] actions = false``."""
    cfg = settings.get("mail_index") if isinstance(settings.get("mail_index"), dict) else {}
    if not cfg.get("actions", True):
        return None
    from intake.mail_actions import MailActions  # noqa: PLC0415

    return MailActions(settings, _mail_index_path(settings))


def _cmd_mail(args: argparse.Namespace, settings: dict) -> None:
    """Build and query the local, searchable mail index used by the review UI."""
    from intake import mailindex  # noqa: PLC0415

    conn = mailindex.connect(_mail_index_path(settings))
    try:
        if args.mail_command == "sync":
            from intake.email import _load_shock_relay  # noqa: PLC0415

            path = settings.get("email", {}).get("shock_relay_config", "")
            if not path:
                raise SystemExit("Set [email] shock_relay_config in config/settings.toml")
            sr = _load_shock_relay(path)
            config = sr.load_config(path)
            sr.validate_imap(config)
            result = mailindex.sync(
                sr,
                config,
                conn,
                since_days=args.since_days,
                limit=args.limit,
                time_budget_s=args.time_budget,
            )
            print(
                f"Mail index: {result.seen} message(s) in window, {result.new} new, "
                f"{result.refreshed} refreshed, {result.gone} gone, "
                f"{result.skipped_large} large (headers only)"
                + (
                    "; stopped early (time budget), run again to continue"
                    if result.stopped_early
                    else ""
                )
            )
        elif args.mail_command == "search":
            rows = mailindex.list_messages(
                conn, query=args.query, queue=args.queue, limit=args.limit
            )
            for row in rows:
                print(
                    f"{(row['sent_at'] or '')[:10]}  {mailindex.row_queue(row):<9} "
                    f"{row['sender'][:34]:<34} {row['subject'][:70]}"
                )
            print(f"\n{len(rows)} result(s)")
        elif args.mail_command == "archive":
            from intake import mail_archive, semantic  # noqa: PLC0415

            try:
                policy = mail_archive.policy_from(settings)
            except mail_archive.ArchiveError as exc:
                raise SystemExit(str(exc)) from exc
            cfg = semantic.config_from(settings, _mail_index_path(settings))
            report = mail_archive.run(
                conn,
                policy,
                apply=args.apply,
                delete_vectors=lambda ids: semantic.delete_vectors(cfg, ids),
            )
            verb = "Compressed" if report.applied else "Would compress"
            saved = report.bytes_before - report.bytes_after
            if policy.lossy:
                print(
                    f"{'Condensed' if report.applied else 'Would condense'} {report.condensed} "
                    f"body(ies) older than {policy.condense_after_years:g} year(s) "
                    f"({policy.finance_condense_years:g} for finance mail; "
                    f"+{policy.gone_wait_years:g} if gone from the mailbox)"
                )
            else:
                print("Lossy condensing is off ([mail_archive] lossy = false).")
            print(
                f"{verb} {report.compressed} body(ies): {report.bytes_before:,} -> "
                f"{report.bytes_after:,} bytes ({saved:,} saved)"
            )
            if not policy.delete:
                print(
                    "Deletion is off ([mail_archive] delete = false): nothing is ever removed. "
                    f"Stages when on: {dict(zip(policy.delete_years, mail_archive.STAGE_NAMES.values(), strict=False))}"
                )
            for stage, count in sorted(report.stages.items()):
                years = policy.delete_years[stage - 1]
                print(
                    f"{'Deleted' if report.applied else 'Would delete'} the "
                    f"{mail_archive.STAGE_NAMES[stage]} of {count} message(s) older than "
                    f"{years} year(s)"
                )
            if report.vectors_pending:
                print(f"{report.vectors_pending} message(s) wait for the vector stage")
            if report.held_back:
                print(f"{report.held_back} message(s) held back because you opened them recently")
            from intake import file_links, semantic_ocr  # noqa: PLC0415
            from intake.db import init_db  # noqa: PLC0415

            ocr_conn = init_db(Path(settings.get("db_path") or _DEFAULT_DB))
            try:
                ocr = mail_archive.run_ocr(
                    ocr_conn,
                    conn,
                    policy,
                    apply=args.apply,
                    delete_vectors=lambda keys: semantic_ocr.delete_ocr_vectors(cfg, keys),
                    receipt_root=file_links.configured_receipt_root(settings),
                )
            finally:
                ocr_conn.close()
            if ocr.restored:
                print(f"{ocr.restored} retired scan(s) were opened again; their vectors return")
            if policy.delete and policy.ocr_vector_years:
                print(
                    f"{'Retired' if ocr.applied else 'Would retire'} the search vectors of "
                    f"{ocr.retired} scan(s) older than {policy.ocr_vector_years} year(s) "
                    f"(scans and their text are never removed); {ocr.held_back} held back "
                    "because you opened them recently"
                )
            if not report.applied:
                print("Plan only; run with --apply to do it.")
        elif args.mail_command == "bodies":
            from intake import semantic  # noqa: PLC0415

            todo = mailindex.missing_bodies(conn)
            if args.limit is not None:
                todo = todo[: args.limit]
            bodies = semantic.CachedBodies(conn, _open_mailbox_bodies(settings, ""))
            kept = 0
            try:
                for n, row in enumerate(todo, 1):
                    kept += int(bodies.get(row) is not None)
                    print(f"\r  {n}/{len(todo)} read, {kept} stored", end="", flush=True)
            finally:
                bodies.close()
            total = conn.execute("SELECT COUNT(*) FROM bodies").fetchone()[0]
            print(
                f"\nStored {kept} body(ies) locally ({len(todo) - kept} unreadable); "
                f"{total} message(s) now have a local copy"
            )
        elif args.mail_command in {"embed", "semantic"}:
            from intake import (
                semantic,  # noqa: PLC0415
                semantic_all,  # noqa: PLC0415
            )

            try:
                cfg = semantic.config_from(settings, _mail_index_path(settings))
                if args.mail_command == "embed":
                    mailbox = None
                    if not args.excerpt_only:
                        mailbox = _open_mailbox_bodies(settings, "or use --excerpt-only")
                    # Stored bodies first; the mailbox only for what is not stored yet.
                    bodies = semantic.CachedBodies(conn, mailbox)
                    try:
                        done = semantic.embed_index(
                            conn,
                            cfg,
                            bodies=bodies,
                            limit=args.limit,
                            progress=lambda n, c: print(
                                f"\r  {n} message(s), {c} chunk(s)", end="", flush=True
                            ),
                        )
                    finally:
                        bodies.close()
                    print(
                        f"\nSemantic index ({cfg.model}): {done.embedded} message(s) embedded "
                        f"({done.full} from the full body), {done.chunks} chunk(s), "
                        f"{done.unchanged} unchanged, {done.removed} vector(s) removed"
                    )
                else:
                    hits = semantic.search(
                        conn,
                        cfg,
                        args.query,
                        limit=args.limit,
                        queue=args.queue,
                        live_only=args.live_only,
                    )
                    for hit in hits:
                        row = hit.row
                        print(
                            f"{hit.score:.3f}  {(row['sent_at'] or '')[:10]}  "
                            f"{mailindex.row_queue(row):<9} {row['sender'][:30]:<30} "
                            f"{row['subject'][:60]}" + ("  [gone]" if row["gone"] else "")
                        )
                        if args.excerpt and row["excerpt"]:
                            print(f"        {semantic_all.snippet(row['excerpt'])}")
                    print(f"\n{len(hits)} result(s)")
            except semantic.SemanticError as exc:
                raise SystemExit(str(exc)) from exc
        elif args.mail_command == "stats":
            for queue, n in mailindex.queue_counts(conn).items():
                print(
                    f"{mailindex.QUEUE_TITLES[queue]:<28} {n['total']:>6}  ({n['unread']} unread)"
                )
            print(f"\nlast sync: {mailindex.get_meta(conn, 'last_sync') or 'never'}")
    finally:
        conn.close()


def _cmd_promos(args: argparse.Namespace, settings: dict) -> None:
    """Summarize the marketing mail triage filed, without changing the mailbox."""
    if args.install_timer:
        _install_promos_timer_units(on_calendar=args.on_calendar)
        return

    from intake.promo_digest import (  # noqa: PLC0415
        extract_facts,
        fetch_promos,
        mark_digested,
        pending,
        render_digest,
        send_digest,
        summarize,
        write_digest,
    )

    state_path = _REPO_ROOT / "data" / "promo-digest-state.json"
    fetched = fetch_promos(settings, since_days=args.since_days, limit=args.limit)
    todo = pending(fetched, state_path)
    if not todo:
        print("No new promotional email to summarize.")
        return
    model_ok = [not args.no_model]
    summaries = {m.message_id: summarize(m, settings, model_ok=model_ok) for m in todo}
    digest_date = date.today()
    digest = render_digest(todo, summaries, digest_date)
    output_dir = Path(args.output_dir or settings.get("reports_dir") or _DEFAULT_REPORTS_DIR)
    output = write_digest(digest, output_dir / "promos", digest_date, html_page=not args.no_html)
    with_offer = sum(1 for m in todo if extract_facts(m.subject, m.body))
    print(
        f"Promotions digest written: {output} ({len(todo)} message(s), {with_offer} with a "
        f"stated offer or deadline; {'local model' if model_ok[0] else 'extractive only'})"
    )
    if args.send:
        send_digest(digest, settings, digest_date)
        mark_digested(todo, state_path)
        print("Promotions digest emailed.")


def _cmd_newsletter(args: argparse.Namespace, settings: dict) -> None:
    """Generate a short digest from new subscribed newsletter issues."""
    if args.install_timer:
        _install_newsletter_timer_units(on_calendar=args.on_calendar)
        return

    from intake.newsletter import (
        fetch_recent_issues,
        file_sent_issues,
        pending_issues,
        render_digest,
        send_digest,
        summarize_issues,
        write_digest,
    )

    issues = fetch_recent_issues(settings, since_days=args.since_days)
    state_path = _REPO_ROOT / "data" / "newsletter-digest-state.json"
    pending = pending_issues(issues, state_path)
    if not pending:
        print("No new newsletter issues to summarize.")
        if args.send:
            filed = file_sent_issues(issues, settings, state_path)
            if filed:
                print(f"Filed {filed} previously summarized newsletter(s).")
        return
    output_dir = Path(args.output_dir or settings.get("reports_dir") or _DEFAULT_REPORTS_DIR)
    output_dir /= "newsletters"
    digest_date = date.today()
    summary = summarize_issues(pending, settings)
    digest = render_digest(pending, summary, digest_date)
    output = write_digest(pending, summary, output_dir, digest_date)
    print(f"Newsletter digest written: {output}")
    if args.send:
        sent = send_digest(pending, digest, settings, state_path, digest_date)
        print("Newsletter digest emailed." if sent else "Newsletter digest already emailed.")
        filed = file_sent_issues(issues, settings, state_path)
        if filed:
            print(f"Filed {filed} summarized newsletter(s).")


def _email_filename_uid(filename: str) -> int | None:
    """Return the Gmail UID embedded in an inline email receipt filename."""
    parts = Path(filename).stem.split("_", 2)
    if len(parts) < 3 or parts[0] != "email":
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def _email_artifact_relpath(row: dict) -> str:
    """Return the artifact file path for an inline email receipt row."""
    receipt_dir = Path(str(row.get("receipt_dir") or ""))
    filename = str(row.get("filename") or "")
    if receipt_dir.name == filename:
        return str(receipt_dir)
    return str(receipt_dir / filename)


def _unique_exhaust_relpath(receipt_root: Path, relpath: str) -> str:
    """Return a non-clobbering exhaust path under *receipt_root*."""
    candidate = receipt_root / relpath
    if not candidate.exists():
        return relpath
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(2, 1000):
        alternate = candidate.with_name(f"{stem}_{index}{suffix}")
        if not alternate.exists():
            return str(alternate.relative_to(receipt_root))
    raise RuntimeError(f"could not allocate exhaust path for {candidate}")


def _cmd_email_prune_nonreceipts(
    args: argparse.Namespace,
    settings: dict,
    conn,
) -> None:
    """Move known non-receipt email rows out of receipt reporting."""
    from intake.db import record_receipt_update
    from intake.email import _is_known_non_receipt_notice

    receipt_root = _require_receipt_dir(settings, getattr(args, "receipt_dir", None))
    dry_run = bool(getattr(args, "dry_run", False))

    row_query = """
            SELECT filename, merchant, total, scan_date, category, receipt_dir,
                   raw_text, processed_by, purchaser, card_last4, processed_at,
                   file_hash
            FROM receipts
            WHERE filename LIKE 'email\\_%' ESCAPE '\\'
            ORDER BY scan_date, filename
            """
    rows = []
    for row in conn.execute(row_query).fetchall():
        rows.append(dict(row))

    candidates: list[tuple[dict, dict | None]] = []
    for row in rows:
        uid = _email_filename_uid(row["filename"])
        email_meta = None
        if uid is not None:
            email_meta = conn.execute(
                """
                SELECT uid, mailbox, message_id, subject, sender, received_at, status
                FROM email_receipts
                WHERE uid = ?
                ORDER BY processed_at DESC
                LIMIT 1
                """,
                (uid,),
            ).fetchone()
            email_meta = dict(email_meta) if email_meta is not None else None
        subject = (email_meta or {}).get("subject") or ""
        sender = (email_meta or {}).get("sender") or ""
        if _is_known_non_receipt_notice(subject, sender, row.get("raw_text") or ""):
            candidates.append((row, email_meta))

    if not candidates:
        print("No known non-receipt email rows found.")
        return

    print(f"Found {len(candidates)} known non-receipt email row(s):")
    removed = 0
    for row, email_meta in candidates:
        current_rel = _email_artifact_relpath(row)
        current_path = receipt_root / current_rel
        target_rel = _unique_exhaust_relpath(
            receipt_root,
            str(Path("exhaust") / "non-receipts" / current_rel),
        )
        print(
            f"  {row['filename']:<28} {row.get('scan_date')}  "
            f"{row.get('merchant') or '?'}  ${float(row.get('total') or 0):.2f}"
        )
        if dry_run:
            print(f"    would move → {target_rel}")
            continue

        moved_artifact = False
        if current_path.exists():
            _move_receipt_artifacts(
                receipt_root,
                current_relpath=current_rel,
                new_relpath=target_rel,
            )
            exhausted_row = dict(row)
            exhausted_row["filename"] = Path(target_rel).name
            exhausted_row["receipt_dir"] = target_rel
            _sync_receipt_sidecar(receipt_root, exhausted_row)
            moved_artifact = True

        record_receipt_update(
            conn,
            row["filename"],
            source="email-prune-nonreceipt",
            note="removed known scheduled/upcoming non-receipt email from receipts",
            changes={
                "status": {"old": "tracked", "new": "non-receipt-exhausted"},
                "receipt_dir": {
                    "old": row["receipt_dir"],
                    "new": target_rel if moved_artifact else None,
                },
                "artifact": {
                    "old": "present" if moved_artifact else "missing",
                    "new": "exhausted" if moved_artifact else "db-row-removed",
                },
            },
        )
        if email_meta is not None:
            conn.execute(
                """
                UPDATE email_receipts
                SET status = 'ignored'
                WHERE uid = ? AND mailbox = ?
                """,
                (email_meta["uid"], email_meta["mailbox"]),
            )
        conn.execute("DELETE FROM receipts WHERE filename = ?", (row["filename"],))
        conn.commit()
        if moved_artifact:
            print(f"    moved → {target_rel}")
        else:
            print(f"    removed DB row; artifact missing at {current_path}")
        removed += 1

    if dry_run:
        print(f"\nDry run complete: {len(candidates)} row(s) would be pruned.")
    else:
        print(f"\nPruned {removed} non-receipt email row(s).")


def _process_inbox(
    settings: dict,
    db_path: Path,
    notified_corrupt: set[str] | None = None,
    watch: InboxWatch | None = None,
) -> tuple[int, int]:
    """Process all supported files currently in the intake inbox folder.

    Returns (ok_count, error_count).  Mirrors _cmd_process but is callable
    from the daemon loop without requiring argparse Namespace objects.
    *notified_corrupt* is a caller-owned set of filenames already notified;
    corrupt-file alerts are skipped for names already in it and new names are
    added so repeated daemon cycles do not re-send the same alert.
    Only files that have stopped changing are touched: *watch* tracks that across
    daemon cycles, and without it the time since the file last changed is used.
    """
    from intake.classify import load_merchant_aliases, load_rules
    from intake.db import init_db
    from intake.document_routing import route_inbox_document

    receipt_dir = Path(settings.get("receipt_dir", ""))
    if not receipt_dir:
        return 0, 0
    pdfs = _intake_receipt_files(receipt_dir)
    if not pdfs:
        return 0, 0

    from intake import sandbox

    if sandbox.enabled() and not sandbox.healthy():
        # Fail closed and transient: never parse locally instead, and leave every file where it is for the next cycle.
        print(
            f"  [inbox] the extractor sandbox at {sandbox.base_url()} is not answering; "
            f"leaving {len(pdfs)} file(s) for the next cycle",
            file=sys.stderr,
        )
        return 0, 0

    from intake import inbox_watch

    quiet = watch or inbox_watch.AgeWatch()
    settle, broken_after = _inbox_waits(settings)
    pdfs, _waiting = inbox_watch.split_settled(pdfs, quiet, settle, broken_after)

    corrupt = [p for p in pdfs if p.stat().st_size == 0 or _is_unreadable_receipt_image(p)]
    if corrupt:
        pdfs = [p for p in pdfs if p not in corrupt]
        # Possibly a stalled upload: say nothing until it has been broken for longer.
        corrupt = [p for p in corrupt if quiet.quiet_seconds(p) >= broken_after]
    if corrupt:
        new_corrupt = [p for p in corrupt if p.name not in (notified_corrupt or set())]
        for p in corrupt:
            reason = "zero-byte" if p.stat().st_size == 0 else "unreadable"
            print(
                f"  [inbox] WARNING: skipping {reason} file (corrupt upload): {p.name}",
                file=sys.stderr,
            )
        if new_corrupt:
            from intake.notify import send_corrupt_intake_notifications

            names = [p.name for p in new_corrupt]
            sent, notify_errors = send_corrupt_intake_notifications(settings, names)
            for channel, error in notify_errors.items():
                print(
                    f"  [{channel}] WARNING: corrupt-file notification failed: {error}",
                    file=sys.stderr,
                )
            for channel, count in sent.items():
                print(f"  [{channel}] notified {count} recipient(s) about corrupt file(s)")
            if notified_corrupt is not None:
                notified_corrupt.update(p.name for p in new_corrupt)
    if not pdfs:
        return 0, 0

    rules = load_rules()
    merchant_aliases = load_merchant_aliases()
    conn = init_db(db_path)
    ok = errors = 0
    pf_events: list[dict] = []
    reserved_paths: set[Path] = set()
    pdfs, live_photo_messages = _collapse_intake_live_photo_duplicates(
        receipt_dir,
        conn,
        pdfs,
        reserved_paths=reserved_paths,
    )
    for message in live_photo_messages:
        print(message)
    for pdf in pdfs:
        # A long batch leaves time for an upload to resume, so look again just before touching it.
        if quiet.quiet_seconds(pdf) < settle:
            print(f"  [inbox] {pdf.name} changed again; leaving it for later")
            continue
        try:
            routed = route_inbox_document(
                pdf,
                settings=settings,
                receipt_dir=receipt_dir,
                conn=conn,
                rules=rules,
                merchant_aliases=merchant_aliases,
                reserved_paths=reserved_paths,
                daemon=True,
            )
            if routed.processed:
                ok += 1
            if routed.personal_finance_event is not None:
                pf_events.append(routed.personal_finance_event)
        except Exception as exc:  # noqa: BLE001
            print(f"  [inbox] ERROR {pdf.name}: {exc}", file=sys.stderr)
            errors += 1
    conn.close()
    _trigger_personal_finance(settings, pf_events, trigger="daemon")
    return ok, errors


def _cmd_daemon(args: argparse.Namespace, settings: dict) -> None:
    """Run the unified intake daemon (file inbox + email polling)."""
    import signal
    import time

    # ── systemd unit install ──────────────────────────────────────────────────
    if getattr(args, "install", False):
        _install_systemd_unit(settings)
        return

    interval: int = getattr(args, "interval", None) or int(
        settings.get("email", {}).get("poll_interval_seconds", 300)
    )
    db_path = Path(getattr(args, "db", None) or settings.get("db_path") or _DEFAULT_DB)

    from intake.db import init_db
    from intake.email import fetch_receipts

    db_conn = init_db(db_path)

    stop = False
    notified_corrupt: set[str] = set()

    from intake import inbox_watch

    watch = inbox_watch.InboxWatch(*_inbox_waits(settings))

    def _inbox_pass(label: str) -> None:
        ok, err = _process_inbox(settings, db_path, notified_corrupt=notified_corrupt, watch=watch)
        watch.mark_handled()
        print(f"[inbox] {label}: {ok} processed, {err} error(s)", flush=True)

    def _handle_signal(signum, frame):  # noqa: ANN001
        nonlocal stop
        print(f"\nintake daemon: received signal {signum}, shutting down…")
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # Ensure output is unbuffered when running as a systemd service (no TTY)
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    sys.stderr.reconfigure(line_buffering=True)  # type: ignore[union-attr]

    print(
        f"intake daemon started — polling every {interval}s  (Ctrl-C or SIGTERM to stop)",
        flush=True,
    )

    while not stop:
        receipt_dir = Path(settings.get("receipt_dir", ""))
        volume_ok = bool(receipt_dir) and receipt_dir.exists()

        if not volume_ok:
            print(
                f"[volume] {receipt_dir} not accessible (LUKS/SMB not mounted?) — skipping cycle",
                flush=True,
            )
        else:
            # 1. Process file inbox
            inbox_files = _intake_receipt_files(receipt_dir)
            watch.observe(inbox_files)
            if inbox_files:
                print(f"[inbox] {len(inbox_files)} receipt file(s) found", flush=True)
                _inbox_pass("done")
            else:
                print("[inbox] nothing new", flush=True)

            # 2. Fetch email receipts (PDFs land in receipt_dir/intake, needs volume)
            email_cfg = settings.get("email", {})
            if email_cfg.get("shock_relay_config"):
                try:
                    result = fetch_receipts(settings, db_conn, verbose=True)
                    print(
                        f"[email] done: {result.attachments_saved} attachment(s), "
                        f"{result.html_processed} inline, {result.errors} error(s)",
                        flush=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"[email] ERROR: {exc}", file=sys.stderr, flush=True)
            else:
                print("[email] skipped (no shock_relay_config configured)", flush=True)

        if not stop:
            print(f"sleeping {interval}s…\n", flush=True)
            # Sleep in small increments so SIGTERM is handled promptly, and keep watching the inbox so a new
            # upload is logged at once and processed as soon as it settles, without waiting for the next poll.
            for second in range(1, interval + 1):
                if stop:
                    break
                time.sleep(1)
                if second % inbox_watch.DEFAULT_POLL_SECONDS:
                    continue
                receipt_dir = Path(settings.get("receipt_dir", ""))
                if not (settings.get("receipt_dir") and receipt_dir.exists()):
                    continue
                try:
                    watch.observe(_intake_receipt_files(receipt_dir))
                    if watch.due():
                        _inbox_pass("settled")
                except Exception as exc:  # noqa: BLE001
                    print(f"[inbox] ERROR: {exc}", file=sys.stderr, flush=True)

    db_conn.close()
    print("intake daemon stopped.", flush=True)


def _install_systemd_unit(settings: dict) -> None:
    """Install the daemon unit through the shared clockwork renderer."""
    _install_clockwork_manifest(
        _build_daemon_manifest_text(sys.executable),
        target="systemd-user",
    )


def _install_report_timer_units(*, on_calendar: str) -> None:
    """Install report service/timer units through the shared clockwork renderer."""
    _install_clockwork_manifest(
        _build_report_manifest_text(
            python_executable=sys.executable,
            on_calendar=on_calendar,
        ),
        target="systemd-user",
    )


def _install_library_timer_units(*, on_calendar: str) -> None:
    """Install the library indexing units through the shared clockwork renderer."""
    _install_clockwork_manifest(
        _build_library_manifest_text(
            python_executable=sys.executable,
            on_calendar=on_calendar,
        ),
        target="systemd-user",
    )


def _install_newsletter_timer_units(*, on_calendar: str) -> None:
    """Install newsletter digest units through the shared clockwork renderer."""
    _install_clockwork_manifest(
        _build_newsletter_manifest_text(
            python_executable=sys.executable,
            on_calendar=on_calendar,
        ),
        target="systemd-user",
    )


def _install_promos_timer_units(*, on_calendar: str) -> None:
    """Install promotions digest units through the shared clockwork renderer."""
    _install_clockwork_manifest(
        _build_promos_manifest_text(
            python_executable=sys.executable,
            on_calendar=on_calendar,
        ),
        target="systemd-user",
    )


def _install_web_unit() -> None:
    """Install the web-serving unit through the shared clockwork renderer."""
    _install_clockwork_manifest(
        _build_web_manifest_text(
            python_executable=sys.executable,
        ),
        target="systemd-user",
    )


def _find_duplicate_groups(rows: list, window_days: int, *, hash_only: bool = False) -> list[list]:
    """Return clusters of rows that likely represent the same transaction.

    Exact file-hash matches are treated as duplicates first. Remaining rows
    fall back to the merchant+total+scan-date heuristic.
    """
    from datetime import date

    def parse_date(s: str | None) -> date | None:
        try:
            return date.fromisoformat((s or "")[:10])
        except ValueError:
            return None

    groups: list[list] = []
    exact_filenames: set[str] = set()

    hash_buckets: dict[str, list] = {}
    for row in rows:
        file_hash = (row.get("file_hash") or "").strip()
        if not file_hash:
            continue
        hash_buckets.setdefault(file_hash, []).append(row)

    for bucket_rows in hash_buckets.values():
        if len(bucket_rows) < 2:
            continue
        bucket_rows.sort(
            key=lambda r: (r["scan_date"] or "", r["processed_at"] or "", r["filename"])
        )
        groups.append(bucket_rows)
        exact_filenames.update(r["filename"] for r in bucket_rows)

    if hash_only:
        return groups

    # Group by (merchant, rounded total).
    buckets: dict[tuple, list] = {}
    for row in rows:
        if row["filename"] in exact_filenames:
            continue
        if row.get("processed_by") == "email-payment":
            continue
        merchant = (row["merchant"] or "").strip().lower()
        total = round(row["total"] or 0.0, 2)
        if not merchant or total == 0.0:
            continue
        buckets.setdefault((merchant, total), []).append(row)
    for bucket_rows in buckets.values():
        if len(bucket_rows) < 2:
            continue
        # Sort by scan_date so window logic is monotone.
        bucket_rows.sort(key=lambda r: r["scan_date"] or "")
        # Sliding-window cluster: start a new cluster when the gap between
        # successive dates exceeds window_days.
        cluster: list = [bucket_rows[0]]
        for row in bucket_rows[1:]:
            prev_d = parse_date(cluster[-1]["scan_date"])
            curr_d = parse_date(row["scan_date"])
            if prev_d and curr_d and abs((curr_d - prev_d).days) <= window_days:
                cluster.append(row)
            else:
                if len(cluster) > 1:
                    groups.append(cluster)
                cluster = [row]
        if len(cluster) > 1:
            groups.append(cluster)

    return groups


def _best_row(rows: list) -> dict:
    """Return the row that best represents the transaction.

    Priority: real local receipt artifact over email/synthetic rows → most
    extra fields filled (purchaser, card_last4) → highest model rank →
    earliest processed_at.
    """
    from intake.extract import model_rank

    def has_local_artifact(row: dict) -> int:
        receipt_dir = str(row.get("receipt_dir") or "").strip()
        return int(bool(receipt_dir) and not receipt_dir.startswith("email/"))

    def score(row: dict) -> tuple:
        local_artifact = has_local_artifact(row)
        extra = sum(1 for f in ("purchaser", "card_last4") if row.get(f))
        rank = model_rank(row.get("processed_by") or "tesseract")
        # Negate processed_at so earlier timestamps sort higher.
        ts = row.get("processed_at") or ""
        return (local_artifact, extra, rank, ts)

    return max(rows, key=score)


def _duplicate_exhaust_relpath(
    receipt_root: Path,
    row: dict,
    *,
    reserved_paths: set[Path] | None = None,
) -> str:
    """Return the exhaust destination for a duplicate receipt artifact."""
    current_rel = row.get("receipt_dir") or ""
    if not current_rel:
        raise ValueError(f"missing receipt_dir for {row.get('filename') or 'receipt'}")

    current_path = receipt_root / current_rel
    if not current_path.exists():
        raise FileNotFoundError(f"receipt file not found: {current_path}")

    category = str(row.get("category") or "").strip().strip("/") or "general"
    dest_dir = receipt_root / "exhaust" / "duplicates" / category
    dest_path = _canonical_receipt_artifact_path(
        dest_dir,
        source_path=current_path,
        scan_date=row.get("scan_date"),
        raw_text=row.get("raw_text"),
        reserved_paths=reserved_paths,
    )
    return str(dest_path.relative_to(receipt_root))


def _cmd_dedup(args: argparse.Namespace, settings: dict) -> None:
    """Detect and optionally merge duplicate receipt rows in the database.

    Two rows are treated as duplicates when they share the same merchant and
    total amount, and their scan dates fall within --window days of each other.

    Without flags, the command lists duplicate groups only (dry-run).
    With --merge, it:
      1. Selects the best keeper row (highest model rank, most complete fields).
      2. Promotes any purchaser/card_last4 from other group members into the
         keeper if the keeper is missing them.
      3. Deletes all non-keeper rows from the DB (PDF files are untouched).
    With --remove, it performs the same keeper merge, then moves duplicate
    artifacts under ``exhaust/duplicates/...`` and records an audited removal
    before deleting the DB row.
    """
    from intake.db import init_db, record_receipt_update, update_receipt_fields

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    window = int(args.window)
    remove = getattr(args, "remove", False)
    merge = bool(getattr(args, "merge", False) or remove)
    receipt_root = None
    if remove:
        receipt_root = _require_receipt_dir(settings, getattr(args, "receipt_dir", None))
    elif getattr(args, "receipt_dir", None) or settings.get("receipt_dir"):
        candidate_root = Path(getattr(args, "receipt_dir", None) or settings["receipt_dir"])
        if candidate_root.exists():
            receipt_root = candidate_root

    conn = init_db(db_path)
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT filename, merchant, total, scan_date, category, receipt_dir, file_hash, raw_text, "
            "processed_by, purchaser, card_last4, processed_at "
            "FROM receipts"
        ).fetchall()
    ]
    rows = _hydrate_missing_file_hashes(conn, rows, receipt_root=receipt_root)

    groups = _find_duplicate_groups(rows, window, hash_only=getattr(args, "hash_only", False))

    if not groups:
        if getattr(args, "hash_only", False):
            print("No duplicates found (exact file-hash matches).")
        else:
            print(f"No duplicates found (merchant+total, within {window}-day window).")
        conn.close()
        return

    total_dupes = sum(len(g) - 1 for g in groups)
    print(f"Found {len(groups)} duplicate group(s), {total_dupes} row(s) to remove:\n")

    planned_removals: dict[str, str] = {}
    if remove:
        reserved_paths: set[Path] = set()
        issues: list[str] = []
        for group in groups:
            keeper = _best_row(group)
            for row in group:
                if row["filename"] == keeper["filename"]:
                    continue
                try:
                    planned_removals[row["filename"]] = _duplicate_exhaust_relpath(
                        receipt_root,
                        row,
                        reserved_paths=reserved_paths,
                    )
                except (FileNotFoundError, ValueError) as exc:
                    issues.append(str(exc))

        if issues:
            print("ERROR: cannot remove duplicates safely:", file=sys.stderr)
            for issue in issues:
                print(f"  - {issue}", file=sys.stderr)
            conn.close()
            sys.exit(1)

    removed = 0
    for i, group in enumerate(groups, 1):
        keeper = _best_row(group)
        merchant = keeper["merchant"] or "?"
        total_amt = keeper["total"]
        exact_hash = bool(keeper.get("file_hash")) and all(
            row.get("file_hash") == keeper.get("file_hash") for row in group
        )
        label = "hash match" if exact_hash else "merchant+total window"
        total_label = f"${total_amt:.2f}" if total_amt is not None else "total unknown"
        print(f"  Group {i} — {merchant!r}  {total_label}  ({len(group)} copies, {label})")
        for row in group:
            tag = " [KEEP]" if row["filename"] == keeper["filename"] else ""
            extras = []
            if row.get("purchaser"):
                extras.append(f"purchaser={row['purchaser']!r}")
            if row.get("card_last4"):
                extras.append(f"card=*{row['card_last4']}")
            extra_str = ("  " + "  ".join(extras)) if extras else ""
            print(
                f"    {'*' if tag else ' '} {row['filename']:<36} "
                f"{row['scan_date']}  {row['processed_by'] or 'tesseract':<12}{tag}{extra_str}"
            )

        if merge:
            # Promote any missing fields from duplicates into the keeper.
            from intake.purchaser import normalize_purchaser

            merged_purchaser = normalize_purchaser(
                keeper.get("purchaser")
                or next((r["purchaser"] for r in group if r.get("purchaser")), None)
            )
            merged_card = keeper.get("card_last4") or next(
                (r["card_last4"] for r in group if r.get("card_last4")), None
            )
            if merged_purchaser != keeper.get("purchaser") or merged_card != keeper.get(
                "card_last4"
            ):
                updated_row, _changes = update_receipt_fields(
                    conn,
                    keeper["filename"],
                    {"purchaser": merged_purchaser, "card_last4": merged_card},
                    source="dedup-merge",
                    note="promoted missing keeper fields from duplicate receipts",
                )
                if receipt_root is not None:
                    _sync_receipt_sidecar(receipt_root, updated_row)
                promoted = []
                if merged_purchaser and merged_purchaser != keeper.get("purchaser"):
                    promoted.append(f"purchaser={merged_purchaser!r}")
                if merged_card and merged_card != keeper.get("card_last4"):
                    promoted.append(f"card=*{merged_card}")
                if promoted:
                    print(f"    ^ promoted into keeper: {', '.join(promoted)}")

            for row in group:
                if row["filename"] != keeper["filename"]:
                    if remove:
                        new_rel = planned_removals[row["filename"]]
                        new_filename = Path(new_rel).name
                        _move_receipt_artifacts(
                            receipt_root,
                            current_relpath=row["receipt_dir"],
                            new_relpath=new_rel,
                        )
                        exhausted_row = dict(row)
                        exhausted_row["filename"] = new_filename
                        exhausted_row["receipt_dir"] = new_rel
                        _sync_receipt_sidecar(receipt_root, exhausted_row)

                        changes = {
                            "status": {"old": "tracked", "new": "duplicate-exhausted"},
                            "keeper_filename": {"old": None, "new": keeper["filename"]},
                            "receipt_dir": {"old": row["receipt_dir"], "new": new_rel},
                        }
                        if new_filename != row["filename"]:
                            changes["filename"] = {"old": row["filename"], "new": new_filename}
                        record_receipt_update(
                            conn,
                            row["filename"],
                            source="dedup-remove",
                            note=f"moved duplicate receipt to exhaust; kept {keeper['filename']}",
                            changes=changes,
                        )
                        conn.execute("DELETE FROM receipts WHERE filename = ?", (row["filename"],))
                        conn.commit()
                        print(f"    - moved duplicate → {new_rel}")
                    else:
                        record_receipt_update(
                            conn,
                            row["filename"],
                            source="dedup-merge-delete",
                            note=f"deleted duplicate DB row; kept {keeper['filename']}",
                            changes={
                                "status": {"old": "tracked", "new": "duplicate-merged-removed"},
                                "keeper_filename": {"old": None, "new": keeper["filename"]},
                            },
                        )
                        conn.execute("DELETE FROM receipts WHERE filename = ?", (row["filename"],))
                    removed += 1
            if not remove:
                conn.commit()

    conn.close()

    if remove:
        print(
            f"\nRemoved {removed} duplicate row(s): moved artifacts to exhaust/duplicates "
            "and recorded audit history."
        )
    elif merge:
        print(f"\nMerged {removed} duplicate row(s) into keepers (PDF files untouched).")
    else:
        print(
            f"\nRun with --merge to consolidate {total_dupes} duplicate row(s), "
            "or --remove to exhaust duplicate artifacts with audit history."
        )


def _cmd_dedup_refs(args: argparse.Namespace, settings: dict) -> None:
    """Print receipts that share an embedded reference ID across different
    merchant names or document types. Report-only — this never modifies the
    database or moves any files; matching IDs need a human to confirm before
    acting (see intake/reference_ids.py for what counts as a match and why)."""
    from intake.db import (
        dismiss_reference_match,
        init_db,
        query_dismissed_reference_matches,
        query_reference_duplicate_groups,
        undismiss_reference_match,
    )

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    conn = init_db(db_path)

    if args.dismiss:
        kind, ref_id = args.dismiss
        dismiss_reference_match(conn, kind, ref_id, note=args.note)
        conn.close()
        print(f"Dismissed {kind} {ref_id!r} — it will no longer be reported.")
        return

    if args.undismiss:
        kind, ref_id = args.undismiss
        undismiss_reference_match(conn, kind, ref_id)
        conn.close()
        print(f"Undismissed {kind} {ref_id!r} — it will be reported again if still matching.")
        return

    if args.show_dismissed:
        dismissed = query_dismissed_reference_matches(conn)
        conn.close()
        if not dismissed:
            print("No dismissed match groups.")
            return
        print(f"{len(dismissed)} dismissed match group(s):\n")
        for row in dismissed:
            print(f"  {row['kind']} {row['ref_id']!r}  (dismissed {row['dismissed_at']})")
            if row.get("note"):
                print(f"    note: {row['note']}")
        return

    groups = query_reference_duplicate_groups(conn)
    conn.close()

    if not groups:
        print("No reference-ID duplicates found.")
        return

    print(f"Found {len(groups)} reference-ID match group(s) — review before acting:\n")
    for i, (kind, ref_id, group) in enumerate(groups, 1):
        print(f"  Group {i} — matching {kind} {ref_id!r}:")
        for row in group:
            total_label = (
                f"${row['total']:.2f}" if row.get("total") is not None else "total unknown"
            )
            print(
                f"    {row['filename']:<36} merchant={row['merchant']!r:<40} "
                f"{total_label:<14} {row['scan_date']}  category={row['category']!r}"
            )
        print()
    print(
        "These are not auto-removed. Confirm each group represents the same real "
        "transaction (matching dates/amounts help), then use `intake correct` or "
        "manually exhaust the duplicate copy. If a group is confirmed NOT a "
        "duplicate, dismiss it: "
        "intake dedup-refs --dismiss <kind> <ref_id> --note '...'"
    )


def _cmd_consolidate(args: argparse.Namespace, settings: dict) -> None:
    """Apply the merchant alias map to existing DB rows and sidecars.

    Does NOT re-OCR.  Two-pass approach:

    Pass 1 — DB rows: update every receipt whose merchant matches an alias,
    and patch the companion sidecar alongside the PDF.

    Pass 2 — filesystem sweep: walk all ``.intake.json`` files in the receipt
    directory and patch any whose merchant matches an alias, even if the file
    is not tracked in the DB (orphaned sidecars from earlier processing runs).
    """
    from intake.classify import load_merchant_aliases
    from intake.db import init_db, update_receipt_fields
    from intake.merchant import consolidate_merchant
    from intake.sidecar import sidecar_path

    db_path = Path(args.db or settings.get("db_path") or _DEFAULT_DB)
    receipt_dir = _require_receipt_dir(settings, getattr(args, "receipt_dir", None))

    merchant_aliases = load_merchant_aliases()
    if not merchant_aliases:
        print("No merchant aliases configured in categories.toml — nothing to do.")
        return

    # ── Pass 1: DB rows ───────────────────────────────────────────────────────
    conn = init_db(db_path)
    rows = conn.execute("SELECT filename, merchant, receipt_dir FROM receipts").fetchall()

    db_changed = db_skipped = 0
    for row in rows:
        filename = row["filename"]
        old_merchant = row["merchant"] or ""
        new_merchant = consolidate_merchant(old_merchant, merchant_aliases)

        if new_merchant == old_merchant:
            db_skipped += 1
            continue

        if args.dry_run:
            print(f"  [db]  {filename}: {old_merchant!r} → {new_merchant!r}  [dry-run]")
            db_changed += 1
            continue

        updated_row, _changes = update_receipt_fields(
            conn,
            filename,
            {"merchant": new_merchant},
            source="consolidate",
            note="applied merchant alias consolidation",
        )
        _sync_receipt_sidecar(receipt_dir, updated_row)

        print(f"  [db]  {filename}: {old_merchant!r} → {new_merchant!r}")
        db_changed += 1

    # ── Pass 2: filesystem sweep (catches orphaned sidecars) ─────────────────
    # Track which sidecar paths were already handled in pass 1.
    db_sc_paths: set[Path] = set()
    for row in rows:
        rel = row["receipt_dir"] or ""
        if rel:
            db_sc_paths.add(sidecar_path(receipt_dir / rel))

    fs_changed = fs_skipped = 0
    for sc_path in sorted(receipt_dir.rglob("*.intake.json")):
        if sc_path in db_sc_paths:
            continue  # already handled in pass 1
        try:
            sc = json.loads(sc_path.read_text())
            old_merchant = sc.get("merchant") or ""
            new_merchant = consolidate_merchant(old_merchant, merchant_aliases)
            if new_merchant == old_merchant:
                fs_skipped += 1
                continue
            if args.dry_run:
                print(
                    f"  [fs]  {sc_path.relative_to(receipt_dir)}: {old_merchant!r} → {new_merchant!r}  [dry-run]"
                )
            else:
                sc["merchant"] = new_merchant
                sc_path.write_text(json.dumps(sc, indent=2))
                print(
                    f"  [fs]  {sc_path.relative_to(receipt_dir)}: {old_merchant!r} → {new_merchant!r}"
                )
            fs_changed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  WARNING: could not patch {sc_path.name}: {exc}", file=sys.stderr)

    suffix = "  (dry-run)" if args.dry_run else ""
    print(
        f"\nDB:  {db_changed} updated, {db_skipped} already canonical.{suffix}"
        f"\nFS:  {fs_changed} sidecar(s) patched, {fs_skipped} skipped.{suffix}"
    )


def _format_bytes(size: int) -> str:
    units = ("B", "KB", "MB", "GB")
    amount = float(size)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(amount)} {unit}"
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{size} B"


def _path_size(path: Path) -> int:
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for child in path.rglob("*"):
        if not child.is_file() or child.is_symlink():
            continue
        try:
            total += child.stat().st_size
        except OSError:
            continue
    return total


def _cleanup_pycache_candidates(root: Path) -> list[Path]:
    def in_ignored_runtime_dir(path: Path) -> bool:
        try:
            return ".venv" in path.relative_to(root).parts
        except ValueError:
            return False

    candidates = [path for path in root.rglob("__pycache__") if not in_ignored_runtime_dir(path)]
    candidates.extend(
        path
        for path in root.rglob("*.pyc")
        if not in_ignored_runtime_dir(path) and "__pycache__" not in path.parts
    )
    return sorted(set(candidates), key=lambda path: (len(path.parts), str(path)))


def _cleanup_personal_finance_event_candidates(event_dir: Path, keep: int) -> list[Path]:
    if keep < 0:
        raise ValueError("--keep-events must be zero or greater")
    if not event_dir.exists():
        return []
    events = sorted(
        event_dir.glob("receipts-*.json"),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        reverse=True,
    )
    return events[keep:]


def _remove_cleanup_candidates(candidates: list[Path]) -> tuple[int, int]:
    removed = 0
    failed = 0
    for path in candidates:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed += 1
            print(f"  WARNING: could not remove {path}: {exc}", file=sys.stderr)
        else:
            removed += 1
    return removed, failed


def _print_cleanup_group(label: str, candidates: list[Path], *, remove: bool) -> None:
    total_size = sum(_path_size(path) for path in candidates)
    action = "removed" if remove else "would remove"
    print(f"{label}: {action} {len(candidates)} item(s), {_format_bytes(total_size)}")
    for path in candidates[:12]:
        print(f"  {path}")
    if len(candidates) > 12:
        print(f"  ... {len(candidates) - 12} more")


def _cmd_cleanup(args: argparse.Namespace, settings: dict) -> None:
    root = Path(args.root).expanduser().resolve() if args.root else _REPO_ROOT
    event_dir = (
        Path(args.personal_finance_event_dir).expanduser().resolve()
        if args.personal_finance_event_dir
        else _personal_finance_event_dir(settings).resolve()
    )
    selected_pycache = bool(args.pycache or args.all)
    selected_pf_events = bool(args.personal_finance_events or args.all)
    if not selected_pycache and not selected_pf_events:
        selected_pycache = True
        selected_pf_events = True

    candidates_by_label: list[tuple[str, list[Path]]] = []
    if selected_pycache:
        candidates_by_label.append(("Python caches", _cleanup_pycache_candidates(root)))
    if selected_pf_events:
        candidates_by_label.append(
            (
                "finance event JSON",
                _cleanup_personal_finance_event_candidates(event_dir, args.keep_events),
            )
        )

    mode = "remove" if args.remove else "dry-run"
    print(f"Cleanup mode: {mode}")
    print(f"Repo root: {root}")
    if selected_pf_events:
        print(f"finance event dir: {event_dir}")
        print(f"keeping newest {args.keep_events} receipts-*.json file(s) plus latest.json")

    total_candidates = 0
    total_failed = 0
    for label, candidates in candidates_by_label:
        total_candidates += len(candidates)
        _print_cleanup_group(label, candidates, remove=args.remove)
        if args.remove and candidates:
            _, failed = _remove_cleanup_candidates(candidates)
            total_failed += failed

    venv = root / ".venv"
    if venv.exists():
        print(f".venv present: {_format_bytes(_path_size(venv))} (manual cleanup only)")

    suffix = "" if args.remove else " (dry-run; pass --remove to delete)"
    print(f"Cleanup complete: {total_candidates} candidate item(s){suffix}")
    if total_failed:
        print(f"Cleanup warnings: {total_failed} item(s) could not be removed", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="intake",
        description="File, index and report on what lands in the intake inbox.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # process
    p_proc = sub.add_parser("process", help="Run the full OCR → classify → move → DB pipeline")
    p_proc.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_proc.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_proc.add_argument("--dry-run", action="store_true", help="Print actions without moving files")

    # report
    p_rep = sub.add_parser("report", help="Generate Markdown and/or HTML summary reports")
    p_rep.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_rep.add_argument("--output-dir", metavar="PATH", help="Directory to write reports into")
    p_rep.add_argument(
        "--format", choices=["md", "html", "both"], default="both", help="Report format"
    )
    p_rep.add_argument(
        "--install-timer",
        action="store_true",
        help="Write user-level systemd units to regenerate reports on a schedule",
    )
    p_rep.add_argument(
        "--on-calendar",
        default="*-*-* 12:00:00",
        help="systemd OnCalendar expression for --install-timer (default: daily at noon)",
    )

    # newsletter
    p_news = sub.add_parser(
        "newsletter", help="Summarize new Token Metrics, Bloomberg, and Hump Days issues"
    )
    p_news.add_argument("--since-days", type=int, default=7, help="Search window (default: 7 days)")
    p_news.add_argument("--output-dir", metavar="PATH", help="Report root (default: reports_dir)")
    p_news.add_argument("--send", action="store_true", help="Email the digest to [gmail].recipient")
    p_news.add_argument("--install-timer", action="store_true", help="Install a daily email timer")
    p_news.add_argument(
        "--on-calendar",
        default="*-*-* 20:00:00",
        help="systemd OnCalendar for --install-timer (default: daily at 20:00)",
    )

    # serve
    p_srv = sub.add_parser(
        "serve",
        help="Serve generated reports over localhost HTTP for wiring-harness/Caddy",
    )
    p_srv.add_argument(
        "--output-dir", metavar="PATH", help="Directory to serve (default: reports_dir)"
    )
    p_srv.add_argument("--host", metavar="HOST", help="Bind host (default: web.host or 127.0.0.1)")
    p_srv.add_argument(
        "--port",
        metavar="PORT",
        type=int,
        help="Bind port (default: web.port or 5200)",
    )
    p_srv.add_argument(
        "--install",
        action="store_true",
        help="Write a systemd user unit file and print activation instructions",
    )

    # backfill
    p_bf = sub.add_parser(
        "backfill",
        help="Ingest receipts already in category folders (tier-aware skip)",
    )
    p_bf.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_bf.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_bf.add_argument("--dry-run", action="store_true", help="Print actions without writing to DB")
    p_bf.add_argument(
        "--notify",
        action="store_true",
        default=False,
        help="Send notifications for each backfilled receipt (default: off — historical data)",
    )

    # translate
    p_tr = sub.add_parser(
        "translate",
        help="Translate OCR text/receipt artifacts and backfill locale metadata",
    )
    p_tr_sub = p_tr.add_subparsers(dest="translate_command", required=True)

    p_tr_text = p_tr_sub.add_parser(
        "text",
        help="Translate OCR or receipt text into English and print the result",
    )
    tr_text_source = p_tr_text.add_mutually_exclusive_group(required=True)
    tr_text_source.add_argument("--text", metavar="TEXT", help="Inline text to translate")
    tr_text_source.add_argument(
        "--text-file",
        metavar="PATH",
        help="Path to a UTF-8 text file containing OCR or source text",
    )
    p_tr_text.add_argument(
        "--language",
        metavar="CODE",
        help="Source language hint such as ja or en (default: auto-detect when possible)",
    )
    p_tr_text.add_argument(
        "--provider",
        choices=["auto", "ollama", "openai", "none"],
        default="auto",
        help="Translation provider (default: settings translation_provider)",
    )
    p_tr_text.add_argument("--model", metavar="NAME", help="Override translation model")
    p_tr_text.add_argument("--base-url", metavar="URL", help="Override Ollama base URL")
    p_tr_text.add_argument(
        "--timeout-seconds",
        metavar="N",
        type=int,
        help="Override translation timeout in seconds",
    )
    p_tr_text.add_argument("--json", action="store_true", help="Emit JSON output")

    p_tr_receipt = p_tr_sub.add_parser(
        "receipt",
        help="Translate a receipt image/PDF into English and print the result",
    )
    p_tr_receipt.add_argument("path", metavar="PATH", help="Receipt image or PDF path")
    p_tr_receipt.add_argument(
        "--language",
        metavar="CODE",
        help="Source language hint such as ja or en (default: auto-detect from OCR)",
    )
    p_tr_receipt.add_argument(
        "--provider",
        choices=["auto", "ollama", "openai", "none"],
        default="auto",
        help="Translation provider (default: settings translation_provider)",
    )
    p_tr_receipt.add_argument("--model", metavar="NAME", help="Override translation model")
    p_tr_receipt.add_argument("--base-url", metavar="URL", help="Override Ollama base URL")
    p_tr_receipt.add_argument(
        "--timeout-seconds",
        metavar="N",
        type=int,
        help="Override translation timeout in seconds",
    )
    p_tr_receipt.add_argument("--json", action="store_true", help="Emit JSON output")

    p_tr_backfill = p_tr_sub.add_parser(
        "backfill",
        help="Backfill language/translation fields for existing receipt rows",
    )
    p_tr_backfill.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_tr_backfill.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_tr_backfill.add_argument(
        "--provider",
        choices=["auto", "ollama", "openai", "none"],
        default="auto",
        help="Translation provider (default: settings translation_provider)",
    )
    p_tr_backfill.add_argument("--model", metavar="NAME", help="Override translation model")
    p_tr_backfill.add_argument("--base-url", metavar="URL", help="Override Ollama base URL")
    p_tr_backfill.add_argument(
        "--timeout-seconds",
        metavar="N",
        type=int,
        help="Override translation timeout in seconds",
    )
    p_tr_backfill.add_argument(
        "--filename",
        action="append",
        metavar="FILENAME",
        help="Restrict to one or more explicit receipt filenames (repeatable)",
    )
    p_tr_backfill.add_argument(
        "--limit",
        metavar="N",
        type=int,
        help="Process only the most recent N matching rows",
    )
    p_tr_backfill.add_argument("--dry-run", action="store_true", help="Preview changes only")
    p_tr_backfill.add_argument(
        "--force",
        action="store_true",
        help="Re-run translation even when translated_text is already present",
    )

    # itemize
    p_itm = sub.add_parser(
        "itemize",
        help="Attempt itemized breakdowns for historical receipts and store them in DB/sidecars",
    )
    p_itm.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_itm.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_itm.add_argument("--dry-run", action="store_true", help="Preview itemization changes only")
    p_itm.add_argument(
        "--force",
        action="store_true",
        help="Re-attempt itemization even when a receipt already has stored items_json",
    )
    p_itm.add_argument(
        "--limit",
        metavar="N",
        type=int,
        help="Process only the most recent N receipt rows",
    )

    # certify
    p_crt = sub.add_parser(
        "certify",
        help="Attempt certification extraction for historical receipts and store it in DB/sidecars",
    )
    p_crt.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_crt.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_crt.add_argument("--dry-run", action="store_true", help="Preview certification changes only")
    p_crt.add_argument(
        "--force",
        action="store_true",
        help="Re-attempt certification extraction even when a receipt already has stored certifications_json",
    )
    p_crt.add_argument(
        "--limit",
        metavar="N",
        type=int,
        help="Process only the most recent N receipt rows",
    )

    # staff
    p_stf = sub.add_parser(
        "staff",
        help="Extract server/cashier/clerk metadata for historical receipts",
    )
    p_stf.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_stf.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_stf.add_argument("--dry-run", action="store_true", help="Preview staff changes only")
    p_stf.add_argument(
        "--force",
        action="store_true",
        help="Re-attempt staff extraction even when a receipt already has stored staff_json",
    )
    p_stf.add_argument(
        "--limit",
        metavar="N",
        type=int,
        help="Process only the most recent N receipt rows",
    )

    # normalize-purchasers
    p_np = sub.add_parser(
        "normalize-purchasers",
        help="Normalize purchaser aliases in existing DB rows and sidecars",
    )
    p_np.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_np.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_np.add_argument("--dry-run", action="store_true", help="Preview purchaser changes only")

    # merge
    p_mrg = sub.add_parser(
        "merge",
        help="Detect and merge multi-page receipt scans into single documents",
    )
    p_mrg.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_mrg.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_mrg.add_argument(
        "--window",
        metavar="MINUTES",
        default=5,
        help="Group PDF receipts whose scan times are within this many minutes (default: 5)",
    )
    p_mrg.add_argument("--dry-run", action="store_true", help="Show groups without merging")

    # exhaust
    p_exh = sub.add_parser(
        "exhaust",
        help="Move product docs / non-receipt PDF receipts to the exhaust folder",
    )
    p_exh.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_exh.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_exh.add_argument("--dry-run", action="store_true", help="Show candidates without moving")

    # review
    p_rev = sub.add_parser(
        "review",
        help="Print flagged receipts to terminal and write reports/review.md",
    )
    p_rev.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_rev.add_argument("--output-dir", metavar="PATH", help="Directory to write review.md into")
    p_rev.add_argument(
        "--show-suppressed",
        action="store_true",
        help="Include records already marked as reviewed",
    )

    # suppress
    p_sup = sub.add_parser(
        "suppress",
        help="Mark flagged receipts as reviewed so they no longer appear in 'intake review'",
    )
    p_sup.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_sup.add_argument(
        "filenames",
        nargs="*",
        metavar="FILENAME",
        help="One or more receipt filenames to suppress (e.g. 20110729_1149.pdf)",
    )
    p_sup.add_argument(
        "--all",
        action="store_true",
        help="Suppress all currently flagged records at once",
    )
    p_sup.add_argument(
        "--unsuppress",
        action="store_true",
        help="Clear the reviewed flag (requires filename argument)",
    )

    # correct
    p_cor = sub.add_parser(
        "correct",
        help="Apply a manual correction, sync the sidecar, and record an audit event",
    )
    p_cor.add_argument("filename", metavar="FILENAME", help="Receipt filename to correct")
    p_cor.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_cor.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_cor.add_argument("--merchant", metavar="NAME", help="Corrected merchant name")
    p_cor.add_argument("--total", metavar="AMOUNT", type=float, help="Corrected total amount")
    p_cor.add_argument("--tax", metavar="AMOUNT", type=float, help="Corrected sales tax")
    p_cor.add_argument("--cash-tendered", metavar="AMOUNT", type=float, help="Cash handed over")
    p_cor.add_argument("--change-due", metavar="AMOUNT", type=float, help="Change given back")
    p_cor.add_argument("--street", metavar="TEXT", help="Store street")
    p_cor.add_argument("--city", metavar="TEXT", help="Store city")
    p_cor.add_argument("--region", metavar="TEXT", help="Store region")
    p_cor.add_argument("--postal-code", metavar="TEXT", help="Store postal code")
    p_cor.add_argument("--country", metavar="TEXT", help="Store country")
    p_cor.add_argument("--store-number", metavar="TEXT", help="Store store number")
    p_cor.add_argument("--category", metavar="PATH", help="Corrected category/subcategory path")
    p_cor.add_argument("--purchaser", metavar="NAME", help="Corrected purchaser name")
    p_cor.add_argument(
        "--clear-purchaser",
        action="store_true",
        help="Clear the stored purchaser value",
    )
    p_cor.add_argument("--card-last4", metavar="LAST4", help="Corrected card last4 value")
    p_cor.add_argument(
        "--clear-card-last4",
        action="store_true",
        help="Clear the stored card_last4 value",
    )
    p_cor.add_argument(
        "--currency",
        metavar="CODE",
        help="Corrected ISO-4217 currency code (e.g. USD, CAD, EUR, JPY)",
    )
    p_cor.add_argument(
        "--certification",
        action="append",
        metavar="SPEC",
        help="Add or replace certifications, e.g. 'AAA=AAA certified' (repeatable)",
    )
    p_cor.add_argument(
        "--clear-certifications",
        action="store_true",
        help="Clear the stored certifications",
    )
    p_cor.add_argument("--note", metavar="TEXT", help="Optional audit note for this correction")

    p_amounts = sub.add_parser(
        "amounts",
        help="Read tax, cash and change from stored receipts and fix totals (plan unless --apply)",
    )
    p_amounts.add_argument("--apply", action="store_true", help="Save the changes")
    p_amounts.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_amounts.add_argument("--db", metavar="PATH", help="SQLite database path")

    p_loc = sub.add_parser(
        "locations",
        help="Read store addresses from stored receipts (plan unless --apply)",
    )
    p_loc.add_argument("--apply", action="store_true", help="Save the changes")
    p_loc.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_loc.add_argument("--db", metavar="PATH", help="SQLite database path")

    # history
    p_hist = sub.add_parser(
        "history",
        help="Show the recorded audit trail for a receipt",
    )
    p_hist.add_argument("filename", metavar="FILENAME", help="Receipt filename")
    p_hist.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_hist.add_argument(
        "--limit",
        metavar="N",
        type=int,
        default=20,
        help="Maximum audit events to show (default: 20)",
    )

    # normalize-filenames
    p_norm = sub.add_parser(
        "normalize-filenames",
        help="Rename tracked receipts to the canonical YYYYMMDD_HHMM.EXT format",
    )
    p_norm.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_norm.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_norm.add_argument("--dry-run", action="store_true", help="Print proposed renames only")

    # dedup
    p_ded = sub.add_parser(
        "dedup",
        help="Detect (and optionally merge) duplicate receipt rows in the database",
    )
    p_ded.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_ded.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_ded.add_argument(
        "--window",
        metavar="DAYS",
        default=3,
        help="Max days between scan dates to consider rows duplicates (default: 3)",
    )
    p_ded.add_argument(
        "--merge",
        action="store_true",
        help="Merge fields into the best row and delete the rest (receipt files untouched)",
    )
    p_ded.add_argument(
        "--remove",
        action="store_true",
        help="Implies --merge; move duplicate artifacts to exhaust/duplicates and audit removal",
    )
    p_ded.add_argument(
        "--hash-only",
        action="store_true",
        help="Only consider exact file-hash duplicate groups",
    )

    # dedup-refs
    p_dref = sub.add_parser(
        "dedup-refs",
        help=(
            "Report receipts sharing an embedded reference ID (EFT/transaction/order/"
            "invoice number) across different merchant names — the same transaction "
            "saved as two different documents. Report-only; never modifies the database."
        ),
    )
    p_dref.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_dref.add_argument(
        "--dismiss",
        nargs=2,
        metavar=("KIND", "REF_ID"),
        help=(
            "Mark a match group as reviewed and not a real duplicate (e.g. a recurring "
            "tag number or shared invoice-series prefix) so it stops resurfacing. "
            "KIND/REF_ID come from a group's 'matching <kind> <ref_id>' header."
        ),
    )
    p_dref.add_argument(
        "--undismiss",
        nargs=2,
        metavar=("KIND", "REF_ID"),
        help="Clear a prior --dismiss so that group reappears",
    )
    p_dref.add_argument(
        "--note",
        metavar="TEXT",
        help="Optional note explaining why a group was dismissed (with --dismiss)",
    )
    p_dref.add_argument(
        "--show-dismissed",
        action="store_true",
        help="List previously dismissed match groups instead of scanning for new ones",
    )

    # consolidate
    p_con = sub.add_parser(
        "consolidate",
        help="Apply merchant aliases to existing DB rows and sidecars (no re-OCR)",
    )
    p_con.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_con.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_con.add_argument("--dry-run", action="store_true", help="Print changes without writing")

    # cleanup
    p_cln = sub.add_parser(
        "cleanup",
        help="Prune generated caches and retained local handoff files",
    )
    p_cln.add_argument("--root", metavar="PATH", help="Repo root to scan (default: this checkout)")
    p_cln.add_argument(
        "--finance-event-dir",
        dest="personal_finance_event_dir",
        metavar="PATH",
        help="Override the finance event directory (default: data/finance-events)",
    )
    p_cln.add_argument(
        "--pycache",
        action="store_true",
        help="Target Python __pycache__ directories and .pyc files",
    )
    p_cln.add_argument(
        "--finance-events",
        dest="personal_finance_events",
        action="store_true",
        help="Target old receipts-*.json finance handoff files",
    )
    p_cln.add_argument(
        "--all",
        action="store_true",
        help="Target all cleanup groups (default when no group is selected)",
    )
    p_cln.add_argument(
        "--keep-events",
        metavar="N",
        type=int,
        default=100,
        help="Newest finance receipts-*.json files to retain (default: 100)",
    )
    p_cln.add_argument(
        "--remove",
        action="store_true",
        help="Delete candidate files; without this, cleanup is a dry-run",
    )

    # audit
    p_aud = sub.add_parser("audit", help="List intake receipt files without processing them")
    p_aud.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")

    # daemon
    p_dmn = sub.add_parser(
        "daemon",
        help="Poll file inbox + email for new receipts continuously (systemd-compatible)",
    )
    p_dmn.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_dmn.add_argument(
        "--interval",
        metavar="SECONDS",
        type=int,
        help="Poll interval in seconds (default: poll_interval_seconds from settings, or 300)",
    )
    p_dmn.add_argument(
        "--install",
        action="store_true",
        help="Write a systemd user unit file and print activation instructions",
    )

    # email
    p_em = sub.add_parser(
        "email",
        help="Fetch receipt emails from Gmail via IMAP (shock-relay)",
    )
    p_em_sub = p_em.add_subparsers(dest="email_command", required=True)

    p_em_fetch = p_em_sub.add_parser("fetch", help="One-shot: fetch and process new receipt emails")
    p_em_fetch.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_em_fetch.add_argument("--dry-run", action="store_true", help="Show what would be fetched")
    p_em_fetch.add_argument(
        "--since-days", metavar="N", type=int, help="Override since_days from settings"
    )

    p_em_daemon = p_em_sub.add_parser(
        "daemon", help="Poll for new receipt emails continuously (systemd-compatible)"
    )
    p_em_daemon.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_em_daemon.add_argument(
        "--interval",
        metavar="SECONDS",
        type=int,
        help="Override poll_interval_seconds from settings",
    )

    p_em_status = p_em_sub.add_parser("status", help="Show email ingestion statistics")
    p_em_status.add_argument("--db", metavar="PATH", help="SQLite database path")

    p_em_prune = p_em_sub.add_parser(
        "prune-nonreceipts",
        help="Move already-ingested scheduled/upcoming email notices out of receipts",
    )
    p_em_prune.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_em_prune.add_argument("--receipt-dir", metavar="PATH", help="Root receipt directory")
    p_em_prune.add_argument("--dry-run", action="store_true", help="Show changes without writing")

    p_em_triage = p_em_sub.add_parser(
        "triage",
        help="File bulk/automated Inbox mail intake never examines (headers only; reversible)",
    )
    p_em_triage.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_em_triage.add_argument("--dry-run", action="store_true", help="Show decisions, move nothing")
    p_em_triage.add_argument(
        "--since-days", metavar="N", type=int, help="Override [email.triage] since_days"
    )
    p_em_sweep = p_em_sub.add_parser(
        "sweep",
        help="One-off triage of old Inbox mail: files promotions and notices (plans by default)",
    )
    p_em_sweep.add_argument("--db", metavar="PATH", help="SQLite database path")
    p_em_sweep.add_argument("--older-than-days", metavar="N", type=int, default=90)
    p_em_sweep.add_argument("--limit", metavar="N", type=int, default=200, help="Most to file")
    p_em_sweep.add_argument("--apply", action="store_true", help="File them, not just list them")

    # local mail index (review UI)
    p_mail = sub.add_parser("mail", help="Local searchable index of the mailbox (review UI)")
    p_mail_sub = p_mail.add_subparsers(dest="mail_command", required=True)
    p_mail_sync = p_mail_sub.add_parser(
        "sync", help="Index new mail and refresh labels/read state (read-only on the mailbox)"
    )
    p_mail_sync.add_argument("--since-days", type=int, default=365, help="Look-back window")
    p_mail_sync.add_argument("--limit", type=int, default=500, help="Max new messages per run")
    p_mail_sync.add_argument(
        "--time-budget", type=float, default=None, metavar="SECONDS", help="Stop gracefully after"
    )
    p_mail_search = p_mail_sub.add_parser("search", help="Full-text search the index")
    p_mail_search.add_argument("query")
    p_mail_search.add_argument("--queue", help="needs, promos, notices, receipts, archive, ...")
    p_mail_search.add_argument("--limit", type=int, default=25)
    p_mail_sub.add_parser("stats", help="Message counts per review queue")
    p_mail_embed = p_mail_sub.add_parser(
        "embed", help="Embed new/changed indexed mail with a local model (semantic search)"
    )
    p_mail_embed.add_argument("--limit", type=int, default=None, help="Max messages this run")
    p_mail_embed.add_argument(
        "--excerpt-only",
        action="store_true",
        help="Do not read the mailbox: use stored bodies, else the stored excerpt",
    )
    p_mail_bodies = p_mail_sub.add_parser(
        "bodies",
        help="Keep a local copy of every readable message body (read-only on the mailbox)",
    )
    p_mail_bodies.add_argument("--limit", type=int, default=None, help="Max messages this run")
    p_mail_archive = p_mail_sub.add_parser(
        "archive",
        help="Compress old mail bodies harder with age; staged deletion is opt-in (plans by default)",
    )
    p_mail_archive.add_argument("--apply", action="store_true", help="Do it, not just plan it")
    p_mail_semantic = p_mail_sub.add_parser(
        "semantic", help="Search the indexed mail by meaning (needs 'mail embed' first)"
    )
    p_mail_semantic.add_argument("query")
    p_mail_semantic.add_argument("--queue", help="needs, promos, notices, receipts, archive, ...")
    p_mail_semantic.add_argument("--limit", type=int, default=10)
    p_mail_semantic.add_argument(
        "--live-only", action="store_true", help="Skip mail that has left the mailbox"
    )
    p_mail_semantic.add_argument(
        "--excerpt", action="store_true", help="Show the stored excerpt under each hit"
    )

    # semantic search over OCR text
    p_ocr = sub.add_parser("ocr", help="Semantic search over OCR'd receipts, letters and documents")
    p_ocr_sub = p_ocr.add_subparsers(dest="ocr_command", required=True)
    p_ocr_embed = p_ocr_sub.add_parser(
        "embed", help="Embed new/changed OCR text with a local model (reads data/intake.db only)"
    )
    p_ocr_embed.add_argument(
        "--kind", action="append", choices=("receipts", "letters", "documents"), help="Repeatable"
    )
    p_ocr_embed.add_argument("--limit", type=int, default=None, help="Max rows this run")
    p_ocr_semantic = p_ocr_sub.add_parser("semantic", help="Search OCR text by meaning")
    p_ocr_semantic.add_argument("query")
    p_ocr_semantic.add_argument("--kind", choices=("receipts", "letters", "documents"))
    p_ocr_semantic.add_argument("--limit", type=int, default=10)
    p_ocr_semantic.add_argument(
        "--excerpt", action="store_true", help="Show the start of the OCR text under each hit"
    )

    # photos and documents intake did not file
    p_lib = sub.add_parser("library", help="Sort and index photos and documents on this server")
    p_lib_sub = p_lib.add_subparsers(dest="library_command", required=True)
    p_lib_scan = p_lib_sub.add_parser("scan", help="Read new/changed files under [library] roots")
    p_lib_scan.add_argument("--limit", type=int, default=None, help="Max files this run")
    p_lib_scan.add_argument("--retry-errors", action="store_true", help="Reread failed files")
    p_lib_embed = p_lib_sub.add_parser("embed", help="Embed scanned files for 'intake search'")
    p_lib_embed.add_argument("--limit", type=int, default=None, help="Max files this run")
    p_lib_sub.add_parser("summary", help="Counts by folder and kind")
    p_lib_places = p_lib_sub.add_parser(
        "places", help="Download GeoNames country files to name where photos were taken"
    )
    p_lib_places.add_argument("countries", nargs="+", help="Two-letter country codes")
    p_lib_browse = p_lib_sub.add_parser("browse", help="List one folder as JSON")
    p_lib_browse.add_argument("--offset", type=int, default=0)
    p_lib_browse.add_argument("path", nargs="?", default="")
    p_lib_mark = p_lib_sub.add_parser("mark", help="Include, exclude or clear a folder")
    p_lib_mark.add_argument("mark", choices=("include", "exclude", "clear"))
    p_lib_mark.add_argument("path")
    p_lib_sub.add_parser("index", help="Scan and embed everything selected")
    p_lib_sub.add_parser("status", help="How the indexing run is going, as JSON")
    for name, extra, text in (
        ("mkdir", ("path", "name"), "Create a folder"),
        ("rename", ("path", "name"), "Rename a file or folder"),
        ("move", ("path", "folder"), "Move a file or folder"),
        ("put", ("source", "path", "name"), "Copy a file into a folder"),
        ("trash", ("path",), "Move a file or folder to the trash"),
        ("restore", ("id",), "Restore from the trash"),
        ("trashed", (), "List the trash as JSON"),
        ("thumb", ("path",), "Make a preview image"),
    ):
        p_change = p_lib_sub.add_parser(name, help=text)
        for positional in extra:
            p_change.add_argument(positional)
    p_lib_schedule = p_lib_sub.add_parser("schedule", help="Install the nightly indexing timer")
    p_lib_schedule.add_argument("--on-calendar", default="*-*-* 03:30:00")

    # one semantic query over mail, OCR and files together
    p_search = sub.add_parser(
        "search", help="Semantic search over mail and OCR'd scans together (local model)"
    )
    p_search.add_argument("query")
    p_search.add_argument(
        "--source",
        action="append",
        choices=("mail", "ocr", "files"),
        help="Repeatable; default all",
    )
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument(
        "--live-only", action="store_true", help="Skip mail that has left the mailbox"
    )
    p_search.add_argument(
        "--excerpt", action="store_true", help="Show the stored text under each hit"
    )
    p_search.add_argument(
        "--json", action="store_true", help="Print one JSON document (for other programs)"
    )
    p_show = sub.add_parser(
        "show", help="Print the full record behind a search hit (read-only; mail is only peeked)"
    )
    p_show.add_argument("source", choices=("mail", "receipts", "letters", "documents", "files"))
    p_show.add_argument("id", help="The id a search result reports")
    p_show.add_argument(
        "--no-mailbox", action="store_true", help="Mail: use the saved excerpt, skip the mailbox"
    )
    p_show.add_argument("--json", action="store_true", help="Print one JSON document")

    # promotions digest
    p_promos = sub.add_parser(
        "promos", help="Summarize the marketing mail triage filed (read-only, local model)"
    )
    p_promos_sub = p_promos.add_subparsers(dest="promos_command", required=True)
    p_promos_digest = p_promos_sub.add_parser(
        "digest", help="Write (and optionally email) a digest"
    )
    p_promos_digest.add_argument("--since-days", type=int, default=14, help="Look-back window")
    p_promos_digest.add_argument("--limit", type=int, default=60, help="Most recent N messages")
    p_promos_digest.add_argument("--output-dir", metavar="PATH", help="Report root")
    p_promos_digest.add_argument("--send", action="store_true", help="Email to [gmail].recipient")
    p_promos_digest.add_argument(
        "--no-html", action="store_true", help="Skip the rendered HTML copy (Markdown only)"
    )
    p_promos_digest.add_argument(
        "--no-model", action="store_true", help="Skip the local model; use extracted facts only"
    )
    p_promos_digest.add_argument(
        "--install-timer", action="store_true", help="Install the weekly email timer"
    )
    p_promos_digest.add_argument(
        "--on-calendar",
        default="Sun *-*-* 19:00:00",
        help="systemd OnCalendar for --install-timer (default: Sundays at 19:00)",
    )

    # career mail
    p_career = sub.add_parser("career", help="Capture employer follow-ups in the career repo")
    p_career_sub = p_career.add_subparsers(dest="career_command", required=True)
    p_career_fetch = p_career_sub.add_parser("fetch", help="Scan employer mail for actions")
    p_career_fetch.add_argument("--dry-run", action="store_true")
    p_career_fetch.add_argument(
        "--refile",
        action="store_true",
        help="also label messages saved earlier ([career].file_mail)",
    )
    p_career_reclassify = p_career_sub.add_parser(
        "reclassify", help="Re-run classification on saved career records and relabel their mail"
    )
    p_career_reclassify.add_argument("--dry-run", action="store_true")
    p_career_sub.add_parser("list", help="List saved career follow-ups")

    args = parser.parse_args()
    settings = _load_settings()
    from intake import location

    location.configure(settings)

    from intake.logsetup import setup_file_logging  # noqa: PLC0415

    setup_file_logging(settings, base_dir=_REPO_ROOT)

    from intake.purchaser import register_purchaser_aliases  # noqa: PLC0415

    register_purchaser_aliases(settings.get("purchaser_aliases", {}))

    if args.command == "process":
        _cmd_process(args, settings)
    elif args.command == "report":
        _cmd_report(args, settings)
    elif args.command == "newsletter":
        _cmd_newsletter(args, settings)
    elif args.command == "promos":
        _cmd_promos(args, settings)
    elif args.command == "mail":
        _cmd_mail(args, settings)
    elif args.command == "serve":
        _cmd_serve(args, settings)
    elif args.command == "backfill":
        _cmd_backfill(args, settings)
    elif args.command == "translate":
        if args.translate_command == "text":
            _cmd_translate_text(args, settings)
        elif args.translate_command == "receipt":
            _cmd_translate_receipt(args, settings)
        elif args.translate_command == "backfill":
            _cmd_translate_backfill(args, settings)
    elif args.command == "itemize":
        _cmd_itemize(args, settings)
    elif args.command == "certify":
        _cmd_certify(args, settings)
    elif args.command == "staff":
        _cmd_staff(args, settings)
    elif args.command == "normalize-purchasers":
        _cmd_normalize_purchasers(args, settings)
    elif args.command == "merge":
        _cmd_merge(args, settings)
    elif args.command == "exhaust":
        _cmd_exhaust(args, settings)
    elif args.command == "review":
        _cmd_review(args, settings)
    elif args.command == "suppress":
        _cmd_suppress(args, settings)
    elif args.command == "correct":
        _cmd_correct(args, settings)
    elif args.command == "history":
        _cmd_history(args, settings)
    elif args.command == "normalize-filenames":
        _cmd_normalize_filenames(args, settings)
    elif args.command == "dedup":
        _cmd_dedup(args, settings)
    elif args.command == "dedup-refs":
        _cmd_dedup_refs(args, settings)
    elif args.command == "consolidate":
        _cmd_consolidate(args, settings)
    elif args.command == "cleanup":
        _cmd_cleanup(args, settings)
    elif args.command == "audit":
        _cmd_audit(args, settings)
    elif args.command == "email":
        _cmd_email(args, settings)
    elif args.command == "career":
        _cmd_career(args, settings)
    elif args.command == "amounts":
        _cmd_amounts(args, settings)
    elif args.command == "locations":
        _cmd_locations(args, settings)
    elif args.command == "ocr":
        _cmd_ocr(args, settings)
    elif args.command == "library":
        _cmd_library(args, settings)
    elif args.command == "search":
        _cmd_search(args, settings)
    elif args.command == "show":
        _cmd_show(args, settings)
    elif args.command == "daemon":
        _cmd_daemon(args, settings)


if __name__ == "__main__":
    main()
