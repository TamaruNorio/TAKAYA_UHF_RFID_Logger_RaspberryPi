"""Commands, routing and single-response validation for the sample."""
from dataclasses import dataclass

from device_metadata import decode_rom_record
from mode_readback import decode_mode_readback

MODELS = {"USM02": ("UTR-SUN02-4CH", 4), "USM06": ("UTR-SUN02V-8CH", 8),
          "USM08": ("UTR-SUN02-8CH", 8)}
MODELS_8CH = ("USM06", "USM08")
PORT_STATES = {None: "未確認", 0: "アンテナの接続OK", 1: "アンテナの接続エラー",
               2: "アンテナがパラメータ異常"}
CHANNELS = (5, 11, 17, *range(23, 38))
GROUP_LENGTHS = {0: 5, 1: 8, 2: 9, 4: 3}
# Masks for fields explicitly described as normally zero, not fixed zero.
RAM_RESERVED = {0: bytes.fromhex("7C F0 FF FF FF"), 2: bytes.fromhex("00 00 00 00 00 FF FF FF FF"),
                4: bytes.fromhex("E1 00 00")}


def frame(command, data=b"", *, address=0):
    body = bytes((2, address, command, len(data))) + data + b"\x03"
    return body + bytes((sum(body) & 255, 13))


ROM = frame(0x4F, b"\x90")
MODE = frame(0x4F, b"\0")
OFF = frame(0x4E, b"\x9e\0")
ENTER = frame(0x4E, b"\0\x65" + bytes(5))
RESTORE = frame(0x4E, bytes(7))
INVENTORY = frame(0x55, b"\x10")
EPC_SETTINGS = frame(0x55, b"\x43\x05\x01")
OUTPUT = frame(0x55, b"\x4a\x00\x00\x04\x00")


def model(reply):
    rom = decode_rom_record(reply)
    if rom.address_raw != 0 or rom.series not in MODELS:
        raise ValueError("対象外のリーダライタ")
    return rom


@dataclass(frozen=True)
class Port:
    number: int
    status: int | None
    external: bool = False
    configured: bool = True

    @property
    def selectable(self):
        return self.configured and self.status == 0


def select_ports(series, ports, selection, continuous):
    limit = 256 if series in MODELS_8CH else 4
    by_number = {port.number: port for port in ports}
    if (not selection or len(selection) != len(set(selection))
            or any(type(n) is not int or not 0 <= n < limit
                   or n not in by_number or not by_number[n].selectable for n in selection)):
        raise ValueError("正常確認済みのアンテナを選択してください。")
    return tuple(sorted(selection))


def check_port(number):
    return frame(0x55, bytes((0x44, number)))


def port_status(reply, number):
    if len(reply) != 3 or reply[:2] != bytes((0x44, number)) or reply[2] not in (0, 1, 2):
        raise ValueError("アンテナ接続確認の応答不一致")
    return Port(number, reply[2])


def command_mode(reply):
    value = decode_mode_readback(reply)
    if value.mode != 0:
        raise ValueError("コマンドモードを確認できません。UTRRWManagerで設定・動作を確認してください（7.4.1項）")
    return value


def mode_command(mode, buzzer_on):
    if mode not in (0x00, 0x65):
        raise ValueError("読取り・復帰以外のリーダライタ動作モードは指定できません")
    return frame(0x4e, bytes((0, mode, 0, 0x10 if buzzer_on else 0, 0, 0, 0)))


def query(group, bank):
    return frame(0x55, bytes((0x43, group, bank)))


def reading_method_error(series, continuous):
    if series in MODELS_8CH and not continuous:
        return "8CHのコマンドモードは使用できません。元の使用アンテナ番号を読戻せません（本文p.141）。"
    return None


def power_fields(body, rom):
    if len(body) != 8 or rom is None or rom.series not in MODELS:
        raise ValueError("出力設定の照合に対応機種・ROMが必要です（7.4.6・7.4.21項）")
    version = int(rom.raw[:4])
    if rom.series == "USM02" and 2052 < version < 2100:
        raise ValueError("このROMのキャリア送信時間の範囲は仕様書で確認できません（本文p.218）")
    send_minimum = 10 if rom.series == "USM02" and version <= 2052 else 1
    fields = (
        ("RF送信出力レベル（0.1 dBm）", 100, 240),
        ("キャリア送信時間（ms）", send_minimum, 4000),
        ("キャリア休止時間（ms）", 50, 4000),
        ("キャリアセンス待ち時間（ms）", 10, 4000),
    )
    for index, (name, low, high) in enumerate(fields):
        value = int.from_bytes(body[index * 2:index * 2 + 2], "little")
        if not low <= value <= high:
            raise ValueError(f"{name}の設定値 {value} が規定範囲 {low}～{high} 外です（本文p.167・217～220）")


