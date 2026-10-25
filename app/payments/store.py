import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pymongo import AsyncMongoClient, ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError, PyMongoError


class PaymentStore:
    def __init__(
        self,
        collection: AsyncCollection[dict[str, Any]],
        migrations: AsyncCollection[dict[str, Any]],
    ) -> None:
        self.collection = collection
        self.migrations = migrations

    async def initialize(self, legacy_path: str) -> None:
        await self.collection.create_index("uid", unique=True)
        await self.collection.create_index("idempotency_key", unique=True, sparse=True)
        migration_id = "legacy-sqlite-import-v1"
        if await self.migrations.find_one({"_id": migration_id}):
            return
        payments = await asyncio.to_thread(self._read_legacy, legacy_path)
        for payment in payments:
            await self.collection.update_one(
                {"uid": payment["uid"]}, {"$setOnInsert": payment}, upsert=True
            )
        await self.migrations.update_one(
            {"_id": migration_id},
            {
                "$setOnInsert": {
                    "completed_at": datetime.now(UTC),
                    "imported_count": len(payments),
                }
            },
            upsert=True,
        )

    @staticmethod
    def _read_legacy(legacy_path: str) -> list[dict[str, Any]]:
        path = Path(legacy_path)
        if not path.exists():
            return []
        with sqlite3.connect(path) as database:
            database.row_factory = sqlite3.Row
            try:
                rows = database.execute("SELECT * FROM payments").fetchall()
            except sqlite3.OperationalError:
                return []
        documents = []
        for row in rows:
            legacy = dict(row)
            document = {
                "uid": legacy["id"],
                "provider_id": legacy["provider_id"],
                "amount": legacy["amount"],
                "callback_url": legacy["return_url"],
                "status": legacy["status"],
                "payment_url": legacy["payment_url"],
            }
            documents.append(document)
        return documents

    async def get_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        return await self.collection.find_one({"idempotency_key": key})

    async def get(self, uid: str) -> dict[str, Any] | None:
        return await self.collection.find_one({"uid": uid})

    async def reserve(self, payment: dict[str, Any]) -> bool:
        try:
            await self.collection.insert_one(payment)
        except DuplicateKeyError:
            return False
        return True

    async def update(self, uid: str, values: dict[str, Any]) -> None:
        await self.collection.update_one({"uid": uid}, {"$set": values})

    async def transition(
        self,
        uid: str,
        from_statuses: list[str],
        values: dict[str, Any],
        entry: dict[str, Any],
    ) -> dict[str, Any] | None:
        """
        Change the status atomically, only from one of ``from_statuses``.

        Returns the updated document, or ``None`` when another caller already
        moved the payment on. ``entry`` is appended to the audit trail.
        """
        return await self.collection.find_one_and_update(
            {"uid": uid, "status": {"$in": from_statuses}},
            {
                "$set": values | {"updated_at": entry["at"]},
                "$push": {"transitions": entry},
            },
            return_document=ReturnDocument.AFTER,
        )


async def create_store(
    mongo_uri: str, database_name: str
) -> tuple[PaymentStore, AsyncMongoClient]:
    client = AsyncMongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
    try:
        await client.admin.command("ping")
    except PyMongoError:
        await client.close()
        raise
    database = client[database_name]
    return PaymentStore(database["payments"], database["migrations"]), client
