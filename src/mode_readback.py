"""動作モード読戻し結果の比較専用。通信・設定変更・停止命令は扱わない。

根拠: TDR-MNL-PRC-UTR-S201-117 Ver.1.17 本文p.152（7.4.1）。
予約領域は通常値から変化しても、定義済み設定の一致判定には含めない。
RAWは変更せず保持する。比較一致だけではRF停止や復元完了を証明しない。
"""
from dataclasses import dataclass
from common.response_parser import ResponseParser

MODE_VALUES = (0x00, 0x65, 0x66)
BUZZER_MASK = 0x10
RESERVED_FLAG_MASK = 0xEF
MODE_READ_DATA_LENGTH = 9


@dataclass(frozen=True)
class ModeReadback:
    """実際に受信したフレームとその定義済み・予約領域。"""
    raw: bytes
    mode: int
    buzzer_on: bool
    reserved: bytes


@dataclass(frozen=True)
class ModeComparison:
    """定義領域の一致と予約領域の変化を独立して示す。"""
    baseline: ModeReadback
    observed: ModeReadback

    @property
    def mode_matches(self) -> bool:
        return self.baseline.mode == self.observed.mode

    @property
    def buzzer_matches(self) -> bool:
        return self.baseline.buzzer_on == self.observed.buzzer_on

    @property
    def defined_settings_match(self) -> bool:
        return self.mode_matches and self.buzzer_matches

    @property
    def reserved_changed(self) -> bool:
        return self.baseline.reserved != self.observed.reserved


def decode_mode_readback(raw: bytes) -> ModeReadback:
    """ADDR=00hの単独読戻しACKを検査し、p.152の定義に従って抽出する。

    入力は照合済みの単一応答であることが上位の責務。
    ここでは応答帰属や送信の成否、機器の個体一致を判定しない。
    """
    if not isinstance(raw, bytes):
        raise TypeError('RAWは不変のbytesで指定してください')
    result = ResponseParser().append(raw, 0)
    # ノイズ付加や連結、残留がある入力を単一応答と扱わない。
    if result.diagnostics or result.buffered_bytes or result.frames != (raw,):
        raise ValueError('単一の正常フレームではありません')
    if (raw[1] != 0x00 or raw[2] != 0x30
            or raw[3] != MODE_READ_DATA_LENGTH):
        raise ValueError('動作モード読戻しACK形式不一致')
    data = raw[4:-3]
    if data[0] != 0 or data[1] not in MODE_VALUES:
        raise ValueError('詳細コードまたは動作モード定義値不一致')
    # bit4だけがブザー定義。ほかは予約値として監査用に保持する。
    reserved = bytes((data[2], data[3] & RESERVED_FLAG_MASK)) + data[4:9]
    return ModeReadback(raw, data[1], bool(data[3] & BUZZER_MASK), reserved)


def compare_mode_readbacks(baseline_raw: bytes, observed_raw: bytes) -> ModeComparison:
    """基準と読戻しを別々に検証し、定義済み2項目のみを比較する。"""
    return ModeComparison(decode_mode_readback(baseline_raw),
                          decode_mode_readback(observed_raw))
