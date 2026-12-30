"""Bounded reading, unchanged protocol decoding, and verified cleanup."""
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from itertools import cycle
from time import monotonic, monotonic_ns

from common.response_parser import ResponseParser
from journal import Journal
from protocol import (CHANNELS, EPC_SETTINGS, GROUP_LENGTHS, INVENTORY, MODE,
                      MODELS_8CH, OFF, OUTPUT, ROM, Port, antenna_label, antenna_payload,
                      antenna_slots, antenna_value, check_port, command_mode, epc_flags, frame, model,
                      mode_command, port_status, power_fields, power_setting, query, ram_body, reading_method_error,
                      route_query, route_value,
                      route_write, select_ports, switch_plan, switch_query, switch_value, switch_write,
                      validate_request)
from response_management import EventReceiver, Kind
from settings import (CurrentSettings, display_bank, inventory_rows, power_sources,
                      read_expanded_select, read_inventory, read_select, select_masks, setting_changes,
                      power_conflict)

COMMAND_POLL_BUDGET = 7


class ReadingNotPerformed(RuntimeError):
    """The requested reading never began and the normal cleanup must still run."""


class SettingsChanged(ReadingNotPerformed):
    def __init__(self, current, changes):
        super().__init__("設定が変わりました。現在値を確認してから読取り開始を押してください。")
        self.current, self.changes = current, changes


def receive_time():
    return monotonic_ns(), datetime.now(timezone.utc)


def duration_bounds(continuous):
    return (1, 7200) if continuous else (COMMAND_POLL_BUDGET, 18000)


def validate_duration(duration, continuous):
    minimum, maximum = duration_bounds(continuous)
    if type(duration) is not int or not minimum <= duration <= maximum:
        raise ValueError(f"運転時間は{minimum}～{maximum}秒です。")


def validate_options(interval, power):
    if type(interval) is not int or not 5 <= interval <= 18000:
        raise ValueError("UHF_Inventory 発行間隔は5～18000秒です。")
    if power is None:
        return None
    try:
        value = Decimal(str(power))
        if value.is_finite() and 10 <= value <= 24:
            rounded = value.quantize(Decimal("0.1"))
            if value == rounded:
                return int(rounded * 10)
    except InvalidOperation:
        pass
    raise ValueError("送信出力（共通設定）は10.0～24.0 dBm、0.1 dBm単位です（7.4.21項）。")


