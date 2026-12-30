"""受信済みバイト列専用。機器接続・送信機能を持たない。"""
from dataclasses import dataclass
from common.response_parser import ResponseParser
from pc_epc_check import PcEpcCheck, check_pc_epc

@dataclass(frozen=True)
class Tag:
    address_raw: int
    pc: str
    uii: str
    rssi_raw: str
    angle_raw: int

    @property
    def pc_epc_check(self) -> PcEpcCheck:
        """受信結果は変更せず、StoredPCとEPC(UII)長を診断する。"""
        return check_pc_epc(bytes.fromhex(self.pc), bytes.fromhex(self.uii))

    @property
    def rssi_dbm(self) -> float:
        """仕様書 Ver.1.17 p.112: 符号付き16bit、MSB先頭、1/10 dBm。"""
        return int.from_bytes(bytes.fromhex(self.rssi_raw), 'big', signed=True) / 10

    @property
    def angle_degrees(self):
        """p.113: 00h～40hのみ位相として表示し、範囲外は生値を残す。"""
        return self.angle_raw * 45 / 16 if self.angle_raw <= 0x40 else None

class ReceiveFault(RuntimeError):
    pass

class UtrReceive:
    """単一受信ストリーム用。異常時は停止し、再利用しない。"""
    def __init__(self):
        self.parser = ResponseParser()
        self.failed = False

    def feed(self, data: bytes, now_ms: int):
        """従来API。タグとその他を別々に返す（受信順が必要ならfeed_ordered）。"""
        ordered = self.feed_ordered(data, now_ms)
        return (tuple(tag for raw, tag in ordered if tag is not None),
                tuple(raw for raw, tag in ordered if tag is None))

    def feed_ordered(self, data: bytes, now_ms: int):
        """完成フレームを実際の受信順で返す。タグ以外はTag=None。"""
        if self.failed:
            raise ReceiveFault('異常後の受信継続は禁止')
        result = self.parser.append(data, now_ms)
        if result.diagnostics:
            self.failed = True
            raise ReceiveFault('; '.join(result.diagnostics))
        ordered = []
        for raw in result.frames:
            d = raw[4:-3]
            if raw[2] != 0x6C or not d or d[0] != 0x09:
                ordered.append((raw, None))
                continue
            # TDR-MNL-PRC-UTR-S201-117 Ver.1.17 p.112–113。
            # UTR回収版 reader.decode_inventory の構造を継承。
            # アドレスは機種別変換が未確定なので生値のまま保持。
            if len(d) < 7 or not 2 <= d[4] <= 64 or len(d) != 5 + d[4]:
                self.failed = True
                raise ReceiveFault('タグ応答の長さ不一致')
            tag = Tag(raw[1], d[5:7].hex().upper(),
                      d[7:].hex().upper(), d[1:3].hex().upper(), d[3])
            ordered.append((raw, tag))
        return tuple(ordered)
