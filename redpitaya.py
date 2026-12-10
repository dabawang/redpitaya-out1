import socket
import queue
import threading
import tkinter as tk
from contextlib import contextmanager
from math import acos, ceil, cos, isclose, isfinite, pi, sin, tau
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


def verify_parameters(query, expected, source):
    for cmd, value in ((f"{source}:FUNC?", "ARBITRARY"), (f"{source}:BURS:STAT?", "CONTINUOUS"),
                       (f"{source}:TRIG:SOUR?", "INT")):
        if query(cmd).strip('"').upper() != value:
            raise RuntimeError(f"{cmd} 与设置不符。")
    if switch_is_on(query, f"{source}:SWEEP:STATE?"):
        raise RuntimeError("扫频仍在运行。")
    for cmd, key in ((f"{source}:FREQ:FIX?", "frequency_hz"), (f"{source}:VOLT?", "amplitude_v"),
                     (f"{source}:VOLT:OFFS?", "offset_v")):
        if not isclose(float(query(cmd)), expected[key], rel_tol=1e-5, abs_tol=1e-5):
            raise RuntimeError(f"{cmd} 与设置不符。")
    reply = query(f"{source}:TRAC:DATA:DATA?", max_reply_bytes=524288)
    stored = [float(item) for item in reply.strip("{}").split(",")]
    if len(stored) != len(expected["template"]) or any(
        abs(a - b) > 1e-5 for a, b in zip(stored, expected["template"])
    ):
        raise RuntimeError("板上波形表与设置不符，请重新开始输出。")

PORT = 5000
TABLE_SIZE = 16384
ADC_RATE = 125_000_000
SCOPE_MS_PER_DIV = (TABLE_SIZE / ADC_RATE * 100, TABLE_SIZE * 65536 / ADC_RATE * 100)
CHANNELS = (1, 2)
TRACE_COLORS = ("#56e2bf", "#70aaff")
WAVEFORMS = ("方波", "直流", "正弦波", "单脉冲", "锯齿波", "三角波")
EDGE_WAVEFORMS = ("方波", "单脉冲")
# Fraction of a full raised-cosine transition between its 10% and 90% points.
EDGE_10_TO_90 = 1 - 2 * acos(0.8) / pi
AUTO_RATE = "自动"
RATE_PRESETS = {
    f"{ADC_RATE / decimation / 1_000_000:.7g}": decimation
    for decimation in (1, 2, 4, 8, 16, 32, 64, 125, 250, 500, 1250, 2500, 12500, 65536)
}


def scope_decimation(ms_per_div):
    target = ms_per_div * ADC_RATE / (100 * TABLE_SIZE)
    if target >= 16:
        return min(65536, round(target))
    return min((1, 2, 4, 8, 16), key=lambda value: abs(value - target))


class ScopeCapture:
    def __init__(self, query, write, settings):
        self.query = query
        self.write = write
        self.input_ranges, ms_per_div = settings
        self.decimation = scope_decimation(ms_per_div)
        self.rate = ADC_RATE / self.decimation

    def configure(self):
        for cmd in (
            "ACQ:RST", f"ACQ:DEC:F {self.decimation}", "ACQ:AVG OFF",
            f"ACQ:SOUR1:GAIN {self.input_ranges[0]}", f"ACQ:SOUR2:GAIN {self.input_ranges[1]}",
            "ACQ:DATA:FORMAT ASCII",
            "ACQ:DATA:UNITS VOLTS", "ACQ:TRIG:DLY 0",
        ):
            self.write(cmd)
        if int(self.query("ACQ:DEC:F?")) != self.decimation or int(self.query("ACQ:TRIG:DLY?")) != 0:
            raise RuntimeError("示波器时基或触发位置读回不符。")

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
                self.write("ACQ:STOP")
                traces = [self.read_channel(channel) for channel in CHANNELS]
                if not cancel.is_set():
                    publish(traces, self.rate, self.input_ranges, trigger)
                return
            if monotonic() >= deadline:
                raise TimeoutError("示波器采集超时。请检查触发设置及 SCPI 服务。")
            cancel.wait(0.02)

    def read_channel(self, channel):
        raw = self.query(f"ACQ:SOUR{channel}:DATA?", max_reply_bytes=524288)
        if not (raw.startswith("{") and raw.endswith("}")):
            raise RuntimeError(f"IN{channel} 采样回包格式异常。")
        samples = [float(value) for value in raw[1:-1].split(",")]
        if len(samples) != TABLE_SIZE or not all(map(isfinite, samples)):
            raise RuntimeError(f"IN{channel} 未返回 16,384 个有效采样点。")
        return samples


def stop_capture(host):
    with scpi_session(host, PORT) as (_, write):
        write("ACQ:STOP")


