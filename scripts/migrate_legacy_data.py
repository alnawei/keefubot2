"""Zero-touch legacy data backup, WAL-safe copy-migration, queue-aware rollback checks, and recovery export.

Safety guarantees:
- NEVER opens original legacy SQLite files with sqlite3.connect (prevents creating or
  mutating -shm/-wal sidecars in the legacy directory).
- Copies source + sidecars (-wal/-shm) via pure read-only binary copy into an isolated
  temp staging directory, runs PRAGMA integrity_check and sqlite3.backup() FROM staging
  into target (folding all committed un-checkpointed WAL frames into a clean target file).
- Validates PicklePersistence deserialization alongside SQLite files so business DB,
  durable inbox, and Pickle backups remain mutually consistent with a manifest.json.
- Enforces strict Update queue rollback gates:
  1) Program rollback is BLOCKED if inbox has pending/processing rows OR if next_offset
     has advanced (Telegram servers already acknowledged updates < next_offset, which
     legacy Bot1/Bot3 run_polling() CANNOT recover).
  2) Provides export-unprocessed-updates for zero-silent-loss recovery & manual audit.
  3) Provides export-for-rollback for controlled maintenance-window rollback preparation.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import pickle
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class FileMigrationRecord:
    kind: str
    source: str
    target: str
    source_sha256: str
    target_sha256: str
    wal_present: bool
    wal_sha256: Optional[str]
    row_counts: dict[str, int]


@dataclass(frozen=True)
class MigrationReport:
    bot_id: str
    backup_archive: str
    target_dir: str
    files: list[FileMigrationRecord]


@dataclass(frozen=True)
class QueueRollbackAudit:
    bot_id: str
    inbox_exists: bool
    pending_count: int
    processing_count: int
    done_count: int
    next_offset: Optional[int]
    offset_advanced: bool
    safe_for_program_rollback: bool
    blocking_reasons: list[str]


@dataclass(frozen=True)
class UnprocessedUpdateExport:
    bot_id: str
    export_file: str
    total_unprocessed: int
    pending_count: int
    processing_count: int
    next_offset: Optional[int]
    items: list[dict[str, Any]]


@dataclass(frozen=True)
class RollbackExportReport:
    bot_id: str
    export_dir: str
    business_row_counts: dict[str, int]
    inbox_row_counts: dict[str, int]
    inbox_pending_count: int
    inbox_processing_count: int
    inbox_done_count: int
    inbox_next_offset: Optional[int]
    unprocessed_export_file: Optional[str]
    pickle_verified: bool
    warning: str


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _stage_sqlite_bundle(source: Path, staging_dir: Path) -> Path:
    """Copy main SQLite file + optional -wal/-shm sidecars via pure binary read."""
    staged_main = staging_dir / source.name
    shutil.copy2(source, staged_main)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{source}{suffix}")
        if sidecar.exists():
            shutil.copy2(sidecar, Path(f"{staged_main}{suffix}"))
    return staged_main


def _inspect_sqlite_conn(conn: sqlite3.Connection, label: str) -> dict[str, int]:
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"SQLite integrity_check failed for {label}: {integrity}")
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    counts: dict[str, int] = {}
    for tbl in sorted(tables):
        counts[tbl] = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
    return counts


def inspect_sqlite_readonly(db_path: Path) -> dict[str, int]:
    """Inspect a SQLite file (including any un-checkpointed -wal) via isolated staging copy."""
    with tempfile.TemporaryDirectory(prefix="kf_inspect_") as tmp:
        staged = _stage_sqlite_bundle(db_path, Path(tmp))
        conn = sqlite3.connect(str(staged))
        try:
            return _inspect_sqlite_conn(conn, str(db_path))
        finally:
            conn.close()


def validate_pickle_file(pickle_path: Path) -> dict[str, Any]:
    """Verify PicklePersistence file deserializes cleanly with expected top-level structure."""
    with open(pickle_path, "rb") as fp:
        data = pickle.load(fp)
    if not isinstance(data, dict):
        raise RuntimeError(
            f"PicklePersistence 根节点异常 ({pickle_path}): 期望 dict，实际 {type(data).__name__}"
        )
    return data


def _fold_copy_sqlite_from_staging(source: Path, target: Path) -> tuple[dict[str, int], dict[str, int]]:
    """Copy source + WAL/SHM into staging, fold ALL committed WAL frames into target via backup()."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"目标文件已存在，拒绝覆盖以防数据丢失: {target}")

    with tempfile.TemporaryDirectory(prefix="kf_stage_") as tmp:
        staged = _stage_sqlite_bundle(source, Path(tmp))
        src_conn = sqlite3.connect(str(staged))
        try:
            src_counts = _inspect_sqlite_conn(src_conn, str(source))
            dst_conn = sqlite3.connect(str(target))
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
                dst_counts = _inspect_sqlite_conn(dst_conn, str(target))
            finally:
                dst_conn.close()
        finally:
            src_conn.close()

    if src_counts != dst_counts:
        raise RuntimeError(
            f"迁移校验失败 ({source.name}): 源记录数 {src_counts} != 目标记录数 {dst_counts}"
        )
    return src_counts, dst_counts


