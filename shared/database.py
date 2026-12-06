import aiosqlite
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
import json
import os
import re
from shared.encryption import FieldEncryptor

log = logging.getLogger("database")


# Safe default permissions for the @everyone role.
# Older builds used a mask that included ADMINISTRATOR, MANAGE_CHANNELS and
# MANAGE_SERVER, effectively making every member an administrator.
DEFAULT_EVERYONE_PERMISSIONS = (
    0x00000001  # CREATE_INVITE
    | 0x00000040  # ADD_REACTIONS
    | 0x00000400  # VIEW_CHANNEL
    | 0x00000800  # SEND_MESSAGES
    | 0x00004000  # EMBED_LINKS
    | 0x00008000  # ATTACH_FILES
    | 0x00010000  # READ_MESSAGE_HISTORY
    | 0x00040000  # USE_EXTERNAL_EMOJIS
    | 0x00100000  # CONNECT
    | 0x00200000  # SPEAK
    | 0x02000000  # USE_VAD
    | 0x04000000  # CHANGE_NICKNAME
)
_LEGACY_EVERYONE_PERMISSIONS = 104324665


class _SqliteCursor:
    """Thin wrapper around aiosqlite cursor to normalize the API."""
    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount

    async def fetchone(self):
        return await self._cursor.fetchone()

    async def fetchall(self):
        return await self._cursor.fetchall()


class _PostgresCursor:
    """Wraps asyncpg results to look like an aiosqlite cursor."""
    def __init__(self, records=None, lastrowid=None, rowcount=None):
        self._records = records or []
        self._lastrowid = lastrowid
        self._rowcount = rowcount

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def rowcount(self):
        return self._rowcount

    async def fetchone(self):
        return self._records[0] if self._records else None

    async def fetchall(self):
        return self._records


class _PostgresAdapter:
    """Translates SQLite-style queries to PostgreSQL."""

    _PLACEHOLDER = re.compile(r"\?")
    _INSERT_TABLE = re.compile(
        r"\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
    )
    # Tables whose SQLite code reads cursor.lastrowid.
    _ID_TABLES = {
        "users", "servers", "channels", "messages", "roles",
        "threads", "server_invites", "direct_messages",
    }

    def __init__(self, pool):
        self._pool = pool

    async def execute(self, sql: str, params: tuple = ()) -> _PostgresCursor:
        sql, pg_params = self._translate(sql, params)
        async with self._pool.acquire() as conn:
            stmt = sql.strip().upper()
            if stmt.startswith("SELECT"):
                records = await conn.fetch(sql, *pg_params)
                return _PostgresCursor(records=list(records))
            elif stmt.startswith("INSERT"):
                match = self._INSERT_TABLE.match(sql)
                table = match.group(1).lower() if match else ""
                if table in self._ID_TABLES and "RETURNING" not in stmt:
                    sql = sql.rstrip(";") + " RETURNING id"
                    record = await conn.fetchrow(sql, *pg_params)
                    return _PostgresCursor(
                        lastrowid=record["id"] if record else None
                    )
                result = await conn.execute(sql, *pg_params)
                rowcount = 0
                if result and " " in result:
                    try:
                        rowcount = int(result.split()[-1])
                    except ValueError:
                        pass
                return _PostgresCursor(rowcount=rowcount)
            else:
                result = await conn.execute(sql, *pg_params)
                # Parse "DELETE 5" or "UPDATE 3" to get rowcount
                rowcount = 0
                if result and " " in result:
                    try:
                        rowcount = int(result.split()[-1])
                    except ValueError:
                        pass
                return _PostgresCursor(rowcount=rowcount)

    async def execute_fetchall(self, sql: str, params: tuple = ()):
        sql, pg_params = self._translate(sql, params)
        async with self._pool.acquire() as conn:
            return await conn.fetch(sql, *pg_params)

    async def executemany(self, sql: str, params_list):
        sql, _ = self._translate(sql, params_list[0] if params_list else ())
        async with self._pool.acquire() as conn:
            await conn.executemany(sql, params_list)

    async def executescript(self, sql: str):
        """Split SQL script into individual statements and execute."""
        async with self._pool.acquire() as conn:
            for statement in self._split_statements(sql):
                statement = statement.strip()
                if statement:
                    await conn.execute(statement)

    async def commit(self):
        # asyncpg operates in autocommit mode for these short statements.
        return

    def _translate(self, sql: str, params: tuple) -> tuple:
        """Convert SQLite SQL to PostgreSQL."""
        # Replace ? with $1, $2, ...
        pg_params = list(params)
        parts = self._PLACEHOLDER.split(sql)
        new_sql = ""
        for i, part in enumerate(parts):
            new_sql += part
            if i < len(parts) - 1:
                new_sql += f"${i + 1}"

        # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING
        new_sql = re.sub(
            r"INSERT OR IGNORE INTO",
            "INSERT INTO",
            new_sql,
            flags=re.IGNORECASE,
        )
        # If we removed OR IGNORE, add ON CONFLICT DO NOTHING
        if "INSERT INTO" in new_sql and "ON CONFLICT" not in new_sql:
            new_sql = new_sql.rstrip(";") + " ON CONFLICT DO NOTHING"

        # CURRENT_TIMESTAMP -> now()
        new_sql = new_sql.replace("CURRENT_TIMESTAMP", "now()")

        # GROUP_CONCAT -> STRING_AGG (cast non-text values for PG)
        new_sql = re.sub(
            r"GROUP_CONCAT\(([^)]+)\)",
            r"STRING_AGG(\1::text, ',')",
            new_sql,
            flags=re.IGNORECASE,
        )

        return new_sql, pg_params

    def _split_statements(self, sql: str):
        """Split a SQL script into individual statements."""
        # Simple split on semicolons, respecting strings
        result = []
        current = []
        in_string = False
        quote_char = None
        for ch in sql:
            if in_string:
                current.append(ch)
                if ch == quote_char:
                    in_string = False
            elif ch in ("'", '"'):
                in_string = True
                quote_char = ch
                current.append(ch)
            elif ch == ";":
                result.append("".join(current))
                current = []
            else:
                current.append(ch)
        if current:
            result.append("".join(current))
        return result


