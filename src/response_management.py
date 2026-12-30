"""UTR受信イベント分類・読取応答照合の机上実装。送信・接続機能なし。

TDR-MNL-PRC-UTR-S201-117 Ver.1.17 p.99–101,112–122,145–152,
188–189,263–264,316–318。30hだけでACK確定しない。
"""
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from common.response_parser import ResponseParser
from device_metadata import decode_rom_record
from utr_receive import Tag, UtrReceive, ReceiveFault


class Kind(str, Enum):
    TAG = 'tag'
    TAG_READ_UNDECODED = 'tag_read_undecoded'
    INVENTORY_END = 'inventory_end'
    ANTENNA_CYCLE = 'antenna_cycle'
    CARRIER = 'carrier'
    ACK_CANDIDATE = 'ack_candidate'
    EMPTY_ACK = 'empty_ack'
    NACK = 'nack'
    MALFORMED = 'malformed'
    UNKNOWN = 'unknown'


@dataclass(frozen=True)
class ReceivedEvent:
    raw: bytes
    kind: Kind
    tag: Optional[Tag] = None
    detail: Optional[int] = None
    channel: Optional[int] = None
    tag_count: Optional[int] = None
    error_codes: tuple[int, ...] = ()

    @property
    def address(self) -> int:
        return self.raw[1]

    @property
    def data(self) -> bytes:
        return self.raw[4:-3]


def _classify(raw: bytes, tag: Optional[Tag]) -> ReceivedEvent:
    """完成済み・SUM検証済みフレーム専用。RAWを必ず保持する。"""
    data = raw[4:-3]
    cmd = raw[2]
    detail = data[0] if data else None
    if tag is not None:
        return ReceivedEvent(raw, Kind.TAG, tag, detail)
    if cmd == 0x6C and detail == 0x0A:
        # 66hとコマンドモードのInventoryReadに共通。内容は未実装。
        return ReceivedEvent(raw, Kind.TAG_READ_UNDECODED, detail=detail)
    if cmd == 0x31:
        if len(data) != 10:
            return ReceivedEvent(raw, Kind.MALFORMED, detail=detail)
        # エラーコード2～4の意味は条件依存。生値のまま保持。
        return ReceivedEvent(raw, Kind.NACK, detail=detail,
                             error_codes=tuple(data[1:5]))
    if cmd != 0x30:
        return ReceivedEvent(raw, Kind.UNKNOWN, detail=detail)
    if not data:
        return ReceivedEvent(raw, Kind.EMPTY_ACK)
    if detail in (0x10, 0x14):
        # 完了応答はコマンドモードにも存在し、受信だけでは非同期と断定不可。
        # p.264の予約値を考慮し5B形はサブコードの値を強制しない。
        if len(data) == 5:
            return ReceivedEvent(raw, Kind.INVENTORY_END, detail=detail,
                                 channel=data[4], tag_count=int.from_bytes(data[2:4], 'little'))
        if len(data) == 2 and data[1] == 1:
            return ReceivedEvent(raw, Kind.ANTENNA_CYCLE, detail=detail)
        if len(data) == 3 and data[1] == 2:
            return ReceivedEvent(raw, Kind.CARRIER, detail=detail, channel=data[2])
        return ReceivedEvent(raw, Kind.MALFORMED, detail=detail)
    return ReceivedEvent(raw, Kind.ACK_CANDIDATE, detail=detail)


class EventReceiver:
    """従来のパーサーを単一所有し、時系列を崩さずイベントを生成する。"""
    def __init__(self):
        self._receive = UtrReceive()

    @property
    def buffered_bytes(self) -> int:
        return self._receive.parser.buffered_bytes

    def take_stop_parser(self) -> Optional[ResponseParser]:
        """Transfer healthy framing state, including any partial frame and its age."""
        if self._receive.failed:
            return None
        self._receive.failed = True
        return self._receive.parser

    def feed(self, data: bytes, now_ms: int) -> tuple[ReceivedEvent, ...]:
        return tuple(_classify(raw, tag)
                     for raw, tag in self._receive.feed_ordered(data, now_ms))


