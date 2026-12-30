"""Bounded asynchronous RAW, diagnostics and rolling UTF-8 CSV."""
from contextlib import ExitStack
import csv
from hashlib import file_digest, sha256
import io
import json
import os
from queue import Empty, Full, Queue
import shutil
from tempfile import TemporaryFile
from threading import Event, Thread
from time import monotonic, monotonic_ns

MIB = 1024 * 1024
FIELDS = ("utc", "event", "antenna", "channel", "tag_count", "epc", "pc", "rssi_dbm", "raw_hex")
NORMAL_QUEUE, TOTAL_QUEUE = 8192, 9216
MAX_PARTS, FINAL_PARTS = 256, 4


def csv_line(values):
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\r\n").writerow(values)
    return output.getvalue().encode()


class Journal:
    def __init__(self, folder, stack, *, part_bytes=MIB):
        self.folder, self.part_bytes = folder, part_bytes
        if shutil.disk_usage(folder.parent).free < 2 * 1024 * MIB:
            raise OSError("保存先に2 GiB以上の空き容量が必要です")
        folder.mkdir(mode=0o700)
        self.reserve = stack.enter_context(TemporaryFile(dir=folder))
        if hasattr(os, "posix_fallocate"):
            os.posix_fallocate(self.reserve.fileno(), 0, 16 * MIB)
        self.queue = Queue(maxsize=TOTAL_QUEUE)
        self.stopping, self.started = Event(), Event()
        self.error = None
        self.cleanup = False
        self.used = self.rx_bytes = self.tx_bytes = 0
        self.rx_digest, self.tx_digest = sha256(), sha256()
        self.next_space = 0.0
        self.header = b"\xef\xbb\xbf" + csv_line(FIELDS)
        self.part_count, self.part_size = 1, len(self.header)
        self.worker = Thread(target=self.write_files, daemon=True)
        self.worker.start()
        stack.callback(self.close)
        if not self.started.wait(5):
            raise OSError("保存スレッド起動未確認")
        self.check_writer()

    def write_data(self, handle, data):
        if handle.write(data) != len(data):
            raise OSError("証跡の短縮書込み")

    def open_csv(self, part):
        name = "inventory.csv" if part == 1 else f"inventory.{part:04d}.csv"
        stream = (self.folder / name).open("xb")
        try:
            self.write_data(stream, self.header)
        except BaseException:
            stream.close()
            raise
        return stream

    @staticmethod
    def sync(stream):
        stream.flush()
        os.fsync(stream.fileno())

    def write_files(self):
        try:
            with ExitStack() as files:
                handles = {name: files.enter_context((self.folder / name).open("xb"))
                           for name in ("rx_stream.bin", "tx_attempt.bin", "events.jsonl")}
                part = 1
                with ExitStack() as csv_stack:
                    output = csv_stack.enter_context(self.open_csv(part))
                    self.started.set()
                    while not self.stopping.is_set() or not self.queue.empty():
                        try:
                            name, data = self.queue.get(timeout=.05)
                        except Empty:
                            continue
                        if name == "csv":
                            if output.tell() + len(data) > self.part_bytes:
                                self.sync(output)
                                csv_stack.close()
                                part += 1
                                output = csv_stack.enter_context(self.open_csv(part))
                            self.write_data(output, data)
                        else:
                            self.write_data(handles[name], data)
                    for stream in (*handles.values(), output):
                        self.sync(stream)
        except Exception as exc:
            self.error = OSError(f"保存スレッド異常: {exc}")
        finally:
            self.started.set()

    def check_writer(self):
        if self.error is not None:
            raise self.error

    def put(self, name, data):
        self.check_writer()
        limit = (512 * MIB + 16 * MIB) if self.cleanup else 512 * MIB
        if self.used + len(data) > limit or (not self.cleanup and self.queue.qsize() >= NORMAL_QUEUE):
            raise OSError("保存容量または保存キュー上限")
        try:
            self.queue.put_nowait((name, data))
        except Full as exc:
            raise OSError("終了時保存キュー上限") from exc
        self.used += len(data)

    def read(self, data):
        if not data:
            return
        limit = (32 * MIB + 512 * 1024) if self.cleanup else 32 * MIB
        if self.rx_bytes + len(data) > limit:
            raise OSError("受信RAW上限")
        self.put("rx_stream.bin", data)
        self.rx_digest.update(data)
        self.log("RX", offset=self.rx_bytes, length=len(data))
        self.rx_bytes += len(data)

    def attempt(self, data):
        self.put("tx_attempt.bin", data)
        self.tx_digest.update(data)
        self.log("TX_ATTEMPT", offset=self.tx_bytes, length=len(data))
        self.tx_bytes += len(data)

    def log(self, event, **info):
        self.put("events.jsonl", (json.dumps(dict(event=event, monotonic_ns=monotonic_ns(), **info),
                                              ensure_ascii=False) + "\n").encode())

    def row(self, *, utc, **data):
        data["utc"] = utc.isoformat(timespec="milliseconds")
        line = csv_line(data.get(name, "") for name in FIELDS)
        if len(self.header) + len(line) > self.part_bytes:
            raise OSError("CSV行が分割上限を超過")
        if self.part_size + len(line) > self.part_bytes:
            limit = MAX_PARTS if self.cleanup else MAX_PARTS - FINAL_PARTS
            if self.part_count >= limit:
                raise OSError("CSV部数上限")
            self.part_count += 1
            self.part_size = len(self.header)
        self.put("csv", line)
        self.part_size += len(line)

    def guard(self):
        self.check_writer()
        if self.queue.qsize() > NORMAL_QUEUE - 128 or self.used > 512 * MIB - 1024:
            raise OSError("次の受信の保存枠不足")
        now = monotonic()
        if now >= self.next_space:
            self.next_space = now + 1
            if shutil.disk_usage(self.folder).free < 512 * MIB:
                raise OSError("運転中の空き容量が512 MiB未満")

    def finish(self, expected=None):
        self.stopping.set()
        self.worker.join(timeout=20)
        if self.worker.is_alive():
            raise OSError("保存終了の期限超過")
        self.check_writer()
        if expected is not None:
            recorded = 0
            for csv_path in self.folder.glob("inventory*.csv"):
                with csv_path.open(encoding="utf-8-sig", newline="") as file:
                    recorded += sum(row["event"] == "TAG" for row in csv.DictReader(file, strict=True))
            if recorded != expected:
                raise OSError("保存後のCSV記録件数が不一致")
            for name, size, digest in (("rx_stream.bin", self.rx_bytes, self.rx_digest),
                                       ("tx_attempt.bin", self.tx_bytes, self.tx_digest)):
                path = self.folder / name
                with path.open("rb") as file:
                    if path.stat().st_size != size or file_digest(file, "sha256").digest() != digest.digest():
                        raise OSError("保存後のRAW長またはSHA256が不一致")

    def close(self):
        if not self.stopping.is_set():
            self.finish()
