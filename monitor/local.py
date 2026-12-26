import secrets
from pathlib import Path


DATA = Path(__file__).resolve().parent.parent / ".local"


def local_key():
    DATA.mkdir(exist_ok=True, mode=0o700)
    key_file = DATA / "secret"
    if not key_file.exists():
        with key_file.open("x", encoding="ascii") as file:
            file.write(secrets.token_urlsafe(64))
    return key_file.read_text(encoding="ascii").strip()
