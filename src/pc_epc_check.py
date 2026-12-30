"""UTR 6Ch/09hのStoredPCとEPC(UII)長の非破壊診断。通信機能なし。"""
from dataclasses import dataclass
from enum import Enum


class PcEpcStatus(str, Enum):
    MATCH = 'match'
    LENGTH_MISMATCH = 'length_mismatch'
    XI_UNVERIFIED = 'xi_unverified'


@dataclass(frozen=True)
class PcEpcCheck:
    expected_bytes: int
    actual_bytes: int
    xi: bool
    umi: bool
    toggle: bool
    status: PcEpcStatus

    @property
    def odd_length(self) -> bool:
        """EPC(UII)はWord単位。奇数バイトも診断情報として保持する。"""
        return bool(self.actual_bytes % 2)


def check_pc_epc(pc: bytes, epc: bytes) -> PcEpcCheck:
    """Ver.1.17 p.85–87, 112–113。受信済みの2B PCとEPCを比較する。

    XI=1の場合の長さ判定は、一致しても未確定として扱う。
    XI=0での不一致も診断に留め、受信拒否・補正・切り詰めを行わない。
    """
    if len(pc) != 2:
        raise ValueError('StoredPC must be exactly 2 bytes')
    # 先頭5bitがEPC Length (Word数)。Word=2 bytes。
    expected = (pc[0] >> 3) * 2
    xi = bool(pc[0] & 0x02)
    actual = len(epc)
    if xi:
        status = PcEpcStatus.XI_UNVERIFIED
    elif expected != actual:
        status = PcEpcStatus.LENGTH_MISMATCH
    else:
        status = PcEpcStatus.MATCH
    return PcEpcCheck(expected, actual, xi, bool(pc[0] & 0x04),
                      bool(pc[0] & 0x01), status)
