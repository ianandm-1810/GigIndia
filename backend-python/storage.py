from __future__ import annotations

import os

from pymongo import AsyncMongoClient

_client: AsyncMongoClient | None = None
_database = None


async def connect_database():
    global _client, _database
    uri = os.getenv("MONGO_URI", "").strip()
    if not uri:
        raise RuntimeError("MONGO_URI is not configured")
    _client = AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=15000)
    await _client.admin.command("ping")
    _database = _client.get_default_database(default="gigindia")
    return _database


def get_database():
    if _database is None:
        raise RuntimeError("MongoDB is not connected")
    return _database


async def close_database():
    global _client, _database
    if _client is not None:
        await _client.close()
    _client = None
    _database = None
