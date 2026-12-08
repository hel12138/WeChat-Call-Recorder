import os
import sys
import time
import math
import array
import shutil
import winreg
import tempfile
import ctypes
from ctypes import wintypes
import threading
from collections import deque
from datetime import datetime
import tkinter as tk
from tkinter import filedialog, messagebox
import lameenc
import pyaudiowpatch as pyaudio
import win32gui
import win32process

# ================= 1. 核心配置区 =================
SYS_GAIN = 1.2              # 收听到的声音增益
MIC_GAIN = 1.8              # 本机麦克风增益
CHUNK_MS = 120              # 120ms 音频块兼顾超低功耗与流畅度

# 微信通话窗口标题关键词库（兼容新旧版本微信）
WINDOW_KEYWORDS = ["微信音视频通话", "语音通话", "视频通话"]
WECHAT_PROCESSES = {"wechat.exe", "weixin.exe"}

# ================= 2. 轻量级原生工具函数 =================
_kernel32 = ctypes.windll.kernel32
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_pid_name_cache = {}


def disable_windows_call_ducking():
    """无需管理员权限，自动将 Windows 声音->通信设为「不执行任何操作」(UserDuckingPreference=3)"""
    reg_path = r"Software\Microsoft\Multimedia\Audio"
    try:
        key = winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            reg_path,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE
        )
        with key:
            winreg.SetValueEx(key, "UserDuckingPreference", 0, winreg.REG_DWORD, 3)
        return True
    except OSError:
        return False


def get_process_name_fast(pid):
    """直接调用系统内核 API 查询进程名，零额外内存开销"""
    cached = _pid_name_cache.get(pid)
    if cached is not None:
        return cached

    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wintypes.DWORD(260)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            name = os.path.basename(buf.value).lower()
            _pid_name_cache[pid] = name
            return name
        return ""
    finally:
        _kernel32.CloseHandle(handle)


# ================= 3. 全局共享状态 =================
is_calling_flag = False
user_exit_flag = False
BAR_COUNT = 26

ui_state = {
    "status": "waiting",        # waiting | recording | saving | done
    "start_time": 0.0,
    "temp_mp3_path": "",
    "default_filename": "",
    "error_msg": "",
    "ducking_disabled": False,
    "sys_targets": deque([0.0] * BAR_COUNT, maxlen=BAR_COUNT),
    "mic_targets": deque([0.0] * BAR_COUNT, maxlen=BAR_COUNT),
    "device_info": "就绪"
}


class DynamicLevelMapper:
    """自适应峰值跟踪音量映射器，拉开轻声与重音的视觉反差"""
    def __init__(self, noise_floor=0.002, min_peak=0.025, decay=0.94):
        self.noise_floor = noise_floor
        self.min_peak = min_peak
        self.decay = decay
        self.running_peak = min_peak

    def compute(self, float_samples):
        n = len(float_samples)
        if n == 0:
            return 0.0
        sq_sum = sum(x * x for x in float_samples)
        rms = math.sqrt(sq_sum / n)

        if rms <= self.noise_floor:
            self.running_peak = max(self.min_peak, self.running_peak * self.decay)
            return 0.0

        if rms > self.running_peak:
            self.running_peak = rms
        else:
            self.running_peak = max(self.min_peak, self.running_peak * self.decay)

        norm = (rms - self.noise_floor) / max(1e-6, self.running_peak - self.noise_floor)
        norm = min(1.0, max(0.0, norm))
        return norm ** 1.35


class AudioRingBuffer:
    """线程安全音频环形缓冲区，配合声卡硬件回调实现零空转采集"""
    def __init__(self, max_samples):
        self.buffer = deque(maxlen=max_samples)
        self.lock = threading.Lock()

    def push(self, samples_iter):
        with self.lock:
            self.buffer.extend(samples_iter)

    def pop_chunk(self, num_samples):
        with self.lock:
            avail = len(self.buffer)
            take = min(avail, num_samples)
            out = [self.buffer.popleft() for _ in range(take)]

        if take < num_samples:
            out.extend([0.0] * (num_samples - take))
        return out


