"""Age out the local mail store: compress bodies harder as mail ages, delete only in stages.

Compression is lossless and always on. A body is stored plain while it is recent, packed with zlib
once it is older than ``zlib_after_days``, and with lzma (a higher ratio) after ``lzma_after_days``;
it is restored transparently when read. Nothing is lost by compressing.

Deletion is opt-in (``[mail_archive] delete = true``) and happens in stages by a message's age,
each stage removing one more layer and keeping the rest::

    stage 1 (first age, default 5 years)   the full body
    stage 2 (10 years)                     the saved excerpt and summary
    stage 3 (15 years)                     the search vectors (no longer found by meaning)
    stage 4 (25 years)                     the index record (a tombstone keeps sync from re-adding it)

The mailbox is never touched. A run only plans unless ``apply`` is set.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from intake import mailindex

DEFAULT_ZLIB_DAYS = 180
DEFAULT_LZMA_DAYS = 730
DEFAULT_DELETE_YEARS = (5, 10, 15, 25)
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
    compressed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    stages: dict[int, int] = field(default_factory=dict)  # stage -> messages moved to it
    vectors_pending: int = 0  # stage 3 reached, but no vector store was available
    applied: bool = False


def policy_from(settings: dict) -> Policy:
    cfg = settings.get("mail_archive")
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        years = tuple(int(y) for y in cfg.get("delete_after_years", DEFAULT_DELETE_YEARS))
        policy = Policy(
            zlib_after_days=int(cfg.get("zlib_after_days", DEFAULT_ZLIB_DAYS)),
            lzma_after_days=int(cfg.get("lzma_after_days", DEFAULT_LZMA_DAYS)),
            delete=cfg.get("delete", False) is True,
            delete_years=years,
            auto=cfg.get("auto", True) is not False,
        )
    except (TypeError, ValueError) as exc:
        raise ArchiveError(f"[mail_archive] has a value that is not a number: {exc}") from exc
    if not 0 < policy.zlib_after_days <= policy.lzma_after_days:
        raise ArchiveError("[mail_archive] needs 0 < zlib_after_days <= lzma_after_days")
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


def _age_days(row, now: datetime) -> float:
    raw = row["sent_at"] or row["first_indexed_at"] or ""
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((now - when).total_seconds() / 86400, 0.0)


def run(
    conn,
    policy: Policy,
    *,
    apply: bool = False,
    now: datetime | None = None,
    delete_vectors: Callable[[list[str]], object] | None = None,
) -> Report:
    """Compress what is old enough and, if allowed, delete the next stage; plan only unless *apply*."""
    now = now or datetime.now(UTC)
    report = Report(applied=apply)
    rank = {name: n for n, name in enumerate(mailindex.CODECS)}

    for row in conn.execute(
        "SELECT b.gm_msgid, b.body, b.codec, b.data, m.sent_at, m.first_indexed_at "
        "FROM bodies b JOIN messages m ON m.gm_msgid = b.gm_msgid"
    ).fetchall():
        target = policy.codec_for(_age_days(row, now))
        if rank[target] <= rank[row["codec"]]:
            continue
        text = mailindex.unpack_body(row["body"], row["codec"], row["data"])
        packed_text, packed = mailindex.pack_body(text, target)
        before = len(row["data"]) if row["data"] is not None else len(row["body"].encode())
        after = len(packed) if packed is not None else len(packed_text.encode())
        report.compressed += 1
        report.bytes_before += before
        report.bytes_after += after
        if apply:
            conn.execute(
                "UPDATE bodies SET body=?, codec=?, data=? WHERE gm_msgid=?",
                (packed_text, target, packed, row["gm_msgid"]),
            )

    if policy.delete and policy.delete_years:
        _delete_stages(conn, policy, report, now, apply, delete_vectors)

    if apply:
        mailindex.set_meta(conn, "last_archive", now.isoformat(timespec="seconds"))
        conn.commit()
        if report.compressed or report.stages:
            with contextlib.suppress(Exception):  # reclaim the freed pages; a busy db retries later
                conn.execute("VACUUM")
    return report


def _delete_stages(conn, policy, report, now, apply, delete_vectors) -> None:
    rows = conn.execute(
        "SELECT gm_msgid, uid, sent_at, first_indexed_at, archive_stage FROM messages"
    ).fetchall()
    wanted = {r["gm_msgid"]: policy.stage_for(_age_days(r, now)) for r in rows}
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
                conn.execute(f"DELETE FROM bodies WHERE gm_msgid IN ({marks})", chunk)  # noqa: S608
            elif stage == 2:
                conn.execute(
                    f"UPDATE messages SET excerpt='', summary='' WHERE gm_msgid IN ({marks})",  # noqa: S608
                    chunk,
                )
            elif stage == 4:
                conn.executemany(
                    "INSERT OR REPLACE INTO tombstones (gm_msgid, uid, deleted_at) "
                    "VALUES (?, ?, ?)",
                    [(g, uid_of[g], now.isoformat(timespec="seconds")) for g in chunk],
                )
                conn.execute(f"DELETE FROM bodies WHERE gm_msgid IN ({marks})", chunk)  # noqa: S608
                conn.execute(f"DELETE FROM messages WHERE gm_msgid IN ({marks})", chunk)  # noqa: S608
            if stage != 4:
                conn.execute(
                    f"UPDATE messages SET archive_stage=? WHERE gm_msgid IN ({marks})",  # noqa: S608
                    [stage, *chunk],
                )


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
