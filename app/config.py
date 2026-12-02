"""Which businesses (your clients) we serve. Key = the phone number their customers dial.
Adding a client = adding an entry here. Re-read on every call, so edits apply without a restart."""
import json
import os
from pathlib import Path


def _load() -> dict:
    path = Path(os.getenv("BUSINESSES_FILE", "config/businesses.json"))
    if not path.exists():
        path = Path("config/businesses.example.json")
    return json.loads(path.read_text())


def get_business(number: str) -> dict | None:
    return _load().get(number)


def first_business() -> tuple[str, dict]:
    data = _load()
    number = next(iter(data))
    return number, data[number]