def observe_input(host, settings, cancel, publish, timebase_updates):
    with scpi_session(host, PORT) as (query, write):
        scope = ScopeCapture(query, write, settings)
        try:
            scope.configure()
            while not cancel.is_set():
                next_timebase = None
                while True:
                    try:
                        next_timebase = timebase_updates.get_nowait()
                    except queue.Empty:
                        break
                if next_timebase is not None and scope_decimation(next_timebase) != scope.decimation:
                    scope = ScopeCapture(query, write, (scope.input_ranges, next_timebase))
                    scope.configure()
                if scope.arm("NOW", cancel):
                    scope.read("NOW", cancel, publish)
                    cancel.wait(0.12)
        finally:
            stop_capture(host)
    return "观察已停止。"


def turn_off(host, channel):
    output = f"OUTPUT{channel}:STATE"
    with scpi_session(host, PORT) as (query, write):
        write(f"{output} OFF")
        if switch_is_on(query, f"{output}?"):
            raise RuntimeError(f"板子未确认 OUT{channel} 关闭。")


def edge_intervals(frequency, duty, edge_ns):
    if not isfinite(edge_ns) or edge_ns < 0:
        raise ValueError("边沿时间须填写非负数。")
    high_count = min(TABLE_SIZE - 1, max(1, round(TABLE_SIZE * duty / 100)))
    if edge_ns == 0:
        return high_count, 0
    max_intervals = min(high_count, TABLE_SIZE - high_count)
    max_edge_ns = max_intervals * EDGE_10_TO_90 / (frequency * TABLE_SIZE) * 1e9
    if edge_ns > max_edge_ns:
        raise ValueError(f"当前频率和占空比下边沿时间最多 {max_edge_ns:.4g} ns。")
    intervals = min(max_intervals, ceil(edge_ns / max_edge_ns * max_intervals))
    return high_count, intervals


def waveform_table(waveform, low, high, duty, *, frequency=1.0, edge_ns=0.0):
    if waveform == "直流":
        return [high] * TABLE_SIZE
    if waveform in EDGE_WAVEFORMS:
        high_count, intervals = edge_intervals(frequency, duty, edge_ns)
        if not intervals:
            return [high] * high_count + [low] * (TABLE_SIZE - high_count)
        span = high - low
        ramp = [(1 - cos(pi * index / intervals)) / 2 for index in range(intervals)]
        rise = [low + span * fraction for fraction in ramp]
        fall = [high - span * fraction for fraction in ramp]
        return (rise + [high] * (high_count - intervals)
                + fall + [low] * (TABLE_SIZE - high_count - intervals))
    span = high - low
    if waveform == "正弦波":
        return [low + span * (1 + sin(tau * index / TABLE_SIZE)) / 2 for index in range(TABLE_SIZE)]
    if waveform == "锯齿波":
        return [low + span * index / (TABLE_SIZE - 1) for index in range(TABLE_SIZE)]
    if waveform == "三角波":
        return [low + span * (1 - abs(2 * index / TABLE_SIZE - 1)) for index in range(TABLE_SIZE)]
    raise ValueError("无法识别波形类型。")


def output_waveform(host, channel, waveform, frequency, low, high, duty, seconds, cancel, report,
                    scope_settings=None, publish=None, edge_ns=0.0):
    source = f"SOUR{channel}"
    output = f"OUTPUT{channel}:STATE"
    scale = max(abs(low), abs(high)) or 1.0
    levels = waveform_table(waveform, low / scale, high / scale, duty, frequency=frequency, edge_ns=edge_ns)
    table = ",".join(format(level, ".9g") for level in levels)
    expected = dict(frequency_hz=frequency, amplitude_v=scale, offset_v=0.0, template=levels)
    periods = frequency * seconds
    hardware_timed = waveform == "单脉冲" or (
        waveform != "直流" and 1 <= round(periods) <= 65536
        and isclose(periods, round(periods), abs_tol=1e-9, rel_tol=0)
    )
    cycles = 1 if waveform == "单脉冲" else round(periods)

    with scpi_session(host, PORT) as (query, write):
        if switch_is_on(query, f"{output}?"):
            raise RuntimeError(f"OUT{channel} 已开启。请先点击「关闭 OUT{channel}」。")
        if cancel.is_set():
            return f"已取消。板子报告 OUT{channel} 已关闭。"
        scope = None
        try:
            for command in (
                f"{source}:SWEEP:STATE OFF", f"{source}:BURS:STAT CONTINUOUS",
                f"{source}:VOLT:OFFS 0", f"{source}:FUNC ARBITRARY",
                f"{source}:TRAC:DATA:DATA " + table, f"{source}:VOLT {scale:.9g}",
                f"{source}:FREQ:FIX {frequency:.9g}", f"{source}:INITVALUE 0",
                f"{source}:TRIG:SOUR INT",
            ):
                if cancel.is_set():
                    return f"已取消。OUT{channel} 已确认关闭。"
                write(command)
            verify_parameters(query, expected, source)
            if hardware_timed:
                for command in (
                    f"{source}:BURS:STAT BURST", f"{source}:BURS:NCYC {cycles}",
                    f"{source}:BURS:NOR 1", f"{source}:BURS:LASTVALUE 0",
                ):
                    write(command)
                if (query(f"{source}:BURS:STAT?").strip('"').upper() != "BURST"
                        or int(query(f"{source}:BURS:NCYC?")) != cycles
                        or int(query(f"{source}:BURS:NOR?")) != 1):
                    raise RuntimeError("单次输出参数读回不符。")
            if scope_settings is not None and not cancel.is_set():
                scope = ScopeCapture(query, write, scope_settings)
                scope.configure()
                scope.arm("AWG_PE", cancel)
            if not cancel.is_set():
                try:
                    write(f"{output} ON")
                    if not cancel.is_set():
                        write(f"{source}:TRIG:INT")
                        timing = "硬件计数" if hardware_timed else "电脑计时，时长约为设定值"
                        report(f"正在输出{waveform} · {seconds:g} 秒 · {timing}")
                        cancel.wait(seconds)
                finally:
                    try:
                        turn_off(host, channel)
                    except Exception as error:
                        raise RuntimeError(f"无法确认 OUT{channel} 关闭。请检查连接后点击「关闭 OUT{channel}」。{error}") from error
            if scope is not None and not cancel.is_set():
                try:
                    scope.read("AWG_PE", cancel, publish)
                except Exception as error:
                    raise RuntimeError(f"OUT{channel} 已关闭，但同步采集失败。{error}") from error
        finally:
            try:
                if scope is not None:
                    stop_capture(host)
            finally:
                if hardware_timed:
                    with scpi_session(host, PORT) as (_, restore):
                        restore(f"{source}:BURS:STAT CONTINUOUS")
    if cancel.is_set():
        return f"已停止。OUT{channel} 已确认关闭。"
    return f"输出完成。OUT{channel} 已确认关闭。"


class GeneratorApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Red Pitaya 波形发生器与示波器")
        self.root.geometry("1130x680")
        self.root.minsize(960, 650)
        self.events = queue.Queue()
        self.cancel = {channel: threading.Event() for channel in CHANNELS}
        self.actions = dict.fromkeys(CHANNELS)
        self.connecting = False
        self.scope_cancel = threading.Event()
        self.scope_running = False
        self.scope_stopping = False
        self.sync_running = False
        self.pending_sync = None
        self.closing = False
        self.entries = {}
        self.waveforms = {}
        self.level_previews = {}
        self.output_status = {}
        self.start_buttons = {}
        self.stop_buttons = {}

        body = ttk.Frame(root, padding=20)
        body.pack(fill="both", expand=True)
        panel = ttk.Frame(body, width=385)
        panel.pack(side="left", fill="y", padx=(0, 20))
        ttk.Label(panel, text="双通道波形发生器", font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w")
        ttk.Label(panel, text="Red Pitaya · SCPI TCP 5000", padding=(0, 2, 0, 14)).pack(anchor="w")

        connection = ttk.LabelFrame(panel, text="设备连接", padding=10)
        connection.pack(fill="x")
        ttk.Label(connection, text="板子 IP").pack(side="left", padx=(0, 12))
        self.host = ttk.Entry(connection, width=23)
        self.host.pack(side="left", fill="x", expand=True)
        self.host.insert(0, "169.254.101.38")
        self.connect_button = ttk.Button(connection, text="检查连接", command=self.connect)
        self.connect_button.pack(side="left", padx=(10, 0))

        self.status = tk.StringVar(value="请确认板子的 SCPI TCP 服务已启动。")
        ttk.Label(panel, textvariable=self.status, wraplength=355, padding=(0, 5, 0, 0)).pack(anchor="w")
        self.output_tabs = ttk.Notebook(panel, width=355)
        self.output_tabs.pack(fill="x", pady=10)
        for channel in CHANNELS:
            self.build_output_tab(channel)
        self.build_scope(body)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(75, self.poll)

    def build_output_tab(self, channel):
        settings = ttk.Frame(self.output_tabs, padding=10)
        self.output_tabs.add(settings, text=f"OUT{channel}")
        settings.columnconfigure(1, weight=1)
        entries = self.entries[channel] = {}
        ttk.Label(settings, text="波形").grid(row=0, column=0, sticky="w", pady=3)
        selector = ttk.Combobox(settings, values=WAVEFORMS, state="readonly")
        selector.set("方波")
        selector.grid(row=0, column=1, sticky="ew", pady=3)
        selector.bind("<<ComboboxSelected>>", lambda event: self.configure_waveform(channel))
        self.waveforms[channel] = selector
        for row, (key, label, default, unit) in enumerate((
            ("frequency", "频率", "50000", "Hz"),
            ("low", "低电平", "0", "V"),
            ("high", "高电平", "1", "V"),
            ("dc", "直流电平", "0.5", "V"),
            ("bias", "偏置电压", "0", "V"),
            ("duty", "占空比", "50", "%"),
            ("width", "高电平脉宽", "1", "ms"),
            ("edge", "边沿 10–90%", "200", "ns"),
            ("seconds", "输出时长", "10", "秒"),
        ), start=1):
            ttk.Label(settings, text=label).grid(row=row, column=0, sticky="w", padx=(0, 20), pady=3)
            entry = ttk.Entry(settings)
            entry.grid(row=row, column=1, sticky="ew", pady=3)
            entry.insert(0, default)
            ttk.Label(settings, text=unit, width=5).grid(row=row, column=2, padx=(10, 0))
            entries[key] = entry
        self.level_previews[channel] = tk.StringVar()
        ttk.Label(settings, textvariable=self.level_previews[channel], wraplength=340).grid(
            row=len(entries) + 1, column=0, columnspan=3, sticky="w", pady=(7, 0)
        )
        for key in ("low", "high", "bias", "dc"):
            entries[key].bind("<KeyRelease>", lambda event: self.update_level_preview(channel))
        self.configure_waveform(channel)

        buttons = ttk.Frame(settings)
        buttons.grid(row=len(entries) + 2, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self.start_buttons[channel] = ttk.Button(buttons, text="开始输出", command=lambda: self.start(channel))
        self.start_buttons[channel].pack(side="left")
        self.stop_buttons[channel] = ttk.Button(buttons, text=f"关闭 OUT{channel}", command=lambda: self.stop(channel))
        self.stop_buttons[channel].pack(side="left", padx=10)
        self.output_status[channel] = tk.StringVar(value="等待操作")
        ttk.Label(settings, textvariable=self.output_status[channel], wraplength=340).grid(
            row=len(entries) + 3, column=0, columnspan=3, sticky="w", pady=(9, 0)
        )

    def build_scope(self, parent):
        panel = ttk.LabelFrame(parent, text="双通道示波器", padding=12)
        panel.pack(side="left", fill="both", expand=True)
        controls = ttk.Frame(panel)
        controls.pack(fill="x")
        self.scope_ranges = {}
        for channel in CHANNELS:
            ttk.Label(controls, text=f"IN{channel}").pack(side="left")
            selector = ttk.Combobox(controls, values=("LV", "HV"), state="readonly", width=3)
            selector.set("LV")
            selector.pack(side="left", padx=(5, 12))
            self.scope_ranges[channel] = selector
        ttk.Label(controls, text="时基 (ms/格)").pack(side="left")
        self.scope_time = ttk.Entry(controls, width=8)
        self.scope_time.insert(0, "0.02")
        self.scope_time.pack(side="left", padx=(5, 12))
        self.scope_time.bind("<Return>", self.apply_scope_timebase)
        self.scope_button = ttk.Button(controls, text="开始观察", command=self.toggle_scope)
        self.scope_button.pack(side="left")
        rate_controls = ttk.Frame(panel)
        rate_controls.pack(fill="x", pady=(7, 0))
        ttk.Label(rate_controls, text="采样率 (MS/s)").pack(side="left")
        self.rate_selector = ttk.Combobox(rate_controls, values=(AUTO_RATE, *RATE_PRESETS),
                                          state="readonly", width=11)
        self.rate_selector.set(AUTO_RATE)
        self.rate_selector.pack(side="left", padx=(5, 8))
        self.rate_selector.bind("<<ComboboxSelected>>", self.select_scope_rate)
        self.auto_timebase = None
        self.sync_output = tk.BooleanVar(value=False)
        ttk.Checkbutton(panel, text="输出时同步采集（用 OUT1 启动触发）",
                        variable=self.sync_output).pack(anchor="w", pady=(9, 4))
        ttk.Label(panel, text="各路量程须与对应输入跳线一致。").pack(anchor="w")
        view_controls = ttk.Frame(panel)
        view_controls.pack(fill="x", pady=(6, 0))
        ttk.Label(view_controls, text="操作轴").pack(side="left")
        self.view_axes = ttk.Combobox(view_controls, values=("双轴", "横轴", "纵轴"),
                                      state="readonly", width=5)
        self.view_axes.set("双轴")
        self.view_axes.pack(side="left", padx=(5, 8))
        ttk.Button(view_controls, text="复位视图", command=self.reset_view).pack(side="left")
        ttk.Label(view_controls, text="滚轮缩放 · 左键拖动").pack(side="left", padx=8)
        self.scope_status = tk.StringVar(value="等待采集")
        ttk.Label(panel, textvariable=self.scope_status, padding=(0, 6, 0, 4)).pack(anchor="w")
        self.plot = tk.Canvas(panel, width=530, height=380, bg="#101c2b", highlightthickness=0)
        self.plot.pack(fill="both", expand=True)
        self.scope_frame = None
        self.view_key = None
        self.view_x = (0.0, 1.0)
        self.view_y = (-1.0, 1.0)
        self.drag_position = None
        self.plot.bind("<Configure>", self.draw_scope)
        self.plot.bind("<MouseWheel>", self.zoom_view)
        self.plot.bind("<ButtonPress-1>", self.begin_pan)
        self.plot.bind("<B1-Motion>", self.pan_view)
        self.plot.bind("<ButtonRelease-1>", self.end_pan)

    def plot_bounds(self):
        return 58, 34, self.plot.winfo_width() - 20, self.plot.winfo_height() - 46

    def input_limit(self):
        return 20 if self.scope_frame and "HV" in self.scope_frame[2] else 1

    def reset_view(self):
        limit = self.input_limit()
        self.view_x, self.view_y = (0.0, 1.0), (-limit, limit)
        self.drag_position = None
        self.draw_scope()

    @staticmethod
    def zoom_axis(bounds, anchor, factor, limits):
        start, end = bounds
        span = end - start
        new_span = max(limits[0], min(limits[1], span * factor))
        pivot = start + span * anchor
        return pivot - new_span * anchor, pivot + new_span * (1 - anchor)

    @staticmethod
    def keep_inside_capture(bounds):
        start, end = bounds
        span = min(1.0, end - start)
        start = max(0.0, min(1.0 - span, start))
        return start, start + span

    def expand_capture(self, factor):
        if self.rate_selector.get() != AUTO_RATE:
            self.scope_status.set("采样率已锁定。切换到自动或选择更低的采样率可扩大采集窗口。")
            return
        try:
            current = float(self.scope_time.get())
        except ValueError:
            current = 0.02
        low, high = SCOPE_MS_PER_DIV
        if not low <= current <= high:
            current = 0.02
        decimation = scope_decimation(current)
        if decimation == 65536:
            if not self.scope_running:
                self.scope_status.set("已到最大采集时基。开始观察或重新同步采集后生效。")
            return
        next_step = decimation * 2 if decimation < 16 else decimation + 1
        requested = max(next_step * low, current * factor)
        target = min(high, requested)
        self.set_scope_time_text(f"{target:.12g}")
        self.request_timebase(target)

    def zoom_view(self, event):
        left, top, right, bottom = self.plot_bounds()
        if not (left <= event.x < right and top <= event.y < bottom) or not event.delta:
            return
        factor = 0.8 ** max(-8, min(8, event.delta / 120))
        axes = self.view_axes.get()
        if axes != "纵轴":
            span = self.view_x[1] - self.view_x[0]
            self.view_x = self.keep_inside_capture(self.zoom_axis(
                self.view_x, (event.x - left) / (right - left), factor, (8 / TABLE_SIZE, 1.0)
            ))
            if factor > 1 and span * factor > 1.0:
                self.expand_capture(span * factor)
        if axes != "横轴":
            limit = self.input_limit()
            self.view_y = self.zoom_axis(self.view_y, (bottom - event.y) / (bottom - top),
                                         factor, (0.0001, 8.0 * limit))
        self.draw_scope()
        return "break"

    def begin_pan(self, event):
        left, top, right, bottom = self.plot_bounds()
        if left <= event.x < right and top <= event.y < bottom:
            self.drag_position = (event.x, event.y)
            self.plot.config(cursor="fleur")

    def pan_view(self, event):
        if self.drag_position is None:
            return
        left, top, right, bottom = self.plot_bounds()
        if right <= left or bottom <= top:
            return
        x, y = self.drag_position
        self.drag_position = event.x, event.y
        axes = self.view_axes.get()
        if axes != "纵轴":
            start, end = self.view_x
            shift = (x - event.x) * (end - start) / (right - left)
            self.view_x = self.keep_inside_capture((start + shift, end + shift))
        if axes != "横轴":
            start, end = self.view_y
            shift = (event.y - y) * (end - start) / (bottom - top)
            self.view_y = start + shift, end + shift
        self.draw_scope()

    def end_pan(self, _event=None):
        self.drag_position = None
        self.plot.config(cursor="")

    def draw_scope(self, _event=None):
        canvas = self.plot
        canvas.delete("all")
        left, top, right, bottom = self.plot_bounds()
        if right <= left or bottom <= top:
            return
        mid = (left + right) / 2
        traces, rate, _, trigger = self.scope_frame or ([], 1, ("LV", "LV"), "")
        x_min, x_max = self.view_x
        y_min, y_max = self.view_y
        x_span, y_span = x_max - x_min, y_max - y_min
        triggered = trigger == "AWG_PE"
        x_zero = 0.5 if triggered else 0.0
        span_ms = TABLE_SIZE / rate * 1000
        for channel, color in zip(CHANNELS, TRACE_COLORS):
            canvas.create_text(left + 75 * (channel - 1), 14, text=f"━ IN{channel}", anchor="w", fill=color)
        for division in range(11):
            x = left + (right - left) * division / 10
            canvas.create_line(x, top, x, bottom, fill="#33475b")
            if traces and division % 2 == 0:
                tick = (x_min + x_span * division / 10 - x_zero) * span_ms
                canvas.create_text(x, bottom + 12, text=f"{tick:.4g}", fill="#dae4ee")
        for division in range(5):
            y = top + (bottom - top) * division / 4
            canvas.create_line(left, y, right, y, fill="#33475b")
            voltage = y_max - y_span * division / 4
            canvas.create_text(left - 6, y, text=f"{voltage:.4g}", anchor="e", fill="#dae4ee")
        if y_min < 0 < y_max:
            zero_y = top + (bottom - top) * y_max / y_span
            canvas.create_line(left, zero_y, right, zero_y, fill="#586f83")
        canvas.create_text(13, top, text="V", fill="#dae4ee")
        canvas.create_text(mid, bottom + 29, text="相对触发时间 (ms)" if triggered else "采样时间 (ms)",
                           fill="#dae4ee")
        if not traces:
            return
        if triggered and x_min <= x_zero <= x_max:
            trigger_x = left + (right - left) * (x_zero - x_min) / x_span
            canvas.create_line(trigger_x, top, trigger_x, bottom, fill="#ffd27a", dash=(4, 4))
        columns = right - left
        for channel, samples, color in zip(CHANNELS, traces, TRACE_COLORS):
            points = self.trace_points(samples, left, columns, top, bottom)
            self.draw_clipped_trace(points, top, bottom, channel, color)

    def trace_points(self, samples, left, width, top, bottom):
        x_min, x_max = self.view_x
        y_min, y_max = self.view_y
        count = len(samples)
        start = max(0, int(x_min * count))
        stop = min(count, int(x_max * count) + 1)
        bucket_size = max(1, int(count * (x_max - x_min) / width))
        for first in range(start, stop, bucket_size):
            segment = samples[first:min(first + bucket_size, stop)]
            if len(segment) > 1:
                indices = sorted({min(range(len(segment)), key=segment.__getitem__),
                                  max(range(len(segment)), key=segment.__getitem__)})
            else:
                indices = (0,)
            for index in indices:
                fraction = ((first + index) / count - x_min) / (x_max - x_min)
                x = left + width * max(0, min(1, fraction))
                y = top + (bottom - top) * (y_max - segment[index]) / (y_max - y_min)
                yield x, y

    def draw_clipped_trace(self, points, top, bottom, channel, color):
        points = iter(points)
        previous = next(points, None)
        line = []
        for current in points:
            x0, y0 = previous
            x1, y1 = current
            previous = current
            if max(y0, y1) < top or min(y0, y1) > bottom:
                continue
            clipped_y0 = max(top, min(bottom, y0))
            clipped_y1 = max(top, min(bottom, y1))
            if y0 != y1:
                slope = (x1 - x0) / (y1 - y0)
                x0, x1 = x0 + slope * (clipped_y0 - y0), x1 + slope * (clipped_y1 - y1)
            if line and line[-2:] != [x0, clipped_y0]:
                self.plot.create_line(*line, fill=color, width=1.4, tags=(f"trace{channel}",))
                line = []
            if not line:
                line.extend((x0, clipped_y0))
            line.extend((x1, clipped_y1))
        if line:
            self.plot.create_line(*line, fill=color, width=1.4, tags=(f"trace{channel}",))

    def set_scope_time_text(self, text):
        self.scope_time.config(state="normal")
        self.scope_time.delete(0, "end")
        self.scope_time.insert(0, text)

    def select_scope_rate(self, _event=None):
        selection = self.rate_selector.get()
        if selection == AUTO_RATE:
            if self.auto_timebase is not None:
                self.set_scope_time_text(self.auto_timebase)
                self.auto_timebase = None
        else:
            if self.auto_timebase is None:
                self.auto_timebase = self.scope_time.get()
            ms_per_div = SCOPE_MS_PER_DIV[0] * RATE_PRESETS[selection]
            self.set_scope_time_text(f"{ms_per_div:.12g}")
            self.scope_time.config(state="readonly")
        self.apply_scope_timebase()

    def apply_scope_timebase(self, _event=None):
        settings = self.scope_settings()
        if settings is not None:
            self.request_timebase(settings[1])

    def request_timebase(self, ms_per_div):
        rate = ADC_RATE / scope_decimation(ms_per_div) / 1_000_000
        if self.scope_running and not self.scope_stopping:
            self.timebase_updates.put(ms_per_div)
            self.scope_status.set(f"正在调整采样率至 {rate:.7g} MS/s…")
        else:
            self.scope_status.set(f"下次采集使用 {rate:.7g} MS/s。")

    def scope_settings(self):
        input_ranges = tuple(self.scope_ranges[channel].get() for channel in CHANNELS)
        selection = self.rate_selector.get()
        if selection != AUTO_RATE:
            return input_ranges, SCOPE_MS_PER_DIV[0] * RATE_PRESETS[selection]
        try:
            ms_per_div = float(self.scope_time.get())
        except ValueError:
            ms_per_div = 0
        low, high = SCOPE_MS_PER_DIV
        if not low <= ms_per_div <= high:
            self.scope_status.set(f"时基范围为 {low:g}–{high:g} ms/格。")
            return None
        return input_ranges, ms_per_div

    def publish_scope(self, *frame):
        self.events.put(("scope", None, frame, True))

    def toggle_scope(self):
        if self.scope_running:
            self.stop_scope()
            return
        host = self.address()
        settings = self.scope_settings()
        if host and settings:
            self.scope_status.set("正在采集 IN1 和 IN2…")
            self.scope_running = True
            self.scope_cancel.clear()
            self.timebase_updates = queue.Queue()
            self.refresh_controls()

            def observe():
                return observe_input(host, settings, self.scope_cancel, self.publish_scope, self.timebase_updates)

            self.run_worker(observe, "scope_done")

    def stop_scope(self):
        self.scope_stopping = True
        self.scope_cancel.set()
        self.refresh_controls()

    def refresh_controls(self):
        busy = self.connecting or any(self.actions.values()) or self.pending_sync is not None or self.scope_running
        self.host.config(state="disabled" if busy or self.closing else "normal")
        self.connect_button.config(state="disabled" if self.connecting or self.closing else "normal")
        for channel, action in self.actions.items():
            pending = channel == 1 and self.pending_sync is not None
            ready = action is None and not pending and not self.closing
            self.start_buttons[channel].config(state="normal" if ready else "disabled")
            can_stop = ready or pending or (action == "output" and not self.cancel[channel].is_set())
            self.stop_buttons[channel].config(state="normal" if can_stop else "disabled")
            suffix = " · 输出中" if action == "output" and not self.cancel[channel].is_set() else ""
            self.output_tabs.tab(channel - 1, text=f"OUT{channel}{suffix}")
        can_observe = not (self.sync_running or self.scope_stopping or self.closing)
        self.scope_button.config(text="停止观察" if self.scope_running else "开始观察",
                                 state="normal" if can_observe else "disabled")

    def run_worker(self, task, completion_event, channel=None):
        def worker():
            try:
                self.events.put((completion_event, channel, task(), True))
            except Exception as error:
                self.events.put((completion_event, channel, str(error), False))

        threading.Thread(target=worker, daemon=True).start()

    def launch(self, channel, action, task, *, sync=False):
        if self.actions[channel] is not None:
            return
        self.actions[channel] = action
        if channel == 1:
            self.sync_running = sync
        self.cancel[channel].clear()
        self.refresh_controls()
        self.run_worker(task, "done", channel)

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
                states = ["开启" if switch_is_on(query, f"OUTPUT{channel}:STATE?") else "关闭"
                          for channel in CHANNELS]
                return f"已连接 {board} · OUT1 {states[0]} · OUT2 {states[1]}"

        self.status.set("正在检查连接…")
        self.connecting = True
        self.refresh_controls()
        self.run_worker(check, "connect_done")

    def output_levels(self, channel):
        entries = self.entries[channel]
        bias = float(entries["bias"].get())
        if self.waveforms[channel].get() == "直流":
            dc = float(entries["dc"].get()) + bias
            return dc, dc
        low, high = (float(entries[key].get()) for key in ("low", "high"))
        return low + bias, high + bias

    def configure_waveform(self, channel):
        waveform = self.waveforms[channel].get()
        inactive = {
            "frequency": waveform in ("直流", "单脉冲"),
            "low": waveform == "直流",
            "high": waveform == "直流",
            "dc": waveform != "直流",
            "duty": waveform != "方波",
            "width": waveform != "单脉冲",
            "edge": waveform not in EDGE_WAVEFORMS,
            "seconds": waveform == "单脉冲",
        }
        for key, disabled in inactive.items():
            self.entries[channel][key].config(state="disabled" if disabled else "normal")
        self.update_level_preview(channel)

    def update_level_preview(self, channel):
        preview = self.level_previews[channel]
        try:
            low, high = self.output_levels(channel)
            if not isfinite(low) or not isfinite(high):
                raise ValueError()
        except ValueError:
            preview.set("请输入有效的电平和偏置。")
            return
        if self.waveforms[channel].get() == "直流":
            warning = "" if -1 <= high <= 1 else "（须在 ±1 V 内）"
            preview.set(f"叠加偏置后：{high:g} V{warning}")
        else:
            warning = "" if -1 <= low < high <= 1 else "（须满足低电平 < 高电平，且在 ±1 V 内）"
            preview.set(f"叠加偏置后：{low:g} 至 {high:g} V{warning}")

    def start(self, channel):
        host = self.address()
        if not host:
            return
        status = self.output_status[channel]
        entries = self.entries[channel]
        waveform = self.waveforms[channel].get()
        dc = waveform == "直流"
        pulse = waveform == "单脉冲"
        try:
            if pulse:
                width_ms = float(entries["width"].get())
                if not 0.001 <= width_ms <= 50_000:
                    status.set("单脉冲宽度须在 0.001 至 50,000 ms 之间。")
                    return
                seconds = width_ms / 500
                frequency = 1 / seconds
            else:
                seconds = float(entries["seconds"].get())
                frequency = 1.0 if dc else float(entries["frequency"].get())
            duty = float(entries["duty"].get()) if waveform == "方波" else 50.0
            edge_ns = float(entries["edge"].get()) if waveform in EDGE_WAVEFORMS else 0.0
            low, high = self.output_levels(channel)
            if not all(isfinite(value) for value in (frequency, low, high, duty, seconds)):
                raise ValueError()
        except ValueError:
            status.set("请在参数框内填写有效数字。")
            return
        if not 0.01 <= frequency <= 50_000_000:
            status.set("频率须在 0.01 至 50,000,000 Hz 之间。")
        elif dc and not -1 <= high <= 1:
            status.set("直流电平叠加偏置后须在 ±1 V 内。")
        elif not dc and not -1 <= low < high <= 1:
            status.set("叠加偏置后的高低电平须在 ±1 V 内，高电平须大于低电平。")
        elif not 0 < duty < 100:
            status.set("占空比须大于 0% 且小于 100%。")
        elif not pulse and not 1 <= seconds <= threading.TIMEOUT_MAX:
            status.set("时长须至少为 1 秒，且在系统计时范围内。")
        else:
            if waveform in EDGE_WAVEFORMS:
                try:
                    edge_intervals(frequency, duty, edge_ns)
                except ValueError as error:
                    status.set(str(error))
                    return
            synced = channel == 1 and self.sync_output.get()
            settings = self.scope_settings() if synced else None
            if synced and settings is None:
                return
            def begin_output():
                if settings is not None:
                    self.scope_frame = None
                    self.draw_scope()
                    self.scope_status.set("等待 OUT1 触发，输出结束后显示本次采样。")
                status.set("正在写入并核对板上参数…")
                self.launch(channel, "output", lambda: output_waveform(
                    host, channel, waveform, frequency, low, high, duty, seconds, self.cancel[channel],
                    lambda message: self.events.put(("progress", channel, message, True)),
                    scope_settings=settings, publish=self.publish_scope, edge_ns=edge_ns,
                ), sync=settings is not None)

            if settings is not None and self.scope_running:
                self.pending_sync = begin_output
                status.set("正在停止自由刷新，随后启动同步输出…")
                self.stop_scope()
            else:
                begin_output()

    def stop(self, channel):
        status = self.output_status[channel]
        action = self.actions[channel]
        if channel == 1 and self.pending_sync is not None:
            self.pending_sync = None
            status.set("已取消同步输出。")
            self.refresh_controls()
            return
        if action == "output":
            self.cancel[channel].set()
            self.refresh_controls()
            status.set(f"正在停止并确认 OUT{channel} 状态…")
        elif action is None:
            host = self.address()
            if not host:
                return

            def stop_output():
                turn_off(host, channel)
                return f"OUT{channel} 已确认关闭。"

            status.set(f"正在关闭 OUT{channel}…")
            self.launch(channel, "stop", stop_output)

    def is_idle(self):
        return not (self.connecting or self.scope_running or any(self.actions.values()))

    def close(self):
        if self.is_idle():
            self.root.destroy()
            return
        self.closing = True
        self.pending_sync = None
        for channel, action in self.actions.items():
            if action == "output":
                self.stop(channel)
        if self.scope_running:
            self.stop_scope()
        self.refresh_controls()

    def poll(self):
        while True:
            try:
                kind, channel, message, success = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                if not self.cancel[channel].is_set():
                    self.output_status[channel].set(message)
                continue
            if kind == "scope":
                self.scope_frame = message
                traces, rate, input_ranges, trigger = message
                label = "OUT1 同步" if trigger == "AWG_PE" else "自由刷新"
                vpp = " · ".join(f"IN{index} {max(samples) - min(samples):.4g} Vpp"
                                 for index, samples in zip(CHANNELS, traces))
                self.scope_status.set(f"{label} · {rate / 1_000_000:.7g} MS/s · "
                                      f"{TABLE_SIZE / rate * 100:.4g} ms/格 · {vpp}")
                key = (rate, input_ranges, trigger)
                previous_key, self.view_key = self.view_key, key
                if previous_key is None or key[1:] != previous_key[1:]:
                    self.reset_view()
                else:
                    if rate != previous_key[0]:
                        self.view_x = (0.0, 1.0)
                    self.draw_scope()
                continue
            if kind == "scope_done":
                self.scope_running = self.scope_stopping = False
                self.scope_status.set("观察已停止。" if success else f"采集失败 · {message}")
                pending, self.pending_sync = self.pending_sync, None
                if pending is not None:
                    if success:
                        pending()
                    else:
                        self.output_status[1].set("采集未确认停止，已取消同步输出。")
            elif kind == "connect_done":
                self.connecting = False
                self.status.set(message if success else f"连接失败 · {message}")
            else:
                if channel == 1:
                    if self.sync_running and self.scope_status.get().startswith("等待 OUT1"):
                        self.scope_status.set("本次无同步波形。")
                    self.sync_running = False
                self.actions[channel] = None
                self.output_status[channel].set(message if success else f"操作失败 · {message}")
            if not success:
                self.closing = False
            if self.closing and self.is_idle():
                self.root.destroy()
                return
            self.refresh_controls()
        self.root.after(75, self.poll)


if __name__ == "__main__":
    window = tk.Tk()
    GeneratorApp(window)
    window.mainloop()
