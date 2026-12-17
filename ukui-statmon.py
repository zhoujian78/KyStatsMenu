#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""KyStatsMenu — 现代化托盘系统监控卡片（麒麟 UKUI）

托盘图标点击 -> 弹出圆角卡片（cairo 自绘），不占桌面、不遮挡。
通过标准 StatusNotifierItem 注册到 ukui-panel 系统托盘。
"""
import os, sys, math, time, collections, traceback, json, sqlite3, logging
import glob, shutil, subprocess, threading
from logging.handlers import RotatingFileHandler
import ctypes as _ct
from ctypes.util import find_library as _find_library

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gio", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Gdk, Gio, GLib, Pango, PangoCairo

# GTK 的 draw 信号与 PangoCairo 都依赖 cairo 外部类型转换器，
# 它由 python3-gi-cairo 提供；缺失时界面会静默白屏，故启动时明确检查。
try:
    gi.require_foreign("cairo")
    CAIRO_FOREIGN_OK = True
except ImportError:
    CAIRO_FOREIGN_OK = False

import cairo
import psutil

WIN_W, WIN_H = 396, 544
CARD = (10, 10, 376, 524)   # x, y, w, h
RADIUS = 20

DARK = dict(
    bg=(0.106, 0.114, 0.137, 0.985), border=(1, 1, 1, 0.10),
    text=(0.925, 0.933, 0.949, 1), dim=(0.60, 0.63, 0.70, 1),
    faint=(0.45, 0.48, 0.55, 1), track=(1, 1, 1, 0.115),
    cpu=(0.431, 0.545, 1.0, 1), mem=(0.204, 0.827, 0.600, 1),
    swap=(0.984, 0.749, 0.141, 1), net=(0.220, 0.741, 0.973, 1),
    disk=(0.655, 0.545, 0.980, 1), temp=(0.984, 0.443, 0.522, 1),
    warn=(1.0, 0.34, 0.38, 1),
)
LIGHT = dict(
    bg=(1, 1, 1, 0.99), border=(0.09, 0.10, 0.14, 0.10),
    text=(0.10, 0.11, 0.14, 1), dim=(0.42, 0.45, 0.52, 1),
    faint=(0.55, 0.58, 0.64, 1), track=(0.09, 0.10, 0.14, 0.105),
    cpu=(0.290, 0.400, 0.980, 1), mem=(0.055, 0.647, 0.435, 1),
    swap=(0.851, 0.596, 0.031, 1), net=(0.024, 0.569, 0.831, 1),
    disk=(0.514, 0.400, 0.937, 1), temp=(0.937, 0.306, 0.400, 1),
    warn=(0.86, 0.16, 0.20, 1),
)

FONT = "Noto Sans CJK SC"
MONO = "Noto Sans Mono"

APP_NAME = "KyStatsMenu"
BAR_W, BAR_H = 330, 30
CONFIG_PATH = os.path.expanduser("~/.config/ukui-statmon/config.json")
HISTORY_PATH = os.path.expanduser("~/.local/share/ukui-statmon/metrics.db")
UI_LOG_PATH = os.path.expanduser("~/.local/state/ukui-statmon/interaction.log")


def _make_ui_log():
    logger = logging.getLogger("ukui-statmon.interaction")
    logger.setLevel(logging.INFO)
    try:
        os.makedirs(os.path.dirname(UI_LOG_PATH), exist_ok=True)
        handler = RotatingFileHandler(UI_LOG_PATH, maxBytes=512 * 1024,
                                      backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(message)s",
                                               datefmt="%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
    except OSError:
        logger.addHandler(logging.StreamHandler(sys.stderr))
    return logger


UI_LOG = _make_ui_log()


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            c = json.load(f)
        if not isinstance(c, dict):
            c = {}
    except Exception:
        c = {}
    if c.get("mode") not in ("card", "bar", "panel"):
        c["mode"] = "card"
    for k in ("bar_x", "bar_y"):
        v = c.get(k)
        c[k] = int(v) if isinstance(v, int) or (isinstance(v, float) and math.isfinite(v)) else None
    items = c.get("bar_items")
    if not isinstance(items, dict):
        items = {}
    if "temp" not in items and ("cpu_temp" in items or "disk_temp" in items):
        items["temp"] = bool(items.get("cpu_temp") or items.get("disk_temp"))
    c["bar_items"] = {k: bool(items.get(k, d)) for k, d in
                      (("cpu", True), ("mem", True), ("temp", True),
                       ("net", True), ("disk", False))}
    v = c.get("interval")
    c["interval"] = int(v) if isinstance(v, (int, float)) and 1 <= v < 61 else 1
    v = c.get("opacity")
    c["opacity"] = round(float(v), 2) if isinstance(v, (int, float)) and 0.2 <= v <= 1 else 0.985
    v = c.get("iface")
    c["iface"] = v.strip() if isinstance(v, str) else ""
    v = c.get("disk_mount")
    c["disk_mount"] = v if isinstance(v, str) and v.startswith("/") else "/"
    v = c.get("temp_warn")
    c["temp_warn"] = int(v) if isinstance(v, (int, float)) and 30 <= v < 121 else 80
    ci = c.get("card_items")
    if not isinstance(ci, dict):
        ci = {}
    c["card_items"] = {k: bool(ci.get(k, True)) for k in
                       ("cpu", "mem", "swap", "net", "disk", "temp", "uptime")}
    return c


def save_config(c):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(c, f)
        os.replace(tmp, CONFIG_PATH)
    except Exception:
        traceback.print_exc()


class HistoryStore:
    """Small persistent time series store; samples are recorded once per minute."""
    def __init__(self, path=HISTORY_PATH):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=2)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS samples ("
                          "ts REAL NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS samples_metric_ts "
                          "ON samples(metric, ts)")
        self.conn.commit()
        self.last_record = 0.0
        self.last_purge = 0.0

    def record(self, sampler, now=None):
        now = time.time() if now is None else now
        if now - self.last_record < 60:
            return
        vals = [("cpu.pct", sampler.cpu),
                ("memory.pct", sampler.mem.percent),
                ("swap.pct", sampler.swap.percent),
                ("net.rx_bps", sampler.rx), ("net.tx_bps", sampler.tx),
                ("disk.read_bps", sampler.dread), ("disk.write_bps", sampler.dwrite),
                ("disk.used_pct", sampler.du.percent)]
        vals.extend(("temp." + str(name).lower().replace(" ", "_"), value)
                    for name, value in sampler.temps)
        try:
            with self.conn:
                self.conn.executemany("INSERT INTO samples(ts,metric,value) VALUES(?,?,?)",
                                      [(now, metric, float(value)) for metric, value in vals])
                if now - self.last_purge >= 86400:
                    self.conn.execute("DELETE FROM samples WHERE ts < ?", (now - 30 * 86400,))
                    self.last_purge = now
            self.last_record = now
        except sqlite3.Error:
            traceback.print_exc()

    def query(self, metric, since):
        return self.conn.execute(
            "SELECT ts,value FROM samples WHERE metric=? AND ts>=? ORDER BY ts",
            (metric, since)).fetchall()

    def clear(self):
        with self.conn:
            self.conn.execute("DELETE FROM samples")

    def close(self):
        self.conn.close()

    def metrics(self):
        return [row[0] for row in self.conn.execute(
            "SELECT DISTINCT metric FROM samples WHERE metric LIKE 'temp.%' ORDER BY metric")]


def _disk_device_paths():
    """List physical block devices; skip partitions and virtual loop/ram devices."""
    skip = ("loop", "ram", "zram", "dm-", "md", "sr")
    result = []
    for sys_path in sorted(glob.glob("/sys/block/*")):
        name = os.path.basename(sys_path)
        if name.startswith(skip) or not os.path.exists(os.path.join(sys_path, "device")):
            continue
        path = "/dev/" + name
        if os.path.exists(path):
            result.append(path)
    return result


def _smartctl_read(device):
    """Read one disk's smartctl JSON, prompting through Polkit only if needed."""
    smartctl = shutil.which("smartctl") or shutil.which(
        "smartctl", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if not smartctl:
        return None, "未安装 smartmontools（smartctl）"

    def run(command):
        try:
            p = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, timeout=25, check=False)
            try:
                data = json.loads(p.stdout) if p.stdout.strip() else None
            except (ValueError, TypeError):
                data = None
            if not isinstance(data, dict):
                return None, p.stderr.strip()
            info = data.get("smartctl", {})
            if info.get("exit_status", p.returncode) & 0x03 or p.returncode < 0:
                messages = [message["string"] for message in info.get("messages", [])
                            if message.get("string")]
                return None, "\n".join(messages) or p.stderr.strip()
            return data, ""
        except subprocess.TimeoutExpired:
            return None, "读取超时"
        except OSError as exc:
            return None, str(exc)

    data, error = run([smartctl, "-j", "-a", device])
    denied = any(reason in error.lower() for reason in
                 ("permission denied", "operation not permitted", "access denied"))
    if data is None and denied and os.access("/usr/bin/pkexec", os.X_OK):
        system_smartctl = shutil.which("smartctl", path="/usr/sbin:/usr/bin:/sbin:/bin")
        if system_smartctl:
            data, error = run(["/usr/bin/pkexec", "--disable-internal-agent",
                               system_smartctl, "-j", "-a", device])
    if data is None:
        if denied:
            return None, "无法完成管理员认证或读取 SMART。{}".format(error)
        return None, error or "smartctl 未返回 SMART 数据"
    return data, ""


def _smart_value(value):
    if isinstance(value, dict):
        return value.get("value", value.get("hours"))
    return value


def _smart_summary(device, data):
    """Map smartctl JSON into compact labels shared by NVMe and ATA disks."""
    basic = [("设备", device)]
    for label, key in (("型号", "model_name"), ("序列号", "serial_number"),
                       ("固件", "firmware_version")):
        value = data.get(key)
        if value:
            basic.append((label, str(value).strip()))
    capacity_info = data.get("user_capacity", {})
    capacity = _smart_value(capacity_info)
    if capacity is None and isinstance(capacity_info, dict):
        capacity = capacity_info.get("bytes")
    if capacity is not None:
        basic.append(("容量", fmt_size(float(capacity))))

    rows = []
    health = data.get("smart_status", {}).get("passed")
    if health is not None:
        rows.append(("健康状态", "正常" if health else "警告"))

    nvme = data.get("nvme_smart_health_information_log") or {}
    temp = _smart_value(nvme.get("temperature"))
    if temp is None:
        temp = _smart_value((data.get("temperature", {}) or {}).get("current"))
    if temp is not None:
        rows.append(("温度", "{} °C".format(temp)))
    for index, value in enumerate(nvme.get("temperature_sensors", []), 1):
        value = _smart_value(value)
        if value is not None:
            rows.append(("传感器温度 {}".format(index), "{} °C".format(value)))
    max_temp = _smart_value(nvme.get("warning_temp_time"))
    if max_temp:
        rows.append(("警告温度累计", "{} 分钟".format(max_temp)))

    used = _smart_value(nvme.get("percentage_used"))
    if used is not None:
        rows.append(("已用寿命", "{}%".format(used)))
        rows.append(("剩余寿命估算", "{}%".format(max(0, 100 - int(used)))))
    spare = _smart_value(nvme.get("available_spare"))
    if spare is not None:
        rows.append(("可用备用空间", "{}%".format(spare)))

    power_hours = _smart_value(nvme.get("power_on_hours"))
    if power_hours is None:
        power_hours = _smart_value((data.get("power_on_time", {}) or {}).get("hours"))
    if power_hours is not None:
        rows.append(("通电时间", "{} 小时".format(power_hours)))
    power_cycles = _smart_value(nvme.get("power_cycles", data.get("power_cycle_count")))
    if power_cycles is not None:
        rows.append(("通电次数", "{}".format(power_cycles)))

    units = 512000.0  # NVMe Data Units are 1000 × 512 bytes.
    for label, key in (("累计读取", "data_units_read"),
                       ("累计写入", "data_units_written")):
        value = _smart_value(nvme.get(key))
        if value is not None:
            rows.append((label, fmt_size(float(value) * units)))
    for label, key in (("介质错误", "media_errors"),
                       ("错误日志条目", "num_err_log_entries"),
                       ("非正常关机", "unsafe_shutdowns"),
                       ("关键警告位", "critical_warning")):
        value = _smart_value(nvme.get(key))
        if value is not None:
            rows.append((label, "0（无）" if key == "critical_warning" and int(value) == 0
                         else str(value)))

    ata = data.get("ata_smart_attributes", {}).get("table", [])
    aliases = {5: "重新分配扇区", 9: "通电时间", 12: "通电次数",
               187: "不可恢复错误", 194: "温度", 197: "待处理扇区",
               198: "离线不可恢复", 199: "接口 CRC 错误"}
    present = {label for label, _value in rows}
    for attr in ata:
        label = aliases.get(attr.get("id"))
        raw = attr.get("raw", {})
        value = _smart_value(raw)
        if label and value is not None and label not in present:
            shown = "{} °C".format(value) if attr.get("id") == 194 else str(value)
            rows.append((label, shown))
            present.add(label)
    return basic, rows


def fmt_rate_short(n):
    if n < 1024:
        return "%.0fB" % n
    if n < 1024 ** 2:
        return "%.1fK" % (n / 1024.0)
    if n < 1024 ** 3:
        return "%.1fM" % (n / 1024.0 ** 2)
    return "%.2fG" % (n / 1024.0 ** 3)


_SETTINGS = {}


def _settings(schema):
    s = _SETTINGS.get(schema)
    if s is None:
        s = Gio.Settings.new(schema)
        _SETTINGS[schema] = s
    return s


def gs_str(schema, key, default=""):
    try:
        v = _settings(schema).get_string(key)
        return v if v is not None else default
    except Exception:
        return default


def gs_bool(schema, key, default=False):
    try:
        return _settings(schema).get_boolean(key)
    except Exception:
        return default


def is_dark():
    if "STATMON_DARK" in os.environ:
        return os.environ["STATMON_DARK"] == "1"
    style = gs_str("org.ukui.style", "style-name", "")
    if "dark" in style.lower():
        return True
    if "light" in style.lower():
        return False
    return bool(gs_bool("org.ukui.SettingsDaemon.plugins.color", "dark-mode", False))


def accent():
    raw = gs_str("org.ukui.style", "theme-color", "").strip()
    try:
        parts = [float(x) for x in raw.split(",")]
        if len(parts) >= 3:
            r, g, b = parts[0], parts[1], parts[2]
            if max(r, g, b) > 1.0:
                r, g, b = r / 255.0, g / 255.0, b / 255.0
            return (r, g, b, 1.0)
    except Exception:
        pass
    return (0.47, 0.45, 0.96, 1.0)


def ui_scale(screen):
    try:
        res = screen.get_resolution()
    except Exception:
        res = None
    s = (res or 96.0) / 96.0
    return max(0.75, min(s, 3.0))


def rr(cr, x, y, w, h, r):
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def make_layout(cr, s, size, bold=False, family=FONT, spacing=None):
    layout = PangoCairo.create_layout(cr)
    fd = Pango.FontDescription()
    fd.set_family(family)
    fd.set_absolute_size(int(round(size * 4 / 3 * Pango.SCALE)))
    fd.set_weight(Pango.Weight.BOLD if bold else Pango.Weight.NORMAL)
    layout.set_font_description(fd)
    layout.set_text(s, -1)
    if spacing is not None:
        layout.set_spacing(int(spacing * Pango.SCALE))
    return layout


