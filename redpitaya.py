import socket
import queue
import threading
import tkinter as tk
from contextlib import contextmanager
from math import isclose, isfinite
from time import monotonic
from tkinter import ttk

@contextmanager
def scpi_session(host, port):
    """短连接。每次操作重新确认目标是 Red Pitaya。"""
    try:
        connection = socket.create_connection((host, port), timeout=5)
    except OSError as error:
        raise ConnectionError(
            f"无法连接 {host}:{port}，请核对板子地址和 SCPI TCP 服务。"
        ) from error

    with connection, connection.makefile("rb") as replies:
        def send(command):
            connection.sendall((command + "\r\n").encode("ascii"))

        def query(command, max_reply_bytes=4096):
            send(command)
            reply = replies.readline(max_reply_bytes)
            if not reply.endswith(b"\n") or not reply.strip():
                raise RuntimeError(f"{command} 未收到有效的 SCPI 响应。")
            return reply.decode("ascii").strip()

        def set_checked(command):
            send(command)
            result = query("SYST:ERR?")
            if result.split(",", 1)[0].strip() not in {"0", "+0"}:
                raise RuntimeError(f"{command} 执行失败：{result}")

        identification = query("*IDN?")
        if "REDPITAYA" not in identification.upper().replace(" ", ""):
            raise RuntimeError(f"地址对应的设备不是 Red Pitaya：{identification!r}")
        yield query, set_checked


def switch_is_on(query, command="OUTPUT1:STATE?"):
    state = query(command).upper().strip('"')
    if state in {"ON", "1", "+1"}:
        return True
    if state in {"OFF", "0", "+0"}:
        return False
    raise RuntimeError(f"{command} 返回了无法识别的状态：{state!r}")


def verify_parameters(query, expected):
    for cmd, value in (("SOUR1:FUNC?", "ARBITRARY"), ("SOUR1:BURS:STAT?", "CONTINUOUS"),
                       ("SOUR1:TRIG:SOUR?", "INT")):
        if query(cmd).strip('"').upper() != value:
            raise RuntimeError(f"{cmd} 与设置不符。")
    if switch_is_on(query, "SOUR1:SWEEP:STATE?"):
        raise RuntimeError("扫频仍在运行。")
    for cmd, key in (("SOUR1:FREQ:FIX?", "frequency_hz"), ("SOUR1:VOLT?", "amplitude_v"),
                     ("SOUR1:VOLT:OFFS?", "offset_v")):
        if not isclose(float(query(cmd)), expected[key], rel_tol=1e-5, abs_tol=1e-5):
            raise RuntimeError(f"{cmd} 与设置不符。")
    reply = query("SOUR1:TRAC:DATA:DATA?", max_reply_bytes=524288)
    stored = [float(item) for item in reply.strip("{}").split(",")]
    if len(stored) != len(expected["template"]) or any(
        abs(a - b) > 1e-5 for a, b in zip(stored, expected["template"])
    ):
        raise RuntimeError("板上波形表与设置不符，请重新开始输出。")

PORT = 5000
TABLE_SIZE = 16384
ADC_RATE = 125_000_000
SCOPE_MS_PER_DIV = (TABLE_SIZE / ADC_RATE * 100, TABLE_SIZE * 65536 / ADC_RATE * 100)


