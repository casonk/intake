"""Age out the local mail store: compress bodies harder as mail ages, delete only in stages.

Compression is lossless and always on. A body is stored plain while it is recent, packed with zlib
once it is older than ``zlib_after_days``, and with lzma (a higher ratio) after ``lzma_after_days``;
it is restored transparently when read. Nothing is lost by compressing.

Deletion is opt-in (``[mail_archive] delete = true``) and happens in stages by a message's age,
each stage removing one more layer and keeping the rest::

    stage 1 (first age, default 5 years)   the full body
    stage 2 (10 years)                     the saved excerpt and summary
    stage 3 (15 years)                     the search vectors (no longer found by meaning)
    stage 4 (25 years)                     the index record (a tombstone stops sync re-adding it)

Between lossless compression and deletion sits an opt-in **lossy** step (``lossy = true``): a body
older than ``condense_after_years`` is condensed to the text unique to the message (quoted replies,
forwarded chains, signatures and link lists dropped, capped at a few thousand characters). Mail
that has left the mailbox waits ``gone_wait_years`` longer, because its local copy is then the only
one; for mail still in Gmail the original stays there and opening the message restores it.

Retention follows **last access** as well as age. A message you open is recorded, and its effective
age becomes the shorter of its real age and the time since you last opened it: a twelve-year-old
message opened yesterday is treated as new (opening it also restores a compressed body to plain),
and goes back down the tiers only after it has sat untouched for as long as a new one would.

OCR text is not archived: the pipeline reads ``raw_text`` for every receipt (reference ids,
purchaser detection, translation), so it stays as it is. What ages is the scans' search vectors,
retired after ``ocr_vector_years`` (opt-in, with ``delete``); the scan, its text and its file stay.

The mailbox is never touched. A run only plans unless ``apply`` is set.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from intake import mailindex

DEFAULT_ZLIB_DAYS = 180
DEFAULT_LZMA_DAYS = 730
DEFAULT_DELETE_YEARS = (5, 10, 15, 25)
DEFAULT_OCR_VECTOR_YEARS = 15
DEFAULT_CONDENSE_YEARS = 3.0
DEFAULT_GONE_WAIT_YEARS = 1.0
DEFAULT_FINANCE_CONDENSE_YEARS = 10.0
DEFAULT_FINANCE_LABELS = ("intake/processed",)
CONDENSED_MAX_CHARS = 4000
CONDENSED_MIN_CHARS = 40
STAGE_NAMES = {
    1: "full body",
    2: "excerpt and summary",
    3: "search vectors",
    4: "index record",
}
RUN_EVERY_SECONDS = 24 * 3600


class ArchiveError(Exception):
    """The settings are not usable."""


@dataclass(frozen=True)
class Policy:
    zlib_after_days: int = DEFAULT_ZLIB_DAYS
    lzma_after_days: int = DEFAULT_LZMA_DAYS
    delete: bool = False
    delete_years: tuple[int, ...] = DEFAULT_DELETE_YEARS
    auto: bool = True
    ocr_vector_years: int = DEFAULT_OCR_VECTOR_YEARS  # 0 keeps every scan's vectors
    count_file_reads: bool = True  # a scan read through Snowbridge counts as opened
    lossy: bool = False
    condense_after_years: float = DEFAULT_CONDENSE_YEARS
    gone_wait_years: float = DEFAULT_GONE_WAIT_YEARS
    finance_condense_years: float = DEFAULT_FINANCE_CONDENSE_YEARS  # receipts and payments
    finance_labels: tuple[str, ...] = DEFAULT_FINANCE_LABELS

    def codec_for(self, age_days: float) -> str:
        if age_days >= self.lzma_after_days:
            return "lzma"
        if age_days >= self.zlib_after_days:
            return "zlib"
        return "none"

    def stage_for(self, age_days: float) -> int:
        return sum(age_days >= years * 365.25 for years in self.delete_years)


@dataclass
class Report:
    condensed: int = 0
    compressed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    stages: dict[int, int] = field(default_factory=dict)  # stage -> messages moved to it
    vectors_pending: int = 0  # stage 3 reached, but no vector store was available
    held_back: int = 0  # old enough to move, but opened recently
    applied: bool = False


@dataclass
class OcrReport:
    restored: int = 0  # retired scans opened since, whose vectors come back on the next embed
    retired: int = 0  # scans whose search vectors were (or would be) retired
    held_back: int = 0  # old enough to retire, but opened recently
    applied: bool = False


def policy_from(settings: dict) -> Policy:
    cfg = settings.get("mail_archive")
    cfg = cfg if isinstance(cfg, dict) else {}
    finance_labels = cfg.get("finance_labels", DEFAULT_FINANCE_LABELS)
    if not (
        isinstance(finance_labels, list | tuple)
        and finance_labels
        and all(isinstance(x, str) and x.strip() for x in finance_labels)
    ):
        raise ArchiveError(
            '[mail_archive] finance_labels must be a non-empty list of label names, like ["a/b"]'
        )
    try:
        years = tuple(int(y) for y in cfg.get("delete_after_years", DEFAULT_DELETE_YEARS))
        policy = Policy(
            zlib_after_days=int(cfg.get("zlib_after_days", DEFAULT_ZLIB_DAYS)),
            lzma_after_days=int(cfg.get("lzma_after_days", DEFAULT_LZMA_DAYS)),
            delete=cfg.get("delete", False) is True,
            delete_years=years,
            auto=cfg.get("auto", True) is not False,
            ocr_vector_years=int(cfg.get("ocr_vector_years", DEFAULT_OCR_VECTOR_YEARS)),
            count_file_reads=cfg.get("count_file_reads", True) is not False,
            lossy=cfg.get("lossy", False) is True,
            condense_after_years=float(cfg.get("condense_after_years", DEFAULT_CONDENSE_YEARS)),
            gone_wait_years=float(cfg.get("gone_wait_years", DEFAULT_GONE_WAIT_YEARS)),
            finance_condense_years=float(
                cfg.get("finance_condense_years", DEFAULT_FINANCE_CONDENSE_YEARS)
            ),
            finance_labels=tuple(finance_labels),
        )
    except (TypeError, ValueError) as exc:
        raise ArchiveError(f"[mail_archive] has a value that is not a number: {exc}") from exc
    if not 0 < policy.zlib_after_days <= policy.lzma_after_days:
        raise ArchiveError("[mail_archive] needs 0 < zlib_after_days <= lzma_after_days")
    if policy.condense_after_years <= 0 or policy.gone_wait_years < 0:
        raise ArchiveError("[mail_archive] condense_after_years must be positive")
    if policy.finance_condense_years < policy.condense_after_years:
        raise ArchiveError("[mail_archive] finance_condense_years must not be shorter")
    condense_by = policy.finance_condense_years + policy.gone_wait_years
    first_delete = policy.delete_years[0] if policy.delete_years else None
    if policy.lossy and policy.delete and first_delete is not None and condense_by >= first_delete:
        raise ArchiveError(
            "[mail_archive] with lossy and delete both on, condensing (finance_condense_years plus "
            "gone_wait_years) must come before the first deletion stage"
        )
    if policy.ocr_vector_years < 0:
        raise ArchiveError("[mail_archive] ocr_vector_years must be 0 (never) or positive")
    if (
        len(years) > len(STAGE_NAMES)
        or list(years) != sorted(set(years))
        or any(y <= 0 for y in years)
    ):
        raise ArchiveError(
            f"[mail_archive] delete_after_years must be up to {len(STAGE_NAMES)} increasing "
            "positive years"
        )
    return policy


_REPLY_HEAD = re.compile(
    r"^(?:on .{5,200} wrote:|-{2,}\s*(?:original message|forwarded message)|_{5,}$|"
    r"begin forwarded message|from:\s.+|sent:\s.+)$",
    re.IGNORECASE,
)
_URL_ONLY = re.compile(r"^\W*(?:https?://|www\.)\S+\W*$", re.IGNORECASE)


def condense_text(text: str) -> str:
    """The text that is unique to a message: no quoted replies, forwarded chains, signatures or
    bare links, blank runs collapsed, capped. Never empty: a body that would shrink to almost
    nothing keeps its first part instead."""
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "--" or stripped == "-- ":  # signature delimiter
            break
        if _REPLY_HEAD.match(stripped):
            break  # everything after a reply header is the earlier thread
        if stripped.startswith(">") or _URL_ONLY.match(stripped):
            continue
        if not stripped and (not kept or not kept[-1]):
            continue
        kept.append(stripped)
    out = "\n".join(kept).strip()
    if len(out) < CONDENSED_MIN_CHARS:
        out = text.strip()
    return out[:CONDENSED_MAX_CHARS]


def _is_finance(row, policy: Policy) -> bool | None:
    """A receipt or payment message: it carries one of the ``finance_labels``.

    None when the stored labels cannot be read, so it could be either.
    """
    try:
        stored = json.loads(row["labels"] or "[]")
    except ValueError:
        return None
    if not isinstance(stored, list):
        return None
    labels = {str(x).lower() for x in stored}
    return any(name.lower() in labels for name in policy.finance_labels)


def _days_since(raw: str | None, now: datetime) -> float | None:
    try:
        when = datetime.fromisoformat(raw or "")
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((now - when).total_seconds() / 86400, 0.0)


def _age_days(row, now: datetime) -> float:
    return _days_since(row["sent_at"] or row["first_indexed_at"], now) or 0.0


def _effective_days(age: float, last_accessed: str | None, now: datetime) -> float:
    """The age retention acts on: the real age, or the time since last opened if that is shorter."""
    idle = _days_since(last_accessed, now) if last_accessed else None
    return age if idle is None else min(age, idle)


def run(
    conn,
    policy: Policy,
    *,
    apply: bool = False,
    now: datetime | None = None,
    delete_vectors: Callable[[list[str]], object] | None = None,
) -> Report:
    """Compress what is old enough and, if allowed, delete the next stage (plan unless *apply*)."""
    now = now or datetime.now(UTC)
    report = Report(applied=apply)
    rank = {name: n for n, name in enumerate(mailindex.CODECS)}

    for row in conn.execute(
        "SELECT b.gm_msgid, b.body, b.codec, b.data, b.condensed, m.sent_at, m.first_indexed_at, "
        "m.gone, m.archive_stage, m.labels, a.last_accessed_at FROM bodies b "
        "JOIN messages m ON m.gm_msgid = b.gm_msgid "
        "LEFT JOIN access a ON a.source = 'mail' AND a.ref = b.gm_msgid"
    ).fetchall():
        age = _age_days(row, now)
        effective = _effective_days(age, row["last_accessed_at"], now)
        target = policy.codec_for(effective)
        condense = False
        finance = _is_finance(row, policy)
        # Condensing cannot be undone, so a message whose labels are unreadable is never condensed.
        if (
            policy.lossy
            and finance is not None
            and not row["condensed"]
            and row["archive_stage"] == 0
        ):
            years = policy.finance_condense_years if finance else policy.condense_after_years
            wait = (years + (policy.gone_wait_years if row["gone"] else 0)) * 365.25
            condense = effective >= wait
            report.held_back += int(not condense and age >= wait)
        if not condense and rank[target] <= rank[row["codec"]]:
            report.held_back += int(rank[policy.codec_for(age)] > rank[row["codec"]])
            continue
        text = mailindex.unpack_body(row["body"], row["codec"], row["data"])
        if condense:
            text = condense_text(text)
            report.condensed += 1
        target = target if rank[target] > rank[row["codec"]] else row["codec"]
        packed_text, packed = mailindex.pack_body(text, target)
        before = len(row["data"]) if row["data"] is not None else len(row["body"].encode())
        after = len(packed) if packed is not None else len(packed_text.encode())
        report.compressed += int(target != row["codec"])
        report.bytes_before += before
        report.bytes_after += after
        if apply:
            conn.execute(
                "UPDATE bodies SET body=?, codec=?, data=?, condensed=? WHERE gm_msgid=?",
                (packed_text, target, packed, int(condense or row["condensed"]), row["gm_msgid"]),
            )

    if policy.delete and policy.delete_years:
        _delete_stages(conn, policy, report, now, apply, delete_vectors)

    if apply:
        mailindex.set_meta(conn, "last_archive", now.isoformat(timespec="seconds"))
        conn.commit()
        if report.compressed or report.condensed or report.stages:
            with contextlib.suppress(Exception):  # reclaim the freed pages; a busy db retries later
                conn.execute("VACUUM")
    return report


def _delete_stages(conn, policy, report, now, apply, delete_vectors) -> None:
    rows = conn.execute(
        "SELECT m.gm_msgid, m.uid, m.sent_at, m.first_indexed_at, m.archive_stage, "
        "a.last_accessed_at FROM messages m "
        "LEFT JOIN access a ON a.source = 'mail' AND a.ref = m.gm_msgid"
    ).fetchall()
    wanted = {}
    for r in rows:
        age = _age_days(r, now)
        wanted[r["gm_msgid"]] = policy.stage_for(_effective_days(age, r["last_accessed_at"], now))
        report.held_back += int(
            policy.stage_for(age) > r["archive_stage"]
            and wanted[r["gm_msgid"]] <= r["archive_stage"]
        )
    stage_of = {r["gm_msgid"]: r["archive_stage"] for r in rows}
    uid_of = {r["gm_msgid"]: r["uid"] for r in rows}
    for stage in range(1, len(policy.delete_years) + 1):
        ids = [g for g, w in wanted.items() if w >= stage and stage_of[g] == stage - 1]
        if not ids:
            continue
        if stage == 3 and delete_vectors is None:
            report.vectors_pending += len(ids)
            for g in ids:  # held at stage 2 so a later run with a vector store finishes it
                wanted[g] = 2
            continue
        report.stages[stage] = len(ids)
        for g in ids:
            stage_of[g] = stage
        if not apply:
            continue
        if stage == 3:
            delete_vectors(ids)  # type: ignore[misc]
        for chunk_start in range(0, len(ids), 500):
            chunk = ids[chunk_start : chunk_start + 500]
            marks = ",".join("?" * len(chunk))
            if stage == 1:
                conn.execute(f"DELETE FROM bodies WHERE gm_msgid IN ({marks})", chunk)
            elif stage == 2:
                conn.execute(
                    f"UPDATE messages SET excerpt='', summary='' WHERE gm_msgid IN ({marks})",
                    chunk,
                )
            elif stage == 4:
                conn.executemany(
                    "INSERT OR REPLACE INTO tombstones (gm_msgid, uid, deleted_at) "
                    "VALUES (?, ?, ?)",
                    [(g, uid_of[g], now.isoformat(timespec="seconds")) for g in chunk],
                )
                conn.execute(f"DELETE FROM bodies WHERE gm_msgid IN ({marks})", chunk)
                conn.execute(f"DELETE FROM messages WHERE gm_msgid IN ({marks})", chunk)
            if stage != 4:
                conn.execute(
                    f"UPDATE messages SET archive_stage=? WHERE gm_msgid IN ({marks})",
                    [stage, *chunk],
                )


def _file_read_at(root: Path | None, row) -> str | None:
    """When a scan's file was last read (a view through Snowbridge counts), if it can be told."""
    from intake import semantic_all  # noqa: PLC0415

    relative = semantic_all.scan_relative(row)
    if root is None or relative is None:
        return None
    try:
        stamp = (root / relative).stat().st_atime
    except OSError:
        return None
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