def ram_body(reply, group, bank, *, detail=0x43, rom=None):
    """Return only comparable and restorable settings from a checked frame."""
    if len(reply) != GROUP_LENGTHS[group] + 3 or reply[:3] != bytes((detail, group, bank)):
        raise ValueError("RAM設定応答の形式・帰属不一致")
    body = bytearray(reply[3:])
    if group == 2:
        if body[0] not in CHANNELS or body[1] not in CHANNELS or body[4] & 0xfc:
            raise ValueError("周波数設定の定義値または0固定ビットを確認してください（7.4.7項）")
        body[1] = 0  # 現在のチャンネルは頻繁に変わるため設定値から除く。
    if group == 1:
        power_fields(body, rom)
    if group == 0 and (body[0] & 0x03) not in (0, 1):
        raise ValueError("アンテナ切替方式の未定義値")
    if group == 4 and (body[0] & 0x0c) == 0x0c:
        raise ValueError("周波数のスキャンモードの未定義値")
    for index, mask in enumerate(RAM_RESERVED.get(group, ())):
        body[index] &= ~mask
    return bytes(body)


def antenna_payload(bank, body):
    if len(body) != GROUP_LENGTHS[0]:
        raise ValueError("アンテナ設定の書込み長不一致")
    return bytes((0x33, 0, bank)) + bytes(
        octet & ~mask for octet, mask in zip(body, RAM_RESERVED[0])
    )


def antenna_value(*numbers, original=None, continuous=False):
    if original is None:  # Also used by the synthetic example to construct its initial setting.
        return bytes((0x80 | int(len(numbers) > 1), sum(1 << n for n in numbers), 0, 0, 0))
    enabled = tuple(n for n in range(4) if original[1] & (1 << n))
    effective = enabled if continuous and original[0] & 1 else enabled[:1]
    if numbers == effective:
        return original
    flags = original[0] | int(continuous and len(numbers) > 1)
    return bytes((flags, sum(1 << n for n in numbers), 0, 0, 0))


def epc_flags(reply):
    if len(reply) != 4 or reply[:3] != b"\x43\x05\x01":
        raise ValueError("EPC(UII)関連パラメータの応答形式・帰属不一致")
    return reply[3] & 0x0f


def antenna_slots(series, profile):
    """List declared return addresses per physical socket. None means direct."""
    if series not in MODELS_8CH:
        return tuple((n,) for n in range(4))
    if profile is None:
        return tuple((n * 32,) for n in range(8))
    if (not isinstance(profile, dict) or profile.keys() != {"external_counts", "confirmed_external"}
            or not isinstance(profile["external_counts"], list) or len(profile["external_counts"]) != 8
            or not isinstance(profile["confirmed_external"], list)):
        raise ValueError("8CHアンテナの登録形式不一致")
    result = []
    for socket, count in enumerate(profile["external_counts"]):
        if count is None:
            result.append((socket * 32,))
        elif type(count) is int and 0 <= count <= 32 and (series == "USM06" or count == 0):
            result.append(tuple(socket * 32 + index for index in range(count)))
        else:
            raise ValueError("機種と外部接続アンテナ数の不一致")
    external = {address for socket, slots in enumerate(result)
                if profile["external_counts"][socket] is not None for address in slots}
    confirmations = profile["confirmed_external"]
    if any(type(address) is not int or address not in external for address in confirmations):
        raise ValueError("外部アンテナの現物確認番号が登録範囲外です")
    return tuple(result)


def antenna_label(series, number, external=False):
    if series not in MODELS_8CH:
        return f"ANT{number}"
    socket, index = divmod(number, 32)
    label = f"ANT{socket + 1}"
    return f"{label} / 外部ANT{index + 1}" if external or index else label


def route_query(bank):
    return frame(0x55, bytes((0x48, bank)))


def route_write(bank, number):
    return frame(0x55, bytes((0x38, bank, *divmod(number, 32))))