class ReadKind(str, Enum):
    ROM = 'rom'
    MODE = 'mode'


class MatchStatus(str, Enum):
    WAITING = 'waiting'
    ACK = 'ack'
    NACK = 'nack'


@dataclass(frozen=True)
class ReadMatch:
    events: tuple[ReceivedEvent, ...]
    response: Optional[ReceivedEvent]

    @property
    def status(self) -> MatchStatus:
        """応答の有無だけで成功を判定しないための明示状態。"""
        if self.response is None:
            return MatchStatus.WAITING
        return MatchStatus.NACK if self.response.kind == Kind.NACK else MatchStatus.ACK


class ReadResponseTracker:
    """ROM・動作モードの読取りのみを想定する机上照合器。

    送信APIなし。同一機器/単一未完了要求・下位受信が正常という前提。
    時間切れや不明な応答以降は再利用不可。遅延ACKの識別IDは仕様にない。
    """
    def __init__(self):
        self._receiver = EventReceiver()
        self._pending = None
        self._last_ms = None
        self.failed = False

    @property
    def buffered_bytes(self) -> int:
        """上位のセッション境界確認用。受信バッファを変更しない。"""
        return self._receiver.buffered_bytes

    def _fault(self, message: str):
        self.failed = True
        self._pending = None
        raise ReceiveFault(message)

    def _clock(self, now_ms: int):
        if type(now_ms) is not int or now_ms < 0 or (
                self._last_ms is not None and now_ms < self._last_ms):
            self._fault('単調時刻の不正')
        self._last_ms = now_ms
        if self._pending is not None and now_ms >= self._pending[2]:
            self._fault('要求応答タイムアウト')

    def begin(self, kind: ReadKind, address: int, now_ms: int, timeout_ms: int):
        """送信を実行しない。外部で計画された読取りの照合条件のみ登録。"""
        if self.failed:
            raise ReceiveFault('異常後は再利用禁止')
        self._clock(now_ms)
        if self._pending is not None or self._receiver.buffered_bytes:
            self._fault('未完了要求または残留データあり')
        if (not isinstance(kind, ReadKind) or type(address) is not int
                or not 0 <= address <= 255 or type(timeout_ms) is not int or timeout_ms <= 0):
            self._fault('要求条件不正')
        self._pending = (kind, address, now_ms + timeout_ms)

    def feed(self, data: bytes, now_ms: int) -> ReadMatch:
        if self.failed:
            raise ReceiveFault('異常後は再利用禁止')
        self._clock(now_ms)
        try:
            events = self._receiver.feed(data, now_ms)
        except (ReceiveFault, ValueError, TypeError) as exc:
            self._fault(str(exc))
        response = None
        for event in events:
            if event.kind in (Kind.TAG, Kind.CARRIER, Kind.ANTENNA_CYCLE, Kind.INVENTORY_END):
                # タグADDRはアンテナ番号の可能性。通知は読取要求を完了させない。
                continue
            if self._pending is None:
                self._fault('未要求または重複応答')
            kind, addr, _ = self._pending
            detail = 0x90 if kind == ReadKind.ROM else 0x00
            if event.address != addr or event.detail != detail:
                self._fault('応答アドレスまたは詳細コード不一致')
            if event.kind == Kind.NACK:
                # NACKは照合結果として返し、後続の自動試行を禁止する。
                response = event
                self._pending = None
                self.failed = True
                continue
            if event.kind != Kind.ACK_CANDIDATE:
                self._fault('期待したACK形式ではない')
            if kind == ReadKind.ROM:
                try:
                    decode_rom_record(event.raw)
                except ValueError as exc:
                    self._fault(str(exc))
            elif len(event.data) != 9 or event.data[1] not in (0, 0x65, 0x66):
                self._fault('動作モード応答の形式または定義値不正')
            response = event
            self._pending = None
        return ReadMatch(events, response)