def generate_default_chinese_name():
    """生成默认汉字日期与具体到分的文件名"""
    now = datetime.now()
    return f"微信通话_{now.month}月{now.day}日{now.hour:02d}点{now.minute:02d}分.mp3"


def check_wechat_window_once():
    """单次扫描桌面是否存在微信独立通话窗口"""
    found = False

    def enum_window_callback(hwnd, _):
        nonlocal found
        if found:
            return
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd).strip()
            if title and any(k in title for k in WINDOW_KEYWORDS):
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if get_process_name_fast(pid) in WECHAT_PROCESSES:
                    found = True

    win32gui.EnumWindows(enum_window_callback, None)
    return found


def window_monitor_worker():
    """超低功耗后台窗口监听线程（带挂断防抖机制）"""
    global is_calling_flag
    miss_count = 0

    while not user_exit_flag and ui_state["status"] in ("waiting", "recording"):
        detected = check_wechat_window_once()
        if detected:
            miss_count = 0
            is_calling_flag = True
        else:
            if is_calling_flag:
                miss_count += 1
                if miss_count >= 2:
                    is_calling_flag = False
        time.sleep(0.8)


def find_universal_audio_devices(p):
    """通用设备识别：直接锁定 Windows 当前激活的默认播放设备（环回）与默认麦克风"""
    wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    wasapi_index = wasapi_info["index"]

    default_spk = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
    selected_loopback = None

    for i in range(p.get_device_count()):
        dev = p.get_device_info_by_index(i)
        if dev["hostApi"] == wasapi_index and dev.get("isLoopbackDevice", False):
            if default_spk["name"] in dev["name"] or dev["name"] in default_spk["name"]:
                selected_loopback = dev
                break

    if selected_loopback is None:
        for i in range(p.get_device_count()):
            dev = p.get_device_info_by_index(i)
            if dev["hostApi"] == wasapi_index and dev.get("isLoopbackDevice", False):
                selected_loopback = dev
                break

    selected_mic = p.get_device_info_by_index(wasapi_info["defaultInputDevice"])
    return selected_loopback, selected_mic


def extract_short_device_name(raw_name):
    """提取简洁的硬件设备名用于右上角状态展示"""
    clean = raw_name.replace("[Loopback]", "").strip()
    if "(" in clean and ")" in clean:
        inner = clean[clean.find("(") + 1:clean.rfind(")")]
        return inner[:14]
    return clean[:14]


def bytes_to_mono_list(raw_bytes, channels):
    """纯标准库将原始 float32 字节流转为单声道列表"""
    arr = array.array('f')
    arr.frombytes(raw_bytes)
    if channels <= 1:
        return arr
    if channels == 2:
        return [(arr[i] + arr[i + 1]) * 0.5 for i in range(0, len(arr), 2)]
    inv_ch = 1.0 / channels
    return [sum(arr[i:i + channels]) * inv_ch for i in range(0, len(arr), channels)]


def resample_if_needed(samples, src_rate, dst_rate, target_len):
    """仅在两端设备采样率不同时执行纯 Python 线性插值重采样"""
    src_len = len(samples)
    if src_rate == dst_rate and src_len == target_len:
        return samples
    if src_len == 0:
        return [0.0] * target_len
    if src_len == 1:
        return [samples[0]] * target_len

    scale = (src_len - 1) / max(1, target_len - 1)
    out = [0.0] * target_len
    for i in range(target_len):
        pos = i * scale
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < src_len:
            out[i] = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
        else:
            out[i] = samples[idx]
    return out


