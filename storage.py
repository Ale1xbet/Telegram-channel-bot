import aiosqlite
import uuid
import hashlib
import asyncio
from pathlib import Path

from config import DB_PATH, MEDIA_DIR


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def init_db():
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS media (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT UNIQUE,
                content_hash TEXT,
                content_type TEXT NOT NULL DEFAULT 'photo',
                caption TEXT,
                text_content TEXT,
                is_proposal INTEGER NOT NULL DEFAULT 0,
                added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                sent_at TEXT,
                scheduled_at TEXT
            )
            """
        )

        cursor = await db.execute("PRAGMA table_info(media)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "content_hash" not in columns:
            await db.execute("ALTER TABLE media ADD COLUMN content_hash TEXT")
        if "scheduled_at" not in columns:
            await db.execute("ALTER TABLE media ADD COLUMN scheduled_at TEXT")
        if "content_type" not in columns:
            await db.execute("ALTER TABLE media ADD COLUMN content_type TEXT NOT NULL DEFAULT 'photo'")
        if "caption" not in columns:
            await db.execute("ALTER TABLE media ADD COLUMN caption TEXT")
        if "text_content" not in columns:
            await db.execute("ALTER TABLE media ADD COLUMN text_content TEXT")
        if "is_proposal" not in columns:
            await db.execute("ALTER TABLE media ADD COLUMN is_proposal INTEGER NOT NULL DEFAULT 0")

        # Заполняем хэши для файлов, добавленных до появления проверки дублей.
        cursor = await db.execute(
            "SELECT id, file_path FROM media WHERE content_type != 'text' AND content_hash IS NULL"
        )
        for media_id, file_path in await cursor.fetchall():
            try:
                digest = await asyncio.to_thread(_file_hash, Path(file_path))
                await db.execute("UPDATE media SET content_hash = ? WHERE id = ?", (digest, media_id))
            except OSError:
                pass

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS queue_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                additions_since_shuffle INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await db.execute(
            "INSERT OR IGNORE INTO queue_meta (id, additions_since_shuffle) VALUES (1, 0)"
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_type TEXT NOT NULL,
                content TEXT NOT NULL,
                submitter_id INTEGER NOT NULL,
                submitter_name TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS proposal_messages (
                admin_message_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_chat_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.commit()


async def add_media(
    file_path: str,
    caption: str | None = None,
    content_type: str = "photo",
    is_proposal: bool = False,
):
    digest = await asyncio.to_thread(_file_hash, Path(file_path))
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT OR IGNORE INTO media
            (file_path, content_type, caption, is_proposal, content_hash)
            VALUES (?, ?, ?, ?, ?)
            """,
            (file_path, content_type, caption, int(is_proposal), digest),
        )
        should_shuffle = False
        if cursor.rowcount and not is_proposal:
            await db.execute(
                "UPDATE queue_meta SET additions_since_shuffle = additions_since_shuffle + 1 WHERE id = 1"
            )
            cursor = await db.execute(
                "SELECT additions_since_shuffle FROM queue_meta WHERE id = 1"
            )
            count = (await cursor.fetchone())[0]
            if count >= 10:
                await db.execute(
                    "UPDATE queue_meta SET additions_since_shuffle = 0 WHERE id = 1"
                )
                should_shuffle = True
        await db.commit()
        return should_shuffle


async def add_text_media(text_content: str, is_proposal: bool = False):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO media (file_path, content_type, text_content, is_proposal)
            VALUES (?, 'text', ?, ?)
            """,
            (f"TEXT:{uuid.uuid4().hex}", text_content, int(is_proposal)),
        )
        await db.commit()


async def create_proposal(
    content_type: str,
    content: str,
    submitter_id: int,
    submitter_name: str,
) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO proposals (content_type, content, submitter_id, submitter_name)
            VALUES (?, ?, ?, ?)
            """,
            (content_type, content, submitter_id, submitter_name),
        )
        await db.commit()
        return cursor.lastrowid


