"""ROM応答の共通デコードと表示用の型式・アンテナ対応表。運転対象の照合はprotocol.pyとsession.pyが行う。

根拠: TDR-MNL-PRC-UTR-S201-117 Ver.1.17 本文 p.2, 67–70, 99, 145。
"""
from dataclasses import dataclass
from typing import Optional
import re

from common.response_parser import ResponseParser

# R4の模擬機種対応表をそのまま移設。実機のROM判定ロジックではない。
MODELS = {
    'USM01': ('UTR-S201', (0,)),
    'USM02': ('UTR-SUN02-4CH', (0, 1, 2, 3)),
    'USM05': ('UTR-SHR201', (0,)),
    'USM06': ('UTR-SUN02V-8CH', tuple(range(1, 9))),
    'USM08': ('UTR-SUN02-8CH', tuple(range(1, 9))),
    'UNKNOWN': ('未対応', ()),
}


@dataclass(frozen=True)
class RomMetadata:
    """RAWに含まれるROMの記録。現在の接続機器を保証しない。"""
    raw: str
    address_raw: int

    @property
    def version(self) -> str:
        return self.raw[0] + '.' + self.raw[1:4]

    @property
    def series(self) -> str:
        return self.raw[4:]

    @property
    def model_name(self) -> str:
        return MODELS.get(self.series, MODELS['UNKNOWN'])[0]

    @property
    def ports(self) -> tuple[int, ...]:
        return MODELS.get(self.series, MODELS['UNKNOWN'])[1]


def decode_rom_record(raw: bytes) -> RomMetadata:
    """保存済みの単一ROM ACKを検証し、表示用情報に変換する。

    CMD=30h、DATA=90h+ASCII 9バイト。SUM不正、余分なデータは拒否。
    未知シリーズは原文を保存し、対応機種やポートを推定しない。
    """
    result = ResponseParser().append(raw, 0)
    if result.diagnostics or result.buffered_bytes or result.frames != (raw,):
        raise ValueError('ROM応答のフレーム不正')
    if raw[2] != 0x30 or raw[3] != 10 or raw[4] != 0x90:
        raise ValueError('ROM ACKの形式不正')
    try:
        value = raw[5:14].decode('ascii')
    except UnicodeDecodeError as exc:
        raise ValueError('ROM応答のASCII不正') from exc
    if re.fullmatch(r'[0-9]{4}[A-Za-z0-9]{5}', value) is None:
        raise ValueError('ROMバージョン形式不正')
    return RomMetadata(value, raw[1])


def antenna_label(series: str, address: int, *, id_output: Optional[bool]) -> Optional[str]:
    """アンテナID有効を別途確認した場合だけ、仕様上の番号を表示する。

    USM06は外部接続数未確認なので符号上のポート/外部番号のみ示す。
    この表示値から実機接続数や切替コマンドを生成してはならない。
    """
    if id_output is not True or type(address) is not int or not 0 <= address <= 255:
        return None
    if series in ('USM01', 'USM02', 'USM05'):
        if address in MODELS[series][1]:
            return f'ANT{address}'
        return None
    port, external = divmod(address, 32)
    if series == 'USM08' and external == 0:
        return f'ANT{port + 1}'
    if series == 'USM06':
        return f'ANT{port + 1} / 外部{external}（接続未確認）'
    return None