class Database:
    def __init__(self, db_path: str = "labhairliom.db", encryptor: Optional[FieldEncryptor] = None):
        self.db_path = db_path
        self.db: Optional[aiosqlite.Connection] = None
        self._pg: Optional[_PostgresAdapter] = None
        self.encryptor = encryptor
        # One-time data migration: pre-rebrand builds used "asciline.db" as the
        # default filename. If the new default doesn't exist yet but the legacy
        # file sits next to it, move it so existing data is preserved. The
        # literal below is intentionally the ONLY legacy-name reference left.
        if not db_path.startswith(("postgresql://", "postgres://")):
            try:
                legacy = os.path.join(os.path.dirname(db_path), "asciline.db")
                if legacy != db_path and os.path.exists(legacy) and not os.path.exists(db_path):
                    os.replace(legacy, db_path)
            except OSError:
                pass

    @property
    def backend(self):
        return self._pg or self.db

    @staticmethod
    def _escape_like(s: str) -> str:
        """Escape % and _ characters for use in LIKE queries."""
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def connect(self):
        if self.db_path.startswith("postgresql://") or self.db_path.startswith("postgres://"):
            try:
                import asyncpg
            except ImportError:
                raise ImportError(
                    "asyncpg is required for PostgreSQL. Install with: pip install asyncpg"
                )
            pool = await asyncpg.create_pool(self.db_path)
            self._pg = _PostgresAdapter(pool)
            await self._pg.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    display_name TEXT,
                    avatar_url TEXT,
                    status TEXT DEFAULT 'offline',
                    about_me TEXT DEFAULT '',
                    auto_ignore_dm INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT,
                    last_seen TEXT
                );
                CREATE TABLE IF NOT EXISTS user_keys (
                    user_id INTEGER PRIMARY KEY,
                    identity_pub TEXT NOT NULL,
                    signing_pub TEXT NOT NULL,
                    updated_at TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS servers (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_id INTEGER NOT NULL,
                    icon_url TEXT,
                    description TEXT DEFAULT '',
                    is_public BOOLEAN DEFAULT FALSE,
                    created_at TEXT,
                    FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS server_members (
                    server_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    nickname TEXT,
                    joined_at TEXT,
                    PRIMARY KEY (server_id, user_id),
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS channels (
                    id SERIAL PRIMARY KEY,
                    server_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    channel_type TEXT NOT NULL DEFAULT 'text',
                    topic TEXT DEFAULT '',
                    position INTEGER DEFAULT 0,
                    is_nsfw BOOLEAN DEFAULT FALSE,
                    slowmode INTEGER DEFAULT 0,
                    encryption_key TEXT,
                    created_at TEXT,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS roles (
                    id SERIAL PRIMARY KEY,
                    server_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    color INTEGER DEFAULT 0,
                    permissions INTEGER DEFAULT 0,
                    position INTEGER DEFAULT 0,
                    is_hoisted BOOLEAN DEFAULT FALSE,
                    is_mentionable BOOLEAN DEFAULT FALSE,
                    created_at TEXT,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS user_roles (
                    user_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    PRIMARY KEY (user_id, role_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS channel_permissions (
                    channel_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    allow INTEGER DEFAULT 0,
                    deny INTEGER DEFAULT 0,
                    PRIMARY KEY (channel_id, role_id),
                    FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
                    FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id SERIAL PRIMARY KEY,
                    channel_id INTEGER NOT NULL,
                    thread_id INTEGER,
                    author_id INTEGER NOT NULL,
                    content TEXT,
                    attachments TEXT DEFAULT '[]',
                    embeds TEXT DEFAULT '[]',
                    reply_to_id INTEGER,
                    is_pinned BOOLEAN DEFAULT FALSE,
                    is_edited BOOLEAN DEFAULT FALSE,
                    is_e2e INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT,
                    edited_at TEXT,
                    deleted_at TEXT,
                    FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
                    FOREIGN KEY (author_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS reactions (
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    emoji TEXT NOT NULL,
                    emoji_token TEXT,
                    created_at TEXT,
                    PRIMARY KEY (message_id, user_id, emoji),
                    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS threads (
                    id SERIAL PRIMARY KEY,
                    channel_id INTEGER NOT NULL,
                    parent_message_id INTEGER,
                    name TEXT NOT NULL,
                    creator_id INTEGER NOT NULL,
                    is_archived BOOLEAN DEFAULT FALSE,
                    created_at TEXT,
                    updated_at TEXT,
                    FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
                    FOREIGN KEY (creator_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS thread_members (
                    thread_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    joined_at TEXT,
                    PRIMARY KEY (thread_id, user_id),
                    FOREIGN KEY (thread_id) REFERENCES threads(id) ON DELETE CASCADE,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS server_bans (
                    server_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    reason TEXT DEFAULT '',
                    banned_by INTEGER NOT NULL,
                    created_at TEXT,
                    PRIMARY KEY (server_id, user_id),
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (banned_by) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS direct_messages (
                    id SERIAL PRIMARY KEY,
                    sender_id INTEGER NOT NULL,
                    recipient_id INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    attachments TEXT DEFAULT '[]',
                    is_read BOOLEAN DEFAULT FALSE,
                    is_e2e INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT,
                    deleted_at TEXT,
                    FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (recipient_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS friendships (
                    user_id INTEGER NOT NULL,
                    friend_id INTEGER NOT NULL,
                    status TEXT DEFAULT 'pending',
                    created_at TEXT,
                    PRIMARY KEY (user_id, friend_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (friend_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS dm_ignores (
                    user_id INTEGER NOT NULL,
                    ignored_id INTEGER NOT NULL,
                    created_at TEXT,
                    PRIMARY KEY (user_id, ignored_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (ignored_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS server_invites (
                    id SERIAL PRIMARY KEY,
                    server_id INTEGER NOT NULL,
                    creator_id INTEGER NOT NULL,
                    code TEXT UNIQUE NOT NULL,
                    code_hash TEXT,
                    uses INTEGER DEFAULT 0,
                    max_uses INTEGER DEFAULT 0,
                    expires_at TEXT,
                    created_at TEXT,
                    FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE,
                    FOREIGN KEY (creator_id) REFERENCES users(id) ON DELETE CASCADE
                );
            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id INTEGER PRIMARY KEY,
                bio TEXT DEFAULT '',
                avatar_url TEXT DEFAULT '',
                custom_status TEXT DEFAULT '',
                avatar_data BYTEA,
                avatar_mime TEXT DEFAULT '',
                updated_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS message_pins (
                message_id INTEGER PRIMARY KEY,
                pinned_by INTEGER NOT NULL,
                pinned_at TEXT,
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE,
                FOREIGN KEY (pinned_by) REFERENCES users(id) ON DELETE CASCADE
            );
                CREATE TABLE IF NOT EXISTS message_search_tokens (
                    message_id INTEGER NOT NULL,
                    token TEXT NOT NULL,
                    PRIMARY KEY (message_id, token),
                    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(channel_id, id);
                CREATE INDEX IF NOT EXISTS idx_messages_author ON messages(author_id);
                CREATE INDEX IF NOT EXISTS idx_server_members_user ON server_members(user_id);
                CREATE INDEX IF NOT EXISTS idx_channels_server ON channels(server_id, position);
                CREATE INDEX IF NOT EXISTS idx_dm_sender ON direct_messages(sender_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_dm_recipient ON direct_messages(recipient_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_dm_sender_id ON direct_messages(sender_id, id);
                CREATE INDEX IF NOT EXISTS idx_dm_recipient_id ON direct_messages(recipient_id, id);
                CREATE INDEX IF NOT EXISTS idx_search_token ON message_search_tokens(token);
            """)
        else:
            self.db = await aiosqlite.connect(self.db_path)
            self.backend.row_factory = aiosqlite.Row
            await self.backend.execute("PRAGMA journal_mode=WAL")
            await self.backend.execute("PRAGMA foreign_keys=ON")
            await self._create_tables()
        # Add encryption lookup columns if encryption is enabled
        if self.encryptor:
            await self._add_encryption_columns()
        # Generate encryption keys for channels that don't have one
        await self._ensure_channel_keys()
        # Ensure per-user settings columns exist (auto_ignore_dm, etc.)
        await self._ensure_user_settings_columns()
        # Add lookup/search/token columns and tables.
        await self._ensure_encryption_schema()
        # Existing PostgreSQL databases need TIMESTAMP → TEXT conversion.
        await self._migrate_pg_timestamp_columns()
        # Refuse to run with the wrong key before touching any rows.
        await self._verify_or_create_key_check()
        # Encrypt legacy plaintext timestamps/statuses and avatar blobs.
        await self._migrate_encrypted_fields()
        await self._migrate_avatar_data()
        # Recompute keyed lookup hashes (usernames, emails, invite codes).
        await self._migrate_lookup_hashes()
        # Build deterministic reaction tokens and the encrypted search index.
        await self._ensure_reaction_tokens()
        await self._ensure_search_index()
        # Repair the legacy @everyone permission mask, which granted admin.
        await self._migrate_everyone_permissions()

    async def close(self):
        if self._pg:
            await self._pg._pool.close()
        elif self.db:
            await self.backend.close()

    # --- Encryption helpers ---------------------------------------------------

    def _enc(self, table: str, column: str, value: Optional[str]) -> Optional[str]:
        """Encrypt a value if encryption is enabled and column is sensitive."""
        if not self.encryptor or value is None:
            return value
        return self.encryptor.encrypt_field(table, column, value)

    def _dec(self, table: str, column: str, value: Optional[str]) -> Optional[str]:
        """Decrypt a value if encryption is enabled and column is sensitive."""
        if not self.encryptor or value is None:
            return value
        return self.encryptor.decrypt_field(table, column, value)

    def _hash_val(self, table: str, column: str, value: str) -> Optional[str]:
        """Get lookup hash for a value, for WHERE clauses on encrypted fields."""
        if not self.encryptor:
            return None
        return self.encryptor.get_lookup_hash(table, column, value)

    @staticmethod
    def _now_iso() -> str:
        """Current UTC time as an ISO-8601 string."""
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    async def _migration_done(self, key: str) -> bool:
        cursor = await self.backend.execute(
            "SELECT 1 FROM meta WHERE key = ?", (key,)
        )
        return await cursor.fetchone() is not None

    async def _mark_migration(self, key: str) -> None:
        await self.backend.execute("DELETE FROM meta WHERE key = ?", (key,))
        await self.backend.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)", (key, "1")
        )
        await self.backend.commit()

    def _enc_now(self, table: str, column: str) -> str:
        """Current timestamp, encrypted when the column is sensitive.

        Using this for every timestamp write keeps ``created_at``,
        ``updated_at``, ``last_seen`` and similar columns opaque at rest even
        when the schema default would otherwise write plaintext.
        """
        now = self._now_iso()
        return self._enc(table, column, now) or now

    def _token(self, value: str) -> str:
        """Deterministic token for reaction/search equality lookups."""
        if not value:
            return ""
        if self.encryptor:
            return self.encryptor.keyed_hash(value)
        return value.lower()

    def _search_token(self, word: str) -> str:
        if self.encryptor:
            return self.encryptor.keyed_hash("search:" + word)
        return word.lower()

    def _reaction_token(self, emoji: str) -> str:
        if self.encryptor:
            return self.encryptor.keyed_hash("reaction:" + emoji)
        return emoji.lower()

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        """Split message text into unique lower-case word tokens."""
        if not text:
            return []
        return list(dict.fromkeys(re.findall(r"\w+", text.lower())))

    @staticmethod
    def _looks_like_ciphertext(value: str) -> bool:
        """Heuristic: base64 of nonce+ciphertext+tag is at least ~40 chars."""
        if len(value) < 40:
            return False
        return bool(re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value))

    def _decrypt_row(self, table: str, row: Optional[dict]) -> Optional[dict]:
        """Decrypt all sensitive fields in a row."""
        if not row or not self.encryptor:
            return row
        result = dict(row)
        for column in self.encryptor.ENCRYPTED_FIELDS.get(table, set()):
            if column in result and result[column]:
                result[column] = self._dec(table, column, result[column])
        return result

    def _decrypt_rows(self, table: str, rows: list) -> list:
        """Decrypt all sensitive fields in a list of rows."""
        return [self._decrypt_row(table, r) for r in rows]

    async def _add_encryption_columns(self):
        """Add lookup hash columns for encrypted fields."""
        if not self.encryptor:
            return
        # Users table: add _username_hash and _email_hash columns
        for col in ("_username_hash", "_email_hash"):
            try:
                await self.backend.execute(
                    f"ALTER TABLE users ADD COLUMN {col} TEXT"
                )
            except Exception:
                pass  # Column already exists
        # Create indexes on hash columns for fast lookups
        try:
            await self.backend.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_username_hash ON users(_username_hash)"
            )
        except Exception:
            pass
        try:
            await self.backend.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_email_hash ON users(_email_hash)"
            )
        except Exception:
            pass
        await self.backend.commit()

    async def _ensure_channel_keys(self):
        """Generate encryption keys for channels that don't have one yet."""
        import secrets as _secrets
        # Ensure the encryption_key column exists (for pre-existing databases)
        try:
            await self.backend.execute(
                "ALTER TABLE channels ADD COLUMN encryption_key TEXT"
            )
            await self.backend.commit()
        except Exception:
            pass  # Column already exists
        cursor = await self.backend.execute(
            "SELECT id FROM channels WHERE encryption_key IS NULL OR encryption_key = ''"
        )
        rows = await cursor.fetchall()
        for row in rows:
            ch_id = row[0] if isinstance(row, (tuple, list)) else dict(row).get("id")
            if ch_id is None:
                continue
            channel_key = _secrets.token_urlsafe(32)
            enc_key = self._enc("channels", "encryption_key", channel_key)
            await self.backend.execute(
                "UPDATE channels SET encryption_key = ? WHERE id = ?",
                (enc_key, ch_id)
            )
        if rows:
            await self.backend.commit()

    async def _ensure_user_settings_columns(self):
        """Add per-user settings columns to existing databases."""
        for stmt in (
            "ALTER TABLE users ADD COLUMN auto_ignore_dm INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await self.backend.execute(stmt)
                await self.backend.commit()
            except Exception:
                pass  # column already exists

    async def _ensure_encryption_schema(self):
        """Add the columns/tables used by encrypted lookups and search."""
        for stmt in (
            "ALTER TABLE reactions ADD COLUMN emoji_token TEXT",
            "ALTER TABLE server_invites ADD COLUMN code_hash TEXT",
            "ALTER TABLE roles ADD COLUMN created_at TIMESTAMP",
            "ALTER TABLE messages ADD COLUMN is_e2e INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE direct_messages ADD COLUMN is_e2e INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                await self.backend.execute(stmt)
                await self.backend.commit()
            except Exception:
                pass  # column already exists
        await self.backend.executescript("""
            CREATE TABLE IF NOT EXISTS message_search_tokens (
                message_id INTEGER NOT NULL,
                token TEXT NOT NULL,
                PRIMARY KEY (message_id, token),
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS user_keys (
                user_id INTEGER PRIMARY KEY,
                identity_pub TEXT NOT NULL,
                signing_pub TEXT NOT NULL,
                updated_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_search_token ON message_search_tokens(token);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_invites_code_hash ON server_invites(code_hash);
            CREATE INDEX IF NOT EXISTS idx_reactions_token ON reactions(message_id, emoji_token);
        """)
        await self.backend.commit()

    async def _verify_or_create_key_check(self):
        """Refuse to open a database with the wrong master key."""
        if not self.encryptor:
            return
        cursor = await self.backend.execute(
            "SELECT value FROM meta WHERE key = ?", ("key_check",)
        )
        row = await cursor.fetchone()
        if row:
            stored = dict(row).get("value")
            ok, plain = self.encryptor.try_decrypt(stored or "")
            if not ok or plain != "labhairliom":
                raise RuntimeError(
                    "Database encryption key does not match this database. "
                    "Use the original .labhairliom_key file; refusing to start."
                )
            return

        # First run with no key-check marker.  Usernames are capped at 32
        # characters, so anything that looks like a 40+ char base64
        # ciphertext in that column must be encrypted.  If it does not
        # decrypt, the supplied key is wrong.
        try:
            cursor = await self.backend.execute(
                "SELECT username FROM users WHERE username IS NOT NULL AND username != '' LIMIT 10"
            )
            for user_row in await cursor.fetchall():
                value = str(dict(user_row).get("username") or "")
                if self._looks_like_ciphertext(value):
                    ok, _plain = self.encryptor.try_decrypt(value)
                    if not ok:
                        raise RuntimeError(
                            "Database appears to be encrypted with a different key. "
                            "Use the original .labhairliom_key file; refusing to start."
                        )
        except RuntimeError:
            raise
        except Exception:
            pass

        await self.backend.execute("DELETE FROM meta WHERE key = ?", ("key_check",))
        await self.backend.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            ("key_check", self.encryptor.encrypt("labhairliom")),
        )
        await self.backend.commit()

    async def _migrate_pg_timestamp_columns(self):
        """Convert legacy PostgreSQL TIMESTAMP columns to TEXT.

        Encrypted timestamps are opaque strings, so PostgreSQL must store them
        as TEXT.  SQLite is dynamically typed and needs no equivalent.
        """
        if not self._pg:
            return
        if await self._migration_done("pg_text_timestamps_v1"):
            return
        columns = (
            ("users", "created_at"), ("users", "last_seen"),
            ("servers", "created_at"), ("server_members", "joined_at"),
            ("channels", "created_at"), ("roles", "created_at"),
            ("messages", "created_at"), ("messages", "edited_at"),
            ("messages", "deleted_at"), ("reactions", "created_at"),
            ("threads", "created_at"), ("threads", "updated_at"),
            ("thread_members", "joined_at"), ("server_bans", "created_at"),
            ("direct_messages", "created_at"), ("direct_messages", "deleted_at"),
            ("friendships", "created_at"), ("server_invites", "expires_at"),
            ("server_invites", "created_at"), ("user_profiles", "updated_at"),
            ("message_pins", "pinned_at"),
        )
        for table, column in columns:
            try:
                await self.backend.execute(
                    f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT"
                )
            except Exception:
                pass
            try:
                await self.backend.execute(
                    f"ALTER TABLE {table} ALTER COLUMN {column} "
                    f"TYPE TEXT USING {column}::text"
                )
            except Exception as exc:
                log.warning(
                    "could not convert %s.%s to TEXT: %s", table, column, exc
                )
        await self._mark_migration("pg_text_timestamps_v1")

    async def _migrate_encrypted_fields(self):
        """Encrypt legacy plaintext values in columns marked as encrypted.

        Older builds relied on schema defaults (``CURRENT_TIMESTAMP``) and
        literal status strings, so timestamps/statuses could be plaintext even
        with encryption enabled.  This one-time pass rewrites them.
        """
        if not self.encryptor:
            return
        if await self._migration_done("encrypted_fields_v3"):
            return
        if self._pg:
            pk_map = {
                "users": ("id",),
                "servers": ("id",),
                "channels": ("id",),
                "messages": ("id",),
                "direct_messages": ("id",),
                "roles": ("id",),
                "threads": ("id",),
                "reactions": ("message_id", "user_id", "emoji"),
                "friendships": ("user_id", "friend_id"),
                "server_bans": ("server_id", "user_id"),
                "server_members": ("server_id", "user_id"),
                "thread_members": ("thread_id", "user_id"),
                "user_profiles": ("user_id",),
                "message_pins": ("message_id",),
                "server_invites": ("id",),
            }
            for table, columns in FieldEncryptor.ENCRYPTED_FIELDS.items():
                pk = pk_map.get(table)
                if not columns or not pk:
                    continue
                try:
                    cursor = await self.backend.execute(f"SELECT * FROM {table}")
                    rows = await cursor.fetchall()
                except Exception:
                    continue
                for row in rows:
                    data = dict(row)
                    updates: dict[str, str] = {}
                    for column in columns:
                        if column not in data:
                            continue
                        value = data[column]
                        if value is None or value == "":
                            continue
                        text = str(value)
                        ok, _plain = self.encryptor.try_decrypt(text)
                        if not ok:
                            if self._looks_like_ciphertext(text):
                                log.warning(
                                    "cannot decrypt %s.%s; leaving it unchanged",
                                    table,
                                    column,
                                )
                                continue
                            updates[column] = self.encryptor.encrypt(text)
                    if updates:
                        set_clause = ", ".join(f"{col} = ?" for col in updates)
                        where = " AND ".join(f"{key} = ?" for key in pk)
                        await self.backend.execute(
                            f"UPDATE {table} SET {set_clause} WHERE {where}",
                            (*updates.values(), *(data[key] for key in pk)),
                        )
            await self._mark_migration("encrypted_fields_v3")
            return
        for table, columns in FieldEncryptor.ENCRYPTED_FIELDS.items():
            if not columns:
                continue
            try:
                cursor = await self.backend.execute(
                    f"SELECT rowid AS __rowid__, * FROM {table}"
                )
                rows = await cursor.fetchall()
            except Exception:
                continue
            for row in rows:
                data = dict(row)
                rowid = data.pop("__rowid__", None)
                if rowid is None:
                    continue
                updates: dict[str, str] = {}
                for column in columns:
                    if column not in data:
                        continue
                    value = data[column]
                    if value is None or value == "":
                        continue
                    text = str(value)
                    ok, _plain = self.encryptor.try_decrypt(text)
                    if not ok:
                        if self._looks_like_ciphertext(text):
                            log.warning(
                                "cannot decrypt %s.%s (looks like ciphertext; "
                                "wrong key?); leaving it unchanged",
                                table,
                                column,
                            )
                            continue
                        updates[column] = self.encryptor.encrypt(text)
                if updates:
                    set_clause = ", ".join(f"{col} = ?" for col in updates)
                    await self.backend.execute(
                        f"UPDATE {table} SET {set_clause} WHERE rowid = ?",
                        (*updates.values(), rowid),
                    )
        await self._mark_migration("encrypted_fields_v3")

    async def _migrate_avatar_data(self):
        """Encrypt legacy plaintext avatar BLOBs."""
        if not self.encryptor:
            return
        if await self._migration_done("avatar_data_v3"):
            return
        try:
            cursor = await self.backend.execute(
                "SELECT user_id, avatar_data FROM user_profiles WHERE avatar_data IS NOT NULL"
            )
            rows = await cursor.fetchall()
        except Exception:
            return
        for row in rows:
            data = dict(row)
            value = data.get("avatar_data")
            if value is None:
                continue
            if isinstance(value, str) and value.startswith("enc1:"):
                continue
            if isinstance(value, bytes) and value.startswith(b"enc1:"):
                continue
            raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            encrypted_avatar = self.encryptor.encrypt_bytes(raw)
            if self._pg:
                encrypted_avatar = encrypted_avatar.encode("ascii")
            await self.backend.execute(
                "UPDATE user_profiles SET avatar_data = ? WHERE user_id = ?",
                (encrypted_avatar, data["user_id"]),
            )
        await self._mark_migration("avatar_data_v3")

    async def _migrate_lookup_hashes(self):
        """Recompute deterministic lookup hashes with the keyed HMAC."""
        if not self.encryptor:
            return
        if await self._migration_done("lookup_hashes_v2"):
            return
        cursor = await self.backend.execute("SELECT id, username, email FROM users")
        for row in await cursor.fetchall():
            data = dict(row)
            username = self._dec("users", "username", data.get("username"))
            email = self._dec("users", "email", data.get("email"))
            await self.backend.execute(
                "UPDATE users SET _username_hash = ?, _email_hash = ? WHERE id = ?",
                (
                    self._hash_val("users", "username", username or ""),
                    self._hash_val("users", "email", email or ""),
                    data["id"],
                ),
            )
        cursor = await self.backend.execute("SELECT id, code FROM server_invites")
        for row in await cursor.fetchall():
            data = dict(row)
            code = self._dec("server_invites", "code", data.get("code"))
            await self.backend.execute(
                "UPDATE server_invites SET code_hash = ? WHERE id = ?",
                (self._hash_val("server_invites", "code", code or ""), data["id"]),
            )
        await self._mark_migration("lookup_hashes_v2")

    async def _ensure_reaction_tokens(self):
        """Populate the deterministic emoji token column."""
        if await self._migration_done("reaction_tokens_v2"):
            return
        if self._pg:
            try:
                cursor = await self.backend.execute(
                    "SELECT message_id, user_id, emoji FROM reactions"
                )
                rows = await cursor.fetchall()
            except Exception:
                return
            for row in rows:
                data = dict(row)
                old_emoji = data.get("emoji")
                emoji = self._dec("reactions", "emoji", old_emoji)
                await self.backend.execute(
                    "UPDATE reactions SET emoji = ?, emoji_token = ? "
                    "WHERE message_id = ? AND user_id = ? AND emoji = ?",
                    (
                        self._enc("reactions", "emoji", emoji),
                        self._reaction_token(emoji or ""),
                        data["message_id"],
                        data["user_id"],
                        old_emoji,
                    ),
                )
            await self._mark_migration("reaction_tokens_v2")
            return
        try:
            cursor = await self.backend.execute(
                "SELECT rowid AS __rowid__, emoji FROM reactions"
            )
            rows = await cursor.fetchall()
        except Exception:
            return
        for row in rows:
            data = dict(row)
            emoji = self._dec("reactions", "emoji", data.get("emoji"))
            await self.backend.execute(
                "UPDATE reactions SET emoji_token = ? WHERE rowid = ?",
                (self._reaction_token(emoji or ""), data["__rowid__"]),
            )
        await self._mark_migration("reaction_tokens_v2")

    async def _index_message(self, message_id: int, content: str) -> None:
        if not self.encryptor:
            return
        for token in self._tokenize(content):
            await self.backend.execute(
                "INSERT OR IGNORE INTO message_search_tokens (message_id, token) "
                "VALUES (?, ?)",
                (message_id, self._search_token(token)),
            )

    async def _remove_search_tokens(self, message_id: int) -> None:
        await self.backend.execute(
            "DELETE FROM message_search_tokens WHERE message_id = ?", (message_id,)
        )

    async def _ensure_search_index(self):
        """Build the keyed word index once for an existing database."""
        if not self.encryptor:
            return
        cursor = await self.backend.execute(
            "SELECT value FROM meta WHERE key = ?", ("search_index_v1",)
        )
        if await cursor.fetchone():
            return
        await self.backend.execute("DELETE FROM message_search_tokens")
        cursor = await self.backend.execute(
            "SELECT id, content FROM messages WHERE content IS NOT NULL AND content != ''"
        )
        for row in await cursor.fetchall():
            data = dict(row)
            content = self._dec("messages", "content", data.get("content"))
            await self._index_message(data["id"], content or "")
        await self.backend.execute("DELETE FROM meta WHERE key = ?", ("search_index_v1",))
        await self.backend.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)", ("search_index_v1", "1")
        )
        await self.backend.commit()

    async def _migrate_everyone_permissions(self):
        """Replace the unsafe legacy @everyone mask on existing databases.

        Role names may be encrypted, so the name is resolved through the
        normal decrypting path.  Only the exact legacy mask is rewritten,
        leaving any deliberately customised @everyone role untouched.
        """
        cursor = await self.backend.execute(
            "SELECT id, name, permissions FROM roles"
        )
        rows = await cursor.fetchall()
        changed = False
        for row in rows:
            data = dict(row)
            name = self._dec("roles", "name", data.get("name"))
            if (
                name == "@everyone"
                and (data.get("permissions") or 0) == _LEGACY_EVERYONE_PERMISSIONS
            ):
                await self.backend.execute(
                    "UPDATE roles SET permissions = ? WHERE id = ?",
                    (DEFAULT_EVERYONE_PERMISSIONS, data["id"]),
                )
                changed = True
        if changed:
            await self.backend.commit()

    async def _create_tables(self):
        await self.backend.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                display_name TEXT,
                avatar_url TEXT,
                status TEXT DEFAULT 'offline',
                about_me TEXT DEFAULT '',
                auto_ignore_dm INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS user_keys (
                user_id INTEGER PRIMARY KEY,
                identity_pub TEXT NOT NULL,
                signing_pub TEXT NOT NULL,
                updated_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                owner_id INTEGER NOT NULL,
                icon_url TEXT,
                description TEXT DEFAULT '',
                is_public BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS server_members (
                server_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                nickname TEXT,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (server_id, user_id),
                FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                channel_type TEXT NOT NULL DEFAULT 'text',
                topic TEXT DEFAULT '',
                position INTEGER DEFAULT 0,
                is_nsfw BOOLEAN DEFAULT 0,
                slowmode INTEGER DEFAULT 0,
                encryption_key TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                color INTEGER DEFAULT 0,
                permissions INTEGER DEFAULT 0,
                position INTEGER DEFAULT 0,
                is_hoisted BOOLEAN DEFAULT 0,
                is_mentionable BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS user_roles (
                user_id INTEGER NOT NULL,
                role_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, role_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS channel_permissions (
                channel_id INTEGER NOT NULL,
                role_id INTEGER NOT NULL,
                allow INTEGER DEFAULT 0,
                deny INTEGER DEFAULT 0,
                PRIMARY KEY (channel_id, role_id),
                FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
                FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                thread_id INTEGER,
                author_id INTEGER NOT NULL,
                content TEXT,
                attachments TEXT DEFAULT '[]',
                embeds TEXT DEFAULT '[]',
                reply_to_id INTEGER,
                is_pinned BOOLEAN DEFAULT 0,
                is_edited BOOLEAN DEFAULT 0,
                is_e2e INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                edited_at TIMESTAMP,
                deleted_at TIMESTAMP,
                FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
                FOREIGN KEY (thread_id) REFERENCES threads(id) ON DELETE SET NULL,
                FOREIGN KEY (author_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS reactions (
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                emoji TEXT NOT NULL,
                emoji_token TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (message_id, user_id, emoji),
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS threads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                parent_message_id INTEGER,
                name TEXT NOT NULL,
                creator_id INTEGER NOT NULL,
                is_archived BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
                FOREIGN KEY (parent_message_id) REFERENCES messages(id) ON DELETE SET NULL,
                FOREIGN KEY (creator_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS thread_members (
                thread_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (thread_id, user_id),
                FOREIGN KEY (thread_id) REFERENCES threads(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS server_bans (
                server_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reason TEXT DEFAULT '',
                banned_by INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (server_id, user_id),
                FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (banned_by) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                attachments TEXT DEFAULT '[]',
                is_read BOOLEAN DEFAULT 0,
                is_e2e INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                deleted_at TIMESTAMP,
                FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (recipient_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS friendships (
                user_id INTEGER NOT NULL,
                friend_id INTEGER NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, friend_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (friend_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS dm_ignores (
                user_id INTEGER NOT NULL,
                ignored_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, ignored_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (ignored_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS server_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER NOT NULL,
                creator_id INTEGER NOT NULL,
                code TEXT UNIQUE NOT NULL,
                code_hash TEXT,
                uses INTEGER DEFAULT 0,
                max_uses INTEGER DEFAULT 0,
                expires_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE CASCADE,
                FOREIGN KEY (creator_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id INTEGER PRIMARY KEY,
                bio TEXT DEFAULT '',
                avatar_url TEXT DEFAULT '',
                custom_status TEXT DEFAULT '',
                avatar_data BLOB,
                avatar_mime TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS message_pins (
                message_id INTEGER PRIMARY KEY,
                pinned_by INTEGER NOT NULL,
                pinned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE,
                FOREIGN KEY (pinned_by) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS message_search_tokens (
                message_id INTEGER NOT NULL,
                token TEXT NOT NULL,
                PRIMARY KEY (message_id, token),
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(channel_id, id);
            CREATE INDEX IF NOT EXISTS idx_messages_author ON messages(author_id);
            CREATE INDEX IF NOT EXISTS idx_server_members_user ON server_members(user_id);
            CREATE INDEX IF NOT EXISTS idx_channels_server ON channels(server_id, position);
            CREATE INDEX IF NOT EXISTS idx_dm_sender ON direct_messages(sender_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_dm_recipient ON direct_messages(recipient_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_dm_sender_id ON direct_messages(sender_id, id);
            CREATE INDEX IF NOT EXISTS idx_dm_recipient_id ON direct_messages(recipient_id, id);
            CREATE INDEX IF NOT EXISTS idx_search_token ON message_search_tokens(token);
        """)
        await self.backend.commit()

    async def create_user(self, username: str, email: str, password_hash: str, salt: str) -> int:
        created_at = self._enc_now("users", "created_at")
        last_seen = self._enc_now("users", "last_seen")
        status = self._enc("users", "status", "offline")
        if self.encryptor:
            enc_user = self._enc("users", "username", username)
            enc_email = self._enc("users", "email", email)
            user_hash = self._hash_val("users", "username", username)
            email_hash = self._hash_val("users", "email", email)
            cursor = await self.backend.execute(
                "INSERT INTO users (username, email, password_hash, salt, status, created_at, last_seen, _username_hash, _email_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (enc_user, enc_email, password_hash, salt, status, created_at, last_seen, user_hash, email_hash)
            )
        else:
            cursor = await self.backend.execute(
                "INSERT INTO users (username, email, password_hash, salt, status, created_at, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (username, email, password_hash, salt, status, created_at, last_seen)
            )
        await self.backend.commit()
        return cursor.lastrowid

    async def get_user_by_username(self, username: str) -> Optional[Dict]:
        # Use lookup hash if encryption is enabled, otherwise query directly
        user_hash = self._hash_val("users", "username", username)
        if user_hash:
            cursor = await self.backend.execute(
                "SELECT * FROM users WHERE _username_hash = ?", (user_hash,)
            )
        else:
            cursor = await self.backend.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            )
        row = await cursor.fetchone()
        return self._decrypt_row("users", dict(row) if row else None)

    async def get_user_by_email(self, email: str) -> Optional[Dict]:
        email_hash = self._hash_val("users", "email", email)
        if email_hash:
            cursor = await self.backend.execute(
                "SELECT * FROM users WHERE _email_hash = ?", (email_hash,)
            )
        else:
            cursor = await self.backend.execute(
                "SELECT * FROM users WHERE email = ?", (email,)
            )
        row = await cursor.fetchone()
        return self._decrypt_row("users", dict(row) if row else None)

    async def get_user_by_id(self, user_id: int) -> Optional[Dict]:
        cursor = await self.backend.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
        return self._decrypt_row("users", dict(row) if row else None)

    async def set_user_keys(
        self, user_id: int, identity_pub: str, signing_pub: str
    ) -> bool:
        """Publish a user's public E2E identity keys (base64 strings)."""
        await self.backend.execute(
            "DELETE FROM user_keys WHERE user_id = ?", (user_id,)
        )
        await self.backend.execute(
            "INSERT INTO user_keys (user_id, identity_pub, signing_pub, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, identity_pub, signing_pub, self._now_iso()),
        )
        await self.backend.commit()
        return True

    async def get_user_keys(self, user_id: int) -> Optional[Dict]:
        rows = await self.backend.execute_fetchall(
            "SELECT user_id, identity_pub, signing_pub FROM user_keys WHERE user_id = ?",
            (user_id,),
        )
        return dict(rows[0]) if rows else None

    async def get_user_keys_many(self, user_ids: list[int]) -> Dict[int, Dict]:
        result: Dict[int, Dict] = {}
        for uid in user_ids:
            if not isinstance(uid, int):
                continue
            keys = await self.get_user_keys(uid)
            if keys:
                result[uid] = keys
        return result

    async def update_user_status(self, user_id: int, status: str):
        enc_status = self._enc("users", "status", status)
        last_seen = self._enc_now("users", "last_seen")
        await self.backend.execute(
            "UPDATE users SET status = ?, last_seen = ? WHERE id = ?",
            (enc_status, last_seen, user_id)
        )
        await self.backend.commit()

    async def update_all_users_offline(self):
        # status is encrypted, so it cannot be compared in SQL.  Decrypt in
        # Python and update only the rows that are not already offline.
        cursor = await self.backend.execute("SELECT id, status FROM users")
        rows = await cursor.fetchall()
        offline = self._enc("users", "status", "offline")
        last_seen = self._enc_now("users", "last_seen")
        for row in rows:
            data = dict(row)
            current = self._dec("users", "status", data.get("status"))
            if current != "offline":
                await self.backend.execute(
                    "UPDATE users SET status = ?, last_seen = ? WHERE id = ?",
                    (offline, last_seen, data["id"]),
                )
        await self.backend.commit()

    async def update_user_email(self, user_id: int, new_email: str) -> bool:
        if self.encryptor:
            enc_email = self._enc("users", "email", new_email)
            email_hash = self._hash_val("users", "email", new_email)
            await self.backend.execute(
                "UPDATE users SET email = ?, _email_hash = ? WHERE id = ?",
                (enc_email, email_hash, user_id)
            )
        else:
            await self.backend.execute(
                "UPDATE users SET email = ? WHERE id = ?",
                (new_email, user_id)
            )
        await self.backend.commit()
        return True

    async def create_server(self, name: str, owner_id: int) -> int:
        enc_name = self._enc("servers", "name", name)
        created_at = self._enc_now("servers", "created_at")
        cursor = await self.backend.execute(
            "INSERT INTO servers (name, owner_id, created_at) VALUES (?, ?, ?)",
            (enc_name, owner_id, created_at)
        )
        server_id = cursor.lastrowid
        # Create default roles first (so add_member can auto-assign @everyone)
        await self.create_role(server_id, "@everyone", 0, DEFAULT_EVERYONE_PERMISSIONS)
        admin_id = await self.create_role(server_id, "Admin", 0xFF0000, 2147483647)
        # Now add owner as member (will auto-assign @everyone)
        await self.add_member(server_id, owner_id)
        # Assign Admin role to owner
        await self.assign_role(owner_id, admin_id)
        await self.create_channel(server_id, "general", "text")
        await self.create_channel(server_id, "General", "voice")
        await self.backend.commit()
        return server_id

    async def get_server(self, server_id: int) -> Optional[Dict]:
        cursor = await self.backend.execute("SELECT * FROM servers WHERE id = ?", (server_id,))
        row = await cursor.fetchone()
        return self._decrypt_row("servers", dict(row) if row else None)

    async def get_user_servers(self, user_id: int) -> List[Dict]:
        cursor = await self.backend.execute("""
            SELECT s.* FROM servers s
            JOIN server_members sm ON s.id = sm.server_id
            WHERE sm.user_id = ?
        """, (user_id,))
        rows = await cursor.fetchall()
        servers = [self._decrypt_row("servers", dict(row)) for row in rows]
        # name is encrypted, so sort after decryption rather than in SQL.
        servers.sort(key=lambda s: (s.get("name") or "").lower())
        return servers

    async def delete_server(self, server_id: int, user_id: int) -> bool:
        # Allow owner OR admin (Administrator permission = 2147483647)
        server = await self.get_server(server_id)
        if not server:
            return False
        if server.get("owner_id") == user_id:
            cursor = await self.backend.execute("DELETE FROM servers WHERE id = ?", (server_id,))
            await self.backend.commit()
            return cursor.rowcount > 0
        # Check if user has Administrator permission via roles
        roles = await self.get_user_roles(user_id, server_id)
        is_admin = any(r.get("permissions", 0) == 2147483647 for r in roles)
        if not is_admin:
            return False
        cursor = await self.backend.execute("DELETE FROM servers WHERE id = ?", (server_id,))
        await self.backend.commit()
        return cursor.rowcount > 0

    async def add_member(self, server_id: int, user_id: int, nickname: str = None):
        enc_nickname = self._enc("server_members", "nickname", nickname)
        joined_at = self._enc_now("server_members", "joined_at")
        await self.backend.execute(
            "INSERT OR IGNORE INTO server_members (server_id, user_id, nickname, joined_at) VALUES (?, ?, ?, ?)",
            (server_id, user_id, enc_nickname, joined_at)
        )
        # Auto-assign @everyone.  Role names may be encrypted, so resolve the
        # name through the decrypting helper rather than comparing ciphertext.
        roles = await self.get_server_roles(server_id)
        everyone = next((r for r in roles if r.get("name") == "@everyone"), None)
        if everyone:
            await self.backend.execute(
                "INSERT OR IGNORE INTO user_roles (user_id, role_id) VALUES (?, ?)",
                (user_id, everyone["id"])
            )
        await self.backend.commit()

    async def remove_member(self, server_id: int, user_id: int):
        await self.backend.execute(
            "DELETE FROM server_members WHERE server_id = ? AND user_id = ?",
            (server_id, user_id)
        )
        await self.backend.commit()

    async def is_member(self, server_id: int, user_id: int) -> bool:
        cursor = await self.backend.execute(
            "SELECT 1 FROM server_members WHERE server_id = ? AND user_id = ?",
            (server_id, user_id)
        )
        return await cursor.fetchone() is not None

    async def get_server_members(self, server_id: int, limit: int = 500) -> List[Dict]:
        limit = min(limit, 500)
        cursor = await self.backend.execute("""
            SELECT u.id, u.username, u.display_name, u.avatar_url, u.status,
                   sm.nickname, sm.joined_at, up.bio, up.custom_status,
                   uk.identity_pub, uk.signing_pub
            FROM users u
            JOIN server_members sm ON u.id = sm.user_id
            LEFT JOIN user_profiles up ON u.id = up.user_id
            LEFT JOIN user_keys uk ON u.id = uk.user_id
            WHERE sm.server_id = ?
        """, (server_id,))
        rows = await cursor.fetchall()
        result = []
        for row in rows:
            d = self._decrypt_row("users", dict(row))
            d = self._decrypt_row("server_members", d)
            d = self._decrypt_row("user_profiles", d)
            # Fetch roles for this member
            roles = await self.get_user_roles(d["id"], server_id)
            d["roles"] = [{"id": r["id"], "name": r["name"], "color": r["color"], "permissions": r["permissions"]} for r in roles]
            result.append(d)
        # username is encrypted, so sort after decryption.
        result.sort(key=lambda m: (m.get("username") or "").lower())
        return result[:limit]

    async def ban_user(self, server_id: int, user_id: int, banned_by: int, reason: str = "") -> bool:
        try:
            enc_reason = self._enc("server_bans", "reason", reason)
            created_at = self._enc_now("server_bans", "created_at")
            await self.backend.execute(
                "INSERT INTO server_bans (server_id, user_id, banned_by, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                (server_id, user_id, banned_by, enc_reason, created_at)
            )
            await self.remove_member(server_id, user_id)
            await self.backend.commit()
            return True
        except Exception:
            return False

    async def unban_user(self, server_id: int, user_id: int) -> bool:
        cursor = await self.backend.execute(
            "DELETE FROM server_bans WHERE server_id = ? AND user_id = ?",
            (server_id, user_id)
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    async def get_server_member(self, server_id: int, user_id: int) -> Optional[Dict]:
        rows = await self.backend.execute_fetchall(
            "SELECT * FROM server_members WHERE server_id = ? AND user_id = ?",
            (server_id, user_id)
        )
        return dict(rows[0]) if rows else None

    async def create_invite(self, server_id: int, creator_id: int, max_uses: int = 0, expires_in_seconds: int = 0) -> dict:
        """Create a server invite code. Returns the invite dict."""
        import secrets
        import string
        code = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(12))
        expires_at = None
        if expires_in_seconds > 0:
            expires_at = (
                datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)
            ).isoformat(timespec="seconds")
        enc_code = self._enc("server_invites", "code", code)
        enc_expires = self._enc("server_invites", "expires_at", expires_at)
        code_hash = self._hash_val("server_invites", "code", code)
        created_at = self._enc_now("server_invites", "created_at")
        cursor = await self.backend.execute(
            "INSERT INTO server_invites (server_id, creator_id, code, code_hash, max_uses, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (server_id, creator_id, enc_code, code_hash, max_uses, enc_expires, created_at)
        )
        await self.backend.commit()
        return {"id": cursor.lastrowid, "code": code, "server_id": server_id, "max_uses": max_uses, "expires_at": expires_at}

    async def join_by_invite(self, code: str, user_id: int) -> dict:
        """Join a server using an invite code. Returns success/error dict."""
        if self.encryptor:
            code_hash = self._hash_val("server_invites", "code", code)
            row = await self.backend.execute_fetchall(
                "SELECT * FROM server_invites WHERE code_hash = ?", (code_hash,)
            )
        else:
            row = await self.backend.execute_fetchall(
                "SELECT * FROM server_invites WHERE code = ?", (code,)
            )
        invite = self._decrypt_row("server_invites", dict(row[0])) if row else None
        if not invite:
            return {"success": False, "error": "Invalid invite code"}
        if await self.is_banned(invite["server_id"], user_id):
            return {"success": False, "error": "You are banned from this server"}
        if invite["max_uses"] > 0 and invite["uses"] >= invite["max_uses"]:
            return {"success": False, "error": "Invite code has expired (max uses reached)"}
        if invite["expires_at"]:
            try:
                exp = datetime.fromisoformat(invite["expires_at"])
                now = datetime.now(timezone.utc)
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if now > exp:
                    return {"success": False, "error": "Invite code has expired"}
            except Exception:
                pass
        # Increment uses by id; the code itself is encrypted.
        await self.backend.execute(
            "UPDATE server_invites SET uses = uses + 1 WHERE id = ?", (invite["id"],)
        )
        await self.backend.commit()
        # Add user to server
        added = await self.add_member(invite["server_id"], user_id)
        if added or await self.get_server_member(invite["server_id"], user_id):
            return {"success": True, "server_id": invite["server_id"]}
        return {"success": False, "error": "Failed to join server"}

    async def list_invites(self, server_id: int) -> list:
        """List all active invites for a server."""
        rows = await self.backend.execute_fetchall(
            """SELECT si.*, u.username as creator_name
               FROM server_invites si
               LEFT JOIN users u ON si.creator_id = u.id
               WHERE si.server_id = ?
               ORDER BY si.id DESC""",
            (server_id,)
        )
        invites = []
        for row in rows:
            d = self._decrypt_row("server_invites", dict(row))
            if d.get("creator_name") and self.encryptor:
                d["creator_name"] = self._dec("users", "username", d["creator_name"])
            invites.append(d)
        return invites

    async def delete_invite(self, invite_id: int, server_id: int) -> bool:
        """Delete a server invite."""
        await self.backend.execute(
            "DELETE FROM server_invites WHERE id = ? AND server_id = ?",
            (invite_id, server_id)
        )
        await self.backend.commit()
        return True

    async def is_banned(self, server_id: int, user_id: int) -> bool:
        cursor = await self.backend.execute(
            "SELECT 1 FROM server_bans WHERE server_id = ? AND user_id = ?",
            (server_id, user_id)
        )
        return await cursor.fetchone() is not None

    async def get_server_bans(self, server_id: int) -> List[Dict]:
        cursor = await self.backend.execute("""
            SELECT u.id, u.username, u.display_name,
                   b.reason as ban_reason, b.created_at as ban_created_at,
                   bu.username as banned_by_username
            FROM server_bans b
            JOIN users u ON b.user_id = u.id
            JOIN users bu ON b.banned_by = bu.id
            WHERE b.server_id = ?
            ORDER BY b.user_id DESC
        """, (server_id,))
        rows = await cursor.fetchall()
        results = []
        for row in rows:
            d = dict(row)
            d = self._decrypt_row("users", d)
            d["reason"] = self._dec("server_bans", "reason", d.pop("ban_reason", None))
            d["created_at"] = self._dec(
                "server_bans", "created_at", d.pop("ban_created_at", None)
            )
            if "banned_by_username" in d:
                d["banned_by_username"] = self._dec("users", "username", d["banned_by_username"])
            results.append(d)
        return results

    async def create_channel(self, server_id: int, name: str, channel_type: str = "text") -> int:
        cursor = await self.backend.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM channels WHERE server_id = ?",
            (server_id,)
        )
        row = await cursor.fetchone()
        position = row[0] if row else 0
        enc_name = self._enc("channels", "name", name)
        # Generate a random AES-256 key for this channel (used for attachment encryption)
        import secrets as _secrets
        channel_key = _secrets.token_urlsafe(32)
        enc_key = self._enc("channels", "encryption_key", channel_key)
        created_at = self._enc_now("channels", "created_at")
        cursor = await self.backend.execute(
            "INSERT INTO channels (server_id, name, channel_type, position, encryption_key, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (server_id, enc_name, channel_type, position, enc_key, created_at)
        )
        await self.backend.commit()
        return cursor.lastrowid

    async def get_server_channels(self, server_id: int) -> List[Dict]:
        cursor = await self.backend.execute(
            "SELECT * FROM channels WHERE server_id = ? ORDER BY position",
            (server_id,)
        )
        rows = await cursor.fetchall()
        return [self._decrypt_row("channels", dict(row)) for row in rows]

    async def get_channel(self, channel_id: int) -> Optional[Dict]:
        cursor = await self.backend.execute("SELECT * FROM channels WHERE id = ?", (channel_id,))
        row = await cursor.fetchone()
        return self._decrypt_row("channels", dict(row) if row else None)

    async def delete_channel(self, channel_id: int):
        await self.backend.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        await self.backend.commit()

    async def save_message(self, channel_id: int, author_id: int, content: str,
                           attachments: list = None, embeds: list = None,
                           reply_to_id: int = None, thread_id: int = None,
                           is_e2e: bool = False) -> int:
        enc_content = self._enc("messages", "content", content)
        enc_attachments = self._enc("messages", "attachments", json.dumps(attachments or []))
        created_at = self._enc_now("messages", "created_at")
        cursor = await self.backend.execute(
            """INSERT INTO messages (channel_id, thread_id, author_id, content, attachments, embeds, reply_to_id, created_at, is_e2e)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (channel_id, thread_id, author_id, enc_content,
             enc_attachments, json.dumps(embeds or []), reply_to_id, created_at,
             1 if is_e2e else 0)
        )
        message_id = cursor.lastrowid
        if not is_e2e:
            await self._index_message(message_id, content)
        if thread_id:
            updated_at = self._enc_now("threads", "updated_at")
            await self.backend.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?",
                (updated_at, thread_id)
            )
        await self.backend.commit()
        return message_id

    async def get_messages(self, channel_id: int, limit: int = 50, before: int = None) -> List[Dict]:
        if before:
            cursor = await self.backend.execute("""
                SELECT m.*, u.username, u.avatar_url
                FROM messages m
                JOIN users u ON m.author_id = u.id
                WHERE m.channel_id = ? AND m.id < ? AND m.deleted_at IS NULL
                ORDER BY m.id DESC
                LIMIT ?
            """, (channel_id, before, limit))
        else:
            cursor = await self.backend.execute("""
                SELECT m.*, u.username, u.avatar_url
                FROM messages m
                JOIN users u ON m.author_id = u.id
                WHERE m.channel_id = ? AND m.deleted_at IS NULL
                ORDER BY m.id DESC
                LIMIT ?
            """, (channel_id, limit))
        rows = await cursor.fetchall()
        messages = [dict(row) for row in rows]
        messages.reverse()
        # Decrypt message fields and usernames
        for i, msg in enumerate(messages):
            messages[i] = self._decrypt_row("messages", msg)
            if "username" in messages[i]:
                messages[i]["username"] = self._dec("users", "username", messages[i]["username"])
            if "avatar_url" in messages[i]:
                messages[i]["avatar_url"] = self._dec(
                    "users", "avatar_url", messages[i]["avatar_url"]
                )
        return messages

    async def edit_message(
        self, message_id: int, author_id: int, new_content: str,
        is_e2e: bool = False,
    ) -> bool:
        enc_content = self._enc("messages", "content", new_content)
        edited_at = self._enc_now("messages", "edited_at")
        cursor = await self.backend.execute(
            """UPDATE messages SET content = ?, is_edited = 1, is_e2e = ?, edited_at = ?
               WHERE id = ? AND author_id = ? AND deleted_at IS NULL""",
            (enc_content, 1 if is_e2e else 0, edited_at, message_id, author_id)
        )
        if cursor.rowcount > 0:
            await self._remove_search_tokens(message_id)
            if not is_e2e:
                await self._index_message(message_id, new_content)
        await self.backend.commit()
        return cursor.rowcount > 0

    async def delete_message(self, message_id: int, user_id: int, is_admin: bool = False) -> bool:
        deleted_at = self._enc_now("messages", "deleted_at")
        if is_admin:
            cursor = await self.backend.execute(
                "UPDATE messages SET deleted_at = ? WHERE id = ?",
                (deleted_at, message_id)
            )
        else:
            cursor = await self.backend.execute(
                "UPDATE messages SET deleted_at = ? WHERE id = ? AND author_id = ?",
                (deleted_at, message_id, user_id)
            )
        if cursor.rowcount > 0:
            await self._remove_search_tokens(message_id)
        await self.backend.commit()
        return cursor.rowcount > 0

    async def add_reaction(self, message_id: int, user_id: int, emoji: str):
        enc_emoji = self._enc("reactions", "emoji", emoji)
        token = self._reaction_token(emoji)
        created_at = self._enc_now("reactions", "created_at")
        # The encrypted emoji cannot be used for equality, so dedupe on the
        # deterministic token instead.
        await self.backend.execute(
            "DELETE FROM reactions WHERE message_id = ? AND user_id = ? AND emoji_token = ?",
            (message_id, user_id, token),
        )
        await self.backend.execute(
            "INSERT INTO reactions (message_id, user_id, emoji, emoji_token, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (message_id, user_id, enc_emoji, token, created_at)
        )
        await self.backend.commit()

    async def remove_reaction(self, message_id: int, user_id: int, emoji: str):
        token = self._reaction_token(emoji)
        await self.backend.execute(
            "DELETE FROM reactions WHERE message_id = ? AND user_id = ? AND emoji_token = ?",
            (message_id, user_id, token)
        )
        await self.backend.commit()

    async def get_reactions(self, message_id: int) -> Dict[str, List[str]]:
        cursor = await self.backend.execute("""
            SELECT emoji_token, MIN(emoji) as emoji, GROUP_CONCAT(user_id) as user_ids
            FROM reactions
            WHERE message_id = ?
            GROUP BY emoji_token
        """, (message_id,))
        rows = await cursor.fetchall()
        return {
            self._dec("reactions", "emoji", row['emoji']): list(
                dict.fromkeys(row['user_ids'].split(','))
            )
            for row in rows
        }

    # --- Thread methods -------------------------------------------------------

    async def create_thread(self, channel_id: int, creator_id: int, name: str,
                            parent_message_id: Optional[int] = None) -> int:
        enc_name = self._enc("threads", "name", name)
        created_at = self._enc_now("threads", "created_at")
        updated_at = self._enc_now("threads", "updated_at")
        cursor = await self.backend.execute(
            "INSERT INTO threads (channel_id, creator_id, name, parent_message_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (channel_id, creator_id, enc_name, parent_message_id, created_at, updated_at)
        )
        thread_id = cursor.lastrowid
        # Auto-add creator as member
        await self.backend.execute(
            "INSERT INTO thread_members (thread_id, user_id, joined_at) VALUES (?, ?, ?)",
            (thread_id, creator_id, self._enc_now("thread_members", "joined_at"))
        )
        await self.backend.commit()
        return thread_id

    async def get_thread(self, thread_id: int) -> Optional[Dict[str, Any]]:
        cursor = await self.backend.execute(
            "SELECT * FROM threads WHERE id = ?", (thread_id,)
        )
        row = await cursor.fetchone()
        return self._decrypt_row("threads", dict(row) if row else None)

    async def get_channel_threads(self, channel_id: int) -> List[Dict[str, Any]]:
        cursor = await self.backend.execute(
            "SELECT * FROM threads WHERE channel_id = ? AND is_archived = 0 ORDER BY id DESC",
            (channel_id,)
        )
        rows = await cursor.fetchall()
        return [self._decrypt_row("threads", dict(r)) for r in rows]

    async def join_thread(self, thread_id: int, user_id: int) -> bool:
        try:
            await self.backend.execute(
                "INSERT INTO thread_members (thread_id, user_id, joined_at) VALUES (?, ?, ?)",
                (thread_id, user_id, self._enc_now("thread_members", "joined_at"))
            )
            await self.backend.commit()
            return True
        except Exception:
            return False

    async def leave_thread(self, thread_id: int, user_id: int) -> bool:
        await self.backend.execute(
            "DELETE FROM thread_members WHERE thread_id = ? AND user_id = ?",
            (thread_id, user_id)
        )
        await self.backend.commit()
        return True

    async def get_thread_members(self, thread_id: int) -> List[int]:
        cursor = await self.backend.execute(
            "SELECT user_id FROM thread_members WHERE thread_id = ?", (thread_id,)
        )
        rows = await cursor.fetchall()
        return [r['user_id'] for r in rows]

    async def is_thread_member(self, thread_id: int, user_id: int) -> bool:
        cursor = await self.backend.execute(
            "SELECT 1 FROM thread_members WHERE thread_id = ? AND user_id = ?",
            (thread_id, user_id)
        )
        return await cursor.fetchone() is not None

    async def archive_thread(self, thread_id: int) -> bool:
        await self.backend.execute(
            "UPDATE threads SET is_archived = 1, updated_at = ? WHERE id = ?",
            (self._enc_now("threads", "updated_at"), thread_id)
        )
        await self.backend.commit()
        return True

    async def get_thread_messages(self, thread_id: int, limit: int = 50,
                                  before: Optional[int] = None) -> List[Dict[str, Any]]:
        limit = max(1, min(limit, 100))
        if before:
            cursor = await self.backend.execute(
                "SELECT * FROM messages WHERE thread_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                (thread_id, before, limit)
            )
        else:
            cursor = await self.backend.execute(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
                (thread_id, limit)
            )
        rows = await cursor.fetchall()
        return [self._decrypt_row("messages", dict(r)) for r in reversed(rows)]

    # --- Search methods -------------------------------------------------------

    async def search_messages(self, query: str, server_id: int = None,
                              channel_id: int = None, limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(limit, 100))

        # Parse "from:user" filter from query
        user_filter = None
        if "from:" in query:
            parts = query.split("from:", 1)
            query = parts[0].strip()
            user_filter = parts[1].strip()

        # Server-side search only covers legacy plaintext messages.  E2E
        # message bodies are decrypted on the client; there is no shared
        # searchable key that the relay could index without seeing plaintext.
        conditions = ["m.deleted_at IS NULL", "m.is_e2e = 0"]
        params: list = []

        if query:
            if self.encryptor:
                tokens = self._tokenize(query)
                if not tokens:
                    return []
                for token in tokens:
                    conditions.append(
                        "EXISTS (SELECT 1 FROM message_search_tokens st "
                        "WHERE st.message_id = m.id AND st.token = ?)"
                    )
                    params.append(self._search_token(token))
            else:
                conditions.append("m.content LIKE ? ESCAPE '\\'")
                params.append(f"%{self._escape_like(query)}%")

        if user_filter:
            user_hash = self._hash_val("users", "username", user_filter)
            if user_hash:
                conditions.append("u._username_hash = ?")
                params.append(user_hash)
            else:
                conditions.append("u.username LIKE ? ESCAPE '\\'")
                params.append(f"%{self._escape_like(user_filter)}%")

        if channel_id:
            conditions.append("m.channel_id = ?")
            params.append(channel_id)
        elif server_id:
            conditions.append("ch.server_id = ?")
            params.append(server_id)

        if not conditions:
            conditions.append("1=1")
        where = " AND ".join(conditions)
        sql = f"""
            SELECT m.*, u.username, ch.name as channel_name
            FROM messages m
            JOIN users u ON m.author_id = u.id
            JOIN channels ch ON m.channel_id = ch.id
            {"JOIN servers s ON ch.server_id = s.id" if server_id and not channel_id else ""}
            WHERE {where}
            ORDER BY m.id DESC
            LIMIT ?
        """
        params.append(limit)
        cursor = await self.backend.execute(sql, params)
        rows = await cursor.fetchall()
        results = [dict(r) for r in rows]
        # Decrypt message content, usernames, and channel names
        for msg in results:
            msg["content"] = self._dec("messages", "content", msg.get("content"))
            msg["attachments"] = self._dec(
                "messages", "attachments", msg.get("attachments")
            )
            msg["created_at"] = self._dec(
                "messages", "created_at", msg.get("created_at")
            )
            if "username" in msg:
                msg["username"] = self._dec("users", "username", msg["username"])
            if "channel_name" in msg:
                msg["channel_name"] = self._dec("channels", "name", msg["channel_name"])
        return results

    async def search_channels(self, query: str, server_id: int = None,
                              limit: int = 20) -> List[Dict[str, Any]]:
        limit = max(1, min(limit, 100))
        if server_id:
            cursor = await self.backend.execute(
                "SELECT * FROM channels WHERE server_id = ?", (server_id,)
            )
        else:
            cursor = await self.backend.execute("SELECT * FROM channels")
        rows = await cursor.fetchall()
        needle = (query or "").lower()
        results = []
        for row in rows:
            channel = self._decrypt_row("channels", dict(row))
            if needle in (channel.get("name") or "").lower():
                results.append(channel)
                if len(results) >= limit:
                    break
        return results

    async def create_role(self, server_id: int, name: str, color: int = 0, permissions: int = 0) -> int:
        enc_name = self._enc("roles", "name", name)
        created_at = self._enc_now("roles", "created_at")
        cursor = await self.backend.execute(
            "INSERT INTO roles (server_id, name, color, permissions, created_at) VALUES (?, ?, ?, ?, ?)",
            (server_id, enc_name, color, permissions, created_at)
        )
        await self.backend.commit()
        return cursor.lastrowid

    async def get_server_roles(self, server_id: int) -> List[Dict]:
        cursor = await self.backend.execute(
            "SELECT * FROM roles WHERE server_id = ? ORDER BY position DESC",
            (server_id,)
        )
        rows = await cursor.fetchall()
        return [self._decrypt_row("roles", dict(row)) for row in rows]

    async def assign_role(self, user_id: int, role_id: int):
        await self.backend.execute(
            "INSERT OR IGNORE INTO user_roles (user_id, role_id) VALUES (?, ?)",
            (user_id, role_id)
        )
        await self.backend.commit()

    async def remove_role(self, user_id: int, role_id: int):
        await self.backend.execute(
            "DELETE FROM user_roles WHERE user_id = ? AND role_id = ?",
            (user_id, role_id)
        )
        await self.backend.commit()

    async def get_user_roles(self, user_id: int, server_id: int) -> List[Dict]:
        cursor = await self.backend.execute("""
            SELECT r.* FROM roles r
            JOIN user_roles ur ON r.id = ur.role_id
            WHERE ur.user_id = ? AND r.server_id = ?
        """, (user_id, server_id))
        rows = await cursor.fetchall()
        return [self._decrypt_row("roles", dict(row)) for row in rows]

    # --- Direct Message Operations ---

    async def save_dm(self, sender_id: int, recipient_id: int, content: str,
                      attachments: list = None, is_e2e: bool = False) -> int:
        enc_content = self._enc("direct_messages", "content", content)
        enc_attachments = self._enc("direct_messages", "attachments", json.dumps(attachments or []))
        created_at = self._enc_now("direct_messages", "created_at")
        cursor = await self.backend.execute(
            """INSERT INTO direct_messages (sender_id, recipient_id, content, attachments, created_at, is_e2e)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sender_id, recipient_id, enc_content, enc_attachments, created_at,
             1 if is_e2e else 0)
        )
        await self.backend.commit()
        return cursor.lastrowid

    async def get_dm_history(self, user_a: int, user_b: int,
                             limit: int = 50, before: int = None) -> List[Dict]:
        if before:
            cursor = await self.backend.execute("""
                SELECT dm.*, u.username as sender_username
                FROM direct_messages dm
                JOIN users u ON dm.sender_id = u.id
                WHERE dm.id < ? AND dm.deleted_at IS NULL
                  AND ((dm.sender_id = ? AND dm.recipient_id = ?)
                    OR (dm.sender_id = ? AND dm.recipient_id = ?))
                ORDER BY dm.id DESC
                LIMIT ?
            """, (before, user_a, user_b, user_b, user_a, limit))
        else:
            cursor = await self.backend.execute("""
                SELECT dm.*, u.username as sender_username
                FROM direct_messages dm
                JOIN users u ON dm.sender_id = u.id
                WHERE dm.deleted_at IS NULL
                  AND ((dm.sender_id = ? AND dm.recipient_id = ?)
                    OR (dm.sender_id = ? AND dm.recipient_id = ?))
                ORDER BY dm.id DESC
                LIMIT ?
            """, (user_a, user_b, user_b, user_a, limit))
        rows = await cursor.fetchall()
        messages = [dict(row) for row in rows]
        messages.reverse()
        # Decrypt DM fields and usernames
        for i, msg in enumerate(messages):
            messages[i] = self._decrypt_row("direct_messages", msg)
            if "sender_username" in messages[i]:
                messages[i]["sender_username"] = self._dec("users", "username", messages[i]["sender_username"])
        return messages

    async def get_dm_conversations(self, user_id: int) -> List[Dict]:
        # created_at is encrypted, so ordering by id is the reliable way to
        # find the latest message per conversation.
        cursor = await self.backend.execute("""
            SELECT dm.id, dm.sender_id, dm.recipient_id, dm.content, dm.created_at,
                   dm.is_e2e as last_message_e2e, u.username as other_username
            FROM direct_messages dm
            JOIN users u ON u.id = CASE WHEN dm.sender_id = ? THEN dm.recipient_id ELSE dm.sender_id END
            WHERE (dm.sender_id = ? OR dm.recipient_id = ?) AND dm.deleted_at IS NULL
            ORDER BY dm.id DESC
        """, (user_id, user_id, user_id))
        rows = await cursor.fetchall()
        results = []
        seen: set[int] = set()
        for row in rows:
            d = dict(row)
            other_id = (
                int(d["recipient_id"]) if int(d["sender_id"]) == user_id
                else int(d["sender_id"])
            )
            if other_id in seen:
                continue
            seen.add(other_id)
            d["other_user_id"] = other_id
            d["other_username"] = self._dec(
                "users", "username", d.get("other_username")
            )
            d["last_message"] = self._dec(
                "direct_messages", "content", d.get("content")
            )
            d["last_message_at"] = self._dec(
                "direct_messages", "created_at", d.get("created_at")
            )
            d.pop("content", None)
            d.pop("created_at", None)
            try:
                unread_cursor = await self.backend.execute(
                    "SELECT COUNT(*) AS c FROM direct_messages "
                    "WHERE sender_id = ? AND recipient_id = ? AND is_read = 0 AND deleted_at IS NULL",
                    (other_id, user_id),
                )
                unread_row = await unread_cursor.fetchone()
                d["unread_count"] = int(
                    unread_row[0] if isinstance(unread_row, (tuple, list))
                    else unread_row["c"]
                )
            except Exception:
                d["unread_count"] = 0
            d["is_friend"] = await self.are_friends(user_id, other_id)
            results.append(d)
        return results

    async def mark_dm_conversation_read(self, user_a: int, user_b: int) -> bool:
        cursor = await self.backend.execute(
            "UPDATE direct_messages SET is_read = 1 "
            "WHERE recipient_id = ? AND sender_id = ? AND is_read = 0",
            (user_a, user_b),
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    async def add_dm_ignore(self, user_id: int, ignored_id: int) -> bool:
        if user_id == ignored_id:
            return False
        try:
            await self.backend.execute(
                "INSERT INTO dm_ignores (user_id, ignored_id) VALUES (?, ?)",
                (user_id, ignored_id),
            )
            await self.backend.commit()
            return True
        except Exception:
            return False

    async def remove_dm_ignore(self, user_id: int, ignored_id: int) -> bool:
        cursor = await self.backend.execute(
            "DELETE FROM dm_ignores WHERE user_id = ? AND ignored_id = ?",
            (user_id, ignored_id),
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    async def is_dm_ignored(self, user_id: int, other_id: int) -> bool:
        cursor = await self.backend.execute(
            "SELECT 1 FROM dm_ignores WHERE user_id = ? AND ignored_id = ?",
            (user_id, other_id),
        )
        return await cursor.fetchone() is not None

    async def get_user_settings(self, user_id: int) -> Dict:
        cursor = await self.backend.execute(
            "SELECT auto_ignore_dm FROM users WHERE id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return {"auto_ignore_dm": 0}
        d = dict(row)
        return {"auto_ignore_dm": int(d.get("auto_ignore_dm") or 0)}

    async def update_user_settings(self, user_id: int, auto_ignore_dm: bool) -> bool:
        cursor = await self.backend.execute(
            "UPDATE users SET auto_ignore_dm = ? WHERE id = ?",
            (1 if auto_ignore_dm else 0, user_id),
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    async def mark_dm_read(self, dm_id: int, user_id: int) -> bool:
        cursor = await self.backend.execute(
            "UPDATE direct_messages SET is_read = 1 WHERE id = ? AND recipient_id = ?",
            (dm_id, user_id)
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    # --- Friendship Operations ---

    async def add_friend_request(self, user_id: int, friend_id: int) -> bool:
        try:
            await self.backend.execute(
                "INSERT INTO friendships (user_id, friend_id, status, created_at) VALUES (?, ?, ?, ?)",
                (
                    user_id,
                    friend_id,
                    self._enc("friendships", "status", "pending"),
                    self._enc_now("friendships", "created_at"),
                )
            )
            await self.backend.commit()
            return True
        except Exception:
            return False

    async def accept_friend_request(self, user_id: int, friend_id: int) -> bool:
        # status is encrypted, so read/decrypt before updating.
        cursor = await self.backend.execute(
            "SELECT status FROM friendships WHERE user_id = ? AND friend_id = ?",
            (friend_id, user_id),
        )
        row = await cursor.fetchone()
        if not row:
            return False
        status = self._dec("friendships", "status", dict(row).get("status"))
        if status != "pending":
            return False
        accepted = self._enc("friendships", "status", "accepted")
        cursor = await self.backend.execute(
            "UPDATE friendships SET status = ? WHERE user_id = ? AND friend_id = ?",
            (accepted, friend_id, user_id),
        )
        await self.backend.commit()
        if cursor.rowcount > 0:
            try:
                await self.backend.execute(
                    "INSERT OR IGNORE INTO friendships (user_id, friend_id, status, created_at) VALUES (?, ?, ?, ?)",
                    (user_id, friend_id, accepted, self._enc_now("friendships", "created_at"))
                )
                await self.backend.commit()
            except Exception:
                pass
            return True
        return False

    async def remove_friend(self, user_id: int, friend_id: int) -> bool:
        cursor = await self.backend.execute(
            "DELETE FROM friendships WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)",
            (user_id, friend_id, friend_id, user_id)
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    async def get_friends(self, user_id: int, limit: int = 500) -> List[Dict]:
        limit = min(limit, 500)
        cursor = await self.backend.execute("""
            SELECT u.id, u.username, u.display_name, u.avatar_url, u.status,
                   f.status as friendship_status
            FROM friendships f
            JOIN users u ON u.id = CASE WHEN f.user_id = ? THEN f.friend_id ELSE f.user_id END
            WHERE (f.user_id = ? OR f.friend_id = ?)
        """, (user_id, user_id, user_id))
        rows = await cursor.fetchall()
        friends: dict[int, Dict] = {}
        for row in rows:
            data = dict(row)
            if self._dec("friendships", "status", data.get("friendship_status")) != "accepted":
                continue
            data.pop("friendship_status", None)
            friend = self._decrypt_row("users", data)
            friends[int(friend["id"])] = friend
        result = sorted(
            friends.values(), key=lambda u: (u.get("username") or "").lower()
        )
        return result[:limit]

    async def get_pending_friend_requests(self, user_id: int) -> List[Dict]:
        cursor = await self.backend.execute("""
            SELECT u.id, u.username, u.display_name, u.avatar_url,
                   f.created_at as friendship_created_at,
                   f.status as friendship_status
            FROM friendships f
            JOIN users u ON u.id = f.user_id
            WHERE f.friend_id = ?
        """, (user_id,))
        rows = await cursor.fetchall()
        requests = []
        for row in rows:
            data = dict(row)
            if self._dec("friendships", "status", data.get("friendship_status")) != "pending":
                continue
            friendship_created = data.pop("friendship_created_at", None)
            data.pop("friendship_status", None)
            data = self._decrypt_row("users", data)
            data["created_at"] = self._dec(
                "friendships", "created_at", friendship_created
            )
            requests.append(data)
        requests.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return requests

    async def are_friends(self, user_id: int, friend_id: int) -> bool:
        cursor = await self.backend.execute(
            "SELECT status FROM friendships WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)",
            (user_id, friend_id, friend_id, user_id)
        )
        rows = await cursor.fetchall()
        return any(
            self._dec("friendships", "status", dict(row).get("status")) == "accepted"
            for row in rows
        )

    # --- User Profile Operations ---

    async def get_user_profile(self, user_id: int, include_avatar: bool = False) -> Optional[Dict]:
        rows = await self.backend.execute_fetchall(
            "SELECT * FROM user_profiles WHERE user_id = ?", (user_id,)
        )
        if not rows:
            return {"user_id": user_id, "bio": "", "avatar_url": "", "custom_status": ""}
        profile = dict(rows[0])
        if self.encryptor:
            profile["bio"] = self._dec("user_profiles", "bio", profile.get("bio", ""))
            profile["avatar_url"] = self._dec("user_profiles", "avatar_url", profile.get("avatar_url", ""))
            profile["custom_status"] = self._dec("user_profiles", "custom_status", profile.get("custom_status", ""))
            profile["updated_at"] = self._dec("user_profiles", "updated_at", profile.get("updated_at", ""))
        if not include_avatar:
            profile.pop("avatar_data", None)
            profile.pop("avatar_mime", None)
        elif self.encryptor and profile.get("avatar_data") is not None:
            profile["avatar_data"] = self.encryptor.decrypt_bytes(
                profile["avatar_data"]
            )
        return profile

    async def get_user_avatar(self, user_id: int) -> Optional[tuple]:
        """Return (avatar_data, avatar_mime) or None."""
        rows = await self.backend.execute_fetchall(
            "SELECT avatar_data, avatar_mime FROM user_profiles WHERE user_id = ? AND avatar_data IS NOT NULL",
            (user_id,)
        )
        if rows:
            data = rows[0][0]
            if self.encryptor and data is not None:
                data = self.encryptor.decrypt_bytes(data)
            return (data, rows[0][1])
        return None

    async def update_user_profile(self, user_id: int, bio: str = None, avatar_url: str = None, custom_status: str = None, avatar_data: bytes = None, avatar_mime: str = None) -> bool:
        existing = await self.get_user_profile(user_id)
        if bio is None:
            bio = existing.get("bio", "")
        if avatar_url is None:
            avatar_url = existing.get("avatar_url", "")
        if custom_status is None:
            custom_status = existing.get("custom_status", "")
        # Enforce length limits
        bio = (bio or "")[:1000]
        custom_status = (custom_status or "")[:128]
        avatar_url = (avatar_url or "")[:2048]
        if avatar_data is not None and self.encryptor:
            encrypted_avatar = self.encryptor.encrypt_bytes(avatar_data)
            avatar_data = (
                encrypted_avatar.encode("ascii")
                if self._pg else encrypted_avatar
            )
        if self.encryptor:
            bio = self._enc("user_profiles", "bio", bio)
            avatar_url = self._enc("user_profiles", "avatar_url", avatar_url)
            custom_status = self._enc("user_profiles", "custom_status", custom_status)
        # Try UPDATE first; if no row exists, INSERT
        updated_at = self._enc_now("user_profiles", "updated_at")
        cursor = await self.backend.execute(
            "UPDATE user_profiles SET bio = ?, avatar_url = ?, custom_status = ?, avatar_data = COALESCE(?, avatar_data), avatar_mime = COALESCE(?, avatar_mime), updated_at = ? WHERE user_id = ?",
            (bio, avatar_url, custom_status, avatar_data, avatar_mime, updated_at, user_id)
        )
        if cursor.rowcount == 0:
            await self.backend.execute(
                "INSERT INTO user_profiles (user_id, bio, avatar_url, custom_status, avatar_data, avatar_mime, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, bio, avatar_url, custom_status, avatar_data, avatar_mime, updated_at)
            )
        await self.backend.commit()
        return True

    # ---- Message pins ----

    async def get_message(self, message_id: int) -> Optional[dict]:
        cursor = await self.backend.execute(
            "SELECT id, channel_id, author_id, content, created_at FROM messages WHERE id = ?",
            (message_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def pin_message(self, message_id: int, user_id: int) -> bool:
        try:
            await self.backend.execute(
                "INSERT OR IGNORE INTO message_pins (message_id, pinned_by, pinned_at) VALUES (?, ?, ?)",
                (message_id, user_id, self._enc_now("message_pins", "pinned_at"))
            )
            await self.backend.commit()
            return True
        except Exception:
            return False

    async def unpin_message(self, message_id: int) -> bool:
        cursor = await self.backend.execute(
            "DELETE FROM message_pins WHERE message_id = ?", (message_id,)
        )
        await self.backend.commit()
        return cursor.rowcount > 0

    async def is_pinned(self, message_id: int) -> bool:
        row = await self.backend.fetchone(
            "SELECT 1 FROM message_pins WHERE message_id = ?", (message_id,)
        )
        return row is not None

    async def get_pinned_messages(self, channel_id: int, limit: int = 100) -> list:
        limit = min(limit, 100)
        cursor = await self.backend.execute(
            """SELECT m.id, m.author_id, m.content, m.created_at, m.is_edited,
                      m.is_e2e, mp.pinned_by, mp.pinned_at, u.display_name
               FROM message_pins mp
               JOIN messages m ON m.id = mp.message_id
               LEFT JOIN users u ON u.id = m.author_id
               WHERE m.channel_id = ?
               ORDER BY m.id DESC
               LIMIT ?""",
            (channel_id, limit)
        )
        rows = await cursor.fetchall()
        results = []
        for row in rows or []:
            data = dict(row)
            data["content"] = self._dec("messages", "content", data.get("content"))
            data["created_at"] = self._dec(
                "messages", "created_at", data.get("created_at")
            )
            data["pinned_at"] = self._dec(
                "message_pins", "pinned_at", data.get("pinned_at")
            )
            data["display_name"] = self._dec(
                "users", "display_name", data.get("display_name")
            )
            results.append(data)
        return results