def route_value(reply, bank, series, *, write_ack=False):
    # p.144: the ACK table shows 48h; its worked write example shows 38h.
    # Either write ACK must still be followed by a separate 48h readback.
    details = (0x38, 0x48) if write_ack else (0x48,)
    if (len(reply) != 4 or reply[0] not in details or reply[1] != bank or reply[2] > 7
            or reply[3] > 31 or (series == "USM08" and reply[3] != 0)):
        raise ValueError("8CH使用アンテナ番号の形式・帰属不一致")
    return reply[2] * 32 + reply[3]


def switch_query(bank):
    return frame(0x55, bytes((0x47, bank, 0)))


def switch_write(bank, value):
    flags, counts = value
    return frame(0x55, bytes((0x37, bank, 0, flags, *counts)))


def switch_value(reply, bank, series, detail=0x47):
    limit = 32 if series == "USM06" else 1
    if len(reply) != 12 or reply[:2] != bytes((detail, bank)) or any(n > limit for n in reply[4:]):
        raise ValueError("8CH外部アンテナ自動切替の形式・設定不一致")
    return reply[3] & 3, tuple(reply[4:])


def switch_plan(numbers):
    counts = []
    for socket in range(8):
        indices = sorted(n % 32 for n in numbers if n // 32 == socket)
        if indices and len(numbers) > 1 and indices != list(range(len(indices))):
            raise ValueError("外部アンテナの自動切替には各出力で先頭から連続した選択が必要です")
        counts.append(len(indices))
    return 2 | int(len(numbers) > 1), tuple(counts)


def power_setting(reply, number):
    if (len(reply) != 6 or reply[:1] != b"\x4a" or reply[2:4] != bytes((number, 1))
            or not 10 <= reply[5] <= 24):
        raise ValueError("アンテナ個別送信出力設定の形式・帰属不一致")
    return bool(reply[1] & 1), reply[5]


def validate_request(request, *, rom=None):
    """Allow only the read/stop commands and bounded RAM transitions used by the app."""
    if request == INVENTORY and rom is not None and rom.series in MODELS_8CH:
        raise ValueError(reading_method_error(rom.series, False))
    if request in (ROM, MODE, OFF, INVENTORY, EPC_SETTINGS, OUTPUT):
        return
    if not isinstance(request, bytes) or not 7 <= len(request) <= 262:
        raise ValueError("送信フレーム形式不正")
    command, data = request[2], request[4:-3]
    if request != frame(command, data):
        raise ValueError("送信フレーム形式不正")
    if command == 0x4e and request in (
        mode_command(0, True), mode_command(0, False),
        mode_command(0x65, True), mode_command(0x65, False),
    ):
        return
    if command == 0x55:
        detail = data[:1]
        if len(data) == 2 and detail in (b"\x40", b"\x41") and data[1] in (0, 1):
            return
        if len(data) == 3 and detail == b"\x42" and data[1] in (0, 1) and data[2] == 7:
            return
        if len(data) == 2 and data in (b"\x48\0", b"\x48\1"):
            return
        if len(data) == 2 and detail == b"\x44" and data[1] < 8:
            return
        if len(data) == 3 and detail == b"\x43" and data[1] in GROUP_LENGTHS and data[2] in (0, 1):
            return
        if len(data) == 3 and detail == b"\x47" and data[1] in (0, 1) and data[2] == 0:
            return
        if len(data) == 4 and detail == b"\x38" and data[1] == 1 and data[2] < 8 and data[3] < 32:
            return
        if len(data) == 5 and data[:2] == b"\x4a\0" and data[3:] == b"\x01\0":
            return
        if (len(data) == 12 and detail == b"\x37" and data[1] in (0, 1)
                and data[2] == 0 and data[3] <= 3 and all(n <= 32 for n in data[4:])):
            return
        if len(data) == 8 and data[:2] == b"\x33\0" and data[2] in (0, 1):
            if data == antenna_payload(data[2], ram_body(data, 0, data[2], detail=0x33)):
                return
        if len(data) == 11 and data[:2] == b"\x33\x01" and data[2] in (0, 1):
            ram_body(data, 1, data[2], detail=0x33, rom=rom)
            return
    raise ValueError("このサンプルの許可範囲外の送信です。FLASH・RFタグへの書込みは禁止です")
