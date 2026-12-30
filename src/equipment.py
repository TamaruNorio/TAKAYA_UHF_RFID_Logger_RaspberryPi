"""Registered USB opening, shared lock and durable stop confirmation."""
import json
import os
from pathlib import Path
import stat
import sys
from contextlib import contextmanager

from rfid_operation_lock import operation_lock


def local_object(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("登録ファイルの所有者・権限を確認してください")
        data = file.read(4097)
        if len(data) > 4096:
            raise ValueError("登録ファイルが大きすぎます")
        return json.loads(data)


def registered_port(serial_api, registration):
    required = {"vid", "pid", "serial_number", "rom"}
    if (not isinstance(registration, dict) or not required <= registration.keys()
            or registration.keys() - (required | {"eight_channel"})
            or any(type(registration[key]) is not int or not 1 <= registration[key] <= 65535
                   for key in ("vid", "pid"))
            or any(not isinstance(registration[key], str) or not registration[key].strip()
                   for key in ("serial_number", "rom"))):
        raise ValueError("登録にはVID・PID・USBシリアル番号・ROMが必要です")
    matches = [port.device for port in serial_api()
               if (port.vid, port.pid, port.serial_number) ==
               (registration["vid"], registration["pid"], registration["serial_number"])]
    if len(matches) != 1:
        raise RuntimeError("登録したUSB機器を一意に確認できません")
    return matches[0]


class SerialWire:
    def __init__(self, registration):
        from serial import Serial
        from serial.tools.list_ports import comports
        self.registration, self.ports = registration, comports
        self.name = registered_port(comports, registration)
        self.port = Serial(self.name, 115200, timeout=.02, write_timeout=.5, exclusive=True)
        try:
            import fcntl
            import termios
            fcntl.ioctl(self.port.fileno(), termios.TIOCEXCL)
            self.verify()
        except BaseException:
            self.port.close()
            raise

    def verify(self):
        opened = os.fstat(self.port.fileno())
        current = os.stat(self.name, follow_symlinks=False)
        if (not stat.S_ISCHR(current.st_mode)
                or (opened.st_dev, opened.st_ino, opened.st_rdev) !=
                   (current.st_dev, current.st_ino, current.st_rdev)):
            raise RuntimeError("USB機器の接続状態が変化しました")

    def write(self, data):
        self.verify()
        return self.port.write(data)

    def read(self):
        return self.port.read(min(256, max(1, self.port.in_waiting)))

    def close(self):
        self.port.close()
        if self.port.is_open:
            raise RuntimeError("USB切断未確認")


@contextmanager
def guarded_connection(registration_path):
    if sys.platform != "linux":
        raise RuntimeError("実運転はLinux専用です")
    registration = local_object(Path(registration_path))
    with operation_lock() as directory:
        # Binary states are durable. Any missing/unknown content fails closed.
        fd = os.open("uhf-state", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "r+b", buffering=0) as state:
            from rfid_operation_lock import check_regular
            check_regular(fd, directory, "uhf-state")
            if state.read(8) != b"READY\n":
                raise RuntimeError("運転保留。管理者が現物と記録を確認してください")

            def mark(value):
                state.seek(0)
                state.write(value)
                state.truncate()
                os.fsync(fd)

            mark(b"HOLD\n")
            wire = SerialWire(registration)
            try:
                yield wire, registration["rom"]
            finally:
                wire.close()
            mark(b"READY\n")
