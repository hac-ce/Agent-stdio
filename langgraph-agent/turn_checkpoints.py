"""Durable graph state and write receipts for Spring-owned turns."""

import base64
import hashlib
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
from cryptography.fernet import Fernet
from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


class CheckpointCipher:
    def __init__(self, token: str):
        key = hashlib.sha256(b"agent-stdio checkpoint v1\0" + token.encode()).digest()
        self.cipher = Fernet(base64.urlsafe_b64encode(key))

    def encrypt(self, plaintext: bytes) -> tuple[str, bytes]:
        return "fernet", self.cipher.encrypt(plaintext)

    def decrypt(self, ciphername: str, ciphertext: bytes) -> bytes:
        if ciphername != "fernet":
            raise ValueError("Invalid checkpoint cipher")
        return self.cipher.decrypt(ciphertext)


def checkpoint_file(user: str, bot: str, conversation: str, turn: str) -> Path:
    scope = "/".join(str(uuid.UUID(value)) for value in (user, bot, conversation, turn))
    name = hashlib.sha256(scope.encode()).hexdigest() + ".db"
    root = Path(os.environ.get("AGENT_CHECKPOINT_ROOT", ".agent-checkpoints"))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root / name


@asynccontextmanager
async def open_checkpoint(path: Path):
    serializer = EncryptedSerializer(CheckpointCipher(os.environ["AGENT_SERVICE_TOKEN"]))
    async with aiosqlite.connect(path) as connection:
        yield AsyncSqliteSaver(connection, serde=serializer)


@asynccontextmanager
async def write_receipt(path: Path, call_id: str):
    """Claim once. An uncertain write requires review instead of automatic re-execution."""
    async with aiosqlite.connect(path) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS write_receipts (id TEXT PRIMARY KEY, done INTEGER NOT NULL)")
        await db.execute("INSERT OR IGNORE INTO write_receipts VALUES (?,0)", (call_id,))
        async with db.execute("SELECT changes(), done FROM write_receipts WHERE id=?", (call_id,)) as rows:
            claimed, done = await rows.fetchone()
        await db.commit()
        async def completed():
            await db.execute("UPDATE write_receipts SET done=1 WHERE id=?", (call_id,))
            await db.commit()
        yield ("new" if claimed else "done" if done else "unknown"), completed


def remove_checkpoint(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def prune_checkpoints(root: Path) -> None:
    expiration = time.time() - 7 * 24 * 3600
    for path in root.glob("*.db"):
        try:
            if path.stat().st_mtime < expiration:
                remove_checkpoint(path)
        except FileNotFoundError:
            continue