class Session:
    def __init__(self, wire, journal, cancel, *, clock=monotonic, stamp=receive_time, eight_channel=None):
        self.wire, self.journal, self.cancel, self.clock = wire, journal, cancel, clock
        self.stamp = stamp
        self.receiver = EventReceiver()
        self.cleanup = False
        self.storage_error = None
        self.continuous_pending = False
        self.dirty = False
        self.ready = False
        self.original = {}
        self.series = "USM02"
        self.rom = None
        self.eight_channel = eight_channel
        self.original_route = self.original_switch = None
        self.route_dirty = self.switch_dirty = self.power_dirty = False
        self.switching = False
        self.flags = 0
        self.buzzer = None
        self.identifies_antenna = True
        self.individual_power_available = False
        self.issued = 0
        self.completed = 0

    def save(self, action, *args, **kwargs):
        try:
            action(*args, **kwargs)
        except OSError as exc:
            self.storage_error = self.storage_error or exc
            if not self.cleanup:
                raise

    def log(self, event, **info):
        self.save(self.journal.log, event, **info)

    def write(self, request):
        validate_request(request, rom=self.rom)
        if not self.cleanup:
            self.journal.guard()
        self.save(self.journal.attempt, request)
        if self.wire.write(request) != len(request):
            raise RuntimeError("部分送信。再送は行いません")

    def read(self, *, timed=False):
        if not self.cleanup:
            self.journal.guard()
        data = self.wire.read()
        stamp = self.stamp() if timed and data else None
        self.save(self.journal.read, data)
        return data, stamp

    def events(self):
        data, _ = self.read()
        return self.receiver.feed(data, int(self.clock() * 1000))

    def timed_events(self):
        data, stamp = self.read(timed=True)
        return self.receiver.feed(data, int(self.clock() * 1000)), stamp

    def quiet(self, seconds=.15):
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            if self.events():
                raise RuntimeError("要求外の応答または受信残留")
        if self.receiver.buffered_bytes:
            raise RuntimeError("未完了の受信フレーム")

    def exchange(self, request, *, empty=False):
        self.quiet(.03)
        self.write(request)
        deadline = self.clock() + 3
        while self.clock() < deadline:
            events = self.events()
            if not events:
                continue
            wanted = Kind.EMPTY_ACK if empty else Kind.ACK_CANDIDATE
            if (self.clock() >= deadline or len(events) != 1 or events[0].kind is not wanted
                    or events[0].address != 0 or self.receiver.buffered_bytes):
                raise RuntimeError("ACK期限・形式・帰属不一致")
            self.quiet(.5 if request == OFF else .15)
            return events[0].raw
        raise TimeoutError("ACK期限超過")

    def mode(self):
        value = command_mode(self.exchange(MODE))
        self.log("MODE_READBACK", reserved=value.raw[8:13].hex())
        if self.buzzer is None:
            self.buzzer = value.buzzer_on
        elif value.buzzer_on != self.buzzer:
            raise RuntimeError("ブザー設定の復元を確認できません（7.4.1項）")
        return value

    def off(self):
        payload = self.exchange(OFF)[4:-3]
        if len(payload) != 2 or payload[0] != 0x9e:
            raise RuntimeError("出力停止応答不一致")

    def snapshot(self):
        return {(group, bank): self.read_setting(group, bank)
                for group in GROUP_LENGTHS if group != 0 or self.series not in MODELS_8CH
                for bank in (0, 1)}

    def read_setting(self, group, bank):
        return self.setting_reply(group, bank)[0]

    def setting_reply(self, group, bank):
        reply = self.exchange(query(group, bank))[4:-3]
        self.log("RAM_READBACK", group=group, bank=bank, payload=reply.hex())
        return ram_body(reply, group, bank, rom=self.rom), reply[3:]

    def inspect(self, expected_rom, *, for_operation=True, selected=None):
        self.quiet(.4)
        found = model(self.exchange(ROM))
        if found.raw != expected_rom:
            raise RuntimeError("登録ROMと一致しません")
        self.mode()
        self.series = found.series
        self.rom = found
        self.individual_power_available = int(found.raw[:4]) >= 2100
        slots = antenna_slots(self.series, self.eight_channel)
        is_eight = self.series in MODELS_8CH
        topology = self.eight_channel if is_eight else None
        if for_operation and (not is_eight or topology is not None):
            self.ready = True
            self.off()
        targets = None if selected is None else set(selected)
        result = []
        for number, addresses in enumerate(slots):
            if self.cancel.is_set():
                break
            routes = addresses or (number * 32,)
            if targets is not None:
                routes = tuple(address for address in routes if address in targets)
                if not routes:
                    continue
            reply = self.exchange(check_port(number))[4:-3]
            status = port_status(reply, number).status
            self.log("ANTENNA_CONNECTION_READBACK", socket=number, status=status,
                     scope="all" if targets is None else "selected",
                     utc=datetime.now(timezone.utc).isoformat(), payload=reply.hex())
            configured = bool(addresses) and (not is_eight or topology is not None)
            external = bool(configured and topology is not None and topology["external_counts"][number] is not None)
            confirmed = topology["confirmed_external"] if external else ()
            for address in routes:
                allowed = status if status != 0 or not external or address in confirmed else None
                result.append(Port(address, allowed, external, configured))
        return self.series, tuple(result)

    def connection_settings(self, rom):
        current, _, _ = self.read_current_settings(rom)
        return current

    def read_current_settings(self, rom, *, selected=None, previous=None):
        series, ports = self.inspect(rom, for_operation=False, selected=selected)
        if previous is not None:
            # Non-selected rows keep their most recent connection-check values.
            ports = tuple(sorted((*ports, *(port for port in previous.ports if port.number not in selected)),
                                 key=lambda port: port.number))
        if self.cancel.is_set():
            raise ReadingNotPerformed("接続確認を中止しました。")
        individual = self.read_individual_power(port.number for port in ports
                                                if port.selectable or not port.external
                                                or (previous is not None and port.number in previous.individual))
        external = {port.number // 32 for port in ports if port.external}
        banks = []
        settings, antennas = {}, {}
        eight = series in MODELS_8CH
        for bank in (0, 1):
            if self.cancel.is_set():
                raise ReadingNotPerformed("接続確認を中止しました。")
            for group in (1, 2, 4):
                settings[group, bank], original = self.setting_reply(group, bank)
                if group == 2:
                    current_channel = original[1]
            if eight:
                route = route_value(self.exchange(route_query(bank))[4:-3], bank, series)
                antenna = (route, self.read_switch(bank))
            else:
                settings[0, bank] = antenna = self.read_setting(0, bank)
            antennas[bank] = antenna
            inventory_reply = self.exchange(read_inventory(bank))[4:-3]
            first_mask = self.exchange(read_select(bank))[4:-3]
            expanded_masks = self.exchange(read_expanded_select(bank))[4:-3]
            self.log("SELECT_SETTINGS_READBACK", bank=bank, inventory=inventory_reply.hex(),
                     select=first_mask.hex(), expanded=expanded_masks.hex())
            inventory = inventory_rows(inventory_reply, bank)
            masks = select_masks(first_mask, expanded_masks, bank)
            banks.append(display_bank(series, bank, settings, current_channel, inventory,
                                      masks, antenna, external=external, individual=individual))
        if self.cancel.is_set():
            raise ReadingNotPerformed("接続確認を中止しました。")
        current = CurrentSettings(self.rom.raw, series, self.buzzer, ports, tuple(banks), individual,
                                  tuple(selected or ()))
        return current, settings, antennas

    def read_individual_power(self, numbers):
        if not self.individual_power_available:
            return {}
        numbers = tuple(numbers)
        if not numbers:
            return {}
        if self.series not in MODELS_8CH:
            reply = self.exchange(OUTPUT)[4:-3]
            self.log("INDIVIDUAL_POWER_READBACK", payload=reply.hex())
            if (len(reply) != 9 or reply[0] != 0x4a or reply[2:4] != b"\0\x04"
                    or any(value not in range(10, 25) for value in reply[5:])):
                raise RuntimeError("アンテナ個別送信出力設定の形式・帰属不一致（7.4.15項）")
            return {number: (bool(reply[1] & 1), reply[5 + number]) for number in numbers}
        readings = {}
        for number in numbers:
            if self.cancel.is_set():
                raise ReadingNotPerformed("アンテナ個別送信出力設定の確認中に停止しました。")
            reply = self.exchange(frame(0x55, bytes((0x4a, 0, number, 1, 0))))[4:-3]
            self.log("INDIVIDUAL_POWER_READBACK", payload=reply.hex())
            readings[number] = power_setting(reply, number)
        if len({active for active, _ in readings.values()}) != 1:
            raise RuntimeError("アンテナ個別送信出力設定の有効状態が不一致（7.4.15項）")
        return readings

    def select_antenna(self, bank, value):
        if self.read_setting(0, bank) == value:
            return
        data = antenna_payload(bank, value)
        self.dirty = True
        ack = self.exchange(frame(0x55, data))[4:-3]
        self.log("ANTENNA_WRITE_ACK", bank=bank, payload=ack.hex())
        if ram_body(ack, 0, bank, detail=0x33) != data[3:] or self.read_setting(0, bank) != data[3:]:
            raise RuntimeError("アンテナ設定の書込み応答または読戻し不一致")

    def select_route(self, bank, number):
        if bank != 1:
            raise ValueError(reading_method_error(self.series, False))
        if route_value(self.exchange(route_query(bank))[4:-3], bank, self.series) == number:
            return
        self.route_dirty = True
        ack = self.exchange(route_write(bank, number))[4:-3]
        if (route_value(ack, bank, self.series, write_ack=True) != number
                or route_value(self.exchange(route_query(bank))[4:-3], bank, self.series) != number):
            raise RuntimeError("8CH使用アンテナ番号の書込み応答または読戻し不一致")

    def set_switch(self, bank, value):
        if self.read_switch(bank) == value:
            return
        self.switch_dirty = True
        ack = self.exchange(switch_write(bank, value))[4:-3]
        self.log("EXTERNAL_SWITCH_ACK", payload=ack.hex())
        if switch_value(ack, bank, self.series, 0x37) != value or self.read_switch(bank) != value:
            raise RuntimeError("8CH外部アンテナ切替設定の書込み応答または読戻し不一致")

    def read_switch(self, bank):
        reply = self.exchange(switch_query(bank))[4:-3]
        self.log("EXTERNAL_SWITCH_READBACK", payload=reply.hex())
        return switch_value(reply, bank, self.series)

    def set_power(self, bank, value):
        power_fields(value, self.rom)
        self.power_dirty = True
        payload = bytes((0x33, 1, bank)) + value
        if self.exchange(frame(0x55, payload))[4:-3] != payload or self.read_setting(1, bank) != value:
            raise RuntimeError("送信出力（共通設定）の書込み応答または読戻し不一致")

    def label(self, address):
        external = self.series == "USM06" and self.eight_channel is not None and (
            self.eight_channel["external_counts"][address // 32] is not None)
        return antenna_label(self.series, address, external)

    def row(self, event, received, ports, record):
        stamp_ns, utc = received
        data = dict(antenna=self.label(ports[0]) if len(ports) == 1 else "",
                    raw_hex=event.raw.hex(), utc=utc)
        if event.kind is Kind.TAG and self.tag_matches(event.address, ports):
            number = event.address if self.identifies_antenna else ports[0]
            data["antenna"] = self.label(number)
            if record.observe(event.tag.uii, number, stamp_ns):
                self.save(self.journal.row, event="TAG", epc=event.tag.uii, pc=event.tag.pc,
                          rssi_dbm=event.tag.rssi_dbm, **data)
        elif (event.kind is Kind.ANTENNA_CYCLE and self.continuous_pending and self.switching
              and self.flags & 0x04 and event.address == 0 and event.data == b"\x10\x01"):
            self.save(self.journal.row, event="ANTENNA_CYCLE", **data)
            self.log("ANTENNA_CYCLE", raw=event.raw.hex())
        elif (event.kind in (Kind.INVENTORY_END, Kind.CARRIER) and event.address == 0
              and event.detail == 0x10 and event.channel in CHANNELS):
            if self.continuous_pending:
                if event.kind is Kind.INVENTORY_END and (not self.flags & 0x02 or event.data[1] != 0):
                    raise RuntimeError("読取りサイクル終了通知の設定または固定値不一致")
                if event.kind is Kind.CARRIER and not self.flags & 0x08:
                    raise RuntimeError("キャリア検知通知の設定不一致")
            self.save(self.journal.row, event="CYCLE" if event.kind is Kind.INVENTORY_END else "CARRIER",
                      channel=event.channel, tag_count=event.tag_count, **data)
        else:
            raise RuntimeError("タグ応答の帰属・応答種別・チャンネル不一致")

    def tag_matches(self, address, ports):
        return address in ports if self.identifies_antenna else len(ports) == 1 and address == 0

    def poll(self, port, record, publish):
        self.quiet(.03)
        self.write(INVENTORY)
        self.issued += 1
        self.log("UHF_Inventory", antenna=port, issued=self.issued)
        publish()
        deadline = self.clock() + 6
        tags = deque()
        ports = (port,)
        try:
            while self.clock() < deadline:
                events, received = self.timed_events()
                for index, event in enumerate(events):
                    if event.kind is Kind.TAG and self.tag_matches(event.address, ports) and len(tags) < 4096:
                        tags.append((event, received))
                    elif (event.kind is Kind.INVENTORY_END and event.address == 0 and event.detail == 0x10
                          and event.tag_count == len(tags) and event.channel in CHANNELS
                          and index == len(events) - 1 and not self.receiver.buffered_bytes):
                        self.quiet(.5)
                        while tags:
                            tag, tag_received = tags.popleft()
                            self.row(tag, tag_received, ports, record)
                        self.row(event, received, ports, record)
                        self.completed += 1
                        return
                    elif event.kind is Kind.CARRIER and event.address == 0 and event.detail == 0x10:
                        self.row(event, received, ports, record)
                    else:
                        raise RuntimeError("UHF_Inventoryの応答・完了・アンテナ帰属不一致")
            raise TimeoutError("UHF_Inventory完了応答なし")
        finally:
            if tags:
                record.mark_undecided(len(tags))

    def stream(self, ports, cutoff, record, publish):
        self.continuous_pending = True
        self.write(mode_command(0x65, self.buzzer))
        deadline = min(cutoff, self.clock() + 2.5)
        entered = False
        while not self.cancel.is_set() and self.clock() < cutoff:
            if not entered and self.clock() >= deadline:
                break
            self.journal.guard()
            events, received = self.timed_events()
            for event in events:
                if not entered and event.kind is Kind.EMPTY_ACK and event.address == 0:
                    if self.clock() >= deadline:
                        raise TimeoutError("モード切替ACK期限超過・開始未確認")
                    entered = True
                    self.log("CONTINUOUS_START_CONFIRMED")
                else:
                    self.row(event, received, ports, record)
                    if event.kind is Kind.TAG:
                        publish()
        if not entered:
            raise TimeoutError("モード切替ACK未確認・読取り開始未確認")

    def stop_stream(self, ports, record):
        parser = self.receiver.take_stop_parser() or ResponseParser()
        inherited = bool(parser.buffered_bytes)
        self.write(mode_command(0, self.buzzer))
        deadline = self.clock() + 3
        invalid = False
        while self.clock() < deadline:
            data, received = self.read(timed=True)
            batch = parser.append(data, int(self.clock() * 1000))
            invalid |= bool(batch.diagnostics)
            for index, raw in enumerate(batch.frames):
                if raw == frame(0x30):
                    if (self.clock() >= deadline or inherited or index != len(batch.frames) - 1
                            or batch.buffered_bytes):
                        raise RuntimeError("停止ACKの受信境界を確認できません")
                    self.receiver = EventReceiver()
                    self.quiet(.5)
                    return not invalid
                inherited = False
                try:
                    for event in EventReceiver().feed(raw, int(self.clock() * 1000)):
                        self.row(event, received, ports, record)
                except (ValueError, RuntimeError):
                    invalid = True
            inherited = inherited and bool(batch.buffered_bytes)
        raise TimeoutError("停止ACK未確認")

    def run(self, rom, selected, continuous, duration, record, publish, *,
            interval=5, power=None, publish_power=None, confirmed_settings=None):
        validate_duration(duration, continuous)
        requested_power = validate_options(interval, power)
        bank = int(continuous)
        ports = ()
        error = None
        try:
            if confirmed_settings is None:
                series, states = self.inspect(rom, for_operation=False, selected=selected)
                if reason := reading_method_error(series, continuous):
                    raise ValueError(reason)
                if self.cancel.is_set():
                    raise ReadingNotPerformed("読取り未実施。開始前に停止しました。")
                ports = select_ports(series, states, selected, continuous)
                self.original = self.snapshot()
                eight = series in MODELS_8CH
                if eight:
                    self.original_route = route_value(self.exchange(route_query(bank))[4:-3], bank, series)
                    self.original_switch = self.read_switch(bank)
                individual = None
            else:
                if reason := reading_method_error(confirmed_settings.series, continuous):
                    raise ValueError(reason)
                now, settings, antennas = self.read_current_settings(
                    rom, selected=selected, previous=confirmed_settings)
                if reason := reading_method_error(now.series, continuous):
                    raise ValueError(reason)
                changes = setting_changes(confirmed_settings, now, selected)
                if changes:
                    self.log("SETTINGS_CHANGED", items=[item for item, _, _ in changes])
                    raise SettingsChanged(now, changes)
                ports = select_ports(now.series, now.ports, selected, continuous)
                self.original = settings
                eight = now.series in MODELS_8CH
                if eight:
                    self.original_route, self.original_switch = antennas[bank]
                individual = {number: now.individual[number] for number in ports if number in now.individual}
            self.ready = True
            self.off()
            self.identifies_antenna = bool(self.original_switch[0] & 2 if eight else self.original[0, bank][0] & 0x80)
            power_value = self.original[1, bank]
            if requested_power is not None:
                power_value = requested_power.to_bytes(2, "little") + power_value[2:]
            if continuous:
                self.switching = len(ports) > 1
                if self.switching and not self.identifies_antenna:
                    raise ValueError("複数アンテナの連続読取りにはアンテナIDが必要です。設定変更前に管理者へ確認してください（5.2・7.4.20・7.4.26項）")
                if eight:
                    flags, counts = self.original_switch
                    if self.switching:
                        _, counts = switch_plan(ports)
                    desired = ((flags & 2) | int(self.switching), counts)
                else:
                    antenna = antenna_value(*ports, original=self.original[0, bank], continuous=True)
                    self.switching = bool(antenna[0] & 1)
                flags = self.exchange(EPC_SETTINGS)[4:-3]
                self.flags = epc_flags(flags)
                self.log("EPC_SETTINGS_READBACK", payload=flags.hex(), defined=self.flags)
                readings = self.read_individual_power(ports) if individual is None else individual
                if reason := power_conflict(requested_power, readings):
                    raise ValueError(reason)
                if power_value != self.original[1, bank]:
                    self.set_power(bank, power_value)
                if eight:
                    self.set_switch(bank, desired)
                    self.select_route(bank, ports[0])
                else:
                    self.select_antenna(bank, antenna)
                if self.cancel.is_set():
                    raise ReadingNotPerformed("読取り未実施。開始前に停止しました。")
                if publish_power is not None:
                    common = int.from_bytes(power_value[:2], "little")
                    publish_power(common, power_sources(common, readings))
                self.stream(ports, self.clock() + duration, record, publish)
            else:
                if power_value != self.original[1, bank]:
                    self.set_power(bank, power_value)
                cutoff = None
                for port in cycle(ports):
                    if self.cancel.is_set() or (cutoff is not None and self.clock() + COMMAND_POLL_BUDGET > cutoff):
                        break
                    self.off()
                    self.select_antenna(bank, antenna_value(port, original=self.original[0, bank]))
                    if self.read_setting(1, bank) != power_value:
                        raise RuntimeError("発行直前の送信出力（共通設定）不一致")
                    started = self.clock()
                    if self.cancel.is_set():
                        break
                    if cutoff is None:
                        cutoff = started + duration
                    elif started + COMMAND_POLL_BUDGET > cutoff:
                        break
                    if not self.completed and publish_power is not None:
                        publish_power(int.from_bytes(power_value[:2], "little"), {})
                    self.poll(port, record, publish)
                    publish()
                    while self.clock() < min(cutoff, started + interval) and not self.cancel.is_set():
                        self.quiet(.04)
                if not self.completed:
                    raise ReadingNotPerformed("読取り未実施。UHF_Inventoryの正常完了が0回です。")
        except Exception as exc:
            error = exc
        finally:
            self.cleanup = True
            self.journal.cleanup = True
            try:
                self.journal.reserve.close()
            except Exception as exc:
                self.storage_error = OSError(f"終了予約ファイルの解放失敗: {exc}")
                self.log("STORAGE_FAULT", stage="stop_reserve_close", reason=str(self.storage_error))
            try:
                if self.ready:
                    if self.continuous_pending and ports:
                        if not self.stop_stream(ports, record):
                            error = error or RuntimeError("停止移行中の応答異常")
                        self.mode()
                        self.off()
                    else:
                        self.receiver = EventReceiver()
                        self.off()
                        self.mode()
                    if self.dirty:
                        self.select_antenna(bank, self.original[0, bank])
                    if self.switch_dirty:
                        self.set_switch(bank, self.original_switch)
                    if self.route_dirty:
                        self.select_route(bank, self.original_route)
                    if self.power_dirty:
                        self.set_power(bank, self.original[1, bank])
                    if self.original_route is not None:
                        route = route_value(self.exchange(route_query(1))[4:-3], 1, self.series)
                        if route != self.original_route or self.read_switch(1) != self.original_switch:
                            raise RuntimeError("自動読み取りモード用RAMの使用アンテナ番号・切替設定の復元不一致")
                    if self.original and self.snapshot() != self.original:
                        raise RuntimeError("終了時のRAM読戻し不一致")
                    self.log("STOP_CONFIRMED", physical_rf="UNKNOWN")
            except Exception as cleanup_error:
                error = cleanup_error if error is None else RuntimeError(f"{error} / 終了確認: {cleanup_error}")
            stats = record.snapshot()
            self.log("READING_TOTALS", issued=self.issued, completed=self.completed,
                     **{key: stats[key] for key in ("total", "accepted", "suppressed", "undecided")})
            if self.storage_error:
                error = self.storage_error if error is None else OSError(f"{error} / {self.storage_error}")
            if error is not None:
                self.log("READING_NOT_PERFORMED" if isinstance(error, ReadingNotPerformed) else "HOLD",
                         reason=str(error))
            try:
                self.journal.finish(expected=record.snapshot()["accepted"] if error is None else None)
            except OSError as exc:
                error = exc if error is None else OSError(f"{error} / 保存: {exc}")
            if error is not None:
                raise error
