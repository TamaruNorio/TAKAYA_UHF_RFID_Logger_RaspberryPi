"""Sample both reading paths with memory-only replies and temporary output."""
import argparse
import csv
from collections import deque
from contextlib import ExitStack
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from journal import Journal
from protocol import INVENTORY, MODE, ROM, frame, mode_command
from recording import Presentation
from session import Session
from settings import read_expanded_select, read_inventory, read_select


SAMPLE_TAG = frame(0x6c, bytes.fromhex("09 ff 00 00 04 08 00 00 01"))


class MemoryReader:
    def __init__(self):
        self.time = 0.0
        self.replies = deque()

    def clock(self):
        return self.time

    def read(self):
        self.time += .05
        return self.replies.popleft() if self.replies else b""

    def write(self, request):
        if request == MODE:
            self.replies.append(frame(0x30, bytes((0, 0, 0, 0x10, 0xa5, 0, 0, 0, 0))))
        elif request == INVENTORY:
            self.replies.extend((SAMPLE_TAG, frame(0x30, bytes.fromhex("10 00 01 00 11"))))
        elif request == mode_command(0x65, True):
            self.replies.extend((frame(0x30), frame(0x30, b"\x10\x02\x0b")))
        elif request == mode_command(0, True):
            self.replies.append(frame(0x30))
        else:
            raise ValueError("この合成例の対象外の要求")
        return len(request)


class SettingsReader(MemoryReader):
    """4CH example with the two RAM banks holding different values."""
    def write(self, request):
        payload = request[4:-3]
        if request == ROM:
            reply = bytes((0x90,)) + b"2040USM02"
        elif request == MODE:
            return super().write(request)
        elif payload[0] == 0x44:
            reply = payload + bytes((int(payload[1] != 0),))
        else:
            bank = payload[2] if payload[0] == 0x43 else payload[1]
            if request == read_inventory(bank):
                reply = payload + bytes.fromhex("1f dc 81 02 00 00 00 00 02")
            elif request == read_select(bank):
                reply = payload + bytes.fromhex("81 f8 00 00 00 20 08 a5")
            elif request == read_expanded_select(bank):
                reply = payload[:2] + (bytes.fromhex("85 00") + bytes(21)) * 7
            elif payload[0] == 0x43:
                settings = {
                    0: bytes.fromhex("80 01 ff 00 00"),
                    1: (175 + bank * 30).to_bytes(2, "little") + bytes.fromhex("64 00 32 00 c8 00"),
                    2: bytes.fromhex("1a 1b c0 1f 00 80 00 00 00"),
                    4: bytes.fromhex("18 bf 00"),
                }
                reply = payload + settings[payload[1]]
            else:
                raise ValueError("現在値表示の合成例に書込み・運転要求が送信されました")
        self.replies.append(frame(0x30, reply))
        return len(request)


def check_settings():
    with TemporaryDirectory(prefix="utr-settings-") as location, ExitStack() as stack:
        journal = Journal(Path(location) / "settings", stack)
        reader = SettingsReader()
        session = Session(reader, journal, Event(), clock=reader.clock)
        result = session.connection_settings("2040USM02")
        if tuple(bank.common for bank in result.banks) != (175, 205):
            raise RuntimeError("合成RAMバンクの照合不一致")
        if not result.ports[0].selectable or any(port.selectable for port in result.ports[1:]):
            raise RuntimeError("合成アンテナ接続状態の照合不一致")
        journal.finish()


def sample_csv(folder):
    with ExitStack() as stack:
        journal = Journal(folder, stack)
        reader = MemoryReader()
        session = Session(reader, journal, Event(), clock=reader.clock)
        record = Presentation("all", "5")
        session.mode()
        session.poll(0, record, lambda: None)
        if not session.buzzer or session.completed != 1:
            raise RuntimeError("合成コマンドモードの照合不一致")
        session.flags = 8
        session.stream((0,), reader.clock() + 1, record, lambda: None)
        if not session.stop_stream((0,), record):
            raise RuntimeError("合成UHF 連続インベントリモードの停止照合不一致")
        session.mode()
        journal.finish(expected=1)
    with (folder / "inventory.csv").open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file, strict=True))
    if {row["event"] for row in rows} != {"TAG", "CYCLE", "CARRIER"}:
        raise RuntimeError("合成タグまたは合成通知の記録がありません")


def main():
    parser = argparse.ArgumentParser(description="機器未接続で設定取得、両方式とCSV保存を確認します。")
    parser.add_argument("--output", type=Path, help="合成CSVを保存する未作成のフォルダー")
    options = parser.parse_args()
    check_settings()
    if options.output is not None:
        sample_csv(options.output)
        print(f"合成CSVを保存しました。 {options.output / 'inventory.csv'}")
    else:
        with TemporaryDirectory(prefix="utr-offline-") as location:
            sample_csv(Path(location) / "sample")
    print("合成応答の確認完了。現在値取得、コマンドモード、UHF 連続インベントリモード、停止、保存。")


if __name__ == "__main__":
    main()
