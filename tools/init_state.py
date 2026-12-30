"""Prepare safety files for the current Linux account without overwriting them."""
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rfid_operation_lock import operation_lock, safety_directory


def create_new(directory, name, content):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.fsync(directory)


def main():
    os.umask(0o077)
    directory = safety_directory()
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            create_new(fd, "operation.lock", b"")
        except FileExistsError:
            pass
    finally:
        os.close(fd)
    with operation_lock() as locked:
        create_new(locked, "uhf-state", b"READY\n")


if __name__ == "__main__":
    try:
        main()
    except FileExistsError:
        raise SystemExit("既存の運転状態を保持しました。初期化は初回のみです。")
