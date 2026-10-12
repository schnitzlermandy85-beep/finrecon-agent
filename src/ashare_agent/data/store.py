"""Append-only evidence archive, with eligibility checked before version selection."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    select,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from ashare_agent.domain import RawDocument, ReplayMode, Snapshot, stable_id, utc


class VersionConflict(ValueError):
    """An existing source version cannot be silently replaced."""


def make_raw_document(
    *,
    source_id: str,
    source_record_id: str,
    record_version: int,
    source_group_id: str,
    asset_ids: tuple[str, ...],
    event_type: str,
    content: str,
    source_uri: str,
    published_at: datetime,
    available_at: datetime,
    ingested_at: datetime,
    time_precision: str = "second",
) -> RawDocument:
    return RawDocument(
        id=stable_id(source_id, source_record_id, str(record_version)),
        source_id=source_id,
        source_record_id=source_record_id,
        record_version=record_version,
        source_group_id=source_group_id,
        asset_ids=asset_ids,
        event_type=event_type,
        content=content,
        source_uri=source_uri,
        published_at=published_at,
        available_at=available_at,
        ingested_at=ingested_at,
        time_precision=time_precision,
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )


class RawStore:
    def __init__(self, url: str = "sqlite+pysqlite:///:memory:") -> None:
        self.engine: Engine = create_engine(url)
        metadata = MetaData()
        self.records = Table(
            "raw_documents",
            metadata,
            Column("dataset_version", String(200), primary_key=True),
            Column("source_id", String(200), primary_key=True),
            Column("source_record_id", String(1000), primary_key=True),
            Column("record_version", Integer, primary_key=True),
            Column("id", String(100), nullable=False),
            Column("available_at", String(40), nullable=False, index=True),
            Column("ingested_at", String(40), nullable=False),
            Column("document_json", Text, nullable=False),
            UniqueConstraint("dataset_version", "id", name="raw_document_id_unique"),
        )
        metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":
            with self.engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE TRIGGER IF NOT EXISTS raw_no_update BEFORE UPDATE ON raw_documents "
                    "BEGIN SELECT RAISE(ABORT, 'raw_documents is append-only'); END"
                )
                connection.exec_driver_sql(
                    "CREATE TRIGGER IF NOT EXISTS raw_no_delete BEFORE DELETE ON raw_documents "
                    "BEGIN SELECT RAISE(ABORT, 'raw_documents is append-only'); END"
                )

    def close(self) -> None:
        self.engine.dispose()

    def _key(self, document: RawDocument, dataset_version: str) -> Any:
        return (
            (self.records.c.dataset_version == dataset_version)
            & (self.records.c.source_id == document.source_id)
            & (self.records.c.source_record_id == document.source_record_id)
            & (self.records.c.record_version == document.record_version)
        )

    @staticmethod
    def _same_version(old: RawDocument, new: RawDocument) -> bool:
        # A repeated fetch preserves the first actual ingestion time.
        return old.model_dump(exclude={"ingested_at"}) == new.model_dump(exclude={"ingested_at"})

    def _append(
        self,
        connection: Connection,
        document: RawDocument,
        dataset_version: str,
    ) -> RawDocument:
        encoded = connection.execute(
            select(self.records.c.document_json).where(self._key(document, dataset_version))
        ).scalar_one_or_none()
        if encoded is not None:
            old = RawDocument.model_validate_json(encoded)
            if not self._same_version(old, document):
                raise VersionConflict("Source version already exists with different immutable data")
            return old
        occupied = connection.execute(
            select(self.records.c.id).where(
                (self.records.c.dataset_version == dataset_version)
                & (self.records.c.id == document.id)
            )
        ).scalar_one_or_none()
        if occupied is not None:
            raise VersionConflict("Document ID is already used by another source version")
        connection.execute(
            self.records.insert().values(
                dataset_version=dataset_version,
                source_id=document.source_id,
                source_record_id=document.source_record_id,
                record_version=document.record_version,
                id=document.id,
                available_at=utc(document.available_at).isoformat(),
                ingested_at=utc(document.ingested_at).isoformat(),
                document_json=document.model_dump_json(),
            )
        )
        return document

    def append(self, document: RawDocument, dataset_version: str = "default") -> RawDocument:
        if not dataset_version.strip():
            raise ValueError("dataset_version cannot be blank")
        try:
            with self.engine.begin() as connection:
                return self._append(connection, document, dataset_version)
        except IntegrityError:
            # A competing insert can win. Its complete immutable record must match.
            with self.engine.begin() as connection:
                return self._append(connection, document, dataset_version)

    def append_many(
        self,
        documents: list[RawDocument] | tuple[RawDocument, ...],
        dataset_version: str = "default",
    ) -> tuple[RawDocument, ...]:
        if not dataset_version.strip():
            raise ValueError("dataset_version cannot be blank")
        with self.engine.begin() as connection:
            return tuple(self._append(connection, doc, dataset_version) for doc in documents)

    def all_documents(self, dataset_version: str = "default") -> tuple[RawDocument, ...]:
        with self.engine.connect() as connection:
            values = connection.execute(
                select(self.records.c.document_json)
                .where(self.records.c.dataset_version == dataset_version)
                .order_by(
                    self.records.c.source_id,
                    self.records.c.source_record_id,
                    self.records.c.record_version,
                )
            ).scalars()
            return tuple(RawDocument.model_validate_json(value) for value in values)

    def load_snapshot(
        self,
        asset_id: str,
        as_of: datetime,
        replay_mode: ReplayMode | str,
        dataset_version: str,
        decision_at: datetime | None = None,
    ) -> Snapshot:
        cutoff = utc(as_of)
        mode = ReplayMode(replay_mode)
        decision = utc(decision_at) if decision_at is not None else cutoff
        if decision < cutoff:
            raise ValueError("decision_at cannot precede as_of")
        latest: dict[tuple[str, str], RawDocument] = {}
        for document in self.all_documents(dataset_version):
            if asset_id not in document.asset_ids or document.available_at > cutoff:
                continue
            if mode == ReplayMode.SYSTEM and document.ingested_at > cutoff:
                continue
            key = (document.source_id, document.source_record_id)
            prior = latest.get(key)
            if prior is None or document.record_version > prior.record_version:
                latest[key] = document
        documents = tuple(sorted(latest.values(), key=lambda doc: doc.id))
        return Snapshot(
            asset_id=asset_id,
            data_cutoff=cutoff,
            decision_at=decision,
            replay_mode=mode,
            documents=documents,
            dataset_version=dataset_version,
            complete=bool(documents),
            issues=() if documents else ("no_eligible_documents",),
        )

    def import_jsonl(self, path: str | Path, dataset_version: str = "default") -> int:
        documents: list[RawDocument] = []
        with Path(path).open("r", encoding="utf-8-sig") as handle:
            for line, value in enumerate(handle, start=1):
                if not value.strip():
                    continue
                try:
                    documents.append(RawDocument.model_validate_json(value))
                except ValueError as exc:
                    raise ValueError(f"Invalid raw JSONL line {line}: {exc}") from exc
        self.append_many(documents, dataset_version)
        return len(documents)

    def export_jsonl(self, path: str | Path, dataset_version: str = "default") -> int:
        documents = self.all_documents(dataset_version)
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("w", encoding="utf-8", newline="\n") as handle:
            for document in documents:
                handle.write(document.model_dump_json() + "\n")
        return len(documents)