def text(cr, x, y, s, size=11, bold=False, color=(0, 0, 0, 1),
         align="left", family=FONT, spacing=None):
    layout = make_layout(cr, s, size, bold, family, spacing)
    w, h = layout.get_pixel_size()
    if align == "right":
        x -= w
    elif align == "center":
        x -= w / 2.0
    cr.set_source_rgba(*color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    return w, h


def fmt_rate(n):
    if n < 1024:
        return "%.0f B/s" % n
    if n < 1024 ** 2:
        return "%.1f KB/s" % (n / 1024.0)
    if n < 1024 ** 3:
        return "%.1f MB/s" % (n / 1024.0 ** 2)
    return "%.2f GB/s" % (n / 1024.0 ** 3)


def fmt_size(n):
    if n < 1024 ** 3:
        return "%.0f MB" % (n / 1024.0 ** 2)
    return "%.1f GB" % (n / 1024.0 ** 3)


def fmt_uptime(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m = sec // 60
    if d:
        return "%d 天 %d 小时" % (d, h)
    if h:
        return "%d 小时 %d 分" % (h, m)
    return "%d 分钟" % m


def temp_color(v, warn, pal):
    """温度达到告警阈值时返回醒目告警色。"""
    if v is not None and v >= warn:
        return pal.get("warn", pal["temp"])
    return pal["temp"]


def temp_label(name):
    s = (name or "").lower()
    if "nvme" in s or "ssd" in s or "drivetemp" in s:
        return "SSD"
    if "core" in s or "cpu" in s or "package" in s or "k10temp" in s or "tz" in s:
        return "CPU"
    if "mt79" in s or "wifi" in s or "phy" in s:
        return "WIFI"
    return (name or "N/A").upper()[:5]


_ICON_CACHE = {}
_PIXMAP_CACHE = None


def make_icon_pix(size):
    if size in _ICON_CACHE:
        return _ICON_CACHE[size]
    from PIL import Image, ImageDraw
    S = size * 4
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.25), fill=(124, 118, 245, 255))
    for i, h in enumerate((0.27, 0.44, 0.60)):
        w = int(S * 0.12)
        x0 = int(S * 0.21) + i * int(S * 0.19)
        hh = int(S * h)
        d.rounded_rectangle([x0, S - int(S * 0.18) - hh, x0 + w, S - int(S * 0.18)],
                            radius=int(w * 0.45), fill=(255, 255, 255, 245))
    out = im.resize((size, size), Image.LANCZOS)
    _ICON_CACHE[size] = out
    return out


def icon_pixmaps():
    global _PIXMAP_CACHE
    if _PIXMAP_CACHE is not None:
        return _PIXMAP_CACHE
    pixmaps = []
    for size in (22, 24, 48):
        im = make_icon_pix(size)
        buf = bytearray()
        for (r, g, b, a) in im.getdata():
            buf += bytes((a, r, g, b))
        pixmaps.append((size, size, bytes(buf)))
    _PIXMAP_CACHE = pixmaps
    return pixmaps


def default_iface():
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if len(p) > 2 and p[1] == "00000000":
                    return p[0]
    except Exception:
        pass
    try:
        for name, st in psutil.net_if_stats().items():
            if name != "lo" and st.isup:
                return name
    except Exception:
        pass
    return "wlan0"


class Sampler:
    def __init__(self, iface="", disk_mount="/"):
        n = psutil.cpu_count() or 1
        self.cores = [0.0] * n
        self.cpu = 0.0
        self.mem = psutil.virtual_memory()
        self.swap = psutil.swap_memory()
        self.iface_cfg = iface          # "" 表示自动选择默认网卡
        self.iface = iface or default_iface()
        self._probe_t = time.time()
        self.prev_net = None
        self.prev_disk = None
        self.prev_t = time.time()
        self.rx = self.tx = 0.0
        self.dread = self.dwrite = 0.0
        self.temps = []
        self.disk_mount = disk_mount
        try:
            self.du = psutil.disk_usage(disk_mount)
        except Exception:
            self.disk_mount = "/"
            self.du = psutil.disk_usage("/")
        self.uptime = 0.0
        self.h_cpu = collections.deque(maxlen=64)
        self.h_rx = collections.deque(maxlen=64)
        self.h_tx = collections.deque(maxlen=64)
        try:
            psutil.cpu_percent(None, percpu=True)
        except Exception:
            pass
        self.sample()

    def read_temps(self):
        out = []
        try:
            t = psutil.sensors_temperatures() or {}
            for chip, entries in t.items():
                for e in entries:
                    if e.current is None:
                        continue
                    label = e.label or chip
                    if label.lower() in ("composite", "temp1", ""):
                        label = chip
                    out.append((label, float(e.current)))
        except Exception:
            pass
        if not out:
            import glob
            for p in sorted(glob.glob("/sys/class/hwmon/hwmon*/temp*_input"))[:6]:
                try:
                    with open(p) as f:
                        v = int(f.read().strip()) / 1000.0
                    d = os.path.dirname(p)
                    with open(os.path.join(d, "name")) as f:
                        name = f.read().strip()
                    if 0 < v < 120:
                        out.append((name, v))
                except Exception:
                    continue
        best = {}
        for n, v in out:
            k = temp_label(n)
            if k not in best or v > best[k]:
                best[k] = v
        order = ["CPU", "SSD", "WIFI"]
        keys = [k for k in order if k in best] + [k for k in best if k not in order]
        return [(k, best[k]) for k in keys][:3]

    def sample(self):
        now = time.time()
        dt = max(now - self.prev_t, 0.001)
        try:
            per = psutil.cpu_percent(None, percpu=True)
            if per:
                self.cores = per
                self.cpu = sum(per) / len(per)
        except Exception:
            pass
        try:
            self.mem = psutil.virtual_memory()
            self.swap = psutil.swap_memory()
        except Exception:
            pass
        rx = tx = 0.0
        previous_net = self.prev_net
        self.prev_net = None
        try:
            counters = psutil.net_io_counters(pernic=True)
            ni = counters.get(self.iface)
            if not self.iface_cfg and (ni is None or now - self._probe_t > 30):
                self._probe_t = now
                new = default_iface()
                if new in counters and new != self.iface:
                    self.iface = new
                    previous_net = None
                    self.h_rx.clear()
                    self.h_tx.clear()
                    ni = counters[new]
            if ni is not None:
                if previous_net is not None and previous_net[0] == self.iface:
                    prev = previous_net[1]
                    rx = max(ni.bytes_recv - prev.bytes_recv, 0) / dt
                    tx = max(ni.bytes_sent - prev.bytes_sent, 0) / dt
                self.prev_net = (self.iface, ni)
        except Exception:
            pass
        self.rx, self.tx = rx, tx
        try:
            di = psutil.disk_io_counters()
            if di is not None:
                if self.prev_disk is not None:
                    self.dread = max(di.read_bytes - self.prev_disk.read_bytes, 0) / dt
                    self.dwrite = max(di.write_bytes - self.prev_disk.write_bytes, 0) / dt
                self.prev_disk = di
        except Exception:
            pass
        self.prev_t = now
        self.h_cpu.append(self.cpu)
        self.h_rx.append(rx)
        self.h_tx.append(tx)
        self.temps = self.read_temps()
        try:
            self.du = psutil.disk_usage(self.disk_mount)
        except Exception:
            pass
        try:
            self.uptime = now - psutil.boot_time()
        except Exception:
            pass


def spark(cr, x, y, w, h, vals, vmax, color):
    vals = list(vals)
    if len(vals) < 2:
        return
    vmax = max(vmax, 1e-9)
    n = len(vals)
    step = w / float(n - 1)
    pts = []
    for i, v in enumerate(vals):
        r = min(max(v, 0.0) / vmax, 1.0)
        pts.append((x + i * step, y + h - r * h))
    cr.move_to(pts[0][0], y + h)
    for px, py in pts:
        cr.line_to(px, py)
    cr.line_to(pts[-1][0], y + h)
    cr.close_path()
    g = cairo.LinearGradient(0, y, 0, y + h)
    g.add_color_stop_rgba(0.0, color[0], color[1], color[2], 0.46)
    g.add_color_stop_rgba(1.0, color[0], color[1], color[2], 0.03)
    cr.set_source(g)
    cr.fill()
    cr.move_to(*pts[0])
    for p in pts[1:]:
        cr.line_to(*p)
    cr.set_source_rgba(color[0], color[1], color[2], 0.95)
    cr.set_line_width(1.7)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.stroke()


def bar(cr, x, y, w, h, ratio, color, pal):
    rr(cr, x, y, w, h, h / 2.0)
    cr.set_source_rgba(*pal["track"])
    cr.fill()
    ratio = min(max(ratio, 0.0), 1.0)
    if ratio > 0.001:
        fw = max(w * ratio, h)
        rr(cr, x, y, fw, h, h / 2.0)
        cr.set_source_rgba(*color)
        cr.fill()


def lw_of(cr, s, size, bold=False, family=FONT):
    return make_layout(cr, s, size, bold, family).get_pixel_size()[0]


_ASCENT = {}


def ascent_of(cr, size, bold=False, family=FONT):
    a = _ASCENT.get((size, bold, family))
    if a is None:
        lay = make_layout(cr, "100", size, bold, family)
        a = -lay.get_line(0).get_extents()[1].y / Pango.SCALE
        _ASCENT[(size, bold, family)] = a
    return a


def ink_bottom(cr, s, size, bold=False, family=FONT):
    lay = make_layout(cr, s, size, bold, family)
    ir, _ = lay.get_line(0).get_extents()
    return ascent_of(cr, size, bold, family) + (ir.y + ir.height) / Pango.SCALE


def pill(cr, x, y, label, value, color, pal):
    size, pad, sep = 9, 9, "  "
    lw = lw_of(cr, label + sep, size)
    vw = lw_of(cr, value, size, bold=True)
    w = lw + vw + pad * 2
    h = 22
    rr(cr, x, y, w, h, 11)
    cr.set_source_rgba(color[0], color[1], color[2], 0.14)
    cr.fill()
    rr(cr, x, y, w, h, 11)
    cr.set_source_rgba(color[0], color[1], color[2], 0.34)
    cr.set_line_width(1)
    cr.stroke()
    text(cr, x + pad, y + 2, label + sep, size=size, color=pal["dim"])
    text(cr, x + pad + lw, y + 2, value, size=size, bold=True, color=color)
    return w


def draw_status_icon(cr, x, y, size, kind, color):
    """Draw the matching WinStatMenu Lucide-style metric glyphs in Cairo."""
    cr.save()
    cr.translate(x, y)
    cr.scale(size / 24.0, size / 24.0)
    cr.set_source_rgba(*color)
    cr.set_line_width(2)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    if kind == "cpu":
        rr(cr, 4, 4, 16, 16, 2); cr.stroke()
        rr(cr, 9, 9, 6, 6, 1); cr.stroke()
        for px in (9, 15):
            cr.move_to(px, 2); cr.line_to(px, 4)
            cr.move_to(px, 20); cr.line_to(px, 22)
        for py in (9, 15):
            cr.move_to(2, py); cr.line_to(4, py)
            cr.move_to(20, py); cr.line_to(22, py)
        cr.stroke()
    elif kind == "memory":
        rr(cr, 2, 5, 20, 13, 2); cr.stroke()
        cr.move_to(2, 14); cr.line_to(22, 14); cr.stroke()
        for px in (6, 10, 14, 18):
            cr.move_to(px, 15); cr.line_to(px, 19)
        for px in (8, 12, 16):
            cr.move_to(px, 8); cr.line_to(px, 11)
        cr.stroke()
    elif kind == "thermometer":
        cr.move_to(14, 14.5); cr.line_to(14, 4)
        cr.arc(12, 4, 2, 0, math.pi)
        cr.line_to(10, 14.5)
        cr.arc(12, 18, 4, math.pi, math.pi * 2)
        cr.close_path(); cr.stroke()
        cr.move_to(12, 16); cr.line_to(12, 19); cr.stroke()
    elif kind == "disk":
        rr(cr, 2, 4, 20, 16, 2); cr.stroke()
        cr.move_to(22, 12); cr.line_to(2, 12); cr.stroke()
        for px in (6, 10):
            cr.arc(px, 16, 0.7, 0, math.pi * 2)
        cr.stroke()
    cr.restore()


# 状态条拖动所需的事件掩码。GTK3 在 X11 走 XInput2，motion 事件的按钮
# 状态位与事件选择在部分会话下会偶发缺失或被重置，因此显式补齐
# BUTTON1_MOTION_MASK，并在 realize / 每次 map 后重新声明；on_motion 也不再
# 依赖 e.state 的按钮位。（1.0.3）
#
# 1.0.4 实测修正：「运行中突然拖不动 / 隐藏再显示就好」的主因其实不是掩码，
# 而是 X11 输入层。本机是 Wayland 会话 + Xwayland，_NET_WM_STATE_ABOVE 只让
# compositor 把状态条画在最上层（看得见），X11 的鼠标事件仍按 Xwayland 内部
# 窗口堆叠顺序派发。任何在状态条之后映射/重建的窗口（典型：Electron 应用
# 最大化后覆盖 (0,0) 全屏）会压住状态条区域，于是点击/双击被它截获。
# 重新映射（hide/show）会把状态条插回 X11 堆叠顶部，同时让 WM 重新应用
# ABOVE —— 这正是手动隐藏/显示能恢复的原因。下面把它自动化。
BAR_EVENT_MASK = (Gdk.EventMask.BUTTON_PRESS_MASK
                  | Gdk.EventMask.BUTTON_RELEASE_MASK
                  | Gdk.EventMask.BUTTON1_MOTION_MASK
                  | Gdk.EventMask.BUTTON_MOTION_MASK
                  | Gdk.EventMask.POINTER_MOTION_MASK)


# --- X11 输入层守护（仅 X11/Xwayland 后端生效，其余后端自动跳过）---------
class _X11WinAttrs(_ct.Structure):
    _fields_ = [
        ("x", _ct.c_int), ("y", _ct.c_int),
        ("width", _ct.c_int), ("height", _ct.c_int),
        ("border_width", _ct.c_int), ("depth", _ct.c_int),
        ("visual", _ct.c_void_p), ("root", _ct.c_ulong),
        ("_class", _ct.c_int), ("bit_gravity", _ct.c_int),
        ("win_gravity", _ct.c_int), ("backing_store", _ct.c_int),
        ("backing_planes", _ct.c_ulong), ("backing_pixel", _ct.c_ulong),
        ("save_under", _ct.c_int), ("colormap", _ct.c_ulong),
        ("map_installed", _ct.c_int), ("map_state", _ct.c_int),
        ("all_event_masks", _ct.c_long), ("your_event_mask", _ct.c_long),
        ("do_not_propagate_mask", _ct.c_long),
        ("override_redirect", _ct.c_int), ("screen", _ct.c_void_p),
    ]


class _X11ErrorEvent(_ct.Structure):
    _fields_ = [("type", _ct.c_int), ("display", _ct.c_void_p),
                ("resourceid", _ct.c_ulong), ("serial", _ct.c_ulong),
                ("error_code", _ct.c_ubyte)]


_X11ErrorHandler = _ct.CFUNCTYPE(_ct.c_int, _ct.c_void_p, _ct.POINTER(_X11ErrorEvent))


