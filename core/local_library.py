import hashlib
import sqlite3
import uuid
from pathlib import Path


ALLOWED_AUDIO_EXTENSIONS = {
    ".aac",
    ".ape",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}


class LocalMusicLibrary:
    """Persistent local music index backed by SQLite."""

    def __init__(self, plugin_data_dir: str | Path):
        self.root = Path(plugin_data_dir).resolve() / "music_library"
        self.audio_dir = self.root / "audio"
        self.staging_dir = self.root / "staging"
        self.voice_cache_dir = self.root / "voice_cache"
        self.database_path = self.root / "library.db"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.voice_cache_dir.mkdir(parents=True, exist_ok=True)
        for stale_file in self.staging_dir.glob("*.part"):
            stale_file.unlink(missing_ok=True)
        for stale_file in self.voice_cache_dir.glob("*.part"):
            stale_file.unlink(missing_ok=True)
        self._initialize_database()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize_database(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS songs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    filename TEXT NOT NULL UNIQUE,
                    original_name TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    @staticmethod
    def validate_extension(filename: str) -> str:
        extension = Path(filename or "").suffix.lower()
        return extension if extension in ALLOWED_AUDIO_EXTENSIONS else ""

    def create_staging_path(self, extension: str) -> Path:
        if extension not in ALLOWED_AUDIO_EXTENSIONS:
            raise ValueError("unsupported audio extension")
        return self.staging_dir / f"{uuid.uuid4().hex}{extension}.part"

    def get_voice_cache_path(self, song_id: str) -> Path:
        normalized_id = str(song_id).removeprefix("local:")
        cache_key = hashlib.sha256(normalized_id.encode("utf-8")).hexdigest()
        return self.voice_cache_dir / f"{cache_key}.mp3"

    def add_song(
        self,
        name: str,
        artist: str,
        original_name: str,
        staging_path: str | Path,
        extension: str,
        size_bytes: int,
    ) -> dict:
        source = Path(staging_path).resolve(strict=True)
        staging_root = self.staging_dir.resolve()
        if source.parent != staging_root:
            raise ValueError("staging file is outside the library directory")
        if extension not in ALLOWED_AUDIO_EXTENSIONS:
            raise ValueError("unsupported audio extension")

        song_id = uuid.uuid4().hex
        filename = f"{song_id}{extension}"
        destination = self.audio_dir / filename
        source.replace(destination)
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO songs (
                        id, name, artist, filename, original_name, size_bytes
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        song_id,
                        name,
                        artist,
                        filename,
                        original_name,
                        size_bytes,
                    ),
                )
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return self.get_song(song_id) or {}

    def get_song(self, song_id: str) -> dict | None:
        normalized_id = str(song_id).removeprefix("local:")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM songs WHERE id = ?",
                (normalized_id,),
            ).fetchone()
        return self._row_to_song(row) if row else None

    def search(self, keyword: str, limit: int = 10) -> list[dict]:
        tokens = [token.casefold() for token in keyword.split() if token]
        if not tokens:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM songs ORDER BY created_at DESC"
            ).fetchall()

        matches = []
        for row in rows:
            name = row["name"].casefold()
            artist = row["artist"].casefold()
            searchable = f"{name} {artist}"
            if not all(token in searchable for token in tokens):
                continue
            score = 0 if keyword.casefold() == name else 1
            if not name.startswith(keyword.casefold()):
                score += 1
            song = self._row_to_song(row)
            if song["path"]:
                matches.append((score, song))
        matches.sort(key=lambda item: item[0])
        return [song for _, song in matches[:limit]]

    def _row_to_song(self, row: sqlite3.Row) -> dict:
        path = (self.audio_dir / row["filename"]).resolve()
        audio_root = self.audio_dir.resolve()
        if path.parent != audio_root or not path.is_file():
            return {
                "id": f"local:{row['id']}",
                "name": row["name"],
                "artist": row["artist"],
                "cover": "",
                "source": "library",
                "path": "",
                "size_bytes": row["size_bytes"],
            }
        return {
            "id": f"local:{row['id']}",
            "name": row["name"],
            "artist": row["artist"],
            "cover": "",
            "source": "library",
            "path": str(path),
            "size_bytes": row["size_bytes"],
        }