def create_backup_archive(
    *,
    bot_id: str,
    sources: list[Path],
    backup_dir: Path,
    manifest: dict[str, Any],
) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    archive_path = backup_dir / f"legacy_{bot_id}_{ts}.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tar:
        for src in sources:
            if src.exists():
                tar.add(src, arcname=src.name)
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{src}{suffix}")
                    if sidecar.exists():
                        tar.add(sidecar, arcname=sidecar.name)
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        info = tarfile.TarInfo(name="manifest.json")
        info.size = len(manifest_bytes)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(manifest_bytes))
    return archive_path


def _snapshot_source_hashes(paths: list[Path]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in paths:
        if p.exists():
            hashes[str(p.resolve())] = sha256_file(p)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{p}{suffix}")
            if sidecar.exists():
                hashes[str(sidecar.resolve())] = sha256_file(sidecar)
    return hashes


def migrate_bot_legacy_data(
    *,
    bot_id: str,
    target_data_root: Path,
    backup_dir: Path,
    legacy_business_db: Optional[Path] = None,
    legacy_durable_inbox: Optional[Path] = None,
    legacy_pickle: Optional[Path] = None,
) -> MigrationReport:
    """Safely backup and WAL-fold copy legacy bot data into data/<bot_id>/ without touching sources."""
    existing_sources = [
        p
        for p in (legacy_business_db, legacy_durable_inbox, legacy_pickle)
        if p is not None and p.exists()
    ]
    if not existing_sources:
        raise FileNotFoundError("未找到任何可供迁移的旧数据文件")

    pre_hashes = _snapshot_source_hashes(existing_sources)
    pre_dir_entries = {
        str(p.parent.resolve()): sorted(x.name for x in p.parent.iterdir())
        for p in existing_sources
    }

    target_dir = (target_data_root / bot_id).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    records: list[FileMigrationRecord] = []

    if legacy_business_db is not None and legacy_business_db.exists():
        wal_path = Path(f"{legacy_business_db}-wal")
        dst = target_dir / "business.sqlite3"
        _src_counts, dst_counts = _fold_copy_sqlite_from_staging(legacy_business_db, dst)
        records.append(
            FileMigrationRecord(
                kind="business_db",
                source=str(legacy_business_db.resolve()),
                target=str(dst),
                source_sha256=pre_hashes[str(legacy_business_db.resolve())],
                target_sha256=sha256_file(dst),
                wal_present=wal_path.exists(),
                wal_sha256=pre_hashes.get(str(wal_path.resolve())),
                row_counts=dst_counts,
            )
        )

    if legacy_durable_inbox is not None and legacy_durable_inbox.exists():
        wal_path = Path(f"{legacy_durable_inbox}-wal")
        dst = target_dir / "durable_inbox.sqlite3"
        _src_counts, dst_counts = _fold_copy_sqlite_from_staging(legacy_durable_inbox, dst)
        records.append(
            FileMigrationRecord(
                kind="durable_inbox",
                source=str(legacy_durable_inbox.resolve()),
                target=str(dst),
                source_sha256=pre_hashes[str(legacy_durable_inbox.resolve())],
                target_sha256=sha256_file(dst),
                wal_present=wal_path.exists(),
                wal_sha256=pre_hashes.get(str(wal_path.resolve())),
                row_counts=dst_counts,
            )
        )

    if legacy_pickle is not None and legacy_pickle.exists():
        dst = target_dir / "persistence.pickle"
        if dst.exists():
            raise FileExistsError(f"目标文件已存在，拒绝覆盖: {dst}")
        shutil.copy2(legacy_pickle, dst)
        validate_pickle_file(dst)
        records.append(
            FileMigrationRecord(
                kind="pickle_persistence",
                source=str(legacy_pickle.resolve()),
                target=str(dst),
                source_sha256=pre_hashes[str(legacy_pickle.resolve())],
                target_sha256=sha256_file(dst),
                wal_present=False,
                wal_sha256=None,
                row_counts={},
            )
        )

    manifest = {
        "bot_id": bot_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_hashes": pre_hashes,
        "migrated_records": [asdict(r) for r in records],
    }
    archive_path = create_backup_archive(
        bot_id=bot_id,
        sources=existing_sources,
        backup_dir=backup_dir,
        manifest=manifest,
    )

    post_hashes = _snapshot_source_hashes(existing_sources)
    if post_hashes != pre_hashes:
        raise RuntimeError("安全断言失败：源旧数据文件哈希在迁移过程中发生变动！")
    for src_dir, before_list in pre_dir_entries.items():
        after_list = sorted(x.name for x in Path(src_dir).iterdir())
        if after_list != before_list:
            raise RuntimeError(
                f"安全断言失败：源目录 {src_dir} 文件列表发生变动 ({before_list} -> {after_list})"
            )

    return MigrationReport(
        bot_id=bot_id,
        backup_archive=str(archive_path.resolve()),
        target_dir=str(target_dir),
        files=records,
    )


def inspect_queue_rollback_safety(
    *,
    bot_id: str,
    new_data_root: Path,
    baseline_next_offset: Optional[int] = None,
) -> QueueRollbackAudit:
    """Audit durable_inbox.sqlite3 (pending/processing/done/next_offset) before allowing program rollback."""
    inbox_path = (new_data_root / bot_id / "durable_inbox.sqlite3").resolve()
    if not inbox_path.exists():
        return QueueRollbackAudit(
            bot_id=bot_id,
            inbox_exists=False,
            pending_count=0,
            processing_count=0,
            done_count=0,
            next_offset=None,
            offset_advanced=False,
            safe_for_program_rollback=True,
            blocking_reasons=[],
        )

    with tempfile.TemporaryDirectory(prefix="kf_qaudit_") as tmp:
        staged = _stage_sqlite_bundle(inbox_path, Path(tmp))
        conn = sqlite3.connect(str(staged))
        try:
            conn.row_factory = sqlite3.Row
            _inspect_sqlite_conn(conn, str(inbox_path))
            counts = {"pending": 0, "processing": 0, "done": 0}
            for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM inbox GROUP BY status"):
                counts[str(row["status"])] = int(row["cnt"])
            qrow = conn.execute("SELECT next_offset FROM queue_state WHERE id = 1").fetchone()
            next_offset = int(qrow["next_offset"]) if qrow and qrow["next_offset"] is not None else None
        finally:
            conn.close()

    reasons: list[str] = []
    if counts["pending"] > 0:
        reasons.append(
            f"durable_inbox 存在 {counts['pending']} 条 pending 未处理 Update，"
            "直接程序回滚会导致旧 Bot1/Bot3 永久丢失这些消息"
        )
    if counts["processing"] > 0:
        reasons.append(
            f"durable_inbox 存在 {counts['processing']} 条 processing 在途/中断 Update，"
            "直接程序回滚会导致业务中断或消息丢失"
        )

    offset_advanced = False
    if next_offset is not None:
        if baseline_next_offset is None or next_offset > baseline_next_offset:
            offset_advanced = True
            reasons.append(
                f"next_offset 已推进至 {next_offset}（基线: {baseline_next_offset}），"
                "Telegram 服务端可能已确认并删除旧 Update，禁止直接执行程序回滚"
            )

    return QueueRollbackAudit(
        bot_id=bot_id,
        inbox_exists=True,
        pending_count=counts["pending"],
        processing_count=counts["processing"],
        done_count=counts["done"],
        next_offset=next_offset,
        offset_advanced=offset_advanced,
        safe_for_program_rollback=len(reasons) == 0,
        blocking_reasons=reasons,
    )


def export_unprocessed_updates(
    *,
    bot_id: str,
    new_data_root: Path,
    export_dir: Path,
) -> UnprocessedUpdateExport:
    """Export all pending/processing updates from durable_inbox.sqlite3 for replay or manual recovery."""
    inbox_path = (new_data_root / bot_id / "durable_inbox.sqlite3").resolve()
    if not inbox_path.exists():
        raise FileNotFoundError(f"durable_inbox.sqlite3 不存在: {inbox_path}")

    export_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    out_file = (export_dir / f"unprocessed_updates_{bot_id}_{ts}.json").resolve()

    items: list[dict[str, Any]] = []
    pending_cnt = 0
    processing_cnt = 0
    next_offset: Optional[int] = None

    with tempfile.TemporaryDirectory(prefix="kf_uexp_") as tmp:
        staged = _stage_sqlite_bundle(inbox_path, Path(tmp))
        conn = sqlite3.connect(str(staged))
        try:
            conn.row_factory = sqlite3.Row
            qrow = conn.execute("SELECT next_offset FROM queue_state WHERE id = 1").fetchone()
            next_offset = int(qrow["next_offset"]) if qrow and qrow["next_offset"] is not None else None

            rows = conn.execute(
                """
                SELECT update_id, status, attempts, next_retry_at, lease_until,
                       last_error, received_at, payload
                FROM inbox
                WHERE status IN ('pending', 'processing')
                ORDER BY update_id ASC
                """
            ).fetchall()
            for r in rows:
                status = str(r["status"])
                if status == "pending":
                    pending_cnt += 1
                else:
                    processing_cnt += 1
                payload = json.loads(r["payload"])
                msg = payload.get("message") or payload.get("edited_message") or {}
                sender = msg.get("from") or (payload.get("callback_query") or {}).get("from") or {}
                chat = msg.get("chat") or {}
                items.append(
                    {
                        "update_id": int(r["update_id"]),
                        "status": status,
                        "attempts": int(r["attempts"]),
                        "last_error": r["last_error"],
                        "received_at": r["received_at"],
                        "summary": {
                            "user_id": sender.get("id"),
                            "username": sender.get("username"),
                            "chat_id": chat.get("id"),
                            "message_id": msg.get("message_id"),
                            "text_or_caption": msg.get("text") or msg.get("caption"),
                            "media_group_id": msg.get("media_group_id"),
                            "callback_data": (payload.get("callback_query") or {}).get("data"),
                        },
                        "payload": payload,
                    }
                )
        finally:
            conn.close()

    result = UnprocessedUpdateExport(
        bot_id=bot_id,
        export_file=str(out_file),
        total_unprocessed=len(items),
        pending_count=pending_cnt,
        processing_count=processing_cnt,
        next_offset=next_offset,
        items=items,
    )
    out_file.write_text(
        json.dumps(asdict(result), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return result


def rollback_bot_migration(
    *,
    bot_id: str,
    target_data_root: Path,
    baseline_next_offset: Optional[int] = None,
    force: bool = False,
) -> Path:
    """Program rollback ONLY (strictly gated on inbox pending=0, processing=0, and unadvanced offset).

    If durable_inbox contains unprocessed updates or next_offset has advanced, raises RuntimeError
    unless force=True (and callers MUST run export_unprocessed_updates or drain first!).
    """
    if not force:
        audit = inspect_queue_rollback_safety(
            bot_id=bot_id,
            new_data_root=target_data_root,
            baseline_next_offset=baseline_next_offset,
        )
        if not audit.safe_for_program_rollback:
            raise RuntimeError(
                f"拒绝执行程序回滚 ({bot_id})："
                + "；".join(audit.blocking_reasons)
                + "。请先排空队列或执行 export-unprocessed-updates / export-for-rollback！"
            )

    target_dir = (target_data_root / bot_id).resolve()
    if target_dir.exists():
        shutil.rmtree(target_dir)
    return target_dir


def export_new_data_for_controlled_rollback(
    *,
    bot_id: str,
    new_data_root: Path,
    export_root: Path,
) -> RollbackExportReport:
    """Controlled data rollback preparation after live traffic during a maintenance window."""
    src_dir = (new_data_root / bot_id).resolve()
    if not src_dir.exists():
        raise FileNotFoundError(f"新架构数据目录不存在: {src_dir}")

    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = (export_root / f"rollback_export_{bot_id}_{ts}").resolve()
    out_dir.mkdir(parents=True, exist_ok=False)

    biz_counts: dict[str, int] = {}
    inbox_counts: dict[str, int] = {}
    next_offset: Optional[int] = None
    pending_cnt = 0
    processing_cnt = 0
    done_cnt = 0
    unprocessed_file: Optional[str] = None
    pickle_ok = False

    biz_src = src_dir / "business.sqlite3"
    if biz_src.exists():
        _, biz_counts = _fold_copy_sqlite_from_staging(biz_src, out_dir / "db.sqlite3")

    inbox_src = src_dir / "durable_inbox.sqlite3"
    if inbox_src.exists():
        _, inbox_counts = _fold_copy_sqlite_from_staging(
            inbox_src, out_dir / "durable_inbox.sqlite3"
        )
        q_audit = inspect_queue_rollback_safety(bot_id=bot_id, new_data_root=new_data_root)
        pending_cnt = q_audit.pending_count
        processing_cnt = q_audit.processing_count
        done_cnt = q_audit.done_count
        next_offset = q_audit.next_offset

        if pending_cnt + processing_cnt > 0:
            uexp = export_unprocessed_updates(
                bot_id=bot_id,
                new_data_root=new_data_root,
                export_dir=out_dir,
            )
            unprocessed_file = uexp.export_file

    pkl_src = src_dir / "persistence.pickle"
    if pkl_src.exists():
        pkl_dst = out_dir / "persistence.pickle"
        shutil.copy2(pkl_src, pkl_dst)
        validate_pickle_file(pkl_dst)
        pickle_ok = True

    summary = RollbackExportReport(
        bot_id=bot_id,
        export_dir=str(out_dir),
        business_row_counts=biz_counts,
        inbox_row_counts=inbox_counts,
        inbox_pending_count=pending_cnt,
        inbox_processing_count=processing_cnt,
        inbox_done_count=done_cnt,
        inbox_next_offset=next_offset,
        unprocessed_export_file=unprocessed_file,
        pickle_verified=pickle_ok,
        warning=(
            "已导出折叠并校验通过的数据副本，未自动覆盖旧目录。"
            "注意：旧版 Bot1/Bot3 (run_polling) 无法读取 durable_inbox.sqlite3，"
            "切回前必须先排空 pending/processing 或按 unprocessed_export_file 完成重放/人工处理。"
        ),
    )
    (out_dir / "rollback_manifest.json").write_text(
        json.dumps(asdict(summary), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Zero-touch legacy SQLite/Pickle migration & queue-safe rollback tool"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mig = sub.add_parser("migrate", help="Backup and WAL-fold copy legacy data into data/<bot_id>/")
    p_mig.add_argument("--bot-id", required=True)
    p_mig.add_argument("--target-data-root", default="./data")
    p_mig.add_argument("--backup-dir", default="./backups")
    p_mig.add_argument("--business-db", default=None)
    p_mig.add_argument("--durable-inbox", default=None)
    p_mig.add_argument("--pickle", default=None)

    p_qchk = sub.add_parser(
        "check-rollback-safety",
        help="Check durable_inbox pending/processing/next_offset before program rollback",
    )
    p_qchk.add_argument("--bot-id", required=True)
    p_qchk.add_argument("--new-data-root", default="./data")
    p_qchk.add_argument("--baseline-offset", type=int, default=None)

    p_uexp = sub.add_parser(
        "export-unprocessed-updates",
        help="Export pending/processing updates from durable_inbox.sqlite3 for recovery",
    )
    p_uexp.add_argument("--bot-id", required=True)
    p_uexp.add_argument("--new-data-root", default="./data")
    p_uexp.add_argument("--export-dir", default="./backups/unprocessed_updates")

    p_rb = sub.add_parser(
        "rollback",
        aliases=["program-rollback"],
        help="Program rollback ONLY when inbox is clean and offset unadvanced",
    )
    p_rb.add_argument("--bot-id", required=True)
    p_rb.add_argument("--target-data-root", default="./data")
    p_rb.add_argument("--baseline-offset", type=int, default=None)
    p_rb.add_argument("--force", action="store_true")

    p_exp = sub.add_parser(
        "export-for-rollback",
        help="Maintenance-window data rollback export after live traffic (never auto-overwrites legacy)",
    )
    p_exp.add_argument("--bot-id", required=True)
    p_exp.add_argument("--new-data-root", default="./data")
    p_exp.add_argument("--export-root", default="./backups/rollback_exports")

    args = parser.parse_args(argv)
    if args.cmd == "migrate":
        report = migrate_bot_legacy_data(
            bot_id=args.bot_id,
            target_data_root=Path(args.target_data_root),
            backup_dir=Path(args.backup_dir),
            legacy_business_db=Path(args.business_db) if args.business_db else None,
            legacy_durable_inbox=Path(args.durable_inbox) if args.durable_inbox else None,
            legacy_pickle=Path(args.pickle) if args.pickle else None,
        )
        print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "check-rollback-safety":
        audit = inspect_queue_rollback_safety(
            bot_id=args.bot_id,
            new_data_root=Path(args.new_data_root),
            baseline_next_offset=args.baseline_offset,
        )
        print(json.dumps(asdict(audit), ensure_ascii=False, indent=2))
        return 0 if audit.safe_for_program_rollback else 4

    if args.cmd == "export-unprocessed-updates":
        uexp = export_unprocessed_updates(
            bot_id=args.bot_id,
            new_data_root=Path(args.new_data_root),
            export_dir=Path(args.export_dir),
        )
        print(json.dumps(asdict(uexp), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "export-for-rollback":
        summary = export_new_data_for_controlled_rollback(
            bot_id=args.bot_id,
            new_data_root=Path(args.new_data_root),
            export_root=Path(args.export_root),
        )
        print(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
        return 0

    removed = rollback_bot_migration(
        bot_id=args.bot_id,
        target_data_root=Path(args.target_data_root),
        baseline_next_offset=args.baseline_offset,
        force=args.force,
    )
    print(f"Program rollback removed target directory: {removed} (legacy source untouched)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
