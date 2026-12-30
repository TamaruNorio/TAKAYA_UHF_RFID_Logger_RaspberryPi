"""UTRの記録設定。RFID機器設定とHFの設定ファイルには触れない。"""
from collections import OrderedDict, deque
from decimal import Decimal, InvalidOperation
import math
from threading import Lock

ALL = "all"
COOLDOWN = "cooldown"
LABELS = {"全件記録": ALL, "重複抑制記録": COOLDOWN}
PRESETS = ("0.5",) + tuple(str(i) for i in range(1, 11))
DEFAULT = (COOLDOWN, "5")
MAX_KEYS = 65_536


def interval_ns(seconds):
    """正の有限値。時計の最小単位に満たない端数は早期再記録を避けて切り上げる。"""
    try:
        if type(seconds) not in (str, int, float):
            raise ValueError
        text = str(seconds).strip()
        if len(text) > 128:
            raise ValueError
        value = float(text)
        if not math.isfinite(value) or value <= 0:
            raise ValueError
        numerator, denominator = Decimal(text).as_integer_ratio()
        return (numerator * 1_000_000_000 + denominator - 1) // denominator
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise ValueError("抑制時間は正の有限数（秒）で入力してください。全件記録は方式で選択します。") from exc


def validate(mode, seconds):
    if mode not in (ALL, COOLDOWN):
        raise ValueError("記録方式が不正です")
    interval_ns(seconds)
    return mode, str(seconds).strip()


class Presentation:
    """One setting and one bounded history per connection.

    The worker owns all writes. The GUI reads a small, consistent snapshot.
    """
    def __init__(self, mode, seconds, *, max_keys=MAX_KEYS):
        self.mode, self.seconds = validate(mode, seconds)
        if type(max_keys) is not int or not 1 <= max_keys <= MAX_KEYS:
            raise ValueError("抑制履歴の上限範囲外")
        self.interval_ns = interval_ns(self.seconds) if mode == COOLDOWN else 0
        self.max_keys = max_keys
        self.last_ns = None
        self.history = OrderedDict()
        self.recent = deque(maxlen=100)
        self.total = self.accepted = self.suppressed = self.undecided = 0
        self.high_water = 0
        self.lock = Lock()

    def observe(self, epc, antenna, stamp_ns):
        if type(stamp_ns) is not int or stamp_ns < 0:
            raise ValueError("読取り時刻の範囲外")
        if type(antenna) is not int or antenna < 0:
            raise ValueError("アンテナ番号の範囲外")
        with self.lock:
            if self.last_ns is not None and stamp_ns < self.last_ns:
                raise ValueError("読取り時刻が逆行")
            self.last_ns = stamp_ns
            self.total += 1
            if self.interval_ns:
                boundary = stamp_ns - self.interval_ns
                while self.history and next(iter(self.history.values())) <= boundary:
                    self.history.popitem(last=False)
                # A zero-length EPC carries no identifier for deduplication.
                if epc:
                    key = (epc.upper(), antenna)
                    if key in self.history:
                        self.suppressed += 1
                        return False
                    if len(self.history) == self.max_keys:
                        self.undecided += 1
                        raise RuntimeError("抑制履歴上限。正確な判定を維持できないため停止")
                    self.history[key] = stamp_ns
                    self.high_water = max(self.high_water, len(self.history))
            self.accepted += 1
            self.recent.append((self.accepted, epc, antenna))
            return True

    def mark_undecided(self, count):
        """Valid individual frames from a poll whose completion was invalid."""
        with self.lock:
            self.total += count
            self.undecided += count

    def snapshot(self, *, include_recent=False):
        with self.lock:
            result = dict(mode=self.mode, interval_ns=self.interval_ns, total=self.total,
                          accepted=self.accepted,
                          suppressed=self.suppressed, undecided=self.undecided,
                          history_size=len(self.history), history_high_water=self.high_water)
            if include_recent:
                result["recent"] = tuple(self.recent)
            return result