def _later(first: str | None, second: str | None) -> str | None:
    return max((x for x in (first, second) if x), default=None)


def run_ocr(
    ocr_conn,
    index_conn,
    policy: Policy,
    *,
    apply: bool = False,
    now: datetime | None = None,
    delete_vectors: Callable[[list[str]], object] | None = None,
    receipt_root: Path | None = None,
) -> OcrReport:
    """Retire the search vectors of scans that are old and have not been opened for as long.

    "Opened" is any of: the search viewer or ``intake show``, or the scan's file being read through
    Snowbridge (its last-read time, when ``count_file_reads`` is on and the share is mounted). A
    stray read only ever delays retirement. A retired scan that is read again is brought back.

    Only vectors go (and only with ``delete`` on): the scan, its OCR text, its row and its file
    are never touched, and a restored scan's vectors return on the next ``ocr embed``.
    """
    from intake import semantic_ocr  # noqa: PLC0415

    now = now or datetime.now(UTC)
    report = OcrReport(applied=apply)
    if not (policy.delete and policy.ocr_vector_years):
        return report
    root = receipt_root if policy.count_file_reads else None
    threshold = policy.ocr_vector_years * 365.25
    retired = {
        f"{r['kind']}:{r['row_id']}": r["retired_at"]
        for r in index_conn.execute("SELECT kind, row_id, retired_at FROM ocr_retired")
    }
    opened = {
        r["ref"]: r["last_accessed_at"]
        for r in index_conn.execute("SELECT ref, last_accessed_at FROM access WHERE source='ocr'")
    }
    due_keys: list[str] = []
    restore_keys: list[str] = []
    for kind in semantic_ocr.KINDS:
        for row in ocr_conn.execute(
            f"SELECT id, scan_date, filename, receipt_dir FROM {kind}"
        ).fetchall():
            key = semantic_ocr.key_of(kind, row["id"])
            last = _later(opened.get(key), _file_read_at(root, row))
            if key in retired:
                if last and last > retired[key]:
                    restore_keys.append(key)
                continue
            age = _days_since(row["scan_date"], now) or 0.0
            if age < threshold:
                continue
            if _effective_days(age, last, now) < threshold:
                report.held_back += 1
                continue
            due_keys.append(key)
    report.retired = len(due_keys)
    report.restored = len(restore_keys)
    if apply and restore_keys:
        index_conn.executemany(
            "DELETE FROM ocr_retired WHERE kind=? AND row_id=?",
            [(k.split(":")[0], int(k.split(":")[1])) for k in restore_keys],
        )
        index_conn.commit()
    if apply and due_keys:
        if delete_vectors is None:
            report.retired = 0
            return report
        delete_vectors(due_keys)
        stamp = now.isoformat(timespec="seconds")
        index_conn.executemany(
            "INSERT OR REPLACE INTO ocr_retired (kind, row_id, retired_at) VALUES (?, ?, ?)",
            [(k.split(":")[0], int(k.split(":")[1]), stamp) for k in due_keys],
        )
        index_conn.commit()
    return report


def due(conn, now: datetime | None = None) -> bool:
    last = mailindex.get_meta(conn, "last_archive")
    if not last:
        return True
    try:
        then = datetime.fromisoformat(last)
    except ValueError:
        return True
    return ((now or datetime.now(UTC)) - then).total_seconds() >= RUN_EVERY_SECONDS


def run_if_due(conn, settings: dict, *, delete_vectors=None) -> Report | None:
    """The daemon's daily pass: apply the policy once a day when ``[mail_archive] auto`` is on."""
    policy = policy_from(settings)
    if not policy.auto or not due(conn):
        return None
    return run(conn, policy, apply=True, delete_vectors=delete_vectors)