class X11InputGuard:
    """只读检查状态条是否仍是自身区域最上层的 X11 可视图窗口。

    XRaiseWindow / 重新声明 ABOVE / 激活窗口在本会话里都无法改变 Xwayland
    内部堆叠顺序，只有重新映射才会把窗口插回顶部，所以这里只做检测。
    """

    def __init__(self):
        self.x11 = None
        self.dpy = None
        self.root = None
        self._last_overlap_wid = None
        self._last_overlap_log = 0.0
        try:
            lib = _find_library("X11")
            if not lib:
                return
            x = _ct.CDLL(lib)
            x.XOpenDisplay.restype = _ct.c_void_p
            x.XOpenDisplay.argtypes = [_ct.c_char_p]
            x.XDefaultRootWindow.restype = _ct.c_ulong
            x.XDefaultRootWindow.argtypes = [_ct.c_void_p]
            x.XQueryTree.restype = _ct.c_int
            x.XQueryTree.argtypes = [
                _ct.c_void_p, _ct.c_ulong,
                _ct.POINTER(_ct.c_ulong), _ct.POINTER(_ct.c_ulong),
                _ct.POINTER(_ct.POINTER(_ct.c_ulong)),
                _ct.POINTER(_ct.c_uint)]
            x.XGetWindowAttributes.restype = _ct.c_int
            x.XGetWindowAttributes.argtypes = [
                _ct.c_void_p, _ct.c_ulong, _ct.POINTER(_X11WinAttrs)]
            x.XTranslateCoordinates.restype = _ct.c_int
            x.XTranslateCoordinates.argtypes = [
                _ct.c_void_p, _ct.c_ulong, _ct.c_ulong,
                _ct.c_int, _ct.c_int, _ct.POINTER(_ct.c_int),
                _ct.POINTER(_ct.c_int), _ct.POINTER(_ct.c_ulong)]
            x.XFree.restype = _ct.c_int
            x.XFree.argtypes = [_ct.c_void_p]
            x.XRaiseWindow.argtypes = [_ct.c_void_p, _ct.c_ulong]
            x.XSync.argtypes = [_ct.c_void_p, _ct.c_int]
            x.XUnmapWindow.argtypes = [_ct.c_void_p, _ct.c_ulong]
            x.XMapRaised.argtypes = [_ct.c_void_p, _ct.c_ulong]
            dpy = x.XOpenDisplay(None)
            if not dpy:
                return
            x.XSetErrorHandler.argtypes = [_X11ErrorHandler]
            x.XSetErrorHandler.restype = _X11ErrorHandler

            @_X11ErrorHandler
            def handle_error(display, event):
                if display == dpy and event.contents.error_code == 3:  # BadWindow
                    return 0
                return previous_handler(display, event)

            previous_handler = x.XSetErrorHandler(handle_error)
            self._error_handler = handle_error  # Keep the C callback alive.
            self.x11, self.dpy, self.root = x, dpy, x.XDefaultRootWindow(dpy)
        except Exception:
            self.x11 = None

    @property
    def available(self):
        return self.x11 is not None

    def covered(self, xid, ignore=()):
        """返回 (found, covered)。

        covered=True 表示有更上层的、已映射的窗口与本窗口区域相交；
        此时 X11 会把该区域的鼠标事件投递给它而不是状态条。
        """
        x = self.x11
        if x is None or not xid:
            return False, False
        r, p, n = _ct.c_ulong(), _ct.c_ulong(), _ct.c_uint()
        kids = _ct.POINTER(_ct.c_ulong)()
        if not x.XQueryTree(self.dpy, self.root, _ct.byref(r), _ct.byref(p),
                            _ct.byref(kids), _ct.byref(n)):
            return False, False
        try:
            rows = []
            for i in range(n.value):
                wid = kids[i]
                a = _X11WinAttrs()
                if not x.XGetWindowAttributes(self.dpy, wid, _ct.byref(a)):
                    continue
                dx, dy, child = _ct.c_int(), _ct.c_int(), _ct.c_ulong()
                if not x.XTranslateCoordinates(self.dpy, wid, self.root, 0, 0,
                                               _ct.byref(dx), _ct.byref(dy),
                                               _ct.byref(child)):
                    continue
                rows.append((i, wid, dx.value, dy.value,
                             a.width, a.height, a.map_state))
            me = next((row for row in rows if row[1] == xid), None)
            if me is None or me[6] != 2:      # IsViewable
                return False, False
            mx, my, mw, mh = me[2], me[3], me[4], me[5]
            for i, wid, gx, gy, gw, gh, ms in rows:
                if i <= me[0] or ms != 2 or wid == xid or wid in ignore:
                    continue
                if (gx < mx + mw and gx + gw > mx
                        and gy < my + mh and gy + gh > my):
                    now = time.monotonic()
                    if wid != self._last_overlap_wid or now - self._last_overlap_log >= 30:
                        UI_LOG.info("bar overlap self=0x%x %d,%d %dx%d blocker=0x%x %d,%d %dx%d",
                                    xid, mx, my, mw, mh, wid, gx, gy, gw, gh)
                        self._last_overlap_log = now
                    self._last_overlap_wid = wid
                    return True, True
            self._last_overlap_wid = None
            return True, False
        finally:
            x.XFree(_ct.cast(kids, _ct.c_void_p))


class StatusBar:
    def __init__(self, app):
        self.app = app
        self._drag = None
        self._double_click = False
        self._pressed_item = None
        self._blank_click_source = 0
        self._last_input = 0.0
        self._hitboxes = {}
        self._fit_w = BAR_W
        w = self.win = Gtk.Window(type=Gtk.WindowType.POPUP)
        w.set_decorated(False)
        w.set_resizable(False)
        w.set_skip_taskbar_hint(True)
        w.set_skip_pager_hint(True)
        w.set_keep_above(True)
        w.set_accept_focus(False)
        w.set_app_paintable(True)
        hint = os.environ.get("STATMON_HINT", "utility")
        w.set_type_hint({"utility": Gdk.WindowTypeHint.UTILITY,
                         "dock": Gdk.WindowTypeHint.DOCK,
                         "dialog": Gdk.WindowTypeHint.DIALOG,
                         "normal": Gdk.WindowTypeHint.NORMAL}.get(hint, Gdk.WindowTypeHint.UTILITY))
        self._measure_layout()
        w.set_default_size(round(self._fit_w * app.s), round(BAR_H * app.s))
        w.set_size_request(round(self._fit_w * app.s), round(BAR_H * app.s))
        screen = w.get_screen()
        screen.connect("monitors-changed", self._on_screen_changed)
        screen.connect("size-changed", self._on_screen_changed)
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            w.set_visual(visual)
        w.add_events(BAR_EVENT_MASK)
        w.connect("draw", self.on_draw)
        w.connect("button-press-event", self.on_press)
        w.connect("motion-notify-event", self.on_motion)
        w.connect("button-release-event", self.on_release)
        w.connect("map-event", self.on_map)
        w.realize()
        # realize 后再声明一次：此时会走 GTK 的 gdk_window_set_events 路径，
        # 确保在 X11/XI2 下真正选中拖动所需的事件。
        w.add_events(BAR_EVENT_MASK)

        # Xwayland 下视觉层与输入层分离：周期性检查堆叠，被压住时自动
        # 重新映射（等价于手动隐藏/显示），无需用户干预。
        self._guard = X11InputGuard()
        self._remap_pending = False
        self._skip_place_once = False
        self._last_remap = 0.0
        self._remap_streak = 0
        self._guard_busy = False
        self._guard_result = None
        if self._guard.available:
            GLib.timeout_add_seconds(1, self._check_input_stack)

    def on_map(self, *a):
        # 重新映射时重新声明事件掩码并清掉残留的拖动状态 —— 这正是
        # 「隐藏再显示后拖动恢复」所做的事，把它内置到每次 map。
        self.win.add_events(BAR_EVENT_MASK)
        self._drag = None
        UI_LOG.info("bar map skip_place=%s", self._skip_place_once)
        # 自愈触发的重新映射跳过 place()：不要主动 move 窗口，X server
        # 会保留 unmap/map 前的位置（见 _check_input_stack 的说明）。
        if self._skip_place_once:
            self._skip_place_once = False
        else:
            self.place()
        return False

    def _ensure_events(self):
        """运行中若掩码被外部重置则自愈，避免必须 hide/show 才能恢复拖动。"""
        gw = self.win.get_window()
        if gw is not None and (gw.get_events() & BAR_EVENT_MASK) != BAR_EVENT_MASK:
            self.win.add_events(BAR_EVENT_MASK)

    def _own_xids(self):
        """忽略本进程自己的窗口（卡片 / 设置窗口），避免误判为被压住。"""
        ids = set()
        st = getattr(self.app, "settings", None)
        detail = getattr(self.app, "detail_window", None)
        history = getattr(self.app, "history_window", None)
        for w in (self.win, self.app.win, getattr(st, "win", None),
                  getattr(detail, "window", None), getattr(history, "window", None)):
            try:
                ids.add(w.get_window().get_xid())
            except Exception:
                pass
        return ids

    def _check_input_stack(self):
        """X11 输入层被后映射窗口压住时，自动 hide/show 重新映射状态条。"""
        started = time.monotonic()
        try:
            if self._remap_pending or self._drag is not None:
                return True
            if not self.win.get_visible() or not self._guard.available:
                return True
            try:
                xid = self.win.get_window().get_xid()
            except Exception:
                return True
            if self._guard_result is None:
                if not self._guard_busy:
                    self._guard_busy = True
                    threading.Thread(target=self._query_input_stack,
                                     args=(xid, self._own_xids()), daemon=True).start()
                return True
            found, covered = self._guard_result
            self._guard_result = None
            if not found:
                return True
            if not covered:
                self._remap_streak = 0
                return True
            now = time.monotonic()
            # 连续操作期间尽快恢复输入，空闲时才逐步退避。
            gap = 1 if now - self._last_input < 30 else min(3 * (2 ** min(self._remap_streak, 4)), 60)
            if now - self._last_remap < gap:
                return True
            self._last_remap = now
            self._remap_streak += 1
            # 不要写回 cfg，也不要让 on_map.place() 重新 move：GDK 的
            # get_position() / move() 与 X11 绝对坐标在 Xwayland 缩放下并不
            # 等价，1.0.4 曾因此让状态条在自愈后漂移（1119 -> 796）。
            # X server 本来就保留 unmap/map 前的位置，跳过 place 即可。
            self.win.get_window().raise_()
            UI_LOG.info("bar popup raised without remap")
        except Exception:
            self._remap_pending = False
            UI_LOG.exception("bar input guard failed")
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            if elapsed_ms >= 100:
                UI_LOG.warning("bar input guard slow elapsed_ms=%d", elapsed_ms)
        return True

    def _query_input_stack(self, xid, ignore):
        started = time.monotonic()
        try:
            result = self._guard.covered(xid, ignore)
        except Exception:
            UI_LOG.exception("bar background input guard failed")
            result = (False, False)
        elapsed_ms = round((time.monotonic() - started) * 1000)
        if elapsed_ms >= 100:
            UI_LOG.info("bar background input query elapsed_ms=%d", elapsed_ms)
        GLib.idle_add(self._input_stack_ready, result)

    def _restore_input_stack(self, xid):
        try:
            x, dpy = self._guard.x11, self._guard.dpy
            x.XUnmapWindow(dpy, xid)
            x.XMapRaised(dpy, xid)
            x.XSync(dpy, 0)
            UI_LOG.info("bar native remap completed xid=0x%x", xid)
        except Exception:
            UI_LOG.exception("bar native remap failed")
        GLib.idle_add(self._restore_input_ready)

    def _restore_input_ready(self):
        self._guard_busy = False
        self._remap_pending = False
        GLib.timeout_add(500, self._clear_skip_place)
        return False

    def _input_stack_ready(self, result):
        self._guard_busy = False
        self._guard_result = result
        self._check_input_stack()
        return False

    def _remap_show(self):
        self._remap_pending = False
        try:
            self.win.show_all()   # 触发 on_map：重声明事件掩码、复位拖动状态
        except Exception:
            self._skip_place_once = False
        return False

    def _clear_skip_place(self):
        """兜底：无论 map-event 是否到达，都不让跳过标志残留。"""
        self._skip_place_once = False
        return False

    def _measure_layout(self):
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
        self._fit_w = int(math.ceil(self._layout(cairo.Context(surface))[3]))

    def _clamp_position(self, x, y, monitor=None):
        display = Gdk.Display.get_default()
        mon = monitor or display.get_monitor_at_point(int(x), int(y))
        mon = mon or display.get_primary_monitor() or display.get_monitor(0)
        g = mon.get_geometry()
        w = round(self._fit_w * self.app.s)
        h = round(BAR_H * self.app.s)
        return (int(min(max(x, g.x), max(g.x, g.x + g.width - w))),
                int(min(max(y, g.y), max(g.y, g.y + g.height - h))))

    def _on_screen_changed(self, *_args):
        if self.win.get_visible():
            self._fit()

    def place(self):
        display = Gdk.Display.get_default()
        g = (display.get_primary_monitor() or display.get_monitor(0)).get_geometry()
        w = round(self._fit_w * self.app.s)
        x, y = self.app.cfg.get("bar_x"), self.app.cfg.get("bar_y")
        if x is None or y is None:
            x = g.x + g.width - w - 8
            y = g.y + 6
        x, y = self._clamp_position(x, y)
        self.win.move(x, y)

    def show(self):
        self._measure_layout()
        width, height = round(self._fit_w * self.app.s), round(BAR_H * self.app.s)
        self.win.set_size_request(width, height)
        self.win.resize(width, height)
        self.place()
        self.win.show_all()

    def hide(self):
        self.win.hide()

    def on_press(self, w, e):
        if e.button == 1:
            self._last_input = time.monotonic()
            self._double_click = (e.type == Gdk.EventType.DOUBLE_BUTTON_PRESS)
            self._pressed_item = self.item_at(e.x / self.app.s, e.y / self.app.s)
            if (self._double_click or self._pressed_item) and self._blank_click_source:
                GLib.source_remove(self._blank_click_source)
                self._blank_click_source = 0
                UI_LOG.info("blank toggle cancelled by press")
            wx, wy = self.win.get_position()
            self._drag = (wx, wy, e.x_root, e.y_root, 0)
            UI_LOG.info("bar press item=%s double=%s x=%.1f y=%.1f",
                        self._pressed_item, self._double_click, e.x, e.y)
            return True
        return False

    def on_motion(self, w, e):
        # _drag 只在左键按下时建立、release 时清除，本身已是拖动状态机；
        # 不再依赖 e.state 中的 BUTTON1_MASK（部分 XI2 事件流下该位会缺失）。
        if self._drag is not None:
            wx, wy, px, py, moved = self._drag
            dx, dy = e.x_root - px, e.y_root - py
            prior = moved
            moved = max(moved, max(abs(dx), abs(dy)))
            self._drag = (wx, wy, px, py, moved)
            # 点击阈值内的手抖不移动窗口；超过阈值后再开始拖动。
            if moved >= 8:
                if prior < 8:
                    UI_LOG.info("bar drag threshold item=%s moved=%.1f",
                                self._pressed_item, moved)
                monitor = Gdk.Display.get_default().get_monitor_at_point(int(e.x_root), int(e.y_root))
                self.win.move(*self._clamp_position(wx + dx, wy + dy, monitor))
            return True
        return False

    def on_release(self, w, e):
        if e.button == 1 and self._drag is not None:
            moved = self._drag[4]
            self._drag = None
            item = self.item_at(e.x / self.app.s, e.y / self.app.s) or self._pressed_item
            UI_LOG.info("bar release item=%s moved=%.1f double=%s", item, moved,
                        self._double_click)
            if moved < 8:
                if item:
                    self.app.open_detail(item, self.item_anchor_x(item), e.time)
                elif self._double_click:
                    self.app.on_bar_click()
                else:
                    try:
                        delay = Gtk.Settings.get_default().get_property(
                            "gtk-double-click-time")
                    except Exception:
                        delay = 250
                    self._blank_click_source = GLib.timeout_add(
                        delay, self._toggle_after_blank_click)
                    UI_LOG.info("blank toggle scheduled delay=%dms", delay)
            else:
                x, y = self.win.get_position()
                x, y = self._clamp_position(x, y)
                self.win.move(x, y)
                self.app.cfg["bar_x"], self.app.cfg["bar_y"] = int(x), int(y)
                save_config(self.app.cfg)
                UI_LOG.info("bar drag end x=%d y=%d", x, y)
            self._double_click = False
            self._pressed_item = None
            return True
        if e.button == 1:
            UI_LOG.info("bar release without press x=%.1f y=%.1f", e.x, e.y)
        return False

    def _toggle_after_blank_click(self):
        self._blank_click_source = 0
        UI_LOG.info("blank toggle fired")
        self.app.on_bar_click()
        return False

    def item_at(self, x, y):
        if not 0 <= y <= BAR_H:
            return None
        for name, (left, right) in self._hitboxes.items():
            if left <= x <= right:
                return name
        return None

    def item_anchor_x(self, name):
        bounds = self._hitboxes.get(name)
        if bounds is None:
            return None
        bar_x, _bar_y = self.win.get_position()
        return bar_x + (bounds[0] + bounds[1]) * self.app.s / 2.0

    def _temps(self):
        cpu = disk = None
        for name, v in self.app.sampler.temps:
            if name == "CPU" and cpu is None:
                cpu = v
            elif name == "SSD" and disk is None:
                disk = v
        return cpu, disk

    def _layout(self, cr):
        pal = self.app.pal
        s = self.app.sampler
        items = self.app.cfg["bar_items"]
        warn = self.app.cfg["temp_warn"]
        ty = (BAR_H - 22) / 2.0
        segs = []
        icons = []
        hitboxes = {}
        x = 10
        slot = lw_of(cr, "1023.9M", 10)
        tslot = lw_of(cr, "100°C", 10, bold=True)
        if items.get("cpu"):
            start = x
            icons.append((x, "cpu", pal["cpu"]))
            x += 18
            segs.append((x, "%d%%" % round(s.cpu), 10, True, pal["cpu"]))
            x += lw_of(cr, "100%", 10) + 13
            hitboxes["cpu"] = (start, x - 7)
        if items.get("mem"):
            start = x
            icons.append((x, "memory", pal["mem"]))
            x += 18
            segs.append((x, "%d%%" % round(s.mem.percent), 10, True, pal["mem"]))
            x += lw_of(cr, "100%", 10) + 13
            hitboxes["memory"] = (start, x - 7)
        if items.get("temp"):
            start = x
            t_cpu, t_ssd = self._temps()
            hottest = max((v for v in (t_cpu, t_ssd) if v is not None), default=None)
            icons.append((x, "thermometer", temp_color(hottest, warn, pal)))
            x += 18
            segs.append((x, "CPU " + ("--" if t_cpu is None else "%d°C" % round(t_cpu)),
                         10, True, temp_color(t_cpu, warn, pal)))
            x += lw_of(cr, "CPU ", 10, bold=True) + tslot + 8
            segs.append((x, "SSD " + ("--" if t_ssd is None else "%d°C" % round(t_ssd)),
                         10, True, temp_color(t_ssd, warn, pal)))
            x += lw_of(cr, "SSD ", 10, bold=True) + tslot + 13
            hitboxes["temp"] = (start, x - 7)
        if items.get("net"):
            start = x
            segs.append((x, "↑", 10, False, pal["net"]))
            segs.append((x + 10, fmt_rate_short(s.tx), 10, True, pal["net"]))
            x += 10 + slot + 8
            segs.append((x, "↓", 10, False, pal["net"]))
            segs.append((x + 10, fmt_rate_short(s.rx), 10, True, pal["net"]))
            x += 10 + slot + 12
            hitboxes["net"] = (start, x - 7)
        if items.get("disk"):
            start = x
            icons.append((x, "disk", pal["disk"]))
            x += 18
            segs.append((x, "读", 9, False, pal["dim"]))
            segs.append((x + lw_of(cr, "读 ", 9), fmt_rate_short(s.dread),
                         10, True, pal["disk"]))
            x += lw_of(cr, "读 ", 9) + slot + 8
            segs.append((x, "写", 9, False, pal["dim"]))
            segs.append((x + lw_of(cr, "写 ", 9), fmt_rate_short(s.dwrite),
                         10, True, pal["disk"]))
            x += lw_of(cr, "写 ", 9) + slot + 12
            hitboxes["disk"] = (start, x - 7)
        self._hitboxes = hitboxes
        return segs, icons, ty, x + 4

    def _fit(self):
        self._measure_layout()
        self.win.set_size_request(round(self._fit_w * self.app.s), round(BAR_H * self.app.s))
        self.win.resize(round(self._fit_w * self.app.s), round(BAR_H * self.app.s))
        self.win.move(*self._clamp_position(*self.win.get_position()))
        return False

    def apply_scale(self):
        self._fit()
        self.win.queue_draw()

    def on_draw(self, widget, cr):
        self._ensure_events()
        pal = self.app.pal
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.scale(self.app.s, self.app.s)

        segs, icons, ty, need = self._layout(cr)
        W = self._fit_w
        H = BAR_H
        if abs(need - self._fit_w) > 1:
            self._fit_w = int(need)
            GLib.idle_add(self._fit)
        for i, a in ((10, 0.05), (5, 0.05)):
            rr(cr, -i / 2.0, -i / 2.0 + 4, W + i, H + i, 15 + i / 2.0)
            cr.set_source_rgba(0, 0, 0, a)
            cr.fill()
        rr(cr, 0, 0, W, H, 15)
        cr.set_source_rgba(*pal["bg"])
        cr.fill_preserve()
        cr.set_source_rgba(*pal["border"])
        cr.set_line_width(1)
        cr.stroke()

        for sx, kind, color in icons:
            draw_status_icon(cr, sx, (H - 14) / 2.0, 14, kind, color)
        base = ascent_of(cr, 10, bold=True)
        for sx, s, size, bold, color in segs:
            text(cr, sx, ty + round(base - ascent_of(cr, size, bold)), s,
                 size=size, bold=bold, color=color)
        return False