def record_call_to_temp_mp3(temp_filepath):
    """硬件回调采集 + 内置 lameenc 实时编码 MP3（无外部 exe 依赖）"""
    p = pyaudio.PyAudio()
    try:
        loopback_dev, mic_dev = find_universal_audio_devices(p)
        if loopback_dev is None or mic_dev is None:
            raise RuntimeError("未检测到可用的扬声器或麦克风设备，请检查电脑音频设置。")

        sys_rate = int(loopback_dev["defaultSampleRate"])
        sys_channels = max(1, int(loopback_dev["maxInputChannels"]))
        mic_rate = int(mic_dev["defaultSampleRate"])
        mic_channels = max(1, int(mic_dev["maxInputChannels"]))

        out_rate = sys_rate
        sys_chunk = int(sys_rate * CHUNK_MS / 1000)
        mic_chunk = int(mic_rate * CHUNK_MS / 1000)
        out_chunk = sys_chunk

        sys_ring = AudioRingBuffer(max_samples=int(sys_rate * 0.8))
        mic_ring = AudioRingBuffer(max_samples=int(mic_rate * 0.8))

        def sys_callback(in_data, frame_count, time_info, status):
            sys_ring.push(bytes_to_mono_list(in_data, sys_channels))
            return (None, pyaudio.paContinue)

        def mic_callback(in_data, frame_count, time_info, status):
            mic_ring.push(bytes_to_mono_list(in_data, mic_channels))
            return (None, pyaudio.paContinue)

        sys_mapper = DynamicLevelMapper()
        mic_mapper = DynamicLevelMapper()

        ui_state["sys_targets"].extend([0.0] * BAR_COUNT)
        ui_state["mic_targets"].extend([0.0] * BAR_COUNT)
        ui_state["start_time"] = time.time()
        ui_state["device_info"] = extract_short_device_name(loopback_dev["name"])
        ui_state["status"] = "recording"

        encoder = lameenc.Encoder()
        encoder.set_bit_rate(192)
        encoder.set_in_sample_rate(out_rate)
        encoder.set_channels(2)
        encoder.set_quality(2)

        sys_stream = p.open(
            format=pyaudio.paFloat32,
            channels=sys_channels,
            rate=sys_rate,
            input=True,
            input_device_index=loopback_dev["index"],
            frames_per_buffer=sys_chunk,
            stream_callback=sys_callback
        )

        mic_stream = p.open(
            format=pyaudio.paFloat32,
            channels=mic_channels,
            rate=mic_rate,
            input=True,
            input_device_index=mic_dev["index"],
            frames_per_buffer=mic_chunk,
            stream_callback=mic_callback
        )

        sys_stream.start_stream()
        mic_stream.start_stream()

        step_sec = CHUNK_MS / 1000.0
        next_tick = time.perf_counter()

        with open(temp_filepath, "wb") as mp3_file:
            try:
                while is_calling_flag and not user_exit_flag:
                    next_tick += step_sec

                    raw_sys = sys_ring.pop_chunk(sys_chunk)
                    raw_mic = mic_ring.pop_chunk(mic_chunk)

                    sys_aligned = resample_if_needed(raw_sys, sys_rate, out_rate, out_chunk)
                    mic_aligned = resample_if_needed(raw_mic, mic_rate, out_rate, out_chunk)

                    sys_mono = [x * SYS_GAIN for x in sys_aligned]
                    mic_mono = [x * MIC_GAIN for x in mic_aligned]

                    ui_state["sys_targets"].append(sys_mapper.compute(sys_mono))
                    ui_state["mic_targets"].append(mic_mapper.compute(mic_mono))

                    pcm_interleaved = array.array('h')
                    for s, m in zip(sys_mono, mic_mono):
                        left = 0.80 * s + 0.40 * m
                        right = 0.40 * s + 0.80 * m
                        if left > 1.0:
                            left = 1.0
                        elif left < -1.0:
                            left = -1.0
                        if right > 1.0:
                            right = 1.0
                        elif right < -1.0:
                            right = -1.0
                        pcm_interleaved.append(int(left * 32767.0))
                        pcm_interleaved.append(int(right * 32767.0))

                    mp3_bytes = encoder.encode(pcm_interleaved.tobytes())
                    if mp3_bytes:
                        mp3_file.write(mp3_bytes)

                    sleep_time = next_tick - time.perf_counter()
                    if sleep_time > 0:
                        time.sleep(sleep_time)
                    else:
                        next_tick = time.perf_counter()
            finally:
                sys_stream.stop_stream()
                sys_stream.close()
                mic_stream.stop_stream()
                mic_stream.close()

                tail_bytes = encoder.flush()
                if tail_bytes:
                    mp3_file.write(tail_bytes)
    except Exception as exc:
        ui_state["error_msg"] = f"录音过程出现异常：\n{exc}"
    finally:
        p.terminate()


