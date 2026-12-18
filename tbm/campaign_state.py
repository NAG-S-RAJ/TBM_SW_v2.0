"""Durable campaign journal and cloud-report outbox."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
import uuid

from .output_paths import TBM_DIR, ensure_output_dir, set_file_owner

STATE_PATH = TBM_DIR.parent / "State" / "campaigns.sqlite3"


class CampaignState:
    def __init__(self, path=STATE_PATH):
        self.path = Path(path)
        self.lock = threading.RLock()

    @contextmanager
    def connect(self):
        ensure_output_dir(self.path.parent)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            with self.path.open("rb") as file:
                set_file_owner(file)
            with connection:
                connection.execute("CREATE TABLE IF NOT EXISTS journal (vin TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                connection.execute("""CREATE TABLE IF NOT EXISTS outbox (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL,
                    vin TEXT NOT NULL, payload TEXT NOT NULL)""")
                yield connection
        finally:
            connection.close()

    def journals(self):
        with self.lock:
            if not self.path.exists():
                return []
            with self.connect() as connection:
                return [json.loads(row[0]) for row in connection.execute("SELECT payload FROM journal")]

    def save(self, entry):
        with self.lock, self.connect() as connection:
            self.save_entry(connection, entry)

    @staticmethod
    def save_entry(connection, entry):
        connection.execute(
            "INSERT INTO journal VALUES (?, ?) ON CONFLICT(vin) DO UPDATE SET payload=excluded.payload",
            (entry["vin"], json.dumps(entry, ensure_ascii=True)),
        )

    def enqueue(self, vin, message, journal=None):
        message = {**message, "message_id": str(uuid.uuid4())}
        with self.lock, self.connect() as connection:
            if journal is not None:
                self.save_entry(connection, journal)
            connection.execute("INSERT INTO outbox (message_id, vin, payload) VALUES (?, ?, ?)",
                               (message["message_id"], vin, json.dumps(message, ensure_ascii=True)))
        return message

    def pending(self, vin):
        with self.lock:
            if not self.path.exists():
                return []
            with self.connect() as connection:
                return [json.loads(row[0]) for row in connection.execute(
                    "SELECT payload FROM outbox WHERE vin=? ORDER BY sequence", (vin,)
                )]

    def acknowledge(self, vin, message_id):
        with self.lock:
            if self.path.exists():
                with self.connect() as connection:
                    connection.execute("DELETE FROM outbox WHERE vin=? AND message_id=?", (vin, message_id))

    def confirm_reset(self):
        with self.lock:
            if self.path.exists():
                with self.connect() as connection:
                    connection.execute("DELETE FROM journal")