def card_css(dark, extra_css=""):
    if dark:
        bg, border, primary, secondary, accent, track = (
            "rgba(25,29,39,244)", "#41495a", "#f3f5fa", "#9aa3b2",
            "#6aa8ff", "#363b46")
        danger = "#ef6b6b"
    else:
        bg, border, primary, secondary, accent, track = (
            "rgba(255,255,255,246)", "#d9dde4", "#394252", "#8b93a3",
            "#398cff", "#eceff3")
        danger = "#e24b4a"
    css = """
    .detail-panel { background-color: BG; border: 1px solid BORDER; border-radius: 12px; }
    .detail-title { color: PRIMARY; font-family: 'Noto Sans CJK SC'; font-size: 18px; font-weight: 700; }
    .detail-section { color: SECONDARY; font-family: 'Noto Sans CJK SC'; font-size: 14px; font-weight: 700; }
    .detail-label { color: PRIMARY; font-family: 'Noto Sans CJK SC'; font-size: 15px; }
    .detail-value { color: ACCENT; font-family: 'Noto Sans CJK SC'; font-size: 15px; font-weight: 700; }
    .detail-hot { color: DANGER; }
    .detail-close { color: SECONDARY; font-size: 23px; padding: 0 4px; }
    .detail-close, .detail-close:hover { background-image: none; border: 0; box-shadow: none; }
    .detail-close:hover { color: PRIMARY; }
    .smart-button { color: ACCENT; font-family: 'Noto Sans CJK SC'; font-size: 14px; }
    .detail-panel scrolledwindow, .detail-panel viewport { background: transparent; border: 0; }
    .detail-progress trough { min-height: 6px; background-color: TRACK; border-radius: 3px; }
    .detail-progress progress { min-height: 6px; background-color: ACCENT; border-radius: 3px; }
    """ + extra_css
    return (css.replace("BG", bg).replace("BORDER", border)
            .replace("PRIMARY", primary).replace("SECONDARY", secondary)
            .replace("ACCENT", accent).replace("TRACK", track).replace("DANGER", danger))


def process_snapshot(kind):
    """Collect readable processes, identifying CPU counters by PID and start time."""
    snapshot = {}
    for pid in psutil.pids():
        try:
            process = psutil.Process(pid)
            with process.oneshot():
                name = process.name()
                if kind == "cpu":
                    times = process.cpu_times()
                    snapshot[(pid, process.create_time())] = (name, times.user + times.system)
                else:
                    snapshot[pid] = (name, process.memory_info().rss)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return snapshot


def top_processes(kind, snapshot, previous, elapsed, cpu_count):
    rows = []
    for key, (name, usage) in snapshot.items():
        if kind == "cpu":
            if key not in previous:
                continue
            pid = key[0]
            usage = max(0, usage - previous[key][1]) * 100 / (elapsed * cpu_count)
        else:
            pid = key
        if usage > 0:
            rows.append((pid, name, usage))
    return sorted(rows, key=lambda row: (-row[2], row[0]))[:5]


def process_display_name(pid, name):
    """Describe interpreted programs without displaying their arguments."""
    generic = name.casefold() in {"mainthread", "main", "node", "nodejs", "bash", "sh"}
    if not generic and not name.startswith("python"):
        return name
    try:
        process = psutil.Process(pid)
        args = process.cmdline()
        executable = os.path.basename(process.exe())
    except (psutil.Error, OSError):
        return name
    if executable in {"node", "nodejs", "bash", "sh"} or executable.startswith("python"):
        if executable.startswith("python") and len(args) >= 3 and args[1] == "-m":
            module = args[2]
            if all(part.isidentifier() for part in module.split(".")):
                return module
        entry_index = 1
        if executable in {"node", "nodejs"}:
            while entry_index < len(args) and args[entry_index].startswith("--max-old-space-size="):
                entry_index += 1
        if args[entry_index:entry_index + 1] == ["--"]:
            entry_index += 1
        # Inspect only the script operand; never use later arguments as the name.
        if len(args) > entry_index and not args[entry_index].startswith("-"):
            folder, script = os.path.split(os.path.normpath(args[entry_index]))
            stem, extension = os.path.splitext(script)
            if extension in {".js", ".mjs", ".cjs", ".py", ".sh"}:
                if stem in {"index", "main", "__main__", "cli", "app"}:
                    if os.path.basename(folder) in {"dist", "build", "lib", "src", "bin"}:
                        folder = os.path.dirname(folder)
                    project = os.path.basename(folder)
                    if project and project != "..":
                        return project
                return script
    return executable or name