class ScopeCapture:
    def __init__(self, query, write, settings):
        self.query = query
        self.write = write
        self.input_range, ms_per_div = settings
        target = ms_per_div * ADC_RATE / (100 * TABLE_SIZE)
        self.decimation = (round(target) if target >= 16 else
                           min((1, 2, 4, 8, 16), key=lambda value: abs(value - target)))
        self.rate = ADC_RATE / self.decimation

    def configure(self):
        for cmd in (
            "ACQ:RST", f"ACQ:DEC:F {self.decimation}", "ACQ:AVG OFF",
            f"ACQ:SOUR1:GAIN {self.input_range}", "ACQ:DATA:FORMAT ASCII",
            "ACQ:DATA:UNITS VOLTS", "ACQ:TRIG:DLY 0",
        ):
            self.write(cmd)
        if int(self.query("ACQ:DEC:F?")) != self.decimation or int(self.query("ACQ:TRIG:DLY?")) != 0:
            raise RuntimeError("IN1 时基或触发位置读回不符。")

    def arm(self, trigger, cancel):
        self.write("ACQ:START")
        if cancel.wait(TABLE_SIZE / (2 * self.rate) + 0.01):
            return False
        self.write(f"ACQ:TRIG {trigger}")
        return True

    def read(self, trigger, cancel, publish):
        deadline = monotonic() + TABLE_SIZE / self.rate + 2
        while not cancel.is_set():
            if switch_is_on(self.query, "ACQ:TRIG:FILL?"):
                raw = self.query("ACQ:SOUR1:DATA?", max_reply_bytes=524288)
                if not (raw.startswith("{") and raw.endswith("}")):
                    raise RuntimeError("IN1 采样回包格式异常。")
                samples = [float(value) for value in raw[1:-1].split(",")]
                if len(samples) != TABLE_SIZE or not all(map(isfinite, samples)):
                    raise RuntimeError("IN1 未返回 16,384 个有效采样点。")
                publish(samples, self.rate, self.input_range, trigger)
                return
            if monotonic() >= deadline:
                raise TimeoutError("IN1 采集超时。请检查触发设置及 SCPI 服务。")
            cancel.wait(0.02)


def stop_capture(host):
    with scpi_session(host, PORT) as (_, write):
        write("ACQ:STOP")


def observe_input(host, settings, cancel, publish):
    with scpi_session(host, PORT) as (query, write):
        scope = ScopeCapture(query, write, settings)
        try:
            scope.configure()
            while not cancel.is_set():
                if scope.arm("NOW", cancel):
                    scope.read("NOW", cancel, publish)
                    write("ACQ:STOP")
                    cancel.wait(0.12)
        finally:
            stop_capture(host)
    return "IN1 观察已停止。"


def turn_off(host):
    with scpi_session(host, PORT) as (query, write):
        write("OUTPUT1:STATE OFF")
        if switch_is_on(query):
            raise RuntimeError("板子未确认 OUT1 关闭。")


def output_square(host, frequency, low, high, duty, seconds, cancel, report,
                  scope_settings=None, publish=None):
    scale = max(abs(low), abs(high))
    high_count = min(TABLE_SIZE - 1, max(1, round(TABLE_SIZE * duty / 100)))
    levels = [high / scale] * high_count + [low / scale] * (TABLE_SIZE - high_count)
    table = ",".join(format(level, ".9g") for level in levels)
    expected = dict(frequency_hz=frequency, amplitude_v=scale, offset_v=0.0, template=levels)
    periods = frequency * seconds
    hardware_timed = 1 <= periods <= 65536 and isclose(periods, round(periods), abs_tol=1e-9, rel_tol=0)

    with scpi_session(host, PORT) as (query, write):
        if switch_is_on(query):
            raise RuntimeError("OUT1 已开启。请先点击「关闭 OUT1」。")
        if cancel.is_set():
            return "已取消。板子报告 OUT1 已关闭。"
        scope = None
        try:
            for command in (
                "SOUR1:SWEEP:STATE OFF", "SOUR1:BURS:STAT CONTINUOUS",
                "SOUR1:VOLT:OFFS 0", "SOUR1:FUNC ARBITRARY",
                "SOUR1:TRAC:DATA:DATA " + table, f"SOUR1:VOLT {scale:.9g}",
                f"SOUR1:FREQ:FIX {frequency:.9g}", "SOUR1:INITVALUE 0",
                "SOUR1:TRIG:SOUR INT",
            ):
                if cancel.is_set():
                    return "已取消。OUT1 已确认关闭。"
                write(command)
            verify_parameters(query, expected)
            if hardware_timed:
                for command in (
                    "SOUR1:BURS:STAT BURST", f"SOUR1:BURS:NCYC {round(periods)}",
                    "SOUR1:BURS:NOR 1", "SOUR1:BURS:LASTVALUE 0",
                ):
                    write(command)
                if (query("SOUR1:BURS:STAT?").strip('"').upper() != "BURST"
                        or int(query("SOUR1:BURS:NCYC?")) != round(periods)
                        or int(query("SOUR1:BURS:NOR?")) != 1):
                    raise RuntimeError("单次输出参数读回不符。")
            if scope_settings is not None and not cancel.is_set():
                scope = ScopeCapture(query, write, scope_settings)
                scope.configure()
                scope.arm("AWG_PE", cancel)
            if not cancel.is_set():
                try:
                    write("OUTPUT1:STATE ON")
                    if not cancel.is_set():
                        write("SOUR1:TRIG:INT")
                        timing = "硬件计数" if hardware_timed else "电脑计时，时长约为设定值"
                        report(f"正在输出 · {seconds:g} 秒 · {timing}")
                        cancel.wait(seconds)
                finally:
                    try:
                        turn_off(host)
                    except Exception as error:
                        raise RuntimeError(f"无法确认 OUT1 关闭。请检查连接后点击「关闭 OUT1」。{error}") from error
            if scope is not None and not cancel.is_set():
                try:
                    scope.read("AWG_PE", cancel, publish)
                except Exception as error:
                    raise RuntimeError(f"OUT1 已关闭，但同步采集失败。{error}") from error
        finally:
            try:
                if scope is not None:
                    stop_capture(host)
            finally:
                if hardware_timed:
                    with scpi_session(host, PORT) as (_, restore):
                        restore("SOUR1:BURS:STAT CONTINUOUS")
    if cancel.is_set():
        return "已停止。OUT1 已确认关闭。"
    return "输出完成。OUT1 已确认关闭。"


class GeneratorApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Red Pitaya 方波发生器与示波器")
        self.root.geometry("1130x560")
        self.root.minsize(960, 535)
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.action = None
        self.scope_cancel = threading.Event()
        self.scope_running = False
        self.scope_stopping = False
        self.sync_running = False
        self.pending_sync = None
        self.closing = False
        self.entries = {}

        body = ttk.Frame(root, padding=20)
        body.pack(fill="both", expand=True)
        panel = ttk.Frame(body, width=385)
        panel.pack(side="left", fill="y", padx=(0, 20))
        ttk.Label(panel, text="OUT1 方波发生器", font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w")
        ttk.Label(panel, text="Red Pitaya · SCPI TCP 5000", padding=(0, 2, 0, 14)).pack(anchor="w")

        connection = ttk.LabelFrame(panel, text="设备连接", padding=10)
        connection.pack(fill="x")
        ttk.Label(connection, text="板子 IP").pack(side="left", padx=(0, 12))
        self.host = ttk.Entry(connection, width=23)
        self.host.pack(side="left", fill="x", expand=True)
        self.host.insert(0, "169.254.101.38")
        self.connect_button = ttk.Button(connection, text="检查连接", command=self.connect)
        self.connect_button.pack(side="left", padx=(10, 0))

        settings = ttk.LabelFrame(panel, text="输出参数", padding=10)
        settings.pack(fill="x", pady=12)
        settings.columnconfigure(1, weight=1)
        for row, (key, label, default, unit) in enumerate((
            ("frequency", "频率", "50000", "Hz"),
            ("low", "低电平", "0", "V"),
            ("high", "高电平", "1", "V"),
            ("bias", "偏置电压", "0", "V"),
            ("duty", "占空比", "50", "%"),
            ("seconds", "输出时长", "10", "秒"),
        )):
            ttk.Label(settings, text=label).grid(row=row, column=0, sticky="w", padx=(0, 20), pady=3)
            entry = ttk.Entry(settings)
            entry.grid(row=row, column=1, sticky="ew", pady=3)
            entry.insert(0, default)
            ttk.Label(settings, text=unit, width=5).grid(row=row, column=2, padx=(10, 0))
            self.entries[key] = entry
        self.level_preview = tk.StringVar()
        ttk.Label(settings, textvariable=self.level_preview).grid(
            row=len(self.entries), column=0, columnspan=3, sticky="w", pady=(7, 0)
        )
        for key in ("low", "high", "bias"):
            self.entries[key].bind("<KeyRelease>", self.update_level_preview)
        self.update_level_preview()

        buttons = ttk.Frame(panel)
        buttons.pack(fill="x")
        self.start_button = ttk.Button(buttons, text="开始输出", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(buttons, text="关闭 OUT1", command=self.stop)
        self.stop_button.pack(side="left", padx=10)
        self.status = tk.StringVar(value="请确认板子的 SCPI TCP 服务已启动。")
        ttk.Label(panel, textvariable=self.status, wraplength=355, padding=(0, 14, 0, 0)).pack(anchor="w")
        self.build_scope(body)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(75, self.poll)

    def build_scope(self, parent):
        panel = ttk.LabelFrame(parent, text="IN1 示波器", padding=12)
        panel.pack(side="left", fill="both", expand=True)
        controls = ttk.Frame(panel)
        controls.pack(fill="x")
        ttk.Label(controls, text="量程").pack(side="left")
        self.scope_range = ttk.Combobox(controls, values=("LV", "HV"), state="readonly", width=4)
        self.scope_range.set("LV")
        self.scope_range.pack(side="left", padx=(5, 12))
        ttk.Label(controls, text="时基 (ms/格)").pack(side="left")
        self.scope_time = ttk.Entry(controls, width=8)
        self.scope_time.insert(0, "0.02")
        self.scope_time.pack(side="left", padx=(5, 12))
        self.scope_button = ttk.Button(controls, text="开始观察", command=self.toggle_scope)
        self.scope_button.pack(side="left")
        self.sync_output = tk.BooleanVar(value=False)
        ttk.Checkbutton(panel, text="输出时同步采集（用 OUT1 首个脉冲触发）",
                        variable=self.sync_output).pack(anchor="w", pady=(9, 4))
        ttk.Label(panel, text="同步测量时连接 OUT1 → IN1，量程须与 IN1 跳线一致。").pack(anchor="w")
        self.scope_status = tk.StringVar(value="等待采集")
        ttk.Label(panel, textvariable=self.scope_status, padding=(0, 6, 0, 4)).pack(anchor="w")
        self.plot = tk.Canvas(panel, width=530, height=380, bg="#101c2b", highlightthickness=0)
        self.plot.pack(fill="both", expand=True)
        self.scope_frame = None
        self.plot.bind("<Configure>", self.draw_scope)

    def draw_scope(self, _event=None):
        canvas = self.plot
        canvas.delete("all")
        left, top = 58, 20
        right, bottom = canvas.winfo_width() - 20, canvas.winfo_height() - 46
        if right <= left or bottom <= top:
            return
        mid = (left + right) / 2
        samples, rate, input_range, trigger = self.scope_frame or ([], 1, "LV", "")
        limit = 1 if input_range == "LV" else 20
        span_ms = len(samples) / rate * 1000
        for division in range(11):
            x = left + (right - left) * division / 10
            canvas.create_line(x, top, x, bottom, fill="#33475b")
            if samples and division % 2 == 0:
                tick = division / 10 - (0.5 if trigger == "AWG_PE" else 0)
                canvas.create_text(x, bottom + 12, text=f"{tick * span_ms:.3g}", fill="#dae4ee")
        for division in range(5):
            y = top + (bottom - top) * division / 4
            canvas.create_line(left, y, right, y, fill="#586f83" if division == 2 else "#33475b")
            canvas.create_text(left - 6, y, text=f"{limit * (1 - division / 2):g}", anchor="e", fill="#dae4ee")
        canvas.create_text(13, top, text="V", fill="#dae4ee")
        canvas.create_text(mid, bottom + 29, text="相对触发时间 (ms)" if trigger == "AWG_PE" else "采样时间 (ms)",
                           fill="#dae4ee")
        if not samples:
            return
        if trigger == "AWG_PE":
            canvas.create_line(mid, top, mid, bottom, fill="#ffd27a", dash=(4, 4))
        points = []
        columns = right - left
        for column in range(columns):
            first = column * len(samples) // columns
            last = max(first + 1, (column + 1) * len(samples) // columns)
            segment = samples[first:last]
            extrema = sorted((min(range(len(segment)), key=segment.__getitem__),
                              max(range(len(segment)), key=segment.__getitem__)))
            for index in extrema:
                volts = max(-limit, min(limit, segment[index]))
                points.extend((left + column, top + (bottom - top) * (1 - volts / limit) / 2))
        canvas.create_line(*points, fill="#56e2bf", width=1.4)

    def scope_settings(self):
        try:
            ms_per_div = float(self.scope_time.get())
        except ValueError:
            ms_per_div = 0
        low, high = SCOPE_MS_PER_DIV
        if not low <= ms_per_div <= high:
            self.scope_status.set(f"时基范围为 {low:g}–{high:g} ms/格。")
            return None
        return self.scope_range.get(), ms_per_div

    def publish_scope(self, *frame):
        self.events.put(("scope", frame, True))

    def toggle_scope(self):
        if self.scope_running:
            self.stop_scope()
            return
        host = self.address()
        settings = self.scope_settings()
        if host and settings:
            self.scope_status.set("正在采集 IN1…")
            self.scope_running = True
            self.scope_cancel.clear()
            self.refresh_controls()

            def observe():
                return observe_input(host, settings, self.scope_cancel, self.publish_scope)

            self.run_worker(observe, "scope_done")

    def stop_scope(self):
        self.scope_stopping = True
        self.scope_cancel.set()
        self.refresh_controls()

    def refresh_controls(self):
        generator_busy = self.action is not None or self.pending_sync is not None
        generator_ready = not generator_busy and not self.closing
        for widget in (self.connect_button, self.start_button):
            widget.config(state="normal" if generator_ready else "disabled")
        self.host.config(state="normal" if generator_ready and not self.scope_running else "disabled")
        can_stop_output = (generator_ready or self.pending_sync is not None
                           or self.action == "output" and not self.cancel.is_set())
        self.stop_button.config(state="normal" if can_stop_output else "disabled")
        can_observe = not (self.sync_running or self.scope_stopping or self.closing)
        self.scope_button.config(text="停止观察" if self.scope_running else "开始观察",
                                 state="normal" if can_observe else "disabled")

    def run_worker(self, task, completion_event):
        def worker():
            try:
                self.events.put((completion_event, task(), True))
            except Exception as error:
                self.events.put((completion_event, str(error), False))

        threading.Thread(target=worker, daemon=True).start()

    def launch(self, action, task, *, sync=False):
        if self.action is not None:
            return
        self.action = action
        self.sync_running = sync
        self.cancel.clear()
        self.refresh_controls()
        self.run_worker(task, "done")

    def address(self):
        host = self.host.get().strip()
        if not host:
            self.status.set("请输入板子的 IP。")
        return host

    def connect(self):
        host = self.address()
        if not host:
            return

        def check():
            with scpi_session(host, PORT) as (query, _):
                board = query("SYST:BRD:NAME?").strip('"')
                state = "开启" if switch_is_on(query) else "关闭"
                return f"已连接 {board} · OUT1 {state}"

        self.status.set("正在检查连接…")
        self.launch("connect", check)

    def output_levels(self):
        low, high, bias = (float(self.entries[key].get()) for key in ("low", "high", "bias"))
        return low + bias, high + bias

    def update_level_preview(self, _event=None):
        try:
            low, high = self.output_levels()
            if not isfinite(low) or not isfinite(high):
                raise ValueError()
        except ValueError:
            self.level_preview.set("请输入有效的电平和偏置。")
            return
        warning = "" if -1 <= low < high <= 1 else "（须满足低电平 < 高电平，且在 ±1 V 内）"
        self.level_preview.set(f"叠加偏置后：{low:g} 至 {high:g} V{warning}")

    def start(self):
        host = self.address()
        if not host:
            return
        try:
            frequency, duty, seconds = (float(self.entries[key].get()) for key in ("frequency", "duty", "seconds"))
            low, high = self.output_levels()
            if not all(isfinite(value) for value in (frequency, low, high, duty, seconds)):
                raise ValueError()
        except ValueError:
            self.status.set("请在参数框内填写有效数字。")
            return
        if not 0.01 <= frequency <= 50_000_000:
            self.status.set("频率须在 0.01 至 50,000,000 Hz 之间。")
        elif not -1 <= low < high <= 1:
            self.status.set("叠加偏置后的高低电平须在 ±1 V 内，高电平须大于低电平。")
        elif not 0 < duty < 100:
            self.status.set("占空比须大于 0% 且小于 100%。")
        elif not 1 <= seconds <= threading.TIMEOUT_MAX:
            self.status.set("时长须至少为 1 秒，且在系统计时范围内。")
        else:
            settings = self.scope_settings() if self.sync_output.get() else None
            if self.sync_output.get() and settings is None:
                return
            def begin_output():
                if settings is not None:
                    self.scope_frame = None
                    self.draw_scope()
                    self.scope_status.set("等待 OUT1 触发，输出结束后显示本次采样。")
                self.status.set("正在写入并核对板上参数…")
                self.launch("output", lambda: output_square(
                    host, frequency, low, high, duty, seconds, self.cancel,
                    lambda message: self.events.put(("progress", message, True)),
                    scope_settings=settings, publish=self.publish_scope,
                ), sync=settings is not None)

            if settings is not None and self.scope_running:
                self.pending_sync = begin_output
                self.status.set("正在停止自由刷新，随后启动同步输出…")
                self.stop_scope()
            else:
                begin_output()

    def stop(self):
        if self.pending_sync is not None:
            self.pending_sync = None
            self.status.set("已取消同步输出。")
            self.refresh_controls()
            return
        if self.action == "output":
            self.cancel.set()
            self.refresh_controls()
            self.status.set("正在停止并确认 OUT1 状态…")
        elif self.action is None:
            host = self.address()
            if not host:
                return

            def stop_output():
                turn_off(host)
                return "OUT1 已确认关闭。"

            self.status.set("正在关闭 OUT1…")
            self.launch("stop", stop_output)

    def close(self):
        if self.action is None and not self.scope_running:
            self.root.destroy()
            return
        self.closing = True
        self.pending_sync = None
        if self.action == "output":
            self.stop()
        if self.scope_running:
            self.stop_scope()
        self.refresh_controls()

    def poll(self):
        while True:
            try:
                kind, message, success = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                if not self.cancel.is_set():
                    self.status.set(message)
                continue
            if kind == "scope":
                self.scope_frame = message
                samples, rate, _, trigger = message
                label = "OUT1 同步" if trigger == "AWG_PE" else "自由刷新"
                self.scope_status.set(f"{label} · {len(samples) / rate * 100:.4g} ms/格 · "
                                      f"{max(samples) - min(samples):.4g} Vpp")
                self.draw_scope()
                continue
            if kind == "scope_done":
                self.scope_running = self.scope_stopping = False
                self.scope_status.set("观察已停止。" if success else f"IN1 采集失败 · {message}")
                pending, self.pending_sync = self.pending_sync, None
                if pending is not None:
                    if success:
                        pending()
                    else:
                        self.status.set("IN1 未确认停止，已取消同步输出。")
            else:
                if self.sync_running and self.scope_status.get().startswith("等待 OUT1"):
                    self.scope_status.set("本次无同步波形。")
                self.action = None
                self.sync_running = False
                self.status.set(message if success else f"操作失败 · {message}")
            if not success:
                self.closing = False
            if self.closing and self.action is None and not self.scope_running:
                self.root.destroy()
                return
            self.refresh_controls()
        self.root.after(75, self.poll)


if __name__ == "__main__":
    window = tk.Tk()
    GeneratorApp(window)
    window.mainloop()
