
"""Read-only connection snapshot and display values (TDR-MNL-PRC-UTR-S201-117)."""
from dataclasses import dataclass

from protocol import CHANNELS, MODELS_8CH, PORT_STATES, antenna_label, frame

CURRENT_ROUTE = "現在選択中のアンテナ番号（参照用）"
CURRENT_CHANNEL = "現在設定されているチャンネル番号"
INDIVIDUAL_POWER = "アンテナ個別送信出力設定（FLASH保持）"
BANK_LABELS = ("コマンドモード用RAM", "自動読み取りモード用RAM")
SCAN_MODES = ("指定周波数固定", "周波数ホッピング", "キャリアセンス優先")
MEMORY_BANKS = ("RFU", "EPC（UII）", "TID", "User")
TARGETS = ("Inventoried(S0)", "Inventoried(S1)", "Inventoried(S2)", "Inventoried(S3)", "SL",
           "Reserved (101b)", "Reserved (110b)", "Reserved (111b)")


def enabled(flag):
    return "有効" if flag else "無効"


def dbm(tenths):
    return f"{tenths // 10}.{tenths % 10} dBm"


def read_inventory(bank):
    return frame(0x55, bytes((0x41, bank)))


def read_select(bank):
    return frame(0x55, bytes((0x40, bank)))


def read_expanded_select(bank):
    return frame(0x55, bytes((0x42, bank, 7)))


def inventory_rows(reply, bank):
    if len(reply) != 11 or reply[:2] != bytes((0x41, bank)):
        raise ValueError("UHF_GetInventoryParamの応答形式・帰属不一致（7.4.3項）")
    flags, parameters, q_range = reply[2:5]
    return (
        ("Selectコマンドの使用", "使用する" if flags & 1 else "使用しない"),
        ("InventoryのTarget / Session値 / Sel値",
         f"{'B' if flags & 0x80 else 'A'} / S{parameters & 3} / {('ALL', 'ALL', '^SL', 'SL')[(parameters >> 2) & 3]}"),
        ("Q値の自動UP/DOWN機能 / アンチコリジョン機能",
         f"{enabled(flags & 2)} / {enabled(flags & 4)}"),
        ("Q値の開始値 / 最小値 / 最大値",
         f"{(flags >> 3) & 15} / {q_range & 15} / {q_range >> 4}"),
    )


def mask_fields(body, *, expanded=False):
    if len(body) < 7 or body[6] > 128:
        raise ValueError("Selectのマスクbit数または応答形式の不一致（7.4.2・7.4.4項）")
    used = (body[6] + 7) // 8
    if len(body) != 7 + (16 if expanded else used) or body[1] & 4:
        raise ValueError("Selectのマスク応答長またはTruncate値（0固定）の不一致（7.4.2・7.4.4項）")
    memory = MEMORY_BANKS[body[0] & 3]
    target = TARGETS[body[0] >> 5]
    action = (body[0] >> 2) & 7
    start = int.from_bytes(body[2:6], "big")
    mask = bytearray(body[7:7 + used])
    if body[6] % 8:
        mask[-1] &= (1 << (body[6] % 8)) - 1  # Unused high bits of the last byte.
    data = mask.hex(" ").upper() or "なし"
    return f"{memory} / {target} / Action {action} / 開始 {start} / {body[6]} bit / {data}"


def select_masks(first, expanded, bank):
    if first[:2] != bytes((0x40, bank)) or expanded[:2] != bytes((0x42, bank)) or len(expanded) != 163:
        raise ValueError("Selectの応答形式・帰属不一致（7.4.2・7.4.4項）")
    return (mask_fields(first[2:]), *(mask_fields(expanded[i:i + 23], expanded=True)
                                      for i in range(2, len(expanded), 23)))


@dataclass(frozen=True)
class BankSettings:
    common: int
    rows: tuple


@dataclass(frozen=True)
class CurrentSettings:
    rom: str
    series: str
    buzzer: bool
    ports: tuple
    banks: tuple
    individual: dict
    rechecked: tuple = ()