async def save_proposal_message(
    admin_message_id: int,
    user_id: int,
    source_chat_id: int,
    source_message_id: int,
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT OR REPLACE INTO proposal_messages
            (admin_message_id, user_id, source_chat_id, source_message_id)
            VALUES (?, ?, ?, ?)
            """,
            (admin_message_id, user_id, source_chat_id, source_message_id),
        )
        await db.commit()


async def get_proposal_message(admin_message_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT admin_message_id, user_id, source_chat_id, source_message_id
            FROM proposal_messages
            WHERE admin_message_id = ?
            """,
            (admin_message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_pending_proposal(proposal_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, content_type, content, submitter_id, submitter_name
            FROM proposals
            WHERE id = ? AND status = 'pending'
            """,
            (proposal_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def set_proposal_status(proposal_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE proposals SET status = ? WHERE id = ? AND status = 'pending'",
            (status, proposal_id),
        )
        await db.commit()


async def get_pending_media():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, file_path, scheduled_at, content_type, caption, text_content, is_proposal, content_hash
            FROM media
            WHERE sent_at IS NULL
            ORDER BY id
            """
        )
        return [dict(row) for row in await cursor.fetchall()]


async def get_pending_media_page(limit: int, offset: int = 0):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, file_path, scheduled_at, content_type, caption, text_content, is_proposal, content_hash FROM media
            WHERE sent_at IS NULL
            ORDER BY id
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return [dict(row) for row in await cursor.fetchall()]


async def get_pending_media_by_id(media_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, file_path, scheduled_at, content_type, caption, text_content, is_proposal, content_hash FROM media
            WHERE id = ? AND sent_at IS NULL
            """,
            (media_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def set_media_scheduled_time(media_id: int, scheduled_at: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE media
            SET scheduled_at = ?
            WHERE id = ? AND sent_at IS NULL
            """,
            (scheduled_at, media_id),
        )
        await db.commit()


async def mark_media_sent(media_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE media SET sent_at = CURRENT_TIMESTAMP WHERE id = ?",
            (media_id,),
        )
        await db.commit()


async def count_pending_media() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM media WHERE sent_at IS NULL"
        )
        row = await cursor.fetchone()
        return row[0]


async def delete_pending_media(media_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT file_path, content_type FROM media WHERE id = ? AND sent_at IS NULL",
            (media_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False

        file_path = Path(row["file_path"]) if row["content_type"] != "text" else None
        await db.execute(
            "DELETE FROM media WHERE id = ? AND sent_at IS NULL",
            (media_id,),
        )
        await db.commit()

    if file_path is not None:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass

    return True


async def clear_pending_media() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT file_path, content_type FROM media WHERE sent_at IS NULL"
        )
        rows = await cursor.fetchall()
        file_paths = [
            row["file_path"] for row in rows
            if row["content_type"] != "text"
        ]

        await db.execute("DELETE FROM media WHERE sent_at IS NULL")
        await db.commit()

    for file_path in file_paths:
        try:
            Path(file_path).unlink(missing_ok=True)
        except OSError:
            pass

    return len(rows)


async def get_pending_hash_duplicates():
    """Возвращает группы одинаковых файлов, находящихся в очереди."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT content_hash, GROUP_CONCAT(id) AS ids, COUNT(*) AS amount
            FROM media
            WHERE sent_at IS NULL AND content_hash IS NOT NULL
            GROUP BY content_hash HAVING COUNT(*) > 1
            ORDER BY MIN(id)
            """
        )
        return [dict(row) for row in await cursor.fetchall()]


async def delete_pending_hash_duplicates() -> int:
    """Удаляет повторные файлы из очереди, оставляя по одному экземпляру каждого хэша."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, file_path, content_type
            FROM media
            WHERE sent_at IS NULL
              AND content_hash IS NOT NULL
              AND id NOT IN (
                  SELECT MIN(id)
                  FROM media
                  WHERE sent_at IS NULL AND content_hash IS NOT NULL
                  GROUP BY content_hash
              )
            """
        )
        rows = await cursor.fetchall()
        if not rows:
            return 0

        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        await db.execute(
            f"DELETE FROM media WHERE sent_at IS NULL AND id IN ({placeholders})",
            ids,
        )
        await db.commit()

    for row in rows:
        if row["content_type"] != "text" and row["file_path"]:
            try:
                Path(row["file_path"]).unlink(missing_ok=True)
            except OSError:
                pass

    return len(rows)


async def has_hash_been_sent(content_hash: str, exclude_id: int) -> bool:
    if not content_hash:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT 1 FROM media
            WHERE content_hash = ? AND sent_at IS NOT NULL AND id != ?
            LIMIT 1
            """,
            (content_hash, exclude_id),
        )
        return await cursor.fetchone() is not None
