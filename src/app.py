"""Tk entry point. Synthetic preview has no transport or filesystem side effects."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
import signal
from threading import Event, Thread
from time import monotonic
import tkinter as tk
from tkinter import messagebox, ttk
from uuid import uuid4

from equipment import guarded_connection
from protocol import MODELS, MODELS_8CH, PORT_STATES, Port, antenna_label, antenna_slots, frame, model, reading_method_error, select_ports
from recording import ALL, LABELS, PRESETS, Presentation
from session import (Journal, ReadingNotPerformed, Session, SettingsChanged,
                     validate_duration, validate_options)
from settings import BANK_LABELS, CurrentSettings, dbm, display_bank, enabled, inventory_rows, power_conflict, power_sources

COMMAND = "コマンドモード"
CONTINUOUS = "UHF 連続インベントリモード"
POWER_CHOICES = tuple(dbm(value) for value in range(100, 241))
TITLE = "TAKAYA UHF RFID Logger"


def preview_ports(series):
    count = MODELS[series][1]
    statuses = (0, 1, 2, None, 0, 1, 0, None)
    memory = model(frame(0x30, b"\x90" + ("0000" + series).encode()))
    ports = tuple(Port(group[0], state)
                  for group, state in zip(antenna_slots(series, None), statuses[:count]))
    return memory.series, ports


def preview_settings(series):
    _, ports = preview_ports(series)
    raw = "2100" + series
    individual = {port.number: (True, 17 + i % 4) for i, port in enumerate(ports)}
    masks = ("EPC（UII） / SL / Action 0 / 開始 32 / 8 bit / A5",
             *("EPC（UII） / SL / Action 1 / 開始 0 / 0 bit / なし",) * 7)
    banks = []
    for bank, common in enumerate((175, 205)):
        settings = {(1, bank): common.to_bytes(2, "little") + bytes.fromhex("64 00 32 00 c8 00"),
                    (2, bank): bytes((26 + bank, 0, 0xc0, 0x1f, 0)),
                    (4, bank): bytes((0x18 if bank else 0x14, 0xbf, 0))}
        antenna = (0, (2, (1, 0, 0, 0, 0, 0, 0, 0))) if series in MODELS_8CH else (0x80, 1)
        inventory = inventory_rows(bytes((0x41, bank, 0x1e | bank)) + bytes.fromhex("dc 81 02 00 00 00 00 02"), bank)
        banks.append(display_bank(series, bank, settings, 27, inventory, masks, antenna,
                                  external=set(), individual=individual))
    return CurrentSettings(raw, series, False, ports, tuple(banks), individual)


class App:
    def __init__(self, window, registration, output, preview=None):
        self.window, self.registration, self.output, self.preview = window, registration, output, preview
        self.series, self.ports = "", ()
        self.current = None
        self.requests = [0, 0]
        self.port_buttons = {}
        self.worker = None
        self.close_requested = False
        self.cancel = Event()
        self.messages = Queue()
        self.checks = {}
        window.title(TITLE)
        window.minsize(925, 600)
        body = ttk.Frame(window, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=TITLE, font=("TkDefaultFont", 18, "bold")).pack(anchor="w")
        self.status = tk.StringVar(value="動作確認を開始してください。")
        ttk.Label(body, textvariable=self.status, wraplength=812).pack(anchor="w", pady=(4, 8))
        self.device = tk.StringVar(value="リーダライタ未確認")
        ttk.Label(body, textvariable=self.device).pack(anchor="w")
        self.tabs = ttk.Notebook(body)
        self.tabs.pack(fill="both", expand=True, pady=(8, 0))
        operation = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(operation, text="読取り操作")
        self.settings_views = []
        self.settings_caption = tk.StringVar(value="接続確認時の現在値（参照専用）")
        for title in BANK_LABELS:
            page = ttk.Frame(self.tabs, padding=8)
            self.tabs.add(page, text=title)
            ttk.Label(page, textvariable=self.settings_caption).grid(row=0, column=0, sticky="w", pady=(0, 6))
            page.rowconfigure(1, weight=1)
            page.columnconfigure(0, weight=1)
            view = ttk.Treeview(page, columns=("item", "value"), show="headings", selectmode="none")
            view.heading("item", text="設定項目")
            view.heading("value", text="現在値")
            view.column("item", width=368, stretch=False)
            view.column("value", width=730, stretch=False)
            vertical = ttk.Scrollbar(page, orient="vertical", command=view.yview)
            horizontal = ttk.Scrollbar(page, orient="horizontal", command=view.xview)
            view.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
            view.grid(row=1, column=0, sticky="nsew")
            vertical.grid(row=1, column=1, sticky="ns")
            horizontal.grid(row=2, column=0, sticky="ew")
            self.settings_views.append(view)
        panel = ttk.LabelFrame(operation, text="アンテナ接続状態（接続確認時）", padding=6)
        self.port_panel = panel
        panel.pack(fill="x", pady=(0, 4))
        self.port_canvas = tk.Canvas(panel, height=88, highlightthickness=0)
        scrollbar = ttk.Scrollbar(panel, orient="vertical", command=self.port_canvas.yview)
        scrollbar.pack(side="right", fill="y")
        self.port_canvas.configure(yscrollcommand=scrollbar.set)
        self.port_canvas.pack(side="left", fill="x", expand=True)
        self.port_frame = ttk.Frame(self.port_canvas)
        self.port_canvas.create_window((0, 0), window=self.port_frame, anchor="nw")
        self.port_frame.bind("<Configure>", lambda event: self.port_canvas.configure(
            scrollregion=self.port_canvas.bbox("all")))
        options = ttk.Frame(operation)
        options.pack(anchor="w", pady=3)
        self.mode = tk.StringVar(value=COMMAND)
        self.record_mode = tk.StringVar(value="全件記録")
        self.duration = tk.StringVar(value="60")
        self.suppression = tk.StringVar(value="5")
        self.interval = tk.StringVar(value="5")
        self.power = tk.StringVar()
        for row, (label, var, values) in enumerate((
            ("読み取り方式", self.mode, (COMMAND, CONTINUOUS)),
            ("記録方式", self.record_mode, tuple(LABELS)),
            ("運転時間（秒）", self.duration, None),
            ("重複抑制時間（秒）", self.suppression, PRESETS),
            ("UHF_Inventory 発行間隔（秒）", self.interval, None),
        )):
            grid_row, pair = divmod(row, 2)
            column = pair * 2
            caption = ttk.Label(options, text=label)
            caption.grid(row=grid_row, column=column, sticky="w", pady=1, padx=(0, 8))
            widget = (ttk.Combobox(options, textvariable=var, values=values, state="normal" if var is self.suppression else "readonly", width=26)
                      if values else ttk.Entry(options, textvariable=var, width=12))
            widget.grid(row=grid_row, column=column + 1, sticky="w", padx=(0, 14))
            if var is self.mode:
                self.mode_control = widget
                widget.bind("<<ComboboxSelected>>", lambda event: self.update_power())
            elif var is self.record_mode:
                widget.bind("<<ComboboxSelected>>", lambda event: self.update_controls())
            elif var is self.suppression:
                self.suppression_controls = caption, widget
            elif var is self.interval:
                self.interval_controls = caption, widget
        ttk.Label(options, text="RF送信出力レベル（共通設定・運転時の指定）").grid(
            row=3, column=0, sticky="w", pady=1, padx=(0, 8))
        self.power_control = ttk.Combobox(options, textvariable=self.power, state="disabled", width=34)
        self.power_control.grid(row=3, column=1, sticky="w", columnspan=3)
        self.power_control.bind("<<ComboboxSelected>>", self.choose_power)
        self.forecast = tk.StringVar(value="適用見込み　接続確認後に表示")
        self.applied = tk.StringVar(value="運転前の照合　未実施")
        for value in (self.forecast, self.applied):
            ttk.Label(operation, textvariable=value, wraplength=790).pack(anchor="w", pady=2)
        buttons = ttk.Frame(operation)
        buttons.pack(anchor="w", pady=(5, 3))
        self.scan_button = ttk.Button(buttons, text="接続確認", command=self.scan)
        self.start_button = ttk.Button(buttons, text="読取り開始", command=self.start, state="disabled")
        self.stop_button = ttk.Button(buttons, text="停止", command=self.stop, state="disabled")
        for button in (self.scan_button, self.start_button, self.stop_button):
            button.pack(side="left", padx=(0, 8))
        self.summary = tk.StringVar(value="受信 0　記録 0　抑制 0　判定未完了 0")
        self.issued = tk.StringVar(value="UHF_Inventory 発行回数 0")
        ttk.Label(operation, textvariable=self.summary).pack(anchor="w", pady=(4, 1))
        self.issued_label = ttk.Label(operation, textvariable=self.issued)
        self.issued_label.pack(anchor="w")
        self.tags = ttk.Treeview(operation, columns=("antenna", "epc"), show="headings", height=3)
        for col, title, width in (("antenna", "アンテナ", 100), ("epc", "EPC（UII）", 470)):
            self.tags.heading(col, text=title)
            self.tags.column(col, width=width)
        self.tags.pack(fill="both", expand=True, pady=(8, 0))
        window.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_timer = window.after(100, self.check_messages)
        self.update_controls()
        if preview:
            self.scan()

    def set_ports(self, series, ports):
        self.series, self.ports = series, ports
        for widget in self.port_frame.winfo_children():
            widget.destroy()
        self.checks.clear()
        self.port_buttons.clear()
        base = {port.number: port for port in ports}
        for group in antenna_slots(series, None):
            if not any(address // 32 == group[0] // 32 for address in base) and series in MODELS_8CH:
                base[group[0]] = Port(group[0], None)
            elif series not in MODELS_8CH:
                base.setdefault(group[0], Port(group[0], None))
        columns = 2
        rows = (len(base) + columns - 1) // columns
        self.port_canvas.configure(height=8 + 29 * min(rows, 4))
        for i, (n, status) in enumerate(sorted(base.items())):
            variable = tk.BooleanVar(value=False)
            label = antenna_label(series, n, status.external)
            description = PORT_STATES[status.status]
            if not status.configured:
                description += "（構成未登録）"
            check = ttk.Checkbutton(self.port_frame, text=f"{label}  {description}",
                                    variable=variable, command=self.update_power)
            check.grid(row=i // columns, column=i % columns, padx=(0, 14), pady=2, sticky="w")
            if not status.selectable:
                check.state(["disabled"])
            self.checks[n] = variable
            self.port_buttons[n] = check
        self.update_power()
        self.port_canvas.yview_moveto(0)

    def show_settings(self, current):
        self.current = current
        self.settings_caption.set("運転前に再取得した値（参照専用）"
                                  if current and current.rechecked else "接続確認時の現在値（参照専用）")
        self.port_panel.configure(text="アンテナ接続状態（選択分を再確認済み・その他は前回値）"
                                  if current and current.rechecked else "アンテナ接続状態（接続確認時）")
        self.requests = [0, 0]
        self.applied.set("運転前の照合　未実施")
        for bank, view in enumerate(self.settings_views):
            view.delete(*view.get_children())
            if current is not None:
                for item, value in current.banks[bank].rows:
                    view.insert("", "end", values=(item, value))
            view.yview_moveto(0)
            view.xview_moveto(0)
        if current is None:
            self.device.set("リーダライタ未確認")
            if self.series:
                self.set_ports(self.series, ())
        else:
            version = current.rom[0] + "." + current.rom[1:4]
            prefix = "合成応答　" if self.preview else ""
            self.device.set(f"{prefix}{MODELS[current.series][0]}　ROM Ver.{version}　"
                            f"リーダライタ動作モード {COMMAND}　ブザー {enabled(current.buzzer)}")
            self.set_ports(current.series, current.ports)
        self.update_power()

    def choose_power(self, _event):
        bank = int(self.mode.get() == CONTINUOUS)
        self.requests[bank] = self.power_control.current()
        self.update_power()

    def update_controls(self):
        continuous = self.mode.get() == CONTINUOUS
        for controls, inactive in ((self.interval_controls, continuous),
                                   (self.suppression_controls, LABELS[self.record_mode.get()] == ALL)):
            for widget in controls:
                widget.state(["disabled" if inactive else "!disabled"])
        if continuous:
            self.issued_label.pack_forget()
        elif not self.issued_label.winfo_manager():
            self.issued_label.pack(anchor="w", before=self.tags)

    def update_power(self):
        self.update_controls()
        bank = int(self.mode.get() == CONTINUOUS)
        selected = tuple(n for n, flag in self.checks.items() if flag.get())
        reason = reading_method_error(self.series, bool(bank))
        if self.current is None:
            self.power_control.configure(state="disabled")
            self.power.set("")
            self.forecast.set("適用見込み　接続確認後に表示")
        else:
            current = self.current.banks[bank].common
            index = self.requests[bank]
            self.power_control.configure(values=(f"現在値を使用（接続時 {dbm(current)}）", *POWER_CHOICES),
                                         state="disabled" if self.worker else "readonly")
            self.power_control.current(index)
            common = 99 + index if index else current
            readings = {n: self.current.individual[n] for n in selected
                        if bank and n in self.current.individual}
            summary = self.power_summary(common, power_sources(common, readings))
            reason = reason or power_conflict(common if index else None, readings)
            if reason:
                summary += "。 " + reason
            self.forecast.set(f"適用見込み　{summary}")
        available = self.worker is None and self.current is not None and bool(selected) and reason is None
        self.start_button.configure(state="normal" if available else "disabled")

    def power_summary(self, common, sources):
        groups = {}
        for number, (value, source) in sources.items():
            if source == "個別設定":
                external = any(port.number == number and port.external for port in self.ports)
                groups.setdefault(value, []).append(antenna_label(self.series, number, external))
        labels = [f"共通 {dbm(common)}"]
        for value, antennas in groups.items():
            label = "、".join(antennas[:3])
            if len(antennas) > 3:
                label += f" ほか{len(antennas) - 3}本（RAM一覧を参照）"
            labels.append(f"{label} {dbm(value)}（個別設定優先）")
        return " / ".join(labels)

    def scan(self):
        if self.preview:
            self.show_settings(preview_settings(self.preview))
            self.status.set("合成応答を表示中。USB通信は行いません。")
            return
        if not messagebox.askokcancel(
            TITLE, "WindowsのUTRRWManagerで事前設定と動作確認が完了した登録機器で接続確認を行います。"
        ):
            return
        self.show_settings(None)
        self.launch(None)

    def start(self):
        try:
            selected = tuple(n for n, flag in self.checks.items() if flag.get())
            continuous = self.mode.get() == CONTINUOUS
            if reason := reading_method_error(self.series, continuous):
                raise ValueError(reason)
            select_ports(self.series, self.ports, selected, continuous)
            try:
                duration = int(self.duration.get())
                interval = 5 if continuous else int(self.interval.get())
                index = self.requests[int(continuous)]
                power = POWER_CHOICES[index - 1].split()[0] if index else None
            except ValueError as exc:
                raise ValueError("運転時間・発行間隔は整数で入力してください。") from exc
            validate_duration(duration, continuous)
            requested = validate_options(interval, power)
            if continuous and self.current:
                readings = {n: self.current.individual[n] for n in selected if n in self.current.individual}
                if reason := power_conflict(requested, readings):
                    raise ValueError(reason)
            record_mode = LABELS[self.record_mode.get()]
            record = Presentation(record_mode, "5" if record_mode == ALL else self.suppression.get())
            if self.preview:
                self.status.set("合成応答の選択を確認しました。USB通信は行いません。")
                return
            if not messagebox.askokcancel(TITLE, "WindowsのUTRRWManagerで事前設定と動作確認が完了した登録機器で読取りを開始します。"):
                return
            self.issued.set("UHF_Inventory 発行回数 0")
            self.applied.set("運転前の照合　確認中")
            self.launch((selected, continuous, duration, record, interval, power, self.current))
        except ValueError as exc:
            self.status.set(str(exc))

    def launch(self, plan):
        self.cancel.clear()
        self.scan_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status.set("動作中。停止後は終了確認が表示されるまでお待ちください。")
        self.worker = Thread(target=self.work, args=(plan,))
        self.mode_control.configure(state="disabled")
        for check in self.port_buttons.values():
            check.state(["disabled"])
        self.update_power()
        self.worker.start()

    def acquisition_folder(self):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return self.output / f"utr-{stamp}-{uuid4().hex[:8]}"

    def work(self, plan):
        try:
            with ExitStack() as stack:
                self.output.mkdir(mode=0o700, parents=True, exist_ok=True)
                folder = self.acquisition_folder()
                journal = Journal(folder, stack)
                not_performed = None
                changed = None
                with guarded_connection(self.registration) as (wire, rom):
                    session = Session(wire, journal, self.cancel, eight_channel=wire.registration.get("eight_channel"))
                    if plan is None:
                        snapshot = None
                        try:
                            snapshot = session.connection_settings(rom)
                        except ReadingNotPerformed as exc:
                            not_performed = str(exc)
                        finally:
                            journal.finish(expected=0 if snapshot is not None else None)
                    else:
                        selected, continuous, duration, record, interval, power, confirmed = plan
                        last = 0.0
                        def publish():
                            nonlocal last
                            now = monotonic()
                            if not continuous or now - last >= .2:
                                self.messages.put(("record", (record, session.issued)))
                                last = now
                        try:
                            session.run(rom, selected, continuous, duration, record, publish,
                                        interval=interval, power=power, confirmed_settings=confirmed,
                                        publish_power=lambda common, sources: self.messages.put(
                                            ("applied", (common, sources))))
                        except SettingsChanged as exc:
                            changed = exc
                        except ReadingNotPerformed as exc:
                            not_performed = str(exc)
                        finally:
                            self.messages.put(("record", (record, session.issued)))
                if changed is not None:
                    self.messages.put(("changed", (changed, folder.name)))
                    return
                if plan is None and snapshot is not None:
                    self.messages.put(("settings", snapshot))
                if not_performed is not None:
                    status = not_performed
                else:
                    status = "接続確認終了" if plan is None else "USB切断・設定照合・保存完了"
                event = "not_performed" if not_performed is not None else "done"
                self.messages.put((event, f"{status}　保存先 {folder.name}"))
        except Exception as exc:
            self.messages.put(("failed", f"運転保留。{exc}"))

    def stop(self):
        self.cancel.set()
        self.status.set("停止確認中")

    def close(self):
        if self.worker:
            self.close_requested = True
            self.stop()
        else:
            self.window.after_cancel(self.poll_timer)
            self.window.destroy()

    def check_messages(self):
        latest = None
        record_ports = self.ports
        try:
            while True:
                kind, value = self.messages.get_nowait()
                if kind == "settings":
                    self.show_settings(value)
                elif kind == "applied":
                    self.applied.set("直近の運転前照合　" + self.power_summary(*value))
                elif kind == "record":
                    latest, issued = value
                else:
                    self.worker.join()
                    self.worker = None
                    self.scan_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self.mode_control.configure(state="readonly")
                    if kind == "changed":
                        changed, folder = value
                        self.show_settings(changed.current)
                        value = f"{changed}　保存先 {folder}"
                        self.status.set(value)
                        if not self.close_requested:
                            details = "\n".join(f"{key}\n  {before} → {after}"
                                                for key, before, after in changed.changes[:6])
                            if len(changed.changes) > 6:
                                details += "\nほかの項目はRAMタブで確認してください。"
                            messagebox.showwarning(TITLE, f"{changed}\n\n{details}", parent=self.window)
                    elif kind == "failed":
                        self.show_settings(None)
                    else:
                        if self.applied.get() == "運転前の照合　確認中":
                            self.applied.set("運転前の照合　未確認")
                        for port in self.ports:
                            if port.selectable:
                                self.port_buttons[port.number].state(["!disabled"])
                    self.update_power()
                    self.status.set(value)
        except Empty:
            pass
        if latest is not None:
            stats = latest.snapshot(include_recent=True)
            self.summary.set("受信 {total}　記録 {accepted}　抑制 {suppressed}　判定未完了 {undecided}".format(**stats))
            self.issued.set(f"UHF_Inventory 発行回数 {issued}")
            self.tags.delete(*self.tags.get_children())
            external = {port.number for port in record_ports if port.external}
            for _, epc, port in reversed(stats["recent"]):
                self.tags.insert("", "end", values=(antenna_label(self.series, port, port in external), epc))
        if self.close_requested and self.worker is None:
            self.window.destroy()
        else:
            self.poll_timer = self.window.after(100, self.check_messages)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--preview", choices=MODELS)
    cli.add_argument("--registration", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--check", action="store_true")
    args = cli.parse_args()
    if args.check:
        from serial import VERSION
        if VERSION != "3.5":
            raise RuntimeError("pySerial 3.5が必要です")
        root = tk.Tk()
        root.withdraw()
        app = App(root, None, None, "USM02")
        try:
            for series, (_, count) in MODELS.items():
                app.preview = series
                app.scan()
                root.update_idletasks()
                controls = app.port_frame.winfo_children()
                if (len(controls) != count or not controls[1].instate(["disabled"])
                        or controls[0].instate(["disabled"])):
                    raise RuntimeError(f"{series}の合成GUI表示・選択制御の不一致")
                if app.current.banks[0].common == app.current.banks[1].common:
                    raise RuntimeError("RAMバンク表示の不一致")
                if not all(view.get_children() for view in app.settings_views):
                    raise RuntimeError("現在値の初期表示なし")
                if app.power_control.current() != 0:
                    raise RuntimeError("共通送信出力の初期値不一致")
            print(f"{TITLE} / Tk {root.tk.call('info', 'patchlevel')} / pySerial {VERSION} / 合成4CH・8CH GUI・現在値表示")
        finally:
            app.close()
        return
    if not args.preview and not (args.registration and args.output):
        cli.error("実運転には --registration と --output が必要です")
    root = tk.Tk()
    app = App(root, args.registration, args.output, args.preview)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: root.after_idle(app.close))
    root.mainloop()


if __name__ == "__main__":
    main()