def setting_changes(previous, current, selected):
    """Compare settings and the selected connection states."""
    selected = set(selected)
    changes = []
    if previous.rom != current.rom:
        changes.append(("ROM", previous.rom, current.rom))
    if previous.buzzer != current.buzzer:
        changes.append(("ブザー", enabled(previous.buzzer), enabled(current.buzzer)))
    def connection_status(snapshot):
        return {port.number: (antenna_label(snapshot.series, port.number, port.external),
                              PORT_STATES[port.status] if port.configured else "構成未登録")
                for port in snapshot.ports if port.number in selected}

    before_ports = connection_status(previous)
    after_ports = connection_status(current)
    for number in sorted(selected):
        name = antenna_label(current.series, number)
        old_label, old_state = before_ports.get(number, (name, "未取得"))
        new_label, new_state = after_ports.get(number, (old_label, "未取得"))
        if (old_label, old_state) != (new_label, new_state):
            changes.append((f"アンテナ接続状態 / {new_label}", old_state, new_state))
    for bank, (old, new) in enumerate(zip(previous.banks, current.banks)):
        before, after = dict(old.rows), dict(new.rows)
        for key in dict.fromkeys((*before, *after)):
            if key not in (CURRENT_CHANNEL, CURRENT_ROUTE) and before.get(key) != after.get(key):
                changes.append((f"{BANK_LABELS[bank]} / {key}",
                                before.get(key, "未取得"), after.get(key, "未取得")))
    return tuple(changes)


def power_conflict(requested, readings):
    if requested is not None and any(active and value * 10 != requested for active, value in readings.values()):
        return "個別送信出力が優先され、指定した共通設定では運転できません（7.4.15・7.4.31項）。"
    return None


def power_sources(common, individual):
    """Each port uses either the common RAM value or the enabled individual value."""
    return {number: (value * 10, "個別設定") if active else (common, "共通設定")
            for number, (active, value) in individual.items()}


def display_bank(series, bank, settings, current_channel, inventory, masks,
                 antenna, *, external, individual):
    common, send, rest, wait = (int.from_bytes(settings[1, bank][i:i + 2], "little")
                                for i in range(0, 8, 2))
    frequency = settings[2, bank]
    allowed = [ch for bit, ch in enumerate(CHANNELS)
               if int.from_bytes(frequency[2:5], "little") & (1 << bit)]
    rf, rssi, retries = settings[4, bank]
    rows = [
        ("RF送信出力レベル（共通設定）", dbm(common)),
        ("キャリア送信時間", f"{send} ms"),
        ("キャリア休止時間", f"{rest} ms"),
        ("キャリアセンス待ち時間", f"{wait} ms"),
        ("周波数の開始チャンネル番号", str(frequency[0])),
        (CURRENT_CHANNEL, str(current_channel)),
        ("使用チャンネル", "、".join(map(str, allowed)) or "なし"),
        ("周波数のスキャンモード", SCAN_MODES[(rf >> 2) & 3]),
        ("RSSIフィルタ / RSSI値", f"{enabled(rf & 2)} / {int.from_bytes(bytes((rssi,)), 'little', signed=True)} dBm"),
        ("InventoryのTarget A/B自動切替", enabled(rf & 0x10)),
        ("インベントリ処理 / リードライト処理のリトライ回数", f"{retries & 15} / {retries >> 4}"),
    ]
    if series in MODELS_8CH:
        number, (flags, counts) = antenna
        rows += [
            (CURRENT_ROUTE if bank == 0 else "使用アンテナ番号（設定値）", antenna_label(series, number, number // 32 in external)),
            ("アンテナ自動切替", "使用する" if flags & 1 else "使用しない"),
            ("外部アンテナID出力", "使用する" if flags & 2 else "使用しない"),
            ("外部接続アンテナ数（ANT1～8）", " / ".join(map(str, counts))),
        ]
    else:
        flags, ports, *_ = antenna
        rows += [
            ("アンテナ切替方式 / アンテナID出力", f"{'制御する' if flags & 1 else '制御しない'} / {enabled(flags & 0x80)}"),
            ("使用するアンテナ", "、".join(f"ANT{n}" for n in range(4) if ports & (1 << n)) or "なし"),
        ]
    if bank == 0:
        state = "コマンドモードでは適用外"
    elif individual:
        state = enabled(next(iter(individual.values()))[0])
    else:
        state = "読取り対象なし、またはROM 2.100未満"
    rows += [(INDIVIDUAL_POWER, state)]
    if bank == 1:
        for number, (value, source) in power_sources(common, individual).items():
            label = antenna_label(series, number, number // 32 in external)
            rows.append((f"{label}の個別送信出力", f"個別 {individual[number][1]} dBm / 適用 {dbm(value)}（{source}）"))
    rows += [*inventory, ("Select マスク条件", masks[0])]
    rows += [(f"拡張Select マスク条件 {i + 2}", mask) for i, mask in enumerate(masks[1:])]
    return BankSettings(common, tuple(rows))
