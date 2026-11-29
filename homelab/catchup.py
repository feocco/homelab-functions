"""Ring catch-up loop: bot's latest status, spoken, and the reply that answers it.

Bot posts its latest status for Joe to ``POST /v1/status/joe``. A short spoken
"catch me up" on the personal ring gesture, or ``POST /v1/catchup/joe``, turns
that status into Grok speech and a phone notification whose tap plays the
MP3. When the status ends in a question, the next personal press-and-hold
within ``REPLY_WINDOW`` is forwarded to bot with ``reply_to`` naming that
question. Each question is answered at most once.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

DEFAULT_TTS_URL = "https://api.x.ai/v1/tts"
DEFAULT_TTS_VOICE = "eve"
MAX_STATUS_CHARS = 4000
MAX_QUESTION_CHARS = 500
REPLY_WINDOW = timedelta(minutes=30)
AUDIO_LIFETIME = timedelta(days=7)
NO_STATUS_SCRIPT = "Bot has not posted a status update yet."

_FILLER = frozenset(
    {"hey", "hi", "ok", "okay", "so", "um", "uh", "please", "bot", "grok", "can", "could", "you"}
)
_CATCHUP_PHRASES = frozenset(
    {("catch", "me", "up"), ("catch", "up"), ("catchup",), ("what", "did", "i", "miss")}
)
_WORD_RE = re.compile(r"[a-z']+")
_URL_RE = re.compile(r"https?://\S+")
_MARKDOWN_RE = re.compile(r"[*_`#>]+")
_SENTENCE_RE = re.compile(r"[^.!?]*[.!?]+")
_AUDIO_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")


class CatchupError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class StatusUpdate:
    id: int
    text: str
    question: str | None
    question_id: str | None
    source: str | None
    created_at: str


@dataclass(frozen=True)
class ReplyLink:
    question_id: str
    question: str
    status_update_id: int
    asked_at: str

    def as_json(self) -> dict[str, object]:
        return asdict(self)


def is_catchup_request(transcript: str) -> bool:
    """True when the whole utterance is a catch-up phrase, give or take filler.

    "Hey bot, catch me up." matches. "Remind me to catch up with Sam" does not,
    so ordinary notes keep going to bot.
    """

    words = tuple(word for word in _WORD_RE.findall(transcript.casefold()) if word not in _FILLER)
    return words in _CATCHUP_PHRASES


def trailing_question(text: str) -> str | None:
    sentences = [sentence.strip() for sentence in _SENTENCE_RE.findall(text.strip())]
    if not sentences or not sentences[-1].endswith("?"):
        return None
    return sentences[-1][:MAX_QUESTION_CHARS]


def spoken_script(status: StatusUpdate | None) -> str:
    if status is None:
        return NO_STATUS_SCRIPT
    body = _MARKDOWN_RE.sub("", _URL_RE.sub("", status.text))
    body = re.sub(r"\s+", " ", body).strip()
    script = f"Here's bot's latest update. {body}"
    if status.question:
        script += " [pause] To answer, hold the ring and speak."
    return script


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class CatchupStore:
    """Status updates, asked questions, and generated audio, in one SQLite file."""

    def __init__(self, path: str, audio_dir: str) -> None:
        self.path = path
        self.audio_dir = Path(audio_dir)
        self._lock = threading.Lock()
        self._ready = False

    def _create_schema(self, connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
                CREATE TABLE IF NOT EXISTS status_updates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    question TEXT,
                    question_id TEXT UNIQUE,
                    source TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS asked_questions (
                    question_id TEXT PRIMARY KEY,
                    status_update_id INTEGER NOT NULL,
                    question TEXT NOT NULL,
                    asked_at TEXT NOT NULL,
                    answered_event_id TEXT UNIQUE,
                    answered_at TEXT
                );
                CREATE TABLE IF NOT EXISTS catchup_audio (
                    token TEXT PRIMARY KEY,
                    status_update_id INTEGER,
                    file_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
        )

    def post_status(
        self,
        text: str,
        *,
        question: str | None = None,
        question_id: str | None = None,
        source: str | None = None,
        now: datetime | None = None,
    ) -> StatusUpdate:
        text = text.strip()
        if not text:
            raise CatchupError("invalid_request", "text is required")
        if len(text) > MAX_STATUS_CHARS:
            raise CatchupError(
                "invalid_request", f"text must be at most {MAX_STATUS_CHARS} characters"
            )
        question = (question or "").strip()[:MAX_QUESTION_CHARS] or trailing_question(text)
        if question:
            question_id = (question_id or "").strip() or f"q_{secrets.token_hex(8)}"
        else:
            question_id = None
        created_at = _utc(now or datetime.now(UTC))
        with self._transaction() as connection:
            try:
                cursor = connection.execute(
                    "INSERT INTO status_updates (text, question, question_id, source, created_at) VALUES (?, ?, ?, ?, ?)",
                    (text, question, question_id, source, created_at),
                )
            except sqlite3.IntegrityError as exc:
                raise CatchupError("invalid_request", "question_id is already used") from exc
        return StatusUpdate(
            int(cursor.lastrowid or 0), text, question, question_id, source, created_at
        )

    def latest_status(self) -> StatusUpdate | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM status_updates ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return StatusUpdate(
            row["id"],
            row["text"],
            row["question"],
            row["question_id"],
            row["source"],
            row["created_at"],
        )

    def mark_asked(self, status: StatusUpdate, *, now: datetime | None = None) -> None:
        """Open the reply window. Re-asking the same question restarts it."""

        if not status.question or not status.question_id:
            return
        asked_at = _utc(now or datetime.now(UTC))
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO asked_questions (question_id, status_update_id, question, asked_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(question_id) DO UPDATE SET asked_at = excluded.asked_at
                WHERE answered_event_id IS NULL
                """,
                (status.question_id, status.id, status.question, asked_at),
            )

    def link_reply(self, event_id: str, *, now: datetime | None = None) -> ReplyLink | None:
        """Claim the newest open question for this ring event.

        Idempotent per event id, so a retried delivery gets the same link.
        """

        moment = now or datetime.now(UTC)
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM asked_questions WHERE answered_event_id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                row = connection.execute(
                    """
                    SELECT * FROM asked_questions
                    WHERE answered_event_id IS NULL AND asked_at >= ?
                    ORDER BY asked_at DESC LIMIT 1
                    """,
                    (_utc(moment - REPLY_WINDOW),),
                ).fetchone()
                if row is None:
                    return None
                connection.execute(
                    "UPDATE asked_questions SET answered_event_id = ?, answered_at = ? WHERE question_id = ?",
                    (event_id, _utc(moment), row["question_id"]),
                )
        return ReplyLink(
            row["question_id"], row["question"], row["status_update_id"], row["asked_at"]
        )

    def save_audio(
        self, audio: bytes, status: StatusUpdate | None, *, now: datetime | None = None
    ) -> str:
        token = secrets.token_urlsafe(24)
        file_name = f"{token}.mp3"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        temp = self.audio_dir / f".{file_name}.tmp"
        temp.write_bytes(audio)
        temp.replace(self.audio_dir / file_name)
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO catchup_audio (token, status_update_id, file_name, created_at) VALUES (?, ?, ?, ?)",
                (
                    token,
                    None if status is None else status.id,
                    file_name,
                    _utc(now or datetime.now(UTC)),
                ),
            )
        return token

    def audio_path(self, token: str, *, now: datetime | None = None) -> Path | None:
        """Return the MP3 for a live token, or None for unknown or expired ones."""

        if not _AUDIO_TOKEN_RE.match(token):
            return None
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM catchup_audio WHERE token = ?", (token,)
            ).fetchone()
        if row is None:
            return None
        created = datetime.fromisoformat(row["created_at"])
        if created < (now or datetime.now(UTC)) - AUDIO_LIFETIME:
            return None
        path = self.audio_dir / row["file_name"]
        return path if path.is_file() else None

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if not self._ready:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                with connection:
                    if not self._ready:
                        self._create_schema(connection)
                        self._ready = True
                    yield connection
            finally:
                connection.close()


class XaiSpeech:
    """Grok text to speech. Returns MP3 bytes; the key stays in the header."""

    def __init__(
        self,
        api_key: str,
        timeout_seconds: float,
        *,
        voice_id: str = DEFAULT_TTS_VOICE,
        url: str = DEFAULT_TTS_URL,
    ) -> None:
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.voice_id = voice_id
        self.url = url

    async def speak(self, text: str) -> bytes:
        if not self.api_key:
            raise CatchupError("tts_not_configured", "XAI_API_KEY is not configured")
        body = {
            "text": text,
            "voice_id": self.voice_id,
            "language": "en",
            "text_normalization": True,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=self.timeout_seconds)) as session,
                session.post(
                    self.url, json=body, headers=headers, allow_redirects=False
                ) as response,
            ):
                audio = await response.read()
                content_type = response.headers.get("Content-Type", "")
                if (
                    response.status != 200
                    or content_type.startswith("application/json")
                    or len(audio) < 512
                ):
                    raise CatchupError(
                        "tts_failed", f"Grok speech failed with status {response.status}"
                    )
        except (TimeoutError, ClientError) as exc:
            raise CatchupError("tts_failed", "Grok speech request failed") from exc
        return audio