class DetailWindow:
    TITLES = {"cpu": "CPU 详情", "memory": "内存详情",
              "temp": "温度详情",
              "net": "网络详情", "disk": "磁盘详情"}

    def __init__(self, app, kind):
        self.app = app
        self.kind = kind
        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.window.set_transient_for(app.bar.win)
        self.window.set_title(self.TITLES.get(kind, "监控详情"))
        self.window.set_decorated(False)
        self.window.set_keep_above(True)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_accept_focus(True)
        self.window.set_app_paintable(True)
        screen = self.window.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            self.window.set_visual(visual)
        self.window.set_resizable(False)
        self.window.connect("delete-event", self.on_delete)
        self.window.connect("focus-out-event", self.on_focus_out)
        outer = Gtk.EventBox()
        outer.set_visible_window(True)
        outer.get_style_context().add_class("detail-panel")
        self.window.add(outer)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_border_width(16)
        root.set_size_request(380, -1)
        outer.add(root)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label=self.TITLES.get(kind, "监控详情"), xalign=0)
        title.get_style_context().add_class("detail-title")
        close = Gtk.Button(label="×")
        close.set_relief(Gtk.ReliefStyle.NONE)
        close.get_style_context().add_class("detail-close")
        close.connect("clicked", lambda *_args: self.window.destroy())
        header.pack_start(title, True, True, 0)
        header.pack_end(close, False, False, 0)
        root.pack_start(header, False, False, 0)
        separator = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        root.pack_start(separator, False, False, 0)
        scroll = Gtk.ScrolledWindow()
        self.scroll = scroll
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_propagate_natural_width(True)
        scroll.set_propagate_natural_height(True)
        self.update_size_limits()
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scroll.add(self.content)
        root.pack_start(scroll, True, True, 0)
        self.values = {}
        self.bars = {}
        self.sensor_rows = {}
        self.core_rows = []
        self._destroyed = False
        self._process_stop = threading.Event() if kind in ("cpu", "memory") else None
        self.window.connect("destroy", self._on_destroy)
        self.window.connect("size-allocate", self._on_size_allocated)
        self._last_size = None
        self._build_content()
        self.set_theme(app.dark)
        self.refresh()
        if self._process_stop is not None:
            threading.Thread(target=self._sample_processes, daemon=True).start()

    def _on_size_allocated(self, _window, allocation):
        size = (allocation.width, allocation.height)
        if size != self._last_size:
            self._last_size = size
            GLib.idle_add(self._reposition_after_resize)

    def _reposition_after_resize(self):
        if not self._destroyed and self.app.detail_window is self:
            self.app._position_detail(self)
        return False

    def update_size_limits(self):
        display = Gdk.Display.get_default()
        bx, by = self.app.bar.win.get_position()
        monitor = display.get_monitor_at_point(bx, by) or display.get_primary_monitor()
        if monitor is None:
            return
        area = monitor.get_workarea()
        bar_h = self.app.bar.win.get_size()[1]
        available = max(by - area.y - 16,
                        area.y + area.height - by - bar_h - 16)
        self.scroll.set_max_content_height(max(120, available - 96))
        self.scroll.set_max_content_width(max(300, area.width - 64))

    def _add_section(self, label):
        title = Gtk.Label(label=label, xalign=0)
        title.get_style_context().add_class("detail-section")
        title.set_margin_top(5)
        self.content.pack_start(title, False, False, 0)

    def _add_value_row(self, label, key):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        name = Gtk.Label(label=label, xalign=0)
        name.get_style_context().add_class("detail-label")
        value = Gtk.Label(label="--", xalign=1)
        value.get_style_context().add_class("detail-value")
        row.pack_start(name, True, True, 0)
        row.pack_end(value, False, False, 0)
        self.content.pack_start(row, False, False, 0)
        self.values[key] = value

    def _add_percent_row(self, label, key):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(label=label, xalign=0)
        name.set_size_request(82, -1)
        name.get_style_context().add_class("detail-label")
        progress = Gtk.ProgressBar()
        progress.set_fraction(0)
        progress.get_style_context().add_class("detail-progress")
        percent = Gtk.Label(label="0%", xalign=1)
        percent.set_size_request(42, -1)
        percent.get_style_context().add_class("detail-value")
        row.pack_start(name, False, False, 0)
        row.pack_start(progress, True, True, 0)
        row.pack_end(percent, False, False, 0)
        self.content.pack_start(row, False, False, 0)
        self.bars[key] = (progress, percent)

    def _build_content(self):
        s = self.app.sampler
        if self.kind == "cpu":
            self._add_section("处理器负载")
            self._add_percent_row("总占用", "cpu")
            self._add_process_table("CPU 占用最高的进程", "CPU 占用")
            self._add_section("各核心")
            for i in range(len(s.cores)):
                key = "core_{}".format(i)
                self._add_percent_row("核心 {:02d}".format(i + 1), key)
                self.core_rows.append(key)
        elif self.kind == "memory":
            self._add_section("物理内存")
            self._add_percent_row("已用", "mem_pct")
            for label, key in (("总量", "mem_total"), ("已用", "mem_used"),
                               ("可用", "mem_available")):
                self._add_value_row(label, key)
            self._add_process_table("内存占用最高的进程", "常驻内存")
            self._add_section("交换分区")
            self._add_percent_row("已用", "swap_pct")
            self._add_value_row("总量", "swap_total")
            self._add_value_row("空闲", "swap_free")
        elif self.kind == "temp":
            self._add_section("温度传感器")
            for name, _value in s.temps:
                self._add_value_row(name, "temp:" + name)
                self.sensor_rows[name] = self.values["temp:" + name]
            if not self.sensor_rows:
                self._add_value_row("温度读数", "temp:none")
        elif self.kind == "net":
            self._add_section("网络接口")
            for label, key in (("当前网卡", "iface"), ("接收速率", "rx"),
                               ("发送速率", "tx"), ("累计接收", "rx_total"),
                               ("累计发送", "tx_total")):
                self._add_value_row(label, key)
            self._add_section("历史走势 · 最近 64 次采样")
            self.net_charts = []
            for label, key, direction in (("↓ 接收", "rx_peak", "rx"),
                                           ("↑ 发送", "tx_peak", "tx")):
                self._add_value_row(label, key)
                chart = Gtk.DrawingArea()
                chart.set_size_request(330, 100)
                chart.connect("draw", self._draw_net_history, direction)
                self.content.pack_start(chart, False, False, 0)
                self.net_charts.append(chart)
        elif self.kind == "disk":
            self._add_smart_section()
            self._add_section("磁盘空间")
            self._add_percent_row("已用", "disk_pct")
            for label, key in (("挂载点", "mount"), ("总量", "disk_total"),
                               ("已用", "disk_used"), ("可用", "disk_free")):
                self._add_value_row(label, key)
            self._add_section("磁盘 I/O")
            self._add_value_row("读取速率", "read_rate")
            self._add_value_row("写入速率", "write_rate")

    def _add_process_table(self, title, usage_label):
        self._add_section(title)
        grid = Gtk.Grid(column_spacing=16, row_spacing=6)
        for column, heading in enumerate(("进程", "PID", usage_label)):
            label = Gtk.Label(label=heading, xalign=0 if column == 0 else 1)
            if column == 2 and self.kind == "cpu":
                label.set_tooltip_text("按所有逻辑核心的总算力计算百分比")
            label.get_style_context().add_class("detail-section")
            grid.attach(label, column, 0, 1, 1)
        self.process_rows = []
        for row in range(1, 6):
            name = Gtk.Label(xalign=0, hexpand=True)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            name.set_max_width_chars(22)
            pid = Gtk.Label(xalign=1)
            usage = Gtk.Label(xalign=1)
            for column, label in enumerate((name, pid, usage)):
                label.set_no_show_all(True)
                label.get_style_context().add_class("detail-value" if column == 2 else "detail-label")
                grid.attach(label, column, row, 1, 1)
            self.process_rows.append((name, pid, usage))
        self.process_status = Gtk.Label(label="正在采集进程数据…", xalign=0)
        self.process_status.set_no_show_all(True)
        self.process_status.get_style_context().add_class("detail-label")
        self.process_status.show()
        grid.attach(self.process_status, 0, 6, 3, 1)
        self.content.pack_start(grid, False, False, 0)

    def _sample_processes(self):
        previous = None
        previous_time = 0
        cpu_count = psutil.cpu_count() or 1
        while not self._process_stop.is_set():
            interval = 2
            now = time.monotonic()
            try:
                snapshot = process_snapshot(self.kind)
                if self.kind == "cpu" and previous is None:
                    interval = 0.4
                else:
                    rows = top_processes(self.kind, snapshot, previous,
                                         max(now - previous_time, 0.001), cpu_count)
                    rows = [(pid, process_display_name(pid, name), usage)
                            for pid, name, usage in rows]
                    if not self._process_stop.is_set():
                        GLib.idle_add(self._show_processes, rows)
                previous, previous_time = snapshot, now
            except (psutil.Error, OSError):
                previous = None
                GLib.idle_add(self._show_processes, None)
            if self._process_stop.wait(interval):
                break

    def _show_processes(self, rows):
        if self._destroyed:
            return False
        self.process_status.set_text("无法读取进程数据" if rows is None else "暂无可显示的进程")
        self.process_status.set_visible(not rows)
        rows = rows or []
        for index, (name, pid, usage) in enumerate(self.process_rows):
            if index < len(rows):
                process_pid, process_name, value = rows[index]
                name.set_text(process_name)
                name.set_tooltip_text(process_name)
                pid.set_text(str(process_pid))
                if self.kind == "cpu":
                    shown = "{:.1f}%".format(value)
                elif value >= 1024 ** 3:
                    shown = "{:.2f} GiB".format(value / 1024 ** 3)
                else:
                    shown = "{:.1f} MiB".format(value / 1024 ** 2)
                usage.set_text(shown)
            for label in (name, pid, usage):
                label.set_visible(index < len(rows))
        return False

    def _add_smart_section(self):
        self._add_section("SMART / 可靠性")
        self.smart_button = Gtk.Button(label="管理员认证并读取 SMART")
        self.smart_button.get_style_context().add_class("smart-button")
        self.smart_button.connect("clicked", self._read_smart_clicked)
        self.content.pack_start(self.smart_button, False, False, 0)
        self.smart_status = Gtk.Label(label="点击按钮读取硬盘健康信息", xalign=0)
        self.smart_status.get_style_context().add_class("detail-label")
        self.smart_status.set_line_wrap(True)
        self.content.pack_start(self.smart_status, False, False, 0)
        self.smart_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self.content.pack_start(self.smart_box, False, False, 0)
        self._show_smart_cache()

    def _draw_net_history(self, widget, cr, direction):
        pal = self.app.pal
        values = list(self.app.sampler.h_rx if direction == "rx" else self.app.sampler.h_tx)
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        left, top, plot_w, plot_h = 6, 8, max(1, width - 12), max(1, height - 32)
        color = pal["net"] if direction == "rx" else pal["mem"]
        cr.set_source_rgba(*pal["track"])
        cr.set_line_width(1)
        for i in range(4):
            y = top + plot_h * i / 3
            cr.move_to(left, y)
            cr.line_to(left + plot_w, y)
        cr.stroke()
        if len(values) >= 2:
            spark(cr, left, top, plot_w, plot_h, values, max(max(values) * 1.15, 1024), color)
        else:
            text(cr, left + 8, top + plot_h / 2, "正在积累采样…", size=13, color=pal["dim"])
        text(cr, left, height - 6, "较早", size=12, color=pal["dim"])
        text(cr, width - 34, height - 6, "现在", size=12, color=pal["dim"])
        return False

    def _show_smart_cache(self):
        cache = self.app.smart_cache
        if cache:
            self.smart_button.set_label("刷新 SMART")
            self._render_smart(cache.values())
            self.smart_status.set_text("显示 {} 块磁盘的缓存，读取时间见各设备".format(len(cache)))
        self.smart_button.set_sensitive(not self.app.smart_busy)
        if self.app.smart_busy:
            self.smart_status.set_text("正在读取 SMART；需要时请在认证窗口输入管理员密码…")

    def set_theme(self, dark):
        css = card_css(dark)
        provider = getattr(self, "_css_provider", None)
        if provider is None:
            provider = Gtk.CssProvider()
            self._css_provider = provider
            Gtk.StyleContext.add_provider_for_screen(
                self.window.get_screen(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        provider.load_from_data(css.encode("utf-8"))
        self.window.queue_draw()

    def on_delete(self, *_args):
        self.window.destroy()
        return True

    def on_focus_out(self, *_args):
        UI_LOG.info("detail focus-out kind=%s active=%s smart_busy=%s",
                    self.kind, self.window.is_active(), self.app.smart_busy)
        GLib.timeout_add(180, self._dismiss_if_inactive)
        return False

    def _dismiss_if_inactive(self):
        # SMART 查询会弹出 Polkit 认证窗，查询完成前不要因焦点转移关闭详情卡片。
        if self._destroyed:
            return False
        if self.kind == "disk" and self.app.smart_busy:
            UI_LOG.info("detail dismiss deferred kind=%s smart_busy", self.kind)
            return False
        if self.window.get_visible() and not self.window.is_active():
            UI_LOG.info("detail dismiss kind=%s inactive", self.kind)
            self.window.destroy()
        else:
            UI_LOG.info("detail retained kind=%s visible=%s active=%s",
                        self.kind, self.window.get_visible(), self.window.is_active())
        return False

    def _on_destroy(self, *_args):
        self._destroyed = True
        if self._process_stop is not None:
            self._process_stop.set()
        provider = getattr(self, "_css_provider", None)
        if provider is not None:
            Gtk.StyleContext.remove_provider_for_screen(self.window.get_screen(), provider)
            self._css_provider = None

    def _read_smart_clicked(self, *_args):
        if self.app.smart_busy:
            return
        self.app.smart_busy = True
        self.smart_button.set_sensitive(False)
        self.scroll.get_vadjustment().set_value(0)
        self.smart_status.set_text("正在扫描硬盘；需要时请在认证窗口输入管理员密码…")
        threading.Thread(target=self._read_smart_worker, daemon=True).start()

    def _read_smart_worker(self):
        results, errors = [], []
        try:
            self._collect_smart(results, errors)
        except Exception:
            UI_LOG.exception("SMART worker failed")
            errors.append("读取 SMART 时发生错误")
        GLib.idle_add(self._smart_read_complete, results, errors)

    def _collect_smart(self, results, errors):
        devices = _disk_device_paths()
        for device in devices:
            data, error = _smartctl_read(device)
            if data is None:
                errors.append("{}：{}".format(device, error))
                continue
            try:
                basic, metrics = _smart_summary(device, data)
            except (AttributeError, TypeError, ValueError):
                errors.append("{} 返回了无法解析的 SMART 数据".format(device))
                continue
            if not metrics:
                errors.append("{} 未报告 SMART 健康数据".format(device))
                continue
            results.append((device, basic, metrics, time.time()))
        if not devices:
            errors.append("没有发现可查询的物理磁盘")

    def _smart_read_complete(self, results, errors):
        self.app.smart_busy = False
        self.app.smart_cache.update((result[0], result) for result in results)
        current = self.app.detail_window
        if current is not None and current.kind == "disk":
            current._show_smart_cache()
            if errors:
                message = "本次更新 {} 块；读取失败：{}".format(len(results), errors[0])
            else:
                message = "读取完成：{} 块磁盘".format(len(results))
            current.smart_status.set_text(message)
        return False

    def _render_smart(self, results):
        for child in self.smart_box.get_children():
            self.smart_box.remove(child)
        for device, basic, metrics, read_at in results:
            heading = Gtk.Label(label=next(
                (value for label, value in basic if label == "型号"), device), xalign=0)
            heading.get_style_context().add_class("detail-section")
            heading.set_margin_top(5)
            self.smart_box.pack_start(heading, False, False, 0)
            read_time = time.strftime("%m-%d %H:%M:%S", time.localtime(read_at))
            for label, value in basic + [("读取时间", read_time)] + metrics:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                name = Gtk.Label(label=label, xalign=0)
                name.set_size_request(96, -1)
                name.get_style_context().add_class("detail-label")
                val = Gtk.Label(label=str(value), xalign=1)
                val.set_ellipsize(Pango.EllipsizeMode.END)
                val.set_tooltip_text(str(value))
                val.set_selectable(True)
                val.get_style_context().add_class("detail-value")
                row.pack_start(name, False, False, 0)
                row.pack_end(val, True, True, 0)
                self.smart_box.pack_start(row, False, False, 0)
        self.smart_box.show_all()

    def refresh(self):
        s = self.app.sampler
        if self.kind == "cpu":
            vals = [("cpu", s.cpu)] + list(zip(self.core_rows, s.cores))
            for key, value in vals:
                bar, pct = self.bars[key]
                bar.set_fraction(max(0.0, min(1.0, value / 100.0)))
                pct.set_text("{:.0f}%".format(value))
        elif self.kind == "memory":
            m, sw = s.mem, s.swap
            for key, pct_value in (("mem_pct", m.percent), ("swap_pct", sw.percent)):
                bar, pct = self.bars[key]
                bar.set_fraction(max(0.0, min(1.0, pct_value / 100.0)))
                pct.set_text("{:.0f}%".format(pct_value))
            for key, value in (("mem_total", fmt_size(m.total)),
                               ("mem_used", fmt_size(m.used)),
                               ("mem_available", fmt_size(m.available)),
                               ("swap_total", fmt_size(sw.total)),
                               ("swap_free", fmt_size(sw.free))):
                self.values[key].set_text(value)
        elif self.kind == "temp":
            temps = dict(s.temps)
            for name, label in self.sensor_rows.items():
                value = temps.get(name)
                label.set_text("--" if value is None else "{:.1f} °C".format(value))
                label.get_style_context().remove_class("detail-hot")
                if value is not None and value >= self.app.cfg["temp_warn"]:
                    label.get_style_context().add_class("detail-hot")
            if "temp:none" in self.values:
                self.values["temp:none"].set_text(
                    "无可用传感器" if not s.temps else "、".join(n for n, _ in s.temps))
        elif self.kind == "net":
            counters = None
            try:
                counters = psutil.net_io_counters(pernic=True).get(s.iface)
            except Exception:
                pass
            for key, value in (("iface", s.iface or "未选择"),
                               ("rx", fmt_rate(s.rx)), ("tx", fmt_rate(s.tx)),
                               ("rx_total", fmt_size(counters.bytes_recv) if counters else "--"),
                               ("tx_total", fmt_size(counters.bytes_sent) if counters else "--")):
                self.values[key].set_text(value)
            self.values["rx_peak"].set_text("峰值 " + fmt_rate(max(s.h_rx, default=0)))
            self.values["tx_peak"].set_text("峰值 " + fmt_rate(max(s.h_tx, default=0)))
            for chart in self.net_charts:
                chart.queue_draw()
        elif self.kind == "disk":
            d = s.du
            bar, pct = self.bars["disk_pct"]
            bar.set_fraction(max(0.0, min(1.0, d.percent / 100.0)))
            pct.set_text("{:.0f}%".format(d.percent))
            for key, value in (("mount", s.disk_mount),
                               ("disk_total", fmt_size(d.total)),
                               ("disk_used", fmt_size(d.used)),
                               ("disk_free", fmt_size(d.free)),
                               ("read_rate", fmt_rate(s.dread)),
                               ("write_rate", fmt_rate(s.dwrite))):
                self.values[key].set_text(value)


class HistoryWindow:
    METRICS = [("CPU 使用率", "cpu.pct", "%"),
               ("内存使用率", "memory.pct", "%"),
               ("交换分区使用率", "swap.pct", "%"),
               ("网络接收", "net.rx_bps", "B/s"),
               ("网络发送", "net.tx_bps", "B/s"),
               ("磁盘读取", "disk.read_bps", "B/s"),
               ("磁盘写入", "disk.write_bps", "B/s"),
               ("磁盘占用", "disk.used_pct", "%")]
    RANGES = [("最近 1 小时", 3600), ("最近 24 小时", 86400),
              ("最近 7 天", 7 * 86400), ("最近 30 天", 30 * 86400)]

    def __init__(self, app):
        self.app = app
        self.metrics = list(self.METRICS)
        for key in app.history.metrics():
            name = key[5:].replace("_", " ").upper()
            self.metrics.append((name + " 温度", key, "°C"))
        self.range_index = 2

        self.window = Gtk.Window(title="历史趋势")
        self.window.set_transient_for(app.win)
        self.window.set_default_size(760, 520)
        self.window.set_decorated(False)
        self.window.set_app_paintable(True)
        screen = self.window.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            self.window.set_visual(visual)
        self.window.get_style_context().add_class("history-window")
        self.window.connect("key-press-event", self._on_key_press)
        outer = Gtk.EventBox()
        outer.get_style_context().add_class("detail-panel")
        self.window.add(outer)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_border_width(16)
        outer.add(root)
        titlebar = Gtk.Box(spacing=8)
        drag_area = Gtk.EventBox()
        drag_area.set_visible_window(False)
        drag_area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        drag_area.connect("button-press-event", self._on_title_press)
        title = Gtk.Label(label="历史趋势", xalign=0)
        title.get_style_context().add_class("detail-title")
        drag_area.add(title)
        titlebar.pack_start(drag_area, True, True, 0)
        close = Gtk.Button(label="×")
        close.set_tooltip_text("关闭")
        close.set_relief(Gtk.ReliefStyle.NONE)
        close.get_style_context().add_class("detail-close")
        close.connect("clicked", lambda *_args: self.window.destroy())
        titlebar.pack_end(close, False, False, 0)
        root.pack_start(titlebar, False, False, 0)
        root.pack_start(Gtk.Separator(), False, False, 0)
        self.style = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(self.window.get_screen(), self.style,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.window.connect("destroy", lambda window: Gtk.StyleContext.remove_provider_for_screen(
            window.get_screen(), self.style))

        controls = Gtk.Box(spacing=12)
        controls.get_style_context().add_class("history-controls")
        self.metric = Gtk.ComboBoxText()
        for label, key, _unit in self.metrics:
            self.metric.append(key, label)
        self.metric.set_active_id("cpu.pct")
        controls.pack_start(self.metric, True, True, 0)
        ranges = Gtk.Box()
        ranges.get_style_context().add_class("linked")
        group = None
        for index, (label, _) in enumerate(self.RANGES):
            button = Gtk.RadioButton.new_with_label_from_widget(group, label.split(" ", 1)[1])
            button.set_mode(False)
            button.set_active(index == self.range_index)
            button.connect("toggled", self._select_range, index)
            ranges.pack_start(button, False, False, 0)
            group = button
        controls.pack_end(ranges, False, False, 0)
        root.pack_start(controls, False, False, 0)

        stats = Gtk.Box(homogeneous=True, spacing=10)
        self.stat_values = []
        for title in ("最新", "最低", "最高", "平均"):
            tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            tile.get_style_context().add_class("history-tile")
            label = Gtk.Label(label=title, xalign=0)
            label.get_style_context().add_class("history-muted")
            value = Gtk.Label(label="—", xalign=0)
            value.get_style_context().add_class("history-value")
            tile.pack_start(label, False, False, 0)
            tile.pack_start(value, False, False, 0)
            stats.pack_start(tile, True, True, 0)
            self.stat_values.append(value)
        root.pack_start(stats, False, False, 0)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        panel.get_style_context().add_class("history-tile")
        header = Gtk.Box(spacing=8)
        self.chart_title = Gtk.Label(xalign=0)
        self.chart_title.get_style_context().add_class("history-title")
        self.sample_count = Gtk.Label()
        self.sample_count.get_style_context().add_class("history-muted")
        header.pack_start(self.chart_title, True, True, 0)
        header.pack_end(self.sample_count, False, False, 0)
        panel.pack_start(header, False, False, 0)
        self.chart = Gtk.DrawingArea()
        self.chart.set_size_request(-1, 220)
        self.chart.connect("draw", self.on_draw)
        panel.pack_start(self.chart, True, True, 0)
        root.pack_start(panel, True, True, 0)

        footer = Gtk.Box()
        clear = Gtk.Button(label="清除历史数据…")
        clear.get_style_context().add_class("flat")
        clear.get_style_context().add_class("history-clear")
        clear.connect("clicked", self.on_clear)
        footer.pack_end(clear, False, False, 0)
        root.pack_start(footer, False, False, 0)
        self.metric.connect("changed", self.refresh)
        self.set_theme()
        self.refresh()

    def set_theme(self):
        css = card_css(self.app.dark, """
            .history-window { background: transparent; color: PRIMARY;
                font-family: 'Noto Sans CJK SC'; }
            .history-window .history-tile { border: 1px solid BORDER;
                border-radius: 12px; padding: 10px 12px; }
            .history-window .history-muted { color: SECONDARY; font-size: 13px; }
            .history-window .history-title { color: PRIMARY; font-size: 15px; font-weight: 700; }
            .history-window .history-value { color: ACCENT; font-size: 18px; font-weight: 700; }
            .history-window separator { background: BORDER; }
            .history-window button.history-clear { color: SECONDARY; text-shadow: none; }
            .history-window button.history-clear:hover { color: PRIMARY; }
            .history-controls button { background: TRACK; color: PRIMARY;
                border-color: BORDER; box-shadow: none; text-shadow: none; }
            .history-controls button:hover { border-color: ACCENT; }
            .history-controls button:checked { color: ACCENT; border-color: ACCENT; }
        """)
        self.style.load_from_data(css.encode("utf-8"))
        self.chart.queue_draw()

    def _on_title_press(self, _widget, event):
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self.window.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _on_key_press(self, _window, event):
        if event.keyval == Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def _select_range(self, button, index):
        if button.get_active():
            self.range_index = index
            self.refresh()

    def _format_value(self, value):
        if self.unit == "B/s":
            return fmt_rate(value)
        return "{:.1f}{}".format(value, self.unit)

    def refresh(self, *_args):
        metric = self.metric.get_active_id() or "cpu.pct"
        title, _, self.unit = next(item for item in self.metrics if item[1] == metric)
        self.end_time = time.time()
        self.start_time = self.end_time - self.RANGES[self.range_index][1]
        self.rows = []
        self.chart_title.set_text(title)
        try:
            self.rows = self.app.history.query(metric, self.start_time)
        except sqlite3.Error:
            UI_LOG.exception("history query failed")
            self.empty_text = "暂时无法读取历史数据"
        else:
            self.empty_text = "该时段暂无采样"
        values = [value for _, value in self.rows]
        stats = (values[-1], min(values), max(values), sum(values) / len(values)) if values else ()
        for index, label in enumerate(self.stat_values):
            label.set_text(self._format_value(stats[index]) if stats else "—")
        self.sample_count.set_text("{} 个采样点".format(len(values)))
        self.chart.queue_draw()

    def on_draw(self, widget, cr):
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        palette = self.app.pal
        if not self.rows:
            text(cr, width / 2, height / 2 - 12, self.empty_text, size=11,
                 color=palette["dim"], align="center")
            return False

        values = [value for _, value in self.rows]
        lo, hi = min(values), max(values)
        padding = (hi - lo) * 0.08 or max(abs(hi) * 0.08, 1)
        lo, hi = lo - padding, hi + padding
        if self.unit != "°C":
            lo = max(0, lo)
        if self.unit == "B/s":
            hi = max(hi, lo + 4)
        ticks = [hi - (hi - lo) * index / 4 for index in range(5)]
        labels = [self._format_value(value) for value in ticks]
        left = max(lw_of(cr, label, 9) for label in labels) + 14
        right, top, bottom = width - 8, 14, height - 27
        if right <= left or bottom <= top:
            return False

        span = self.end_time - self.start_time
        for index, label in enumerate(labels):
            y = top + (bottom - top) * index / 4
            text(cr, left - 10, y - 8, label, size=9, color=palette["dim"], align="right")
            cr.set_source_rgba(*palette["track"])
            cr.set_line_width(1)
            cr.move_to(left, y)
            cr.line_to(right, y)
            cr.stroke()

        time_format = "%m-%d %H:%M" if span > 3600 else "%H:%M"
        for index, alignment in enumerate(("left", "center", "right")):
            stamp = self.start_time + span * index / 2
            x = left + (right - left) * index / 2
            text(cr, x, bottom + 8, time.strftime(time_format, time.localtime(stamp)),
                 size=9, color=palette["dim"], align=alignment)

        color = self.app.acc
        segments = []
        previous_ts = None
        for ts, value in self.rows:
            if ts > self.end_time:
                break
            if previous_ts is None or ts - previous_ts > 180:
                segments.append([])
            x = left + (right - left) * (ts - self.start_time) / span
            y = bottom - (bottom - top) * (value - lo) / (hi - lo)
            segments[-1].append((x, y))
            previous_ts = ts

        gradient = cairo.LinearGradient(0, top, 0, bottom)
        gradient.add_color_stop_rgba(0, *color[:3], 0.28)
        gradient.add_color_stop_rgba(1, *color[:3], 0.03)
        cr.set_line_width(2)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for points in segments:
            if len(points) == 1:
                cr.set_source_rgba(*color)
                cr.arc(*points[0], 2.5, 0, 2 * math.pi)
                cr.fill()
                continue
            cr.move_to(points[0][0], bottom)
            for point in points:
                cr.line_to(*point)
            cr.line_to(points[-1][0], bottom)
            cr.close_path()
            cr.set_source(gradient)
            cr.fill()
            cr.move_to(*points[0])
            for point in points[1:]:
                cr.line_to(*point)
            cr.set_source_rgba(*color)
            cr.stroke()
        return False

    def on_clear(self, *_args):
        dialog = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                   message_type=Gtk.MessageType.WARNING,
                                   buttons=Gtk.ButtonsType.CANCEL,
                                   text="清除全部历史数据？")
        dialog.add_button("清除", Gtk.ResponseType.ACCEPT)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT:
            self.app.history.clear()
            self.refresh()


class SettingsWindow:
    def __init__(self, app):
        self.app = app
        w = self.win = Gtk.Window(title="系统监控设置")
        w.set_resizable(False)
        w.set_default_size(380, 500)
        w.set_border_width(10)
        w.connect("delete-event", self.on_delete)
        nb = Gtk.Notebook()
        w.add(nb)

        # ---- 状态条 ----
        p1 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        p1.set_border_width(12)
        lab = Gtk.Label(xalign=0)
        lab.set_markup("<b>状态条显示内容</b>")
        p1.pack_start(lab, False, False, 0)
        self.checks = {}
        for key, name in (("cpu", "CPU"), ("mem", "内存"),
                          ("temp", "温度（CPU / SSD）"),
                          ("net", "网速 ↑ / ↓"), ("disk", "磁盘 读 / 写")):
            c = Gtk.CheckButton(label=name)
            c.set_active(bool(app.cfg["bar_items"].get(key)))
            c.connect("toggled", self.on_toggle, key)
            p1.pack_start(c, False, False, 0)
            self.checks[key] = c
        nb.append_page(p1, Gtk.Label(label="状态条"))

        # ---- 卡片 ----
        p2 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        p2.set_border_width(12)
        lab = Gtk.Label(xalign=0)
        lab.set_markup("<b>卡片显示区块</b>")
        p2.pack_start(lab, False, False, 0)
        self.card_checks = {}
        for key, name in (("cpu", "CPU / 每核 / 曲线"), ("mem", "内存"),
                          ("swap", "交换"), ("net", "网络"), ("disk", "磁盘"),
                          ("temp", "温度"), ("uptime", "运行时间（页脚）")):
            c = Gtk.CheckButton(label=name)
            c.set_active(bool(app.cfg["card_items"].get(key, True)))
            c.connect("toggled", self.on_card_toggle, key)
            p2.pack_start(c, False, False, 0)
            self.card_checks[key] = c
        nb.append_page(p2, Gtk.Label(label="卡片"))

        # ---- 常规 ----
        p3 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        p3.set_border_width(12)

        lab = Gtk.Label(xalign=0)
        lab.set_markup("<b>刷新间隔</b>")
        p3.pack_start(lab, False, False, 0)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.spin = Gtk.SpinButton.new(Gtk.Adjustment(float(app.interval), 1, 60, 1, 5, 0), 1, 0)
        self.spin.set_snap_to_ticks(True)
        self.spin.connect("value-changed", self.on_interval)
        row.pack_start(self.spin, False, False, 0)
        row.pack_start(Gtk.Label(label="秒"), False, False, 0)
        p3.pack_start(row, False, False, 0)

        lab = Gtk.Label(xalign=0)
        lab.set_margin_top(6)
        lab.set_markup("<b>背景不透明度</b>")
        p3.pack_start(lab, False, False, 0)
        self.scale = Gtk.Scale.new(Gtk.Orientation.HORIZONTAL,
                                   Gtk.Adjustment(float(app.opacity * 100), 20, 100, 1, 10, 0))
        self.scale.set_digits(0)
        self.scale.connect("format-value", lambda s, v: "%d%%" % round(v))
        self.scale.connect("value-changed", self.on_opacity)
        p3.pack_start(self.scale, False, False, 0)

        lab = Gtk.Label(xalign=0)
        lab.set_margin_top(6)
        lab.set_markup("<b>温度告警阈值</b>")
        p3.pack_start(lab, False, False, 0)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.warn_spin = Gtk.SpinButton.new(
            Gtk.Adjustment(float(app.cfg["temp_warn"]), 30, 120, 1, 5, 0), 1, 0)
        self.warn_spin.set_snap_to_ticks(True)
        self.warn_spin.connect("value-changed", self.on_temp_warn)
        row.pack_start(self.warn_spin, False, False, 0)
        row.pack_start(Gtk.Label(label="°C（超过后显示告警色）"), False, False, 0)
        p3.pack_start(row, False, False, 0)

        lab = Gtk.Label(xalign=0)
        lab.set_margin_top(6)
        lab.set_markup("<b>监控网卡</b>")
        p3.pack_start(lab, False, False, 0)
        self.iface_combo = Gtk.ComboBoxText()
        self.iface_combo.append("__auto__", "自动（默认路由）")
        try:
            names = sorted(psutil.net_if_stats().keys())
        except Exception:
            names = []
        for n in names:
            self.iface_combo.append(n, n)
        cur = app.cfg["iface"]
        if cur and cur not in names:
            self.iface_combo.append(cur, cur + "（不可用）")
        self.iface_combo.set_active_id(cur or "__auto__")
        self.iface_combo.connect("changed", self.on_iface)
        p3.pack_start(self.iface_combo, False, False, 0)

        lab = Gtk.Label(xalign=0)
        lab.set_margin_top(6)
        lab.set_markup("<b>磁盘挂载点</b>")
        p3.pack_start(lab, False, False, 0)
        self.mount_combo = Gtk.ComboBoxText()
        mounts = ["/"]
        try:
            for part in psutil.disk_partitions(all=False):
                if part.mountpoint not in mounts:
                    mounts.append(part.mountpoint)
        except Exception:
            pass
        curm = app.cfg["disk_mount"]
        if curm not in mounts:
            mounts.append(curm)
        for m in mounts:
            self.mount_combo.append(m, m)
        self.mount_combo.set_active_id(curm)
        self.mount_combo.connect("changed", self.on_mount)
        p3.pack_start(self.mount_combo, False, False, 0)
        nb.append_page(p3, Gtk.Label(label="常规"))
        self.win.show_all()

    def on_delete(self, *a):
        self.win.hide()
        return True

    def on_toggle(self, btn, key):
        self.app.cfg["bar_items"][key] = btn.get_active()
        save_config(self.app.cfg)
        self.app.bar.win.queue_draw()

    def on_card_toggle(self, btn, key):
        self.app.set_card_item(key, btn.get_active())

    def on_interval(self, btn):
        self.app.set_interval(int(btn.get_value()))

    def on_opacity(self, s):
        self.app.set_opacity(s.get_value() / 100.0)

    def on_temp_warn(self, btn):
        self.app.set_temp_warn(int(btn.get_value()))

    def on_iface(self, combo):
        v = combo.get_active_id()
        self.app.set_iface("" if v in (None, "__auto__") else v)

    def on_mount(self, combo):
        self.app.set_disk_mount(combo.get_active_id() or "/")

    def sync(self):
        for k, c in self.checks.items():
            c.set_active(bool(self.app.cfg["bar_items"].get(k)))
        for k, c in self.card_checks.items():
            c.set_active(bool(self.app.cfg["card_items"].get(k, True)))
        self.spin.set_value(self.app.interval)
        self.scale.set_value(self.app.opacity * 100)
        self.warn_spin.set_value(self.app.cfg["temp_warn"])
        self.iface_combo.set_active_id(self.app.cfg["iface"] or "__auto__")
        self.mount_combo.set_active_id(self.app.cfg["disk_mount"])
        self.win.show_all()


PANEL_WIDGET = "org.ukui.statmon"
PANEL_WIDGET_PATH = "/usr/share/ukui/widgets/" + PANEL_WIDGET
PANEL_XML = """<node><interface name="org.ukui.statmon.Panel">
  <method name="GetMetrics"><arg type="s" direction="out"/></method>
  <method name="Open">
    <arg type="s" direction="in"/><arg type="i" direction="in"/>
    <arg type="i" direction="in"/>
  </method>
  <method name="OpenAnchored">
    <arg type="s" direction="in"/><arg type="s" direction="in"/>
    <arg type="s" direction="in"/><arg type="d" direction="in"/>
    <arg type="d" direction="in"/>
  </method>
</interface></node>"""


def panel_popup_position(edge, anchor_x, anchor_y, width, height, workarea):
    gap = 4
    x, y = anchor_x - width / 2, anchor_y - height / 2
    if edge == "top":
        y = anchor_y + gap
    elif edge == "bottom":
        y = anchor_y - height - gap
    elif edge == "left":
        x = anchor_x + gap
    elif edge == "right":
        x = anchor_x - width - gap
    if workarea is not None:
        right = workarea.x + max(0, workarea.width - width)
        bottom = workarea.y + max(0, workarea.height - height)
        x = min(max(x, workarea.x), right)
        y = min(max(y, workarea.y), bottom)
    return round(x), round(y)


class App:
    def __init__(self):
        self.cfg = load_config()
        self.sampler = Sampler(self.cfg["iface"], self.cfg["disk_mount"])
        self.history = None
        try:
            self.history = HistoryStore()
        except (OSError, sqlite3.Error):
            UI_LOG.exception("history storage unavailable")
        if self.history is not None:
            self.history.record(self.sampler)
        self.history_window = None
        self.detail_window = None
        self.smart_cache = {}
        self.smart_busy = False
        self.dark = is_dark()
        self.pal = dict(DARK if self.dark else LIGHT)
        self.acc = accent()
        self.pal["cpu"] = self.acc
        self.close_box = None
        self.hide_source = 0

        self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.win.set_title(APP_NAME)
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_keep_above(True)
        self.win.set_accept_focus(True)
        self.win.set_app_paintable(True)
        self.win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.KEY_PRESS_MASK
                            | Gdk.EventMask.FOCUS_CHANGE_MASK)
        hint = os.environ.get("STATMON_HINT", "utility")
        self.win.set_type_hint({"utility": Gdk.WindowTypeHint.UTILITY,
                                "dock": Gdk.WindowTypeHint.DOCK,
                                "dialog": Gdk.WindowTypeHint.DIALOG,
                                "normal": Gdk.WindowTypeHint.NORMAL}.get(hint, Gdk.WindowTypeHint.UTILITY))
        self.s = ui_scale(self.win.get_screen())
        self.win.set_default_size(round(WIN_W * self.s), round(WIN_H * self.s))
        self.win.set_size_request(round(WIN_W * self.s), round(WIN_H * self.s))
        screen = self.win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            self.win.set_visual(visual)
        self.win.connect("draw", self.on_draw)
        self.win.connect("button-press-event", self.on_click)
        self.win.connect("key-press-event", self.on_key)
        self.win.connect("focus-out-event", self.on_focus_out)
        self.win.connect("destroy", Gtk.main_quit)
        self.win.connect("map-event", lambda *a: (self.place(), False)[1])
        self.win.realize()

        self.mode = self.cfg["mode"]
        self.panel_change_pending = False
        if self.mode == "panel" and not os.path.isfile(PANEL_WIDGET_PATH + "/metadata.json"):
            self.mode = "card"
        self.opacity = self.cfg["opacity"]
        self.apply_opacity()
        self.bar = StatusBar(self)
        if self.mode != "panel":
            self.win.set_transient_for(self.bar.win)
        self.settings = None
        self.fallback_icon = None
        if self.mode == "bar":
            # 延后到主循环里再映射：__init__ 之后还有同步 DBus 注册，
            # 让首次 map 发生在 GDK 事件循环运转之后，减少事件选择竞态。
            GLib.idle_add(lambda: (self.bar.show(), False)[1])

        self.tray = TrayItem(self.toggle, self.switch_mode, self.open_settings,
                             self.open_history, self.quit, self.menu_items,
                             self.enable_fallback_icon)
        self.panel_node = Gio.DBusNodeInfo.new_for_xml(PANEL_XML)
        self.tray.conn.register_object("/org/ukui/statmon/Panel",
                                       self.panel_node.interfaces[0],
                                       self.panel_call, None, None)
        self.interval = self.cfg["interval"]
        self.tick_src = GLib.timeout_add_seconds(self.interval, self.tick)
        GLib.timeout_add_seconds(30, self.refresh_theme)

    def refresh_theme(self):
        d = is_dark()
        a = accent()
        if d != self.dark or a != self.acc:
            self.dark = d
            self.pal = dict(DARK if d else LIGHT)
            self.acc = a
            self.pal["cpu"] = a
            self.apply_opacity()
            self.win.queue_draw()
            if self.detail_window is not None:
                self.detail_window.set_theme(d)
            if self.history_window is not None:
                self.history_window.set_theme()
        s = ui_scale(self.win.get_screen())
        if abs(s - self.s) > 0.01:
            self.s = s
            self.win.resize(round(WIN_W * s), round(WIN_H * s))
            self.win.set_size_request(round(WIN_W * s), round(WIN_H * s))
            self.bar.apply_scale()
            self.place()
            self.win.queue_draw()
        return True

    def apply_opacity(self):
        base = DARK if self.dark else LIGHT
        self.pal["bg"] = base["bg"][:3] + (self.opacity,)

    def set_opacity(self, v):
        v = round(max(0.2, min(1.0, float(v))), 2)
        if v == self.opacity:
            return
        self.opacity = v
        self.cfg["opacity"] = v
        save_config(self.cfg)
        self.apply_opacity()
        self.win.queue_draw()
        self.bar.win.queue_draw()

    def tick(self):
        started = time.monotonic()
        try:
            self.sampler.sample()
            if self.history is not None:
                self.history.record(self.sampler)
            if self.win.get_visible():
                self.win.queue_draw()
            if self.bar.win.get_visible():
                self.bar.win.queue_draw()
            if self.detail_window is not None and self.detail_window.window.get_visible():
                self.detail_window.refresh()
        except Exception:
            traceback.print_exc()
            UI_LOG.exception("sample tick failed")
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            if elapsed_ms >= 100:
                UI_LOG.warning("sample tick slow elapsed_ms=%d", elapsed_ms)
        return True

    def panel_call(self, _conn, _sender, _path, _interface, method, params, reply):
        if method == "GetMetrics":
            reply.return_value(GLib.Variant("(s)", (json.dumps(self.panel_metrics()),)))
            return
        kind, *anchor = params.unpack()
        if self.mode == "panel" and kind == "card":
            self.on_bar_click()
        elif self.mode == "panel" and kind in DetailWindow.TITLES:
            if method == "OpenAnchored":
                panel_anchor = self.resolve_panel_anchor(*anchor)
                if panel_anchor is not None:
                    self.open_detail(kind, panel_anchor=panel_anchor)
            else:
                x, y = anchor
                self.open_detail(kind, anchor_x=x, panel_y=y)
        reply.return_value(None)

    @staticmethod
    def resolve_panel_anchor(screen_name, edge, relative_x, relative_y):
        if edge not in ("top", "bottom", "left", "right"):
            return None
        if not all(math.isfinite(value) for value in (relative_x, relative_y)):
            return None
        display = Gdk.Display.get_default()
        _, pointer_x, pointer_y = display.get_default_seat().get_pointer().get_position()
        monitor = display.get_monitor_at_point(pointer_x, pointer_y) or display.get_primary_monitor()
        for index in range(display.get_n_monitors()):
            candidate = display.get_monitor(index)
            if screen_name and candidate.get_model() == screen_name:
                monitor = candidate
                break
        if monitor is None:
            return None
        geometry = monitor.get_geometry()
        x = geometry.x + geometry.width * min(1, max(0, relative_x))
        y = geometry.y + geometry.height * min(1, max(0, relative_y))
        return edge, x, y, monitor.get_workarea()

    def panel_metrics(self):
        if self.mode != "panel":
            return []
        s = self.sampler
        cpu_temp, ssd_temp = self.bar._temps()

        def temperature(value):
            return "—" if value is None else f"{value:.0f}°C"

        cpu, memory = f"{s.cpu:.0f}%", f"{s.mem.percent:.0f}%"
        up, down = fmt_rate_short(s.tx), fmt_rate_short(s.rx)
        read, write = fmt_rate_short(s.dread), fmt_rate_short(s.dwrite)
        metrics = [
            ("cpu", "cpu", f"CPU {cpu}", cpu),
            ("mem", "memory", f"内存 {memory}", memory),
            ("temp", "temp", f"CPU {temperature(cpu_temp)} / SSD {temperature(ssd_temp)}",
             temperature(cpu_temp if cpu_temp is not None else ssd_temp)),
            ("net", "net", f"↑{up} ↓{down}", f"↓{down}"),
            ("disk", "disk", f"读 {read} 写 {write}", read),
        ]
        return [{"kind": kind, "text": label, "short": short}
                for key, kind, label, short in metrics if self.cfg["bar_items"].get(key)] or [
                    {"kind": "card", "text": APP_NAME, "short": "监控"}]

    def next_mode(self):
        if self.mode == "panel" and self.classic_panel_config() is not None:
            return "bar"
        if self.mode == "bar" and os.path.isfile(PANEL_WIDGET_PATH + "/metadata.json"):
            return "panel"
        return "bar" if self.mode == "card" else "card"

    def menu_items(self):
        mode_name = {"card": "卡片", "bar": "状态条", "panel": "任务栏"}
        target = mode_name[self.next_mode()]
        label = "状态条" if self.mode == "bar" else "卡片"
        return [(1, f"显示/隐藏{label}"), (2, f"切换到{target}模式"),
                (3, "设置…"), (4, "历史趋势…"), (5, "退出")]

    def open_history(self):
        if self.history is None:
            dialog = Gtk.MessageDialog(
                message_type=Gtk.MessageType.WARNING, buttons=Gtk.ButtonsType.CLOSE,
                text="历史趋势暂不可用")
            dialog.format_secondary_text("无法打开历史数据库。实时监控仍可使用。")
            dialog.connect("response", lambda window, _response: window.destroy())
            dialog.show()
            return
        if self.history_window is None:
            self.history_window = HistoryWindow(self)
            self.history_window.window.connect(
                "destroy", lambda *_args: setattr(self, "history_window", None))
        self.history_window.refresh()
        self.history_window.window.show_all()
        self.history_window.window.present()

    def open_detail(self, kind, anchor_x=None, event_time=Gdk.CURRENT_TIME,
                    panel_y=None, panel_anchor=None):
        started = time.monotonic()
        detail = self.detail_window
        UI_LOG.info("detail request kind=%s current=%s anchor=%s", kind,
                    detail.kind if detail else None, anchor_x)
        from_panel = panel_y is not None or panel_anchor is not None
        if detail is not None:
            if from_panel and detail.kind == kind and detail.window.get_visible():
                self.close_detail()
                return
            if detail.kind != kind:
                self.close_detail()
                detail = None
        if detail is None:
            detail = DetailWindow(self, kind)
            self.detail_window = detail
            detail.window.connect("destroy", self._on_detail_destroy, detail)
            UI_LOG.info("detail created kind=%s elapsed_ms=%d", kind,
                        round((time.monotonic() - started) * 1000))
        detail.refresh()
        UI_LOG.info("detail refreshed kind=%s elapsed_ms=%d", kind,
                    round((time.monotonic() - started) * 1000))
        detail.panel_anchor = panel_anchor
        detail.panel_y = panel_y
        detail.anchor_x = anchor_x
        detail.window.set_transient_for(None if from_panel else self.bar.win)
        detail.window.show_all()
        self._position_detail(detail)
        detail.window.present_with_time(event_time)
        GLib.timeout_add(120, self._log_detail_state, detail)
        UI_LOG.info("detail presented kind=%s visible=%s active=%s elapsed_ms=%d",
                    kind, detail.window.get_visible(), detail.window.is_active(),
                    round((time.monotonic() - started) * 1000))

    def _position_detail(self, detail):
        anchor_x = getattr(detail, "anchor_x", None)
        try:
            panel_anchor = getattr(detail, "panel_anchor", None)
            if panel_anchor is not None:
                edge, x, y, workarea = panel_anchor
                width, height = detail.window.get_size()
                x, y = panel_popup_position(edge, x, y, width, height, workarea)
                detail.window.move(x, y)
                UI_LOG.info("panel detail positioned kind=%s edge=%s x=%d y=%d",
                            detail.kind, edge, x, y)
                return
            bar_x, bar_y = self.bar.win.get_position()
            panel_y = getattr(detail, "panel_y", None)
            if panel_y is not None:
                bar_y = panel_y
            popup_w, popup_h = detail.window.get_size()
            anchor_x = anchor_x if anchor_x is not None else bar_x + popup_w / 2.0
            display = Gdk.Display.get_default()
            monitor = display.get_monitor_at_point(int(anchor_x), int(bar_y))
            monitor = monitor or display.get_primary_monitor()
            geometry = monitor.get_workarea() if monitor else None
            x = int(anchor_x - popup_w / 2.0)
            y = bar_y + round(BAR_H * self.s) + 8
            if geometry:
                min_x, max_x = geometry.x + 8, geometry.x + geometry.width - popup_w - 8
                x = min(max(x, min_x), max(min_x, max_x))
                if panel_y is not None and panel_y >= geometry.y + geometry.height / 2:
                    y = bar_y - popup_h - 8
                elif y + popup_h > geometry.y + geometry.height - 8:
                    y = bar_y - popup_h - 8
                min_y, max_y = geometry.y + 8, geometry.y + geometry.height - popup_h - 8
                y = min(max(y, min_y), max(min_y, max_y))
            detail.window.move(x, y)
            UI_LOG.info("detail positioned kind=%s x=%d y=%d size=%dx%d",
                        detail.kind, x, y, popup_w, popup_h)
        except Exception:
            UI_LOG.exception("detail position failed kind=%s", detail.kind)

    def _log_detail_state(self, detail):
        if not detail._destroyed:
            UI_LOG.info("detail settled kind=%s mapped=%s active=%s position=%s size=%s",
                        detail.kind, detail.window.get_mapped(), detail.window.is_active(),
                        detail.window.get_position(), detail.window.get_size())
        return False

    def _on_detail_destroy(self, _window, detail):
        UI_LOG.info("detail destroyed kind=%s current=%s", detail.kind,
                    self.detail_window.kind if self.detail_window else None)
        if self.detail_window is detail:
            self.detail_window = None

    def close_detail(self):
        detail = self.detail_window
        if detail is not None:
            UI_LOG.info("detail close requested kind=%s", detail.kind)
            detail.window.destroy()

    def set_iface(self, iface):
        iface = (iface or "").strip()
        if iface == self.cfg["iface"]:
            return
        self.cfg["iface"] = iface
        save_config(self.cfg)
        self.sampler.iface_cfg = iface
        self.sampler.iface = iface or default_iface()
        self.sampler.prev_net = None
        self.sampler.h_rx.clear()
        self.sampler.h_tx.clear()
        self.win.queue_draw()
        self.bar.win.queue_draw()

    def set_disk_mount(self, mount):
        mount = mount if isinstance(mount, str) and mount.startswith("/") else "/"
        if mount == self.cfg["disk_mount"]:
            return
        self.cfg["disk_mount"] = mount
        save_config(self.cfg)
        self.sampler.disk_mount = mount
        try:
            self.sampler.du = psutil.disk_usage(mount)
        except Exception:
            pass
        self.win.queue_draw()
        self.bar.win.queue_draw()

    def set_temp_warn(self, v):
        v = max(30, min(120, int(v)))
        if v == self.cfg["temp_warn"]:
            return
        self.cfg["temp_warn"] = v
        save_config(self.cfg)
        self.win.queue_draw()
        self.bar.win.queue_draw()

    def set_card_item(self, key, value):
        self.cfg["card_items"][key] = bool(value)
        save_config(self.cfg)
        self.win.queue_draw()

    def enable_fallback_icon(self):
        """SNI 注册失败时回退到传统 Gtk.StatusIcon（X11 可用）。"""
        if self.fallback_icon is not None or not hasattr(Gtk, "StatusIcon"):
            return
        try:
            icon = Gtk.StatusIcon()
            icon.set_tooltip_text(APP_NAME)
            try:
                gi.require_version("GdkPixbuf", "2.0")
                from gi.repository import GdkPixbuf
                im = make_icon_pix(24)
                pb = GdkPixbuf.Pixbuf.new_from_data(
                    im.tobytes(), GdkPixbuf.Colorspace.RGB, True, 8,
                    im.width, im.height, im.width * 4)
                icon.set_from_pixbuf(pb)
            except Exception:
                icon.set_from_icon_name("kystatsmenu")
            icon.connect("activate", lambda *a: self.toggle())
            icon.connect("popup-menu", self.on_fallback_menu)
            icon.set_visible(True)
            self.fallback_icon = icon
            print("kystatsmenu: SNI 不可用，已回退到 Gtk.StatusIcon", flush=True)
        except Exception:
            traceback.print_exc()

    def on_fallback_menu(self, icon, button, activate_time):
        menu = Gtk.Menu()
        for label, cb in (("显示/隐藏", self.toggle),
                          ("切换模式", self.switch_mode),
                          ("设置…", self.open_settings),
                          ("历史趋势…", self.open_history),
                          ("退出", self.quit)):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda w, f=cb: f())
            menu.append(item)
        menu.show_all()
        menu.popup(None, None, None, None, button, activate_time)

    def open_settings(self):
        if self.settings is None:
            self.settings = SettingsWindow(self)
        else:
            self.settings.sync()
        self.settings.win.present()

    def set_interval(self, sec):
        sec = max(1, min(60, int(sec)))
        if sec == self.interval:
            return
        self.interval = sec
        self.cfg["interval"] = sec
        save_config(self.cfg)
        if self.tick_src:
            GLib.source_remove(self.tick_src)
        self.tick_src = GLib.timeout_add_seconds(sec, self.tick)

    def switch_mode(self):
        if self.panel_change_pending:
            return
        target = self.next_mode()
        classic_config = self.classic_panel_config()
        if classic_config is not None:
            if self.mode == "panel":
                self.apply_mode("bar")
                return
            if target == "panel" and any(
                widget.get("id") == PANEL_WIDGET
                for view in classic_config.get("_views", [])
                for widget in view.get("widgets", [])
            ):
                self.apply_mode(target)
                return
        if "panel" not in (self.mode, target):
            self.apply_mode(target)
            return
        self.panel_change_pending = True
        method = "addCustomWidget" if target == "panel" else "removeCustomWidget"
        self.tray.conn.call("org.ukui.panel", "/panel", "org.ukui.panel", method,
                            GLib.Variant("(s)", (PANEL_WIDGET,)), GLib.VariantType("(b)"),
                            Gio.DBusCallFlags.NONE, 3000, None, self.panel_changed, target)

    @staticmethod
    def classic_panel_config():
        config_dir = GLib.get_user_config_dir()
        path = os.path.join(config_dir, "org.ukui", "ukui-panel", "panel.json")
        try:
            with open(path, encoding="utf-8") as config_file:
                config = json.load(config_file)
        except (OSError, ValueError):
            return None
        if isinstance(config, dict) and config.get("currentPanelVersion") == 0:
            return config
        return None

    def panel_changed(self, connection, result, target):
        self.panel_change_pending = False
        try:
            success, = connection.call_finish(result).unpack()
        except GLib.Error:
            UI_LOG.exception("UKUI panel mode change failed")
            message = "无法连接 UKUI 面板。请确认面板已启动后重试。"
        else:
            if success:
                self.apply_mode(target)
                return
            UI_LOG.warning("UKUI panel rejected widget update target=%s", target)
            message = ("当前使用经典任务栏。原生嵌入需要三岛任务栏，部分 UKUI 版本未提供切换入口。"
                       if self.classic_panel_config() is not None else "UKUI 面板拒绝了小组件更新。")
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.WARNING,
                                   buttons=Gtk.ButtonsType.CLOSE,
                                   text="无法切换任务栏模式")
        dialog.format_secondary_text(message)
        dialog.connect("response", lambda window, _response: window.destroy())
        dialog.show()

    def apply_mode(self, target):
        self.mode = target
        self.close_detail()
        self.win.set_transient_for(self.bar.win if target != "panel" else None)
        self.cfg["mode"] = self.mode
        save_config(self.cfg)
        self.hide()
        self.bar.hide()
        if self.mode == "bar":
            self.bar.show()
        elif self.mode == "card":
            self.show()
        try:
            self.tray.menu.notify_items_changed()
        except Exception:
            traceback.print_exc()

    def quit(self):
        try:
            if self.history is not None:
                self.history.close()
        except Exception:
            pass
        if self.fallback_icon is not None:
            try:
                self.fallback_icon.set_visible(False)
            except Exception:
                pass
        try:
            self.tray.conn.emit_signal(None, "/StatusNotifierItem",
                                       "org.kde.StatusNotifierItem", "NewStatus",
                                       GLib.Variant("s", "Passive"))
        except Exception:
            traceback.print_exc()
        Gtk.main_quit()

    def place(self):
        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        g = mon.get_geometry()
        x = g.x + g.width - round(WIN_W * self.s) - round(8 * self.s)
        y = g.y + g.height - round(WIN_H * self.s) - round(52 * self.s)
        self.win.move(x, y)

    def toggle(self):
        if self.hide_source:
            GLib.source_remove(self.hide_source)
            self.hide_source = 0
        if self.mode == "bar":
            if self.bar.win.get_visible():
                self.bar.hide()
            else:
                self.bar.show()
            return
        if self.win.get_visible():
            self.hide()
        else:
            self.show()

    def on_bar_click(self):
        UI_LOG.info("main card toggle from bar visible=%s", self.win.get_visible())
        self.close_detail()
        if self.win.get_visible():
            self.hide()
        else:
            self.show(Gtk.get_current_event_time())

    def show(self, event_time=Gdk.CURRENT_TIME):
        if self.hide_source:
            GLib.source_remove(self.hide_source)
            self.hide_source = 0
        self.win.show_all()
        self.place()
        self.win.present_with_time(event_time)
        UI_LOG.info("main card shown event_time=%s", event_time)
        GLib.timeout_add(80, lambda: (self.place(), False)[1])
        GLib.timeout_add(300, lambda: (self.place(), False)[1])

    def hide(self):
        if self.hide_source:
            GLib.source_remove(self.hide_source)
            self.hide_source = 0
        self.win.hide()
        UI_LOG.info("main card hidden")

    def on_focus_out(self, w, e):
        UI_LOG.info("main card focus-out visible=%s", self.win.get_visible())
        if self.win.get_visible() and not self.hide_source:
            self.hide_source = GLib.timeout_add(150, self._auto_hide)
        return False

    def _auto_hide(self):
        self.hide_source = 0
        if not self.win.is_active():
            self.hide()
        return False

    def on_key(self, w, e):
        if e.keyval == Gdk.KEY_Escape:
            self.hide()
            return True
        return False

    def on_click(self, w, e):
        x, y = e.x / self.s, e.y / self.s
        UI_LOG.info("main card press x=%.1f y=%.1f close_box=%s", x, y, self.close_box)
        if self.close_box:
            bx, by, bw, bh = self.close_box
            if bx <= x <= bx + bw and by <= y <= by + bh:
                self.hide()
                return True
        return False

    def on_draw(self, widget, cr):
        pal = self.pal
        s = self.sampler
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.scale(self.s, self.s)

        cx, cy, cw, ch = CARD
        # soft shadow
        for i, a in ((12, 0.055), (8, 0.055), (4, 0.06)):
            rr(cr, cx - i / 2.0, cy - i / 2.0 + 5, cw + i, ch + i, RADIUS + i / 2.0)
            cr.set_source_rgba(0, 0, 0, a)
            cr.fill()
        rr(cr, cx, cy, cw, ch, RADIUS)
        cr.set_source_rgba(*pal["bg"])
        cr.fill_preserve()
        cr.set_source_rgba(*pal["border"])
        cr.set_line_width(1)
        cr.stroke()

        x0 = cx + 20
        x1 = cx + cw - 20
        W = x1 - x0

        # header
        text(cr, x0, cy + 16, APP_NAME, size=15, bold=True, color=pal["text"])
        cwid, _ch = text(cr, x1, cy + 19, "×", size=14, color=pal["faint"], align="right")
        self.close_box = (x1 - cwid - 8, cy + 12, cwid + 16, 24)
        text(cr, x1 - cwid - 18, cy + 20, s.iface, size=9, color=pal["faint"], align="right")
        cr.set_source_rgba(*pal["track"])
        cr.rectangle(x0, cy + 44, W, 1)
        cr.fill()

        y = cy + 56
        card = self.cfg["card_items"]
        warn = self.cfg["temp_warn"]
        first = True

        def begin(key):
            nonlocal first, y
            if not card.get(key, True):
                return False
            if not first:
                cr.set_source_rgba(*pal["track"])
                cr.rectangle(x0, y, W, 1)
                cr.fill()
                y += 14
            first = False
            return True

        # ---- CPU
        if begin("cpu"):
            text(cr, x0, y, "CPU", size=10, color=pal["dim"])
            text(cr, x0 + lw_of(cr, "CPU  ", 10) + 2, y, "%d 核" % len(s.cores),
                 size=9, color=pal["faint"])
            text(cr, x1, y - 9, "%d%%" % round(s.cpu), size=22, bold=True,
                 color=pal["cpu"], align="right")
            y += 34
            cvmax = max(max(s.h_cpu) * 1.45, 14.0) if s.h_cpu else 100.0
            spark(cr, x0, y, W, 40, s.h_cpu, min(cvmax, 100.0), pal["cpu"])
            y += 48
            n = len(s.cores)
            gap = 5.0
            if n > 1:
                gap = max(1.0, min(5.0, (W - n * 3.0) / (n - 1)))
            bw = max((W - gap * (n - 1)) / float(n), 3.0)
            for i, v in enumerate(s.cores):
                bx = x0 + i * (bw + gap)
                rr(cr, bx, y, bw, 6, 3)
                cr.set_source_rgba(*pal["track"])
                cr.fill()
                ratio = min(max(v / 100.0, 0.0), 1.0)
                fw = max(bw * ratio, 4.0)
                rr(cr, bx, y, fw, 6, 3)
                c = pal["cpu"]
                cr.set_source_rgba(c[0], c[1], c[2], 0.92 if ratio > 0.05 else 0.5)
                cr.fill()
            y += 16

        # ---- MEM
        if begin("mem"):
            m = s.mem
            text(cr, x0, y, "内存", size=10, color=pal["dim"])
            text(cr, x1, y, "%s / %s" % (fmt_size(m.used), fmt_size(m.total)),
                 size=10, color=pal["dim"], align="right")
            y += 23
            bar(cr, x0, y, W, 8, m.percent / 100.0, pal["mem"], pal)
            y += 19
            text(cr, x0, y, "%d%%" % round(m.percent), size=9, bold=True, color=pal["mem"])
            text(cr, x1, y, "可用 %s" % fmt_size(m.available), size=9, color=pal["faint"], align="right")
            y += 21

        # ---- SWAP
        if begin("swap"):
            sw = s.swap
            text(cr, x0, y, "交换", size=9, color=pal["faint"])
            text(cr, x1, y, "%s / %s" % (fmt_size(sw.used), fmt_size(sw.total)),
                 size=9, color=pal["faint"], align="right")
            y += 20
            bar(cr, x0, y, W, 5, (sw.percent / 100.0) if sw.total else 0.0, pal["swap"], pal)
            y += 16

        # ---- NET
        if begin("net"):
            text(cr, x0, y, "网络", size=10, color=pal["dim"])
            text(cr, x1, y, "↓ %s   ↑ %s" % (fmt_rate(s.rx), fmt_rate(s.tx)),
                 size=10, color=pal["net"], align="right")
            y += 16
            rmax = max(max(s.h_rx) * 1.7, 4096.0) if s.h_rx else 4096.0
            text(cr, x0, y + 4, "↓", size=9, color=pal["faint"])
            spark(cr, x0 + 14, y, W - 14, 26, s.h_rx, rmax, pal["net"])
            y += 30
            tmax = max(max(s.h_tx) * 1.7, 4096.0) if s.h_tx else 4096.0
            text(cr, x0, y + 4, "↑", size=9, color=pal["faint"])
            spark(cr, x0 + 14, y, W - 14, 26, s.h_tx, tmax, pal["net"])
            y += 34

        # ---- DISK
        if begin("disk"):
            du = s.du
            text(cr, x0, y, "磁盘", size=10, color=pal["dim"])
            text(cr, x1, y, "已用 %d%%" % round(du.percent), size=10, color=pal["disk"], align="right")
            y += 23
            bar(cr, x0, y, W, 6, du.percent / 100.0, pal["disk"], pal)
            y += 11
            text(cr, x0, y, "读 %s   写 %s" % (fmt_rate(s.dread), fmt_rate(s.dwrite)),
                 size=9, color=pal["faint"])
            text(cr, x1, y, "剩余 %s" % fmt_size(du.free), size=9, color=pal["faint"], align="right")
            y += 20

        # ---- TEMP
        if begin("temp"):
            text(cr, x0, y, "温度", size=10, color=pal["dim"])
            if s.temps:
                px = x0 + lw_of(cr, "温度  ", 10) + 2
                for name, v in s.temps[:2]:
                    wpx = pill(cr, px, y, name, "%.0f°C" % v,
                               temp_color(v, warn, pal), pal)
                    px += wpx + 8
            else:
                text(cr, x0 + 40, y, "无传感器", size=9, color=pal["faint"])

        # footer
        foot = os.uname().nodename
        if card.get("uptime", True):
            foot += " · 已运行 %s" % fmt_uptime(s.uptime)
        text(cr, x0, cy + ch - 22, foot, size=8, color=pal["faint"])
        text(cr, x1, cy + ch - 22, "更新 %s" % time.strftime("%H:%M:%S"),
             size=8, color=pal["faint"], align="right")
        return False


SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewToolTip"/>
  </interface>
</node>
"""


MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/>
      <arg type="i" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="u" direction="out"/>
      <arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupLayout">
      <arg type="ai" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="u" direction="out"/>
      <arg type="a(iia{sv}av)" direction="out"/>
    </method>
    <method name="GetProperties">
      <arg type="i" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="a{sv}" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/>
      <arg type="s" direction="in"/>
      <arg type="v" direction="in"/>
      <arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="ai" direction="in"/>
      <arg type="as" direction="in"/>
      <arg type="v" direction="in"/>
      <arg type="u" direction="in"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" direction="in"/>
      <arg type="b" direction="out"/>
    </method>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
    <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="ai"/></signal>
  </interface>
</node>
"""


class MenuHandler:
    def __init__(self, conn, get_items, on_show_hide, on_switch_mode,
                 on_settings, on_history, on_quit):
        self.conn = conn
        self.get_items = get_items
        self.on_show_hide = on_show_hide
        self.on_switch_mode = on_switch_mode
        self.on_settings = on_settings
        self.on_history = on_history
        self.on_quit = on_quit
        self.revision = 3
        node = Gio.DBusNodeInfo.new_for_xml(MENU_XML)
        conn.register_object("/MenuBar", node.interfaces[0],
                             self._call, self._get, None)
        GLib.timeout_add(1000, self._emit_layout_updated)

    def notify_items_changed(self):
        self.revision += 1
        try:
            self.conn.emit_signal(None, "/MenuBar", "com.canonical.dbusmenu",
                                  "LayoutUpdated",
                                  GLib.Variant("(ui)", (self.revision, 0)))
        except Exception:
            traceback.print_exc()

    def _emit_layout_updated(self):
        try:
            self.conn.emit_signal(None, "/MenuBar", "com.canonical.dbusmenu",
                                  "LayoutUpdated",
                                  GLib.Variant("(ui)", (self.revision, 0)))
        except Exception:
            traceback.print_exc()
        return False

    @staticmethod
    def _item_props(label):
        return {
            "enabled": GLib.Variant("b", True),
            "label": GLib.Variant("s", label),
            "visible": GLib.Variant("b", True),
        }

    @staticmethod
    def _root_props():
        return {
            "version": GLib.Variant("u", 4),
            "children-display": GLib.Variant("s", "submenu"),
        }

    @staticmethod
    def _layout_props():
        return {"children-display": GLib.Variant("s", "submenu")}

    def _children(self):
        return [GLib.Variant("(ia{sv}av)", (i, self._item_props(l), []))
                for i, l in self.get_items()]

    def _get(self, conn, sender, path, iface, prop):
        if prop == "Version":
            return GLib.Variant("u", 4)
        if prop == "Status":
            return GLib.Variant("s", "normal")
        if prop == "IconThemePath":
            return GLib.Variant("as", [])
        return None

    def _call(self, conn, sender, path, iface, method, params, inv):
        try:
            if method == "GetLayout":
                self.revision += 1
                inv.return_value(GLib.Variant(
                    "(u(ia{sv}av))", (self.revision,
                                       (0, self._layout_props(), self._children()))))
                return
            if method == "GetGroupLayout":
                self.revision += 1
                inv.return_value(GLib.Variant(
                    "(ua(iia{sv}av))", (self.revision,
                                        [(0, 0, self._layout_props(), self._children())])))
                return
            if method == "GetProperties":
                mid = params.get_child_value(0).get_int32()
                props = (self._root_props() if mid == 0
                         else self._item_props(dict(self.get_items()).get(mid, "")))
                inv.return_value(GLib.Variant("(a{sv})", (props,)))
                return
            if method == "GetGroupProperties":
                arr = [(0, self._root_props())] + [(i, self._item_props(l)) for i, l in self.get_items()]
                inv.return_value(GLib.Variant("(a(ia{sv}))", (arr,)))
                return
            if method == "AboutToShow":
                inv.return_value(GLib.Variant("(b)", (False,)))
                return
            if method == "Event":
                mid = params.get_child_value(0).get_int32()
                if params.get_child_value(1).get_string() == "clicked":
                    if mid == 1:
                        GLib.idle_add(lambda: (self.on_show_hide(), False)[1])
                    elif mid == 2:
                        GLib.idle_add(lambda: (self.on_switch_mode(), False)[1])
                    elif mid == 3:
                        GLib.idle_add(lambda: (self.on_settings(), False)[1])
                    elif mid == 4:
                        GLib.idle_add(lambda: (self.on_history(), False)[1])
                    elif mid == 5:
                        GLib.idle_add(lambda: (self.on_quit(), False)[1])
        except Exception:
            traceback.print_exc()
        inv.return_value(None)