def recording_lifecycle_worker():
    """等待来电 -> 录制本次通话 -> 挂断后通知主线程弹出保存对话框"""
    while not is_calling_flag and not user_exit_flag:
        time.sleep(0.4)

    if user_exit_flag:
        return

    default_name = generate_default_chinese_name()
    temp_path = os.path.join(tempfile.gettempdir(), f"wechat_rec_{int(time.time())}.mp3")

    ui_state["default_filename"] = default_name
    ui_state["temp_mp3_path"] = temp_path

    record_call_to_temp_mp3(temp_path)

    if not user_exit_flag:
        ui_state["status"] = "saving"


class AppleStyleAudioMonitorUI:
    """仿 Apple 灵动岛 / 语音备忘录 60FPS 物理缓动波形悬浮窗"""
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("微信通话采样监控")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.95)

        self.bg_card = "#161618"
        self.bg_header = "#1C1C1E"
        self.border_col = "#2C2C2E"
        self.root.configure(bg=self.border_col)

        self.win_w = 382
        self.win_h = 152
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        pos_x = screen_w - self.win_w - 24
        pos_y = screen_h - self.win_h - 68
        self.root.geometry(f"{self.win_w}x{self.win_h}+{pos_x}+{pos_y}")

        self.context_menu = tk.Menu(self.root, tearoff=0, bg="#2C2C2E", fg="#F5F5F7", activebackground="#0A84FF")
        duck_label = "✓ 已自动关闭系统通信降音" if ui_state["ducking_disabled"] else "手动关闭系统通信降音"
        self.context_menu.add_command(label=duck_label, command=self._reapply_ducking_fix)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="退出录音程序", command=self._force_exit)

        container = tk.Frame(self.root, bg=self.bg_card)
        container.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        self._drag_x = 0
        self._drag_y = 0
        for widget in (self.root, container):
            widget.bind("<Button-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<Button-3>", self._show_context_menu)

        header_frame = tk.Frame(container, bg=self.bg_header, height=32)
        header_frame.pack(fill=tk.X)
        header_frame.pack_propagate(False)
        header_frame.bind("<Button-1>", self._start_drag)
        header_frame.bind("<B1-Motion>", self._on_drag)
        header_frame.bind("<Button-3>", self._show_context_menu)

        self.dot_canvas = tk.Canvas(header_frame, width=16, height=16, bg=self.bg_header, highlightthickness=0)
        self.dot_canvas.pack(side=tk.LEFT, padx=(12, 4), pady=8)
        self.dot_halo = self.dot_canvas.create_oval(2, 2, 14, 14, fill="#2C2C2E", outline="")
        self.dot_core = self.dot_canvas.create_oval(4.5, 4.5, 11.5, 11.5, fill="#FF9F0A", outline="")

        self.title_label = tk.Label(
            header_frame, text="待命 · 等待微信通话...", fg="#F5F5F7", bg=self.bg_header,
            font=("Microsoft YaHei UI", 9, "bold")
        )
        self.title_label.pack(side=tk.LEFT)

        self.close_btn = tk.Label(
            header_frame, text="×", fg="#8E8E93", bg=self.bg_header,
            font=("Microsoft YaHei UI", 12), cursor="hand2"
        )
        self.close_btn.pack(side=tk.RIGHT, padx=(4, 10))
        self.close_btn.bind("<Button-1>", lambda _e: self._force_exit())
        self.close_btn.bind("<Enter>", lambda e: self.close_btn.config(fg="#FF453A"))
        self.close_btn.bind("<Leave>", lambda e: self.close_btn.config(fg="#8E8E93"))

        self.dev_label = tk.Label(
            header_frame, text="防降音已启" if ui_state["ducking_disabled"] else "就绪",
            fg="#8E8E93", bg=self.bg_header, font=("Microsoft YaHei UI", 8)
        )
        self.dev_label.pack(side=tk.RIGHT, padx=6)

        self.canvas = tk.Canvas(container, width=self.win_w - 2, height=118, bg=self.bg_card, highlightthickness=0)
        self.canvas.pack()
        self.canvas.bind("<Button-1>", self._start_drag)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<Button-3>", self._show_context_menu)

        self.canvas.create_line(16, 59, self.win_w - 18, 59, fill="#242426")

        self.sys_bars = self._init_capsule_row(30, "对方", "#0A84FF")
        self.mic_bars = self._init_capsule_row(89, "本机音频", "#30D158")

        self.sys_smooth = [0.0] * BAR_COUNT
        self.mic_smooth = [0.0] * BAR_COUNT
        self._save_dialog_shown = False

    def _reapply_ducking_fix(self):
        ok = disable_windows_call_ducking()
        if ok:
            messagebox.showinfo("设置成功", "已将 Windows 通信音量策略设为「不执行任何操作」（无需管理员权限）。", parent=self.root)
        else:
            messagebox.showwarning("提示", "注册表写入受限，请手动在系统声音->通信中选择「不执行任何操作」。", parent=self.root)

    def _show_context_menu(self, event):
        self.context_menu.tk_popup(event.x_root, event.y_root)

    def _force_exit(self):
        global user_exit_flag
        user_exit_flag = True
        self.root.destroy()

    def _start_drag(self, event):
        self._drag_x = event.x
        self._drag_y = event.y

    def _on_drag(self, event):
        x = self.root.winfo_x() + event.x - self._drag_x
        y = self.root.winfo_y() + event.y - self._drag_y
        self.root.geometry(f"+{x}+{y}")

    def _init_capsule_row(self, y_center, label_text, active_color):
        self.canvas.create_text(
            18, y_center, text=label_text, anchor="w",
            fill="#E5E5EA", font=("Microsoft YaHei UI", 10, "bold")
        )
        start_x = 100
        step_x = 10
        bar_thickness = 4.5
        handles = []

        for idx in range(BAR_COUNT):
            cx = start_x + idx * step_x
            line_id = self.canvas.create_line(
                cx, y_center, cx, y_center,
                width=bar_thickness, fill=active_color, capstyle=tk.ROUND
            )
            handles.append((line_id, cx, y_center))

        return handles

    def _animate_capsule_row(self, handles, smooth_vals, target_deque):
        max_half_h = 18.0
        targets = list(target_deque)

        for i in range(BAR_COUNT):
            target = targets[i]
            cur = smooth_vals[i]

            if target > cur:
                nxt = cur + (target - cur) * 0.45
            else:
                nxt = cur + (target - cur) * 0.18

            if nxt < 0.005:
                nxt = 0.0

            if abs(nxt - cur) > 0.002 or (nxt == 0.0 and cur != 0.0):
                smooth_vals[i] = nxt
                line_id, cx, y_center = handles[i]
                half_h = nxt * max_half_h
                self.canvas.coords(line_id, cx, y_center - half_h, cx, y_center + half_h)

    def _prompt_save_location(self):
        """挂断后弹出 Windows 文件保存路径选择对话框"""
        if ui_state["error_msg"]:
            messagebox.showerror("录音提示", ui_state["error_msg"], parent=self.root)
            ui_state["status"] = "done"
            self.root.destroy()
            return

        self.title_label.config(text="通话结束 · 请选择保存位置")
        self.dot_canvas.itemconfig(self.dot_core, fill="#30D158")
        self.dot_canvas.itemconfig(self.dot_halo, fill="#1B3A24")

        temp_file = ui_state["temp_mp3_path"]
        default_name = ui_state["default_filename"]
        desktop_dir = os.path.join(os.path.expanduser("~"), "Desktop")

        if os.path.exists(temp_file) and os.path.getsize(temp_file) > 0:
            save_path = filedialog.asksaveasfilename(
                parent=self.root,
                title="选择微信通话录音保存位置",
                initialdir=desktop_dir if os.path.exists(desktop_dir) else os.getcwd(),
                initialfile=default_name,
                defaultextension=".mp3",
                filetypes=[("MP3 音频文件", "*.mp3"), ("所有文件", "*.*")]
            )
            if save_path:
                try:
                    shutil.move(temp_file, save_path)
                except Exception:
                    shutil.copy2(temp_file, save_path)
                    os.remove(temp_file)
            else:
                if messagebox.askyesno("未选择路径", f"您取消了路径选择，是否将录音自动保存到桌面？\n文件名：{default_name}", parent=self.root):
                    fallback = os.path.join(desktop_dir, default_name)
                    shutil.move(temp_file, fallback)
                else:
                    try:
                        os.remove(temp_file)
                    except OSError:
                        pass

        ui_state["status"] = "done"
        self.root.destroy()

    def update_loop(self):
        status = ui_state["status"]

        if status == "done" or user_exit_flag:
            self.root.destroy()
            return

        if status == "saving":
            if not self._save_dialog_shown:
                self._save_dialog_shown = True
                self.root.after(100, self._prompt_save_location)
            return

        now = time.time()
        if status == "recording":
            elapsed = int(now - ui_state["start_time"])
            mins, secs = divmod(elapsed, 60)
            self.title_label.config(text=f"正在录制  {mins:02d}:{secs:02d}")
            self.dev_label.config(text=ui_state["device_info"])

            self.dot_canvas.itemconfig(self.dot_core, fill="#FF453A")
            self.dot_canvas.itemconfig(self.dot_halo, fill="#3A1D20")
            pulse = 0.5 + 0.5 * math.sin(now * 4.5)
            halo_r = 4.5 + pulse * 2.5
            self.dot_canvas.coords(self.dot_halo, 8 - halo_r, 8 - halo_r, 8 + halo_r, 8 + halo_r)

            self._animate_capsule_row(self.sys_bars, self.sys_smooth, ui_state["sys_targets"])
            self._animate_capsule_row(self.mic_bars, self.mic_smooth, ui_state["mic_targets"])

            self.root.after(16, self.update_loop)
        else:
            pulse = 0.5 + 0.5 * math.sin(now * 2.5)
            halo_r = 4.5 + pulse * 1.8
            self.dot_canvas.coords(self.dot_halo, 8 - halo_r, 8 - halo_r, 8 + halo_r, 8 + halo_r)
            self.root.after(60, self.update_loop)

    def run(self):
        self.update_loop()
        self.root.mainloop()


def main():
    # 启动即静默修正当前用户的 Windows 通信降音策略（无需管理员权限）
    ui_state["ducking_disabled"] = disable_windows_call_ducking()

    t_mon = threading.Thread(target=window_monitor_worker, daemon=True)
    t_mon.start()

    t_rec = threading.Thread(target=recording_lifecycle_worker, daemon=True)
    t_rec.start()

    app = AppleStyleAudioMonitorUI()
    app.run()

    os._exit(0)


if __name__ == "__main__":
    main()