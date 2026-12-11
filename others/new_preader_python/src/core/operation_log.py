"""批次操作日志（N2 / P2.12–P2.13）：批次状态的**单一数据源**。

设计约束（对应计划 0.4）：
* A3 依赖注入：仓储、``BatchLink``、撤销/重做处理器全部由构造函数注入。
* A4 单一数据源：列清单来自 ``OPERATION_LOG_SCHEMA``，批次状态只在本服务变更。
* A5 抽象边界：``OperationLogRepository`` 是 ABC，``BatchLink`` /
  ``UndoHandler`` / ``RedoHandler`` 是 Protocol，UI 只面向接口。
* A7 纯函数：extra 序列化、行映射、参数生成均无副作用。

P2.12 只落地日志本体与接口；P2.16/P2.17 通过注入的处理器补全
「单事务 DB 恢复 + 文件分阶段报告」与重做，接口签名不再变化。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from src.core.database_manager import OPERATION_LOG_SCHEMA
from src.core.file_snapshot_service import (
    FileSnapshotService,
    SnapshotReport,
    backup_from_dict,
)
from src.utils.logger import get_logger

logger = get_logger(__name__)

ROW_SNAPSHOT_TABLES = frozenset({
    "crawl_history", "crawled_novel_ids", "merged_book_sources",
})
ROW_SNAPSHOT_COLUMNS = frozenset({
    "id", "file_path", "novel_id", "site_id", "merged_file_path",
})


class RowSnapshotService:
    """关键表整行快照/恢复（P4.9）：补章的原地 UPDATE / 直接 DELETE 统一撤销依据。

    表与条件列使用白名单，避免把调用方字符串拼进 SQL；恢复按主键 id
    用 ``INSERT OR REPLACE`` 覆盖整行，保证撤销后不残留半更新状态。
    """

    def __init__(self, db_path: str):
        self._db_path = db_path

    @staticmethod
    def _quote(identifier: str) -> str:
        return '"' + str(identifier).replace('"', '""') + '"'

    def capture(self, table: str, column: str,
                values: Sequence[Any]) -> List[Dict[str, Any]]:
        if table not in ROW_SNAPSHOT_TABLES or column not in ROW_SNAPSHOT_COLUMNS:
            raise ValueError(f"不支持的快照目标: {table}.{column}")
        keys = [value for value in values if value not in (None, "")]
        if not keys:
            return []
        placeholders = ",".join("?" for _ in keys)
        with sqlite3.connect(self._db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {column} IN ({placeholders})",
                tuple(keys),
            ).fetchall()
        return [dict(row) for row in rows]

    def restore(self, table: str, rows: Sequence[Dict[str, Any]],
                delete_ids: Sequence[Any] = ()) -> Dict[str, Any]:
        """恢复整行快照；``delete_ids`` 用于复原「操作后本应不存在」的行。"""
        if table not in ROW_SNAPSHOT_TABLES:
            raise ValueError(f"不支持的恢复目标: {table}")
        ok = 0
        errors: List[str] = []
        with sqlite3.connect(self._db_path) as conn:
            for key in delete_ids:
                try:
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (key,))
                except sqlite3.Error as exc:
                    errors.append(f"{table}#{key} 删除失败: {exc}")
            for row in rows:
                if "id" not in row:
                    errors.append("快照行缺少主键 id")
                    continue
                columns = list(row.keys())
                sql = (
                    f"INSERT OR REPLACE INTO {table} "
                    f"({','.join(self._quote(name) for name in columns)}) "
                    f"VALUES ({','.join('?' for _ in columns)})"
                )
                try:
                    conn.execute(sql, tuple(row[name] for name in columns))
                    ok += 1
                except sqlite3.Error as exc:
                    errors.append(f"{table}#{row['id']}: {exc}")
            conn.commit()
        return {"ok": ok, "failed": len(errors), "errors": errors}



def now_iso() -> str:
    """当前时间 ISO 字符串（纯函数）。"""
    return datetime.now().isoformat()


def serialize_extra(extra: Optional[Dict[str, Any]]) -> str:
    """把扩展信息序列化为 JSON（纯函数）。"""
    return json.dumps(extra or {}, ensure_ascii=False, default=str)


def deserialize_extra(raw: Optional[str]) -> Dict[str, Any]:
    """还原扩展信息，非法 JSON 时返回空字典（纯函数）。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


class OperationStatus(str, Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNDONE = "undone"


@dataclass
class OperationRecord:
    """操作批次快照，与 ``OPERATION_LOG_SCHEMA`` 的列一一对应。"""

    operation_id: str
    operation_type: str
    status: OperationStatus = OperationStatus.RUNNING
    target_count: int = 0
    success_count: int = 0
    fail_count: int = 0
    extra: str = "{}"
    created_at: str = ""
    finished_at: Optional[str] = None
    undone_at: Optional[str] = None

    @property
    def extra_obj(self) -> Dict[str, Any]:
        return deserialize_extra(self.extra)


def record_from_row(row: Any) -> OperationRecord:
    """把 ``sqlite3.Row`` 映射为 ``OperationRecord``（纯函数）。"""
    return OperationRecord(
        operation_id=row["operation_id"],
        operation_type=row["operation_type"],
        status=OperationStatus(row["status"]),
        target_count=row["target_count"] or 0,
        success_count=row["success_count"] or 0,
        fail_count=row["fail_count"] or 0,
        extra=row["extra"] or "{}",
        created_at=row["created_at"] or "",
        finished_at=row["finished_at"],
        undone_at=row["undone_at"],
    )


def record_to_params(record: OperationRecord) -> Tuple[Any, ...]:
    """按 ``OPERATION_LOG_SCHEMA`` 列顺序生成写入参数（纯函数）。"""
    return (
        record.operation_id,
        record.operation_type,
        record.status.value,
        record.target_count,
        record.success_count,
        record.fail_count,
        record.extra,
        record.created_at,
        record.finished_at,
        record.undone_at,
    )


class OperationLogRepository(ABC):
    """操作日志持久化接口。"""

    @abstractmethod
    def save(self, record: OperationRecord) -> None: ...

    @abstractmethod
    def get(self, operation_id: str) -> Optional[OperationRecord]: ...

    @abstractmethod
    def list(self, limit: int = 50) -> List[OperationRecord]: ...


class SQLiteOperationLogRepository(OperationLogRepository):
    """基于 ``operation_log`` 表的仓储，表结构复用 ``OPERATION_LOG_SCHEMA``。"""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = threading.RLock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _execute(
        self,
        sql: str,
        params: Tuple[Any, ...] = (),
        *,
        fetch: str = "none",
    ) -> Any:
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(sql, params)
                if fetch == "one":
                    return cursor.fetchone()
                if fetch == "all":
                    return cursor.fetchall()
                return cursor.rowcount
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._execute(OPERATION_LOG_SCHEMA.create_table_sql())

    def save(self, record: OperationRecord) -> None:
        sql = OPERATION_LOG_SCHEMA.upsert_sql(
            ("operation_id",), ("created_at",)
        )
        with self._lock:
            self._execute(sql, record_to_params(record))

    def get(self, operation_id: str) -> Optional[OperationRecord]:
        with self._lock:
            row = self._execute(
                "SELECT * FROM operation_log WHERE operation_id = ?",
                (operation_id,),
                fetch="one",
            )
        return record_from_row(row) if row else None

    def list(self, limit: int = 50) -> List[OperationRecord]:
        with self._lock:
            rows = self._execute(
                "SELECT * FROM operation_log ORDER BY created_at DESC, operation_id DESC LIMIT ?",
                (max(1, int(limit)),),
                fetch="all",
            )
        return [record_from_row(row) for row in rows]


class BatchLink(Protocol):
    """把 ``operation_id`` 同步为回收站 ``batch_id`` 的接口（P2.13）。"""

    def ensure_batch(
        self, operation_id: str, operation_type: str, note: str = ""
    ) -> str: ...


class UndoHandler(Protocol):
    """撤销执行器（P2.16 注入）：返回分阶段报告。"""

    def undo(self, operation_id: str) -> Dict[str, Any]: ...


class RedoHandler(Protocol):
    """重做执行器（P2.17 注入）：返回分阶段报告。"""

    def redo(self, operation_id: str) -> Dict[str, Any]: ...


class SnapshotSink(Protocol):
    """把文件覆盖快照同步到回收站条目的接口（P2.15）。"""

    def attach(self, operation_id: str, backups: List[Dict[str, Any]]) -> int: ...


class RecycleSnapshotSink:
    """``SnapshotSink`` 的回收站实现：operation_id 与 batch_id 已对齐。"""

    def __init__(self, recycle_bin: Any):
        self._recycle_bin = recycle_bin

    def attach(self, operation_id: str, backups: List[Dict[str, Any]]) -> int:
        return self._recycle_bin.attach_file_backups(operation_id, backups)


class RecycleBatchLink:
    """``BatchLink`` 的回收站实现：两个表共用同一个 id。"""

    def __init__(self, recycle_bin: Any):
        self._recycle_bin = recycle_bin

    def ensure_batch(
        self, operation_id: str, operation_type: str, note: str = ""
    ) -> str:
        return self._recycle_bin.create_batch(
            operation=operation_type, note=note, batch_id=operation_id
        )


def empty_report(operation_id: str, status: str, reason: str = "") -> Dict[str, Any]:
    """构造统一的撤销/重做报告骨架（纯函数，避免各处理器自造协议）。"""
    return {
        "operation_id": operation_id,
        "status": status,
        "db": {},
        "files": {},
        "errors": [],
        "reason": reason,
    }


class RecycleUndoHandler:
    """撤销执行器（P2.16 + P4.9）：文件与关键表整行恢复 + DB 单事务恢复。"""

    def __init__(self, repository: OperationLogRepository, recycle_bin: Any,
                 snapshot_service: FileSnapshotService,
                 row_snapshots: Optional[RowSnapshotService] = None):
        self._repository = repository
        self._recycle_bin = recycle_bin
        self._snapshot_service = snapshot_service
        self._row_snapshots = row_snapshots

    def undo(self, operation_id: str) -> Dict[str, Any]:
        record = self._repository.get(operation_id)
        if record is None:
            return empty_report(operation_id, "not_found", "操作记录不存在")
        raw = record.extra_obj.get("file_backups") or []
        backups = [item for item in (backup_from_dict(data) for data in raw) if item]

        # 撤销前的当前内容（即操作完成后状态）留作重做依据
        redo_backups = []
        errors: List[str] = []
        if backups:
            redo_snapshot = self._snapshot_service.snapshot(
                [item.original_path for item in backups], f"{operation_id}_redo"
            )
            redo_backups = [item.to_dict() for item in redo_snapshot.backups]
            errors.extend(f"重做快照: {err}" for err in redo_snapshot.errors)

        files_report = (
            self._snapshot_service.restore(backups)
            if backups else {"ok": 0, "failed": 0, "restored": [], "errors": []}
        )
        # P4.9：补章的原地改标题 / 直接删历史不进回收站条目，
        # 用 operation_log.extra 的整行快照统一恢复。重做快照必须在
        # restore_batch 之前抓取，否则会把「撤销时刚恢复的源行」误当成
        # 操作完成后的状态，导致重做后历史行复活。
        snapshots = record.extra_obj.get("row_snapshots") or {}
        scopes = record.extra_obj.get("row_snapshot_scopes") or {}
        redo_rows: Dict[str, Any] = {}
        undo_delete_ids: Dict[str, List[Any]] = {}
        if self._row_snapshots is not None and snapshots:
            for table, rows in snapshots.items():
                try:
                    ids = [row.get("id") for row in rows if row.get("id") is not None]
                    scope = scopes.get(table) or {}
                    column = scope.get("column") or "id"
                    values = scope.get("values")
                    if values is None:
                        values = ids
                    current = self._row_snapshots.capture(table, column, values)
                    current_ids = {
                        row.get("id") for row in current
                        if row.get("id") is not None
                    }
                    snapshot_ids = set(ids)
                    redo_rows[table] = {
                        "rows": current,
                        "delete_ids": [key for key in ids if key not in current_ids],
                    }
                    # P4.11：当前存在但快照中不存在的行是本次操作新增的，
                    # 撤销时需要删除；缺失 scope 的旧记录退化为按 id 捕获。
                    undo_delete_ids[table] = [
                        key for key in current_ids if key not in snapshot_ids
                    ]
                except Exception as exc:
                    errors.append(f"重做行快照 {table}: {exc}")
                    redo_rows[table] = {"rows": [], "delete_ids": []}

        db_report = self._recycle_bin.restore_batch(
            operation_id, keep_history=True, restore_files=False
        )

        row_report: Dict[str, Any] = {}
        if self._row_snapshots is not None and snapshots:
            for table, rows in snapshots.items():
                try:
                    result = self._row_snapshots.restore(
                        table, rows, delete_ids=undo_delete_ids.get(table, ())
                    )
                except Exception as exc:
                    result = {"ok": 0, "failed": len(rows), "errors": [str(exc)]}
                row_report[table] = result
                errors.extend(f"行恢复 {table}: {err}" for err in result["errors"])

        report = empty_report(operation_id, "undone")
        report["db"] = db_report
        report["files"] = files_report
        report["row_snapshots"] = row_report
        report["redo_backups"] = redo_backups
        report["extra_changes"] = {"row_snapshots_redo": redo_rows} if redo_rows else {}
        report["errors"] = (
            errors
            + list(files_report["errors"])
            + list(db_report.get("file_errors") or [])
        )
        return report


class RecycleRedoHandler:
    """重做执行器（P2.17 + P4.9）：恢复撤销前文件内容与关键表状态。"""

    def __init__(self, repository: OperationLogRepository, recycle_bin: Any,
                 snapshot_service: FileSnapshotService,
                 row_snapshots: Optional[RowSnapshotService] = None):
        self._repository = repository
        self._recycle_bin = recycle_bin
        self._snapshot_service = snapshot_service
        self._row_snapshots = row_snapshots

    def redo(self, operation_id: str) -> Dict[str, Any]:
        record = self._repository.get(operation_id)
        if record is None:
            return empty_report(operation_id, "not_found", "操作记录不存在")
        raw = record.extra_obj.get("redo_file_backups") or []
        backups = [item for item in (backup_from_dict(data) for data in raw) if item]
        files_report = (
            self._snapshot_service.restore(backups)
            if backups else {"ok": 0, "failed": 0, "restored": [], "errors": []}
        )
        db_report = self._recycle_bin.redo_batch(operation_id)
        errors = list(files_report["errors"])
        rows = record.extra_obj.get("row_snapshots_redo") or {}
        if self._row_snapshots is not None and rows:
            for table, payload in rows.items():
                if isinstance(payload, dict):
                    items = payload.get("rows", [])
                    delete_ids = payload.get("delete_ids", [])
                else:  # 兼容早期只有行列表的 extra 结构
                    items, delete_ids = payload, []
                try:
                    result = self._row_snapshots.restore(table, items, delete_ids)
                except Exception as exc:
                    result = {"ok": 0, "failed": len(items), "errors": [str(exc)]}
                errors.extend(f"行重做 {table}: {err}" for err in result["errors"])
        report = empty_report(operation_id, "redone")
        report["db"] = db_report
        report["files"] = files_report
        report["row_snapshots"] = {"ok": sum(1 for _ in rows), "errors": errors}
        report["errors"] = errors
        return report


class OperationLog:
    """批次状态的唯一入口：UI 不直接改 ``recycle_batches`` 或 ``operation_log``。

    Args:
        repository: 注入的持久化实现（A3）。
        batch_link: 注入后，``begin()`` 会把同一 id 写入 ``recycle_batches``（P2.13）。
        undo_handler / redo_handler: P2.16 / P2.17 注入的恢复执行器。
    """

    _instance: Optional["OperationLog"] = None

    def __init__(
        self,
        repository: OperationLogRepository,
        *,
        batch_link: Optional[BatchLink] = None,
        undo_handler: Optional[UndoHandler] = None,
        redo_handler: Optional[RedoHandler] = None,
        snapshot_service: Optional[FileSnapshotService] = None,
        snapshot_sink: Optional[SnapshotSink] = None,
        row_snapshot_service: Optional[RowSnapshotService] = None,
    ):
        self._repository = repository
        self._batch_link = batch_link
        self._undo_handler = undo_handler
        self._redo_handler = redo_handler
        self._snapshot_service = snapshot_service
        self._snapshot_sink = snapshot_sink
        self._row_snapshot_service = row_snapshot_service

    @classmethod
    def get_instance(cls) -> "OperationLog":
        """应用级单例；测试请直接构造注入。"""
        if cls._instance is None:
            from src.config.config_manager import ConfigManager
            from src.core.recycle_bin import get_recycle_bin

            config = ConfigManager.get_instance().get_config()
            db_path = os.path.expanduser(config["paths"]["database"])
            recycle_bin = get_recycle_bin()
            repository = SQLiteOperationLogRepository(db_path)
            snapshot_service = FileSnapshotService()
            row_snapshot_service = RowSnapshotService(db_path)
            cls._instance = cls(
                repository,
                batch_link=RecycleBatchLink(recycle_bin),
                undo_handler=RecycleUndoHandler(
                    repository, recycle_bin, snapshot_service, row_snapshot_service
                ),
                redo_handler=RecycleRedoHandler(
                    repository, recycle_bin, snapshot_service, row_snapshot_service
                ),
                snapshot_service=snapshot_service,
                snapshot_sink=RecycleSnapshotSink(recycle_bin),
                row_snapshot_service=row_snapshot_service,
            )
        return cls._instance

    def begin(
        self,
        operation_type: str,
        target_count: int = 0,
        extra: Optional[Dict[str, Any]] = None,
        *,
        note: str = "",
        operation_id: Optional[str] = None,
    ) -> str:
        """开始一批操作，返回 ``operation_id``（与回收站 ``batch_id`` 相同）。"""
        operation_id = operation_id or uuid.uuid4().hex
        if self._batch_link is not None:
            linked = self._batch_link.ensure_batch(operation_id, operation_type, note)
            if linked:
                operation_id = linked
        self._repository.save(
            OperationRecord(
                operation_id=operation_id,
                operation_type=operation_type,
                status=OperationStatus.RUNNING,
                target_count=target_count,
                extra=serialize_extra(extra),
                created_at=now_iso(),
            )
        )
        return operation_id

    def _finish(
        self,
        operation_id: str,
        status: OperationStatus,
        *,
        success_count: Optional[int] = None,
        fail_count: Optional[int] = None,
        extra_changes: Optional[Dict[str, Any]] = None,
    ) -> Optional[OperationRecord]:
        record = self._repository.get(operation_id)
        if record is None:
            return None
        if success_count is not None:
            record.success_count = success_count
        if fail_count is not None:
            record.fail_count = fail_count
        if extra_changes:
            merged = record.extra_obj
            merged.update(extra_changes)
            record.extra = serialize_extra(merged)
        record.status = status
        record.finished_at = now_iso()
        self._repository.save(record)
        return record

    def success(
        self,
        operation_id: str,
        *,
        success_count: Optional[int] = None,
        fail_count: int = 0,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[OperationRecord]:
        return self._finish(
            operation_id,
            OperationStatus.SUCCEEDED,
            success_count=success_count,
            fail_count=fail_count,
            extra_changes=extra,
        )

    def fail(
        self,
        operation_id: str,
        *,
        success_count: int = 0,
        fail_count: Optional[int] = None,
        error: Optional[str] = None,
    ) -> Optional[OperationRecord]:
        changes = {"error": error} if error else None
        return self._finish(
            operation_id,
            OperationStatus.FAILED,
            success_count=success_count,
            fail_count=fail_count,
            extra_changes=changes,
        )

    def update_extra(
        self, operation_id: str, **changes: Any
    ) -> Optional[OperationRecord]:
        """合并扩展信息（P2.15/P2.17 用它保存文件快照与重做摘要）。"""
        record = self._repository.get(operation_id)
        if record is None:
            return None
        merged = record.extra_obj
        merged.update(changes)
        record.extra = serialize_extra(merged)
        self._repository.save(record)
        return record

    def snapshot_files(
        self, operation_id: str, paths: Sequence[str]
    ) -> SnapshotReport:
        """原地覆盖前备份文件，并把清单写入 ``operation_log.extra``（P2.15）。

        同时通过 ``SnapshotSink`` 同步到 ``recycle_items.extra``；两处共用
        同一份 ``file_backups`` 数据，避免各模块自造快照协议。
        """
        service = self._snapshot_service or FileSnapshotService()
        report = service.snapshot(paths, operation_id)
        backups = [item.to_dict() for item in report.backups]
        self.update_extra(
            operation_id,
            file_backups=backups,
            file_snapshot_missing=list(report.missing),
            file_snapshot_errors=list(report.errors),
        )
        if self._snapshot_sink is not None:
            self._snapshot_sink.attach(operation_id, backups)
        return report

    def snapshot_rows(
        self, operation_id: str, table: str, column: str, values: Sequence[Any]
    ) -> List[Dict[str, Any]]:
        """把关键表整行快照合并进 ``extra.row_snapshots``（P4.9 单一入口）。"""
        service = self._row_snapshot_service
        if service is None:
            return []
        rows = service.capture(table, column, values)
        record = self._repository.get(operation_id)
        if record is None:
            return rows
        snapshots = dict(record.extra_obj.get("row_snapshots") or {})
        merged = {row.get("id"): row for row in snapshots.get(table, [])}
        for row in rows:
            merged[row.get("id")] = row
        snapshots[table] = list(merged.values())
        # P4.11：记录本次快照的作用域，撤销时据此识别「操作后新增的行」并删除，
        # 使 UPSERT / INSERT 型写入也能完整回到操作前状态。
        scopes = dict(record.extra_obj.get("row_snapshot_scopes") or {})
        scopes[table] = {
            "column": column,
            "values": [value for value in values if value not in (None, "")],
        }
        self.update_extra(
            operation_id, row_snapshots=snapshots, row_snapshot_scopes=scopes
        )
        return rows

    def restore_files(self, operation_id: str) -> Dict[str, Any]:
        """按 ``extra.file_backups`` 逐项写回并校验哈希（供 P2.16 撤销处理器复用）。"""
        record = self._repository.get(operation_id)
        if record is None:
            return {"ok": 0, "failed": 0, "restored": [], "errors": ["操作记录不存在"]}
        service = self._snapshot_service or FileSnapshotService()
        raw = record.extra_obj.get("file_backups") or []
        backups = [item for item in (backup_from_dict(data) for data in raw) if item]
        return service.restore(backups)

    def undo(self, operation_id: str) -> Dict[str, Any]:
        """委托撤销处理器，统一返回分阶段报告（P2.16 注入实现）。"""
        record = self._repository.get(operation_id)
        if record is None:
            return empty_report(operation_id, "not_found", "操作记录不存在")
        if record.status == OperationStatus.UNDONE:
            return empty_report(operation_id, "already_undone", "该操作已撤销")

        previous_status = record.status.value
        report = empty_report(operation_id, "undone")
        handler_result = None
        if self._undo_handler is not None:
            handler_result = self._undo_handler.undo(operation_id)
            report.update(handler_result)
        else:
            report["reason"] = "未注入撤销处理器，仅标记状态（P2.16 补全）"

        merged = record.extra_obj
        merged["status_before_undo"] = previous_status
        if handler_result:
            if handler_result.get("redo_backups"):
                merged["redo_file_backups"] = handler_result["redo_backups"]
            merged.update(handler_result.get("extra_changes") or {})
        record.extra = serialize_extra(merged)
        record.status = OperationStatus.UNDONE
        record.undone_at = now_iso()
        self._repository.save(record)
        return report

    def redo(self, operation_id: str) -> Dict[str, Any]:
        """委托重做处理器（P2.17 注入实现）。"""
        record = self._repository.get(operation_id)
        if record is None:
            return empty_report(operation_id, "not_found", "操作记录不存在")
        if record.status != OperationStatus.UNDONE:
            return empty_report(operation_id, "not_undone", "只有已撤销的操作可重做")

        report = empty_report(operation_id, "redone")
        if self._redo_handler is not None:
            report.update(self._redo_handler.redo(operation_id))
        else:
            return empty_report(operation_id, "unavailable", "未注入重做处理器（P2.17 补全）")

        restored = record.extra_obj.get("status_before_undo", OperationStatus.SUCCEEDED.value)
        record.status = OperationStatus(restored)
        record.undone_at = None
        self._repository.save(record)
        return report

    def latest_undoable(self, limit: int = 200) -> Optional[OperationRecord]:
        """P4.14：最近一个可撤销批次；跳过进行中与已撤销记录。"""
        for record in self.list(limit):
            if record.status in (OperationStatus.SUCCEEDED, OperationStatus.FAILED):
                return record
        return None

    def undo_latest(self, limit: int = 200) -> Dict[str, Any]:
        """P4.14：U 键单一入口，撤销最近可撤销批次并同步 ``operation_log`` 状态。"""
        record = self.latest_undoable(limit)
        if record is None:
            return empty_report("", "not_found", "没有可撤销的操作")
        return self.undo(record.operation_id)

    def get(self, operation_id: str) -> Optional[OperationRecord]:
        return self._repository.get(operation_id)

    def list(self, limit: int = 50) -> List[OperationRecord]:
        return self._repository.list(limit)