class TrayItem:
    def __init__(self, on_activate, on_switch_mode, on_settings, on_history, on_quit,
                 menu_items_provider, on_register_failed=None):
        self.on_activate = on_activate
        self.on_register_failed = on_register_failed
        self.menu_items_provider = menu_items_provider
        self.node = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
        self.iface = self.node.interfaces[0]
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.conn.register_object("/StatusNotifierItem", self.iface,
                                  self._call, self._get, None)
        self.menu = MenuHandler(self.conn, self.on_menu_items,
                                on_activate, on_switch_mode, on_settings,
                                on_history, on_quit)
        self.name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
        Gio.bus_own_name_on_connection(self.conn, self.name,
                                       Gio.BusNameOwnerFlags.NONE,
                                       self._acquired, self._lost)

    def on_menu_items(self):
        return self.menu_items_provider()

    def _acquired(self, conn, name):
        try:
            conn.call_sync("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                           "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                           GLib.Variant("(s)", (name,)), None,
                           Gio.DBusCallFlags.NONE, 1500, None)
            print("SNI registered as %s" % name, flush=True)
        except Exception as e:
            print("SNI register failed: %s" % e, flush=True)
            if self.on_register_failed is not None:
                GLib.idle_add(lambda: (self.on_register_failed(), False)[1])

    def _lost(self, conn, name):
        print("SNI name lost", flush=True)

    def _get(self, conn, sender, path, iface, prop):
        v = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "kystatsmenu"),
            "Title": GLib.Variant("s", APP_NAME),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", "kystatsmenu"),
            "IconPixmap": GLib.Variant("a(iiay)", icon_pixmaps()),
            "Menu": GLib.Variant("o", "/MenuBar"),
            "ItemIsMenu": GLib.Variant("b", False),
            "ToolTip": GLib.Variant("(sa(iiay)ss)",
                                    ("kystatsmenu", [(0, 0, b"")], APP_NAME,
                                     "CPU / 内存 / 网络 / 磁盘")),
        }.get(prop)
        return v

    def _call(self, conn, sender, path, iface, method, params, inv):
        try:
            if method in ("Activate", "SecondaryActivate"):
                GLib.idle_add(lambda: (self.on_activate(), False)[1])
        except Exception:
            pass
        inv.return_value(GLib.Variant("()", ()))


def acquire_instance_lock():
    # DBUS_NAME_FLAG_DO_NOT_QUEUE: 请求即失败，不排队等锁
    try:
        conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = conn.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "RequestName",
            GLib.Variant("(su)", ("org.ukui.statmon", 0x4)),
            GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, -1, None)
        return res.get_child_value(0).get_uint32() == 1
    except Exception:
        traceback.print_exc()
        return False


def main():
    if not CAIRO_FOREIGN_OK:
        sys.stderr.write(
            "kystatsmenu: 缺少 python3-gi-cairo（gi._gi_cairo），"
            "GTK 无法绘制界面，请安装后重试。\n")
        sys.exit(1)
    if not acquire_instance_lock():
        print("kystatsmenu: another instance already running", flush=True)
        sys.exit(0)
    app = App()
    autoshow = ("--show" in sys.argv) or os.environ.get("STATMON_SHOW") == "1"
    GLib.timeout_add(400, lambda: (app.show() if autoshow else False, False)[1])
    Gtk.main()


if __name__ == "__main__":
    main()
