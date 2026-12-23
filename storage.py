"""SQLite-хранилище файлов с отдельным пространством для каждого браузера."""

from contextlib import contextmanager, closing
from datetime import datetime, timezone
from secrets import token_urlsafe
import sqlite3

TYPES = {"txt", "md", "csv", "json", "log"}
FILE_LIMIT = 256 * 1024
SPACE_LIMIT = 4 * 1024 * 1024
SPACE_FILES = 32
SERVICE_LIMIT = 64 * 1024 * 1024
SERVICE_FILES = 4096
MAX_INT = (1 << 63) - 1
ORDERS = {
    "recent": "modified_at DESC, id DESC",
    "name": "name_key, id",
    "size": "size DESC, id DESC",
}


class StorageError(Exception):
    """Ошибка операции, которую можно показать пользователю."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def timestamp():
    """Вернуть UTC-время для сортировки и метаданных."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path):
    """Открыть соединение, возвращающее строки с именованными полями."""
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def initialize(path, secret):
    """Подготовить базу и сохранить ключ сессий между перезапусками."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL,
                name TEXT NOT NULL,
                name_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                content BLOB NOT NULL,
                created_at TEXT NOT NULL,
                modified_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                UNIQUE (owner, name_key)
            );
        """)
        if secret:
            return secret
        db.execute(
            "INSERT OR IGNORE INTO settings VALUES ('session_key', ?)", (token_urlsafe(48),)
        )
        return db.execute("SELECT value FROM settings WHERE key='session_key'").fetchone()[0]


@contextmanager
def write(db):
    """Сериализовать проверку квоты и изменение данных одной транзакцией."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def usage(db, owner=None):
    """Подсчитать число файлов и объём пространства или всего сервиса."""
    where = "" if owner is None else " WHERE owner = ?"
    args = () if owner is None else (owner,)
    return db.execute(
        "SELECT count(*) AS files, COALESCE(sum(length(content)), 0) AS size "
        "FROM files" + where, args,
    ).fetchone()


def check_quota(db, owner, extra_bytes, extra_files=0):
    """Проверить персональную и общую квоты перед записью."""
    if extra_bytes <= 0 and not extra_files:
        return
    space, service = usage(db, owner), usage(db)
    if space["files"] + extra_files > SPACE_FILES or space["size"] + extra_bytes > SPACE_LIMIT:
        raise StorageError(409, "В пространстве нет места. Скачайте и удалите лишние файлы.")
    if service["files"] + extra_files > SERVICE_FILES or service["size"] + extra_bytes > SERVICE_LIMIT:
        raise StorageError(503, "Достигнут общий лимит хранилища. Попробуйте позже.")


def list_files(db, owner, query, kind, sort):
    """Отобрать файлы пространства по имени и расширению."""
    return db.execute(
        "SELECT id, name, kind, length(content) AS size, created_at, modified_at "
        "FROM files WHERE owner=? AND instr(name_key, ?) > 0 AND (?='' OR kind=?) "
        f"ORDER BY {ORDERS[sort]}",
        (owner, query, kind, kind),
    ).fetchall()


def file_by_id(db, owner, file_id):
    """Найти запись в своём пространстве по идентификатору."""
    item = None
    if 1 <= file_id <= MAX_INT:
        item = db.execute(
            "SELECT * FROM files WHERE id=? AND owner=?", (file_id, owner)
        ).fetchone()
    if item is None:
        raise StorageError(404, "Файл не найден.")
    return item


def create(db, owner, name, kind, data):
    """Сохранить новый файл без перезаписи одноимённого."""
    moment = timestamp()
    with write(db):
        check_quota(db, owner, len(data), 1)
        result = db.execute(
            "INSERT INTO files(owner,name,name_key,kind,content,created_at,modified_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner,name_key) DO NOTHING",
            (owner, name, name.casefold(), kind, data, moment, moment),
        )
        if not result.rowcount:
            raise StorageError(409, "Файл с таким именем уже существует.")
        return result.lastrowid


def save(db, owner, file_id, revision, data):
    """Сохранить текст, если файл не изменился после открытия редактора."""
    with write(db):
        item = file_by_id(db, owner, file_id)
        if item["revision"] != revision:
            raise StorageError(409, "Файл изменился в другой вкладке.")
        check_quota(db, owner, len(data) - len(item["content"]))
        db.execute(
            "UPDATE files SET content=?, modified_at=?, revision=revision+1 WHERE id=?",
            (data, timestamp(), file_id),
        )


def rename(db, owner, file_id, name, kind):
    """Переименовать файл, сохранив его содержимое и дату создания."""
    with write(db):
        item = file_by_id(db, owner, file_id)
        if item["name"] == name:
            return
        conflict = db.execute(
            "SELECT 1 FROM files WHERE owner=? AND name_key=? AND id<>?",
            (owner, name.casefold(), file_id),
        ).fetchone()
        if conflict:
            raise StorageError(409, "Файл с таким именем уже существует.")
        db.execute(
            "UPDATE files SET name=?, name_key=?, kind=?, modified_at=?, revision=revision+1 "
            "WHERE id=?", (name, name.casefold(), kind, timestamp(), file_id),
        )


def delete(db, owner, file_id):
    """Удалить только файл из текущего пространства."""
    with write(db):
        file_by_id(db, owner, file_id)
        db.execute("DELETE FROM files WHERE id=?", (file_id,))


def archive_items(db, owner):
    """Получить имена и содержимое файлов для резервной копии."""
    return db.execute("SELECT name, content FROM files WHERE owner=? ORDER BY name_key", (owner,))
