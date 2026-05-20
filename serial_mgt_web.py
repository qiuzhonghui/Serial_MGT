#!/usr/bin/env python3
"""
串口管理 Web 工具
支持 ARM/X86 处理器，兼容 Armbian、Debian、Ubuntu、RHEL 等 Linux 系统。
Web版：扫描USB串口 → 网页管理 → 网页串口终端。
持久化修改串口名称/波特率等参数，新设备自动提示配置。
仅依赖: Python3 + pyserial + flask （无 flask-socketio / eventlet）
启动: python3 serial_mgt_web.py
默认端口: 5000
"""

import os
import sys
import json
import glob
import hashlib
import datetime
import subprocess
import threading
import collections
import time
import logging
from pathlib import Path
from threading import Lock, Event

# ── Logging ───────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("serial_mgt")
logging.getLogger("werkzeug").setLevel(logging.WARNING)

# ── Dependency checks ─────────────────────────────────
try:
    import serial
    import serial.tools.list_ports
except ImportError:
    print("[ERROR] Python 'pyserial' module not installed.")
    print("        pip3 install pyserial")
    print("        or: apt install python3-serial")
    sys.exit(1)

try:
    from flask import Flask, render_template_string, request, jsonify, Response
except ImportError:
    print("[ERROR] Python 'flask' module not installed.")
    print("        pip3 install flask")
    print("        or: apt install python3-flask")
    sys.exit(1)

# ── Constants ─────────────────────────────────────────
VERSION = "1.1.0"
CONFIG_DIR = Path.home() / ".config" / "serial_mgt"
CONFIG_FILE = CONFIG_DIR / "devices.json"
SCRATCHPAD_FILE = CONFIG_DIR / "scratchpad.txt"
DEFAULT_BAUDRATE = 115200
WEB_HOST = os.environ.get("SERIAL_MGT_HOST", "0.0.0.0")
WEB_PORT = int(os.environ.get("SERIAL_MGT_PORT", 5000))

DATA_BITS_MAP = {5: serial.FIVEBITS, 6: serial.SIXBITS, 7: serial.SEVENBITS, 8: serial.EIGHTBITS}
PARITY_MAP = {
    "N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
    "O": serial.PARITY_ODD, "M": serial.PARITY_MARK, "S": serial.PARITY_SPACE,
}
STOP_BITS_MAP = {1: serial.STOPBITS_ONE, 1.5: serial.STOPBITS_ONE_POINT_FIVE, 2: serial.STOPBITS_TWO}

app = Flask(__name__)
app.secret_key = os.environ.get("SERIAL_MGT_SECRET", os.urandom(24).hex())


# ╔══════════════════════════════════════════════════════╗
# ║                 SerialManager                       ║
# ╚══════════════════════════════════════════════════════╝

RxEntry = collections.namedtuple("RxEntry", ["text", "hex"])


class SerialManager:
    """Encapsulates serial connection state with thread-safe access."""

    def __init__(self):
        self._conn = None
        self._lock = Lock()
        self._rx_buffer = collections.deque(maxlen=5000)
        self._stop = Event()
        self._generation = 0

    # ── Public properties ──────────────────────────────

    @property
    def is_connected(self):
        with self._lock:
            return self._conn is not None and self._conn.is_open

    # ── Connection management ──────────────────────────

    def connect(self, path, baudrate, data_bits, parity, stop_bits,
                dtr=True, rts=True):
        """Open a new serial connection. Returns (success, error_message)."""
        self._stop.set()
        time.sleep(0.15)

        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

            self._stop.clear()
            self._rx_buffer.clear()
            self._generation += 1

            try:
                ser = serial.Serial(
                    port=path,
                    baudrate=baudrate,
                    bytesize=DATA_BITS_MAP.get(data_bits, serial.EIGHTBITS),
                    parity=PARITY_MAP.get(parity, serial.PARITY_NONE),
                    stopbits=STOP_BITS_MAP.get(float(stop_bits), serial.STOPBITS_ONE),
                    timeout=0.05,
                    xonxoff=False,
                    rtscts=False,
                    dsrdtr=False,
                )
                ser.dtr = dtr
                ser.rts = rts
                ser.reset_output_buffer()
                self._conn = ser
            except Exception as e:
                log.warning("Failed to open %s: %s", path, e)
                return False, str(e)

        # Brief settle for DTR/RTS to avoid line-noise garbage
        time.sleep(0.1)
        ser.reset_input_buffer()

        t = threading.Thread(target=self._reader_thread, daemon=True)
        t.start()
        log.info("Connected to %s @ %d %d%s%s (DTR=%s RTS=%s)",
                 path, baudrate, data_bits, parity, stop_bits, dtr, rts)
        return True, None

    def disconnect(self):
        """Close the serial connection."""
        self._stop.set()
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
        log.info("Serial disconnected")

    # ── Data I/O ───────────────────────────────────────

    def send(self, data):
        """Send bytes to the serial port. Returns (success, error_message)."""
        with self._lock:
            if self._conn is None or not self._conn.is_open:
                return False, "未连接串口"
            try:
                self._conn.write(data.encode("utf-8", errors="replace"))
                self._conn.flush()
                return True, None
            except serial.SerialException as e:
                log.warning("Send failed: %s", e)
                return False, str(e)

    def drain_rx(self):
        """Atomically drain the receive buffer. Returns list of RxEntry."""
        with self._lock:
            entries = list(self._rx_buffer)
            self._rx_buffer.clear()
        return entries

    # ── Control ────────────────────────────────────────

    def set_dtr(self, state):
        with self._lock:
            if self._conn is not None and self._conn.is_open:
                self._conn.dtr = state
                return True
        return False

    def set_rts(self, state):
        with self._lock:
            if self._conn is not None and self._conn.is_open:
                self._conn.rts = state
                return True
        return False

    # ── Internal reader thread ─────────────────────────

    def _reader_thread(self):
        my_gen = self._generation
        while not self._stop.is_set():
            if self._generation != my_gen:
                break
            try:
                with self._lock:
                    ser = self._conn
                if ser is None:
                    time.sleep(0.15)
                    continue
                try:
                    if not ser.is_open:
                        time.sleep(0.5)
                        continue
                    waiting = ser.in_waiting
                    if waiting > 0:
                        data = ser.read(min(waiting, 4096))
                        if not data:
                            time.sleep(0.01)
                            continue
                    else:
                        time.sleep(0.05)
                        continue
                except serial.SerialException as e:
                    if self._generation != my_gen:
                        break
                    log.warning("Reader port error: %s", e)
                    with self._lock:
                        if self._conn is ser:
                            try:
                                ser.close()
                            except Exception:
                                pass
                            self._conn = None
                    time.sleep(0.5)
                    continue
                except (OSError, TypeError, ValueError) as e:
                    if self._generation != my_gen:
                        break
                    log.debug("Reader transient error: %s", e)
                    time.sleep(0.1)
                    continue
                if data:
                    try:
                        text = data.decode("utf-8", errors="replace")
                    except Exception:
                        text = repr(data)
                    hex_str = data.hex()
                    with self._lock:
                        self._rx_buffer.append(RxEntry(text=text, hex=hex_str))
            except Exception as e:
                log.error("Reader unexpected error: %s", e)
                time.sleep(0.3)


active_connections: dict[str, SerialManager] = {}


# ╔══════════════════════════════════════════════════════╗
# ║               Config Helpers                       ║
# ╚══════════════════════════════════════════════════════╝

def load_config():
    if not CONFIG_FILE.exists():
        return {"devices": {}}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config = json.load(f)
        if "devices" not in config:
            config["devices"] = {}
        return config
    except (json.JSONDecodeError, IOError) as e:
        log.warning("Failed to load config: %s", e)
        return {"devices": {}}


def save_config(config):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.chmod(CONFIG_FILE, 0o600)
    except (IOError, TypeError) as e:
        log.error("Failed to save config: %s", e)


def get_usb_port_path(device_path):
    """Return the physical USB port location (e.g. '1-3.2'), stable across reboots."""
    try:
        syspath = f"/sys/class/tty/{os.path.basename(device_path)}"
        device_link = os.path.join(syspath, "device")
        if not os.path.exists(device_link):
            return None
        # Resolve the device symlink to get the full sysfs path
        real_device = os.path.realpath(device_link)
        # Walk up to find the USB device level (the one with 'devpath')
        parent = os.path.dirname(real_device)
        for _ in range(5):
            devpath_file = os.path.join(parent, "devpath")
            if os.path.exists(devpath_file):
                with open(devpath_file, "r") as f:
                    return f.read().strip()
            parent = os.path.dirname(parent)
    except (IOError, OSError):
        pass
    return None


def get_device_uid(device_path):
    uid = None
    if os.path.exists(device_path):
        try:
            syspath = f"/sys/class/tty/{os.path.basename(device_path)}"
            if os.path.exists(syspath):
                for candidate in ["serial", "device/serial", "device/../serial"]:
                    candidate_path = os.path.join(syspath, candidate)
                    if os.path.exists(candidate_path):
                        with open(candidate_path, "r") as f:
                            val = f.read().strip()
                        if val:
                            uid = val
                            break
        except (IOError, OSError) as e:
            log.debug("sysfs UID read failed for %s: %s", device_path, e)

    if not uid:
        try:
            result = subprocess.run(
                ["udevadm", "info", "--query=property", "--name=" + device_path],
                capture_output=True, text=True, timeout=5,
            )
            for line in result.stdout.splitlines():
                if line.startswith("ID_SERIAL_SHORT="):
                    uid = line.split("=", 1)[1]
                    break
                if line.startswith("ID_SERIAL="):
                    uid = line.split("=", 1)[1]
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
            log.debug("udevadm failed for %s: %s", device_path, e)

    if not uid:
        # Fall back to USB port path — stable across reboots for same physical port
        port_path = get_usb_port_path(device_path)
        if port_path:
            uid = f"port:{port_path}"
        else:
            try:
                stat = os.stat(device_path)
                dev_id = f"{os.major(stat.st_rdev)}:{os.minor(stat.st_rdev)}"
                uid = hashlib.md5(dev_id.encode()).hexdigest()[:12]
            except OSError as e:
                log.debug("stat UID failed for %s: %s", device_path, e)

    if not uid:
        uid = os.path.basename(device_path)

    return uid


def get_device_info(device_path):
    info = {
        "path": device_path,
        "device": os.path.basename(device_path),
        "uid": get_device_uid(device_path),
        "usb_port": get_usb_port_path(device_path),
        "description": "",
        "manufacturer": "",
        "product": "",
        "is_usb": ("ttyUSB" in os.path.basename(device_path)
                   or "ttyACM" in os.path.basename(device_path)),
    }

    try:
        ports = list(serial.tools.list_ports.grep(device_path))
        if ports:
            port = ports[0]
            info["description"] = port.description or ""
            info["manufacturer"] = port.manufacturer or ""
            info["product"] = port.product or ""
            if port.vid is not None and port.pid is not None:
                info["vid"] = f"{port.vid:04x}"
                info["pid"] = f"{port.pid:04x}"
                info["is_usb"] = True
            if port.serial_number:
                info["serial_number"] = port.serial_number
    except Exception as e:
        log.debug("pyserial info failed for %s: %s", device_path, e)

    if not info["description"] and os.path.exists(device_path):
        syspath = f"/sys/class/tty/{os.path.basename(device_path)}"
        try:
            for attr in ["product", "manufacturer"]:
                attr_path = os.path.join(syspath, "device", attr)
                if not os.path.exists(attr_path):
                    attr_path = os.path.join(syspath, "device/..", attr)
                if os.path.exists(attr_path):
                    with open(attr_path, "r") as f:
                        info[attr] = f.read().strip()
        except (IOError, OSError) as e:
            log.debug("sysfs info failed for %s: %s", device_path, e)

    return info


def scan_serial_ports():
    ports = []
    patterns = ["/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyS*", "/dev/ttyAMA*"]
    seen = set()
    for pattern in patterns:
        for device_path in sorted(glob.glob(pattern)):
            if device_path not in seen:
                seen.add(device_path)
                ports.append(get_device_info(device_path))
    return ports


def matches_device(info, saved):
    # USB port path is the most reliable identifier for identical adapters
    if info.get("usb_port") and saved.get("usb_port") == info["usb_port"]:
        return True
    if saved.get("uid") and saved["uid"] == info["uid"]:
        return True
    if info["path"] == saved.get("path", ""):
        return True
    if info.get("serial_number") and saved.get("serial_number") == info["serial_number"]:
        return True
    if info.get("vid") and info.get("pid"):
        svid = saved.get("vid", "")
        spid = saved.get("pid", "")
        if svid and spid and svid == info["vid"] and spid == info["pid"]:
            if (not saved.get("serial_number")
                    or saved.get("serial_number") == info.get("serial_number")):
                return True
    return False


def find_saved_device(info, config):
    devices = config.get("devices", {})
    # Priority 1: USB port match — most reliable across reboots for same physical port
    if info.get("usb_port"):
        for key, saved in devices.items():
            if saved.get("usb_port") == info["usb_port"]:
                return key, saved
    # Priority 2: exact path match, but verify via usb_port if both have one
    for key, saved in devices.items():
        if saved.get("path") == info["path"]:
            if info.get("usb_port") and saved.get("usb_port"):
                if info["usb_port"] != saved["usb_port"]:
                    continue  # path swapped — this is a different device
            return key, saved
    # Priority 3: UID or serial/vid-pid match if saved path no longer exists
    if info.get("uid"):
        for key, saved in devices.items():
            if matches_device(info, saved):
                saved_path = saved.get("path", "")
                if saved_path and not os.path.exists(saved_path):
                    return key, saved
    return None, None


# ╔══════════════════════════════════════════════════════╗
# ║                HTML Template                        ║
# ╚══════════════════════════════════════════════════════╝

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>串口设备管理工具 v{{ version }}</title>
<style>
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: 'Consolas', 'Menlo', 'DejaVu Sans Mono', monospace;
  background: #0d1117; color: #c9d1d9; height: 100vh; overflow: hidden;
  display: flex; flex-direction: column;
}
.header {
  background: #161b22; border-bottom: 1px solid #30363d;
  padding: 12px 24px; display: flex; align-items: center; justify-content: space-between;
  flex-shrink: 0;
}
.header h1 { font-size: 18px; color: #58a6ff; }
.header .subtitle { font-size: 12px; color: #8b949e; margin-left: 12px; }
.header .version { font-size: 11px; color: #484f58; }
.container { flex: 1; display: flex; overflow: hidden; }
.sidebar {
  width: 420px; min-width: 320px; background: #161b22;
  border-right: 1px solid #30363d; display: flex; flex-direction: column;
  overflow: hidden; flex-shrink: 0;
}
.sidebar-header {
  padding: 14px 16px; border-bottom: 1px solid #30363d;
  display: flex; align-items: center; justify-content: space-between;
}
.sidebar-header h2 { font-size: 14px; color: #c9d1d9; }
.btn {
  padding: 6px 14px; border: 1px solid #30363d; border-radius: 6px;
  background: #21262d; color: #c9d1d9; cursor: pointer; font-size: 12px;
  font-family: inherit; transition: all 0.15s;
}
.btn:hover { background: #30363d; border-color: #8b949e; }
.btn-primary { background: #238636; border-color: #2ea043; color: #fff; }
.btn-primary:hover { background: #2ea043; }
.btn-danger { background: #da3633; border-color: #f85149; color: #fff; }
.btn-danger:hover { background: #f85149; }
.btn-warn { background: #9e6a03; border-color: #d2991d; color: #fff; }
.btn-warn:hover { background: #d2991d; }
.btn-sm { padding: 3px 8px; font-size: 10px; }
.device-list { flex: 1; overflow-y: auto; padding: 8px; }
.scratchpad-bar {
  flex-shrink: 0; border-top: 1px solid #30363d; background: #0d1117;
}
.scratchpad-header {
  padding: 6px 12px 2px; display: flex; justify-content: space-between; align-items: center;
}
.scratchpad-header span { font-size: 12px; color: #8b949e; }
.scratchpad-header .scratchpad-hint { font-size: 10px; color: #484f58; }
.scratchpad-container {
  position: relative; width: 100%; height: 100px;
}
.scratchpad-input {
  width: 100%; height: 100px; padding: 8px 36px 8px 12px; background: #0d1117;
  border: none; border-top: 1px solid #21262d; color: #c9d1d9;
  font-family: inherit; font-size: 12px; resize: vertical; outline: none;
  line-height: 1.4;
}
.scratchpad-input::placeholder { color: #484f58; }
.scratchpad-input:focus { border-color: #58a6ff; }
.scratchpad-buttons {
  position: absolute; top: 8px; right: 4px; bottom: 8px;
  display: flex; flex-direction: column; gap: 2px;
  overflow-y: auto; pointer-events: none; width: 30px;
}
.scratchpad-line-btn {
  pointer-events: auto; padding: 1px 4px; font-size: 9px; min-height: 16px;
  background: #238636; color: #fff; border: none; border-radius: 4px;
  cursor: pointer; font-family: inherit; flex-shrink: 0;
}
.scratchpad-line-btn:hover { background: #2ea043; }
.scratchpad-line-btn.hidden { display: none; }
.section-title {
  font-size: 12px; color: #8b949e; padding: 8px 8px 6px;
  border-bottom: 1px solid #21262d; margin-bottom: 6px;
}
.device-card {
  background: #0d1117; border: 1px solid #21262d; border-radius: 8px;
  padding: 10px 12px; margin-bottom: 8px;
}
.device-card.new { border-color: #9e6a03; }
.device-card.active { border-color: #2ea043; }
.device-name {
  font-size: 14px; font-weight: bold; color: #58a6ff; margin-bottom: 4px;
  display: flex; align-items: center; gap: 8px;
}
.device-name .badge {
  color: #fff; font-size: 10px; padding: 1px 6px;
  border-radius: 4px; font-weight: normal;
}
.badge-new { background: #9e6a03; }
.badge-connected { background: #238636; }
.device-meta { font-size: 11px; color: #8b949e; margin-bottom: 8px; }
.device-meta span { margin-right: 12px; }
.device-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.terminal-area { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
.terminal-menu {
  padding: 6px 16px; background: #161b22; border-bottom: 1px solid #30363d;
  display: flex; align-items: center; gap: 8px; flex-shrink: 0; flex-wrap: wrap;
}
.terminal-menu .btn { padding: 4px 10px; font-size: 11px; }
.terminal-menu label { font-size: 11px; color: #8b949e; display: flex; align-items: center; gap: 3px; }
.terminal-menu input[type="checkbox"] { accent-color: #58a6ff; }
.terminal-menu input[type="number"] {
  width: 45px; padding: 2px 4px; background: #0d1117; border: 1px solid #30363d;
  border-radius: 4px; color: #c9d1d9; font-family: inherit; font-size: 11px;
  text-align: center;
}
.terminal-menu .separator { width: 1px; height: 18px; background: #30363d; margin: 0 4px; }
.terminal-header {
  padding: 10px 16px; background: #161b22; border-bottom: 1px solid #30363d;
  display: flex; align-items: center; justify-content: space-between; flex-shrink: 0;
}
.terminal-header .conn-info { font-size: 13px; color: #58a6ff; }
.terminal-header .conn-info .port { color: #7ee787; }
.terminal-output {
  flex: 1; overflow-y: auto; padding: 12px 16px;
  background: #0d1117; font-size: 13px; line-height: 1.5;
  white-space: pre-wrap; word-break: break-all;
  font-family: 'Consolas', 'Menlo', 'DejaVu Sans Mono', monospace;
  user-select: text; -webkit-user-select: text;
  outline: none; border: 1px solid #30363d;
}
.terminal-output.focused { border-color: #58a6ff; box-shadow: 0 0 0 2px rgba(88, 166, 255, 0.2); }
.terminal-output .rx { color: #c9d1d9; }
.terminal-output .tx { color: #58a6ff; }
.terminal-output .info { color: #8b949e; }
.terminal-output .warn { color: #d2991d; }
.terminal-output .error { color: #f85149; }
.terminal-output .echo { color: #484f58; }
.terminal-cursor {
  display: inline-block; width: 8px; height: 15px; vertical-align: text-bottom;
  background: #c9d1d9;
}
/* ── Tab bar ── */
.tab-bar {
  display: flex; align-items: center; background: #161b22;
  border-bottom: 1px solid #30363d; flex-shrink: 0;
  overflow-x: auto; min-height: 34px;
}
.tab-bar::-webkit-scrollbar { height: 3px; }
.tab-bar::-webkit-scrollbar-thumb { background: #30363d; border-radius: 2px; }
.tab-item {
  display: flex; align-items: center; gap: 6px;
  padding: 6px 12px; font-size: 12px; color: #8b949e;
  border-right: 1px solid #21262d; cursor: pointer;
  white-space: nowrap; user-select: none;
  transition: background 0.15s; min-width: 0; flex-shrink: 0;
}
.tab-item:hover { background: #21262d; color: #c9d1d9; }
.tab-item.active { background: #0d1117; color: #58a6ff; border-bottom: 2px solid #58a6ff; }
.tab-item .tab-label { overflow: hidden; text-overflow: ellipsis; max-width: 200px; }
.tab-item .tab-close {
  font-size: 14px; line-height: 1; color: #484f58;
  padding: 0 2px; border-radius: 3px; flex-shrink: 0;
}
.tab-item .tab-close:hover { color: #f85149; background: #30363d; }
.tab-item .tab-status {
  width: 6px; height: 6px; border-radius: 50%; flex-shrink: 0;
}
.tab-status.connected { background: #2ea043; }
.tab-status.disconnected { background: #f85149; }
.tab-content {
  flex: 1; display: none; flex-direction: column; overflow: hidden;
}
.tab-content.active { display: flex; }
.placeholder {
  flex: 1; display: flex; align-items: center; justify-content: center;
  flex-direction: column; color: #484f58; font-size: 16px;
}
.placeholder .icon { font-size: 48px; margin-bottom: 12px; }
.modal-overlay {
  position: fixed; top: 0; left: 0; width: 100%; height: 100%;
  background: rgba(0,0,0,0.7); display: flex; align-items: center;
  justify-content: center; z-index: 100;
}
.modal {
  background: #161b22; border: 1px solid #30363d; border-radius: 12px;
  padding: 24px; width: 440px; max-height: 80vh; overflow-y: auto;
}
.modal h3 { font-size: 16px; color: #58a6ff; margin-bottom: 16px; }
.modal label { display: block; font-size: 12px; color: #8b949e; margin-bottom: 4px; margin-top: 12px; }
.modal input, .modal select {
  width: 100%; padding: 8px 12px; background: #0d1117; border: 1px solid #30363d;
  border-radius: 6px; color: #c9d1d9; font-family: inherit; font-size: 13px;
  outline: none;
}
.modal input:focus, .modal select:focus { border-color: #58a6ff; }
.modal-actions { display: flex; gap: 8px; margin-top: 20px; justify-content: flex-end; }
.toast {
  position: fixed; top: 16px; right: 16px; padding: 10px 20px;
  border-radius: 8px; font-size: 13px; z-index: 200; animation: slideIn 0.3s;
}
.toast.success { background: #238636; color: #fff; }
.toast.error { background: #da3633; color: #fff; }
.toast.warn { background: #9e6a03; color: #fff; }
@keyframes slideIn { from { transform: translateX(100%); opacity: 0; } to { transform: translateX(0); opacity: 1; } }
</style>
</head>
<body>

<div class="header">
  <div style="display:flex;align-items:center;">
    <h1>SERIAL PORT MANAGER</h1>
    <span class="subtitle">串口设备管理工具</span>
  </div>
  <span class="version">v{{ version }}</span>
</div>

<div class="container">
  <div class="sidebar" id="sidebar">
    <div class="sidebar-header">
      <h2>设备列表</h2>
      <button class="btn" onclick="refreshPorts()">刷新</button>
    </div>
    <div class="device-list" id="deviceList"></div>
    <div id="hiddenSection" style="display:none;flex-shrink:0;border-top:1px solid #30363d;">
      <div class="section-title" onclick="toggleHiddenDevices()" style="cursor:pointer;user-select:none;display:flex;align-items:center;gap:6px;">
        <span id="hiddenToggleIcon">&#9654;</span> 已隐藏 (<span id="hiddenCount">0</span>)
      </div>
      <div id="hiddenDeviceList" style="display:none;padding:4px 8px;max-height:240px;overflow-y:auto;"></div>
    </div>
    <div class="scratchpad-bar">
      <div class="scratchpad-header">
        <span>便签</span>
        <span class="scratchpad-hint">拖选文本自动复制 | 右键粘贴到终端</span>
      </div>
      <div class="scratchpad-container">
        <textarea id="scratchpad" class="scratchpad-input" placeholder="粘贴/输入临时文本在此..."
                  autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"></textarea>
        <div id="scratchpadButtons" class="scratchpad-buttons"></div>
      </div>
    </div>
  </div>

  <div class="terminal-area" id="terminalArea">
    <div class="tab-bar" id="tabBar" style="display:none;"></div>
    <div id="terminalMenu" class="terminal-menu" style="display:none;">
      <button class="btn" onclick="adjustFontSize(-1)">字体-</button>
      <button class="btn" onclick="adjustFontSize(1)">字体+</button>
      <button class="btn" id="hexToggle" onclick="toggleHexMode()">HEX</button>
      <button class="btn" onclick="copySelection()">复制</button>
      <button class="btn" onclick="pasteToTerminal()">粘贴</button>
      <button class="btn" onclick="saveTerminalLog()">保存日志</button>
      <span class="separator"></span>
      <label><input type="checkbox" id="autoReconnectToggle" onchange="toggleAutoReconnect(this.checked)" checked>自动重连</label>
      <span>间隔:</span>
      <input type="number" id="reconnectInterval" value="10" min="1" max="60">
      <span>次:</span>
      <input type="number" id="reconnectMaxAttempts" value="3" min="1" max="100">
      <button class="btn" onclick="manualReconnect()">手动重连(R)</button>
      <span class="separator"></span>
      <label><input type="checkbox" id="dtrToggle" onchange="setDtr(this.checked)" checked>DTR</label>
      <label><input type="checkbox" id="rtsToggle" onchange="setRts(this.checked)" checked>RTS</label>
      <label><input type="checkbox" id="echoToggle" onchange="toggleLocalEcho(this.checked)">本地回显</label>
    </div>
    <div id="terminalPlaceholder" class="placeholder">
      <div class="icon">&#x1F5A7;</div>
      <div>选择左侧设备开始连接</div>
    </div>
    <div id="terminalContainer" style="display:none;flex:1;flex-direction:column;overflow:hidden;">
      <div class="terminal-header">
        <div class="conn-info">
          已连接: <span class="port" id="connPort">-</span>
          <span style="color:#8b949e;font-size:11px;margin-left:8px;" id="connParams"></span>
        </div>
        <button class="btn btn-danger" onclick="disconnectDevice()">断开</button>
      </div>
      <div id="tabContents" style="flex:1;display:flex;flex-direction:column;overflow:hidden;"></div>
    </div>
  </div>
</div>

<div id="modalOverlay" class="modal-overlay" style="display:none;"></div>
<div id="toastContainer"></div>
<input type="text" id="keyboardCapture" style="position:fixed;top:-100px;left:-100px;width:1px;height:1px;opacity:0;" tabindex="-1">
<div id="pasteTarget" contenteditable="true" style="position:fixed;top:-100px;left:-100px;width:1px;height:1px;opacity:0;"></div>

<script>
// ── State ────────────────────────────────────────────
var tabs = {};               // {conn_id: tabObject}
var activeTabId = null;      // currently visible tab conn_id
var tabOrder = [];           // ordered conn_id list for tab bar
var pollTimer = null;
var pollInterval = 50;
var fontSize = 13;
var maxTerminalElements = 2000;

// ── API helper ───────────────────────────────────────
function api(method, url, body) {
  var opts = { method: method, headers: {'Content-Type': 'application/json'} };
  if (body) opts.body = JSON.stringify(body);
  return fetch(url, opts).then(function(r) { return r.json(); }).catch(function(e) {
    console.error('[api] ' + method + ' ' + url + ' failed:', e);
    return { error: String(e) };
  });
}

// ── Tab management ───────────────────────────────────
function createTabContentDom() {
  var wrapper = document.createElement('div');
  wrapper.className = 'tab-content';
  var output = document.createElement('div');
  output.className = 'terminal-output';
  output.tabIndex = 0;
  var cursor = document.createElement('span');
  cursor.className = 'terminal-cursor';
  var rxBuffer = document.createElement('span');
  rxBuffer.appendChild(cursor);
  output.appendChild(rxBuffer);
  wrapper.appendChild(output);
  document.getElementById('tabContents').appendChild(wrapper);

  // Click: switch to this tab and focus
  output.addEventListener('click', function(e) {
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed) {
      for (var cid in tabs) {
        if (tabs[cid].outputEl === output) { switchToTab(cid); break; }
      }
      focusTerminal();
    }
  });
  // Mouseup: copy selection
  output.addEventListener('mouseup', function(e) {
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed) return;
    var text = sel.toString();
    if (text && copyTextToClipboard(text)) showToast('已复制', 'success');
  });
  // Right-click: switch to this tab and paste
  output.addEventListener('contextmenu', function(e) {
    e.preventDefault();
    for (var cid in tabs) {
      if (tabs[cid].outputEl === output) { switchToTab(cid); break; }
    }
    _tryPasteToSerial();
    focusTerminal();
  });

  return { wrapper: wrapper, output: output, rxBuffer: rxBuffer, cursor: cursor };
}

function createTab(connId, port, connectParams, label) {
  var dom = createTabContentDom();
  var tab = {
    conn_id: connId,
    port: port,
    label: label || port.split('/').pop(),
    connectParams: connectParams,
    hexMode: false,
    localEcho: false,
    autoReconnectEnabled: true,
    reconnectInterval: 10,
    reconnectMaxAttempts: 3,
    reconnectAttemptCount: 0,
    reconnectTimer: null,
    isDisconnectedByUser: false,
    dtr: connectParams.dtr !== undefined ? connectParams.dtr : true,
    rts: connectParams.rts !== undefined ? connectParams.rts : true,
    _ansiTail: '',
    wrapperEl: dom.wrapper,
    outputEl: dom.output,
    rxBufferEl: dom.rxBuffer,
    cursorEl: dom.cursor,
    tabBarEl: null
  };
  return tab;
}

function renderTabBar() {
  var bar = document.getElementById('tabBar');
  bar.innerHTML = '';
  tabOrder.forEach(function(connId) {
    var tab = tabs[connId];
    if (!tab) return;
    var el = document.createElement('div');
    el.className = 'tab-item' + (connId === activeTabId ? ' active' : '');
    el.onclick = function() { switchToTab(connId); };

    var status = document.createElement('span');
    status.className = 'tab-status ' + (tab.isDisconnectedByUser ? 'disconnected' : 'connected');

    var label = document.createElement('span');
    label.className = 'tab-label';
    label.textContent = tab.label;
    label.title = tab.port + ' @ ' + tab.connectParams.baudrate;

    var closeBtn = document.createElement('span');
    closeBtn.className = 'tab-close';
    closeBtn.textContent = '×';
    closeBtn.onclick = function(e) { e.stopPropagation(); disconnectTab(connId); };

    el.appendChild(status);
    el.appendChild(label);
    el.appendChild(closeBtn);
    tab.tabBarEl = el;
    bar.appendChild(el);
  });
  bar.style.display = tabOrder.length > 0 ? 'flex' : 'none';
}

function switchToTab(connId) {
  if (connId === activeTabId) return;
  // Hide current
  if (activeTabId && tabs[activeTabId]) {
    tabs[activeTabId].wrapperEl.classList.remove('active');
  }
  activeTabId = connId;
  var tab = tabs[connId];
  if (!tab) return;
  tab.wrapperEl.classList.add('active');
  // Update menu controls
  document.getElementById('dtrToggle').checked = tab.dtr;
  document.getElementById('rtsToggle').checked = tab.rts;
  document.getElementById('echoToggle').checked = tab.localEcho;
  document.getElementById('autoReconnectToggle').checked = tab.autoReconnectEnabled;
  document.getElementById('reconnectInterval').value = tab.reconnectInterval;
  document.getElementById('reconnectMaxAttempts').value = tab.reconnectMaxAttempts;
  var hexBtn = document.getElementById('hexToggle');
  hexBtn.style.background = tab.hexMode ? '#2ea043' : '';
  hexBtn.style.borderColor = tab.hexMode ? '#2ea043' : '';
  document.getElementById('connPort').textContent = tab.label;
  document.getElementById('connParams').textContent =
    '@' + tab.connectParams.baudrate + ' ' + tab.connectParams.data_bits +
    tab.connectParams.parity + tab.connectParams.stop_bits +
    ' DTR:' + (tab.dtr ? 'ON' : 'OFF') + ' RTS:' + (tab.rts ? 'ON' : 'OFF');
  renderTabBar();
  focusTerminal();
}

function disconnectTab(connId, userInitiated) {
  var tab = tabs[connId];
  if (!tab) return;
  tab.isDisconnectedByUser = true;
  if (tab.reconnectTimer) {
    clearTimeout(tab.reconnectTimer);
    tab.reconnectTimer = null;
  }
  api('POST', '/api/disconnect', {conn_id: connId}).then(function() {
    // Remove tab DOM
    if (tab.tabBarEl) tab.tabBarEl.remove();
    if (tab.wrapperEl) tab.wrapperEl.remove();
    delete tabs[connId];
    tabOrder = tabOrder.filter(function(id) { return id !== connId; });

    if (tabOrder.length === 0) {
      activeTabId = null;
      stopPolling();
      document.getElementById('terminalMenu').style.display = 'none';
      document.getElementById('terminalContainer').style.display = 'none';
      document.getElementById('terminalPlaceholder').style.display = 'flex';
    } else if (activeTabId === connId) {
      switchToTab(tabOrder[tabOrder.length - 1]);
    } else {
      renderTabBar();
    }
    refreshPorts();
  });
}

function isPortInAnyTab(path) {
  for (var cid in tabs) {
    if (tabs[cid].port === path && !tabs[cid].isDisconnectedByUser) return true;
  }
  return false;
}

function disconnectTabByPath(path) {
  for (var cid in tabs) {
    if (tabs[cid].port === path && !tabs[cid].isDisconnectedByUser) {
      disconnectTab(cid);
      return;
    }
  }
}

// ── Hide / unhide devices ────────────────────────────
var hiddenPaths = [];

function loadHiddenPaths() {
  try {
    var raw = localStorage.getItem('serialMgtHidden');
    hiddenPaths = raw ? JSON.parse(raw) : [];
  } catch (ex) { hiddenPaths = []; }
}

function saveHiddenPaths() {
  try { localStorage.setItem('serialMgtHidden', JSON.stringify(hiddenPaths)); } catch (ex) {}
}

function hideDevice(path) {
  if (hiddenPaths.indexOf(path) === -1) {
    hiddenPaths.push(path);
    saveHiddenPaths();
  }
  refreshPorts();
}

function unhideDevice(path) {
  hiddenPaths = hiddenPaths.filter(function(p) { return p !== path; });
  saveHiddenPaths();
  refreshPorts();
}

function toggleHiddenDevices() {
  var list = document.getElementById('hiddenDeviceList');
  var icon = document.getElementById('hiddenToggleIcon');
  if (list.style.display === 'none') {
    list.style.display = 'block';
    icon.textContent = '▾';
  } else {
    list.style.display = 'none';
    icon.textContent = '▸';
  }
}

function renderHiddenDevices(allDevices) {
  var section = document.getElementById('hiddenSection');
  var list = document.getElementById('hiddenDeviceList');
  var countEl = document.getElementById('hiddenCount');

  var hidden = allDevices.filter(function(d) { return hiddenPaths.indexOf(d.path) !== -1; });

  if (hidden.length === 0) {
    section.style.display = 'none';
    return;
  }

  section.style.display = 'block';
  countEl.textContent = hidden.length;

  var html = '';
  hidden.forEach(function(dev) {
    html += '<div class="device-card" style="margin-bottom:4px;">';
    html += '<div class="device-name" style="font-size:12px;">' + escHtml(dev.device) + '</div>';
    html += '<div class="device-meta" style="margin-bottom:4px;">';
    html += '<span>' + escHtml(dev.path) + '</span>';
    if (dev.description) html += '<span>' + escHtml(dev.description) + '</span>';
    html += '</div>';
    html += '<div class="device-actions">';
    html += '<button class="btn btn-sm" onclick="unhideDevice(\'' + escAttr(dev.path) + '\')">取消隐藏</button>';
    html += '</div></div>';
  });
  list.innerHTML = html;
}

function refreshPorts() {
  api('GET', '/api/ports').then(function(data) {
    // Merge and filter: exclude hidden devices from main lists
    var allDevices = data.known.concat(data.new_devices);
    data.known = data.known.filter(function(d) { return hiddenPaths.indexOf(d.path) === -1; });
    data.new_devices = data.new_devices.filter(function(d) { return hiddenPaths.indexOf(d.path) === -1; });
    renderDeviceList(data.known, data.new_devices);
    renderHiddenDevices(allDevices);
  });
}

// ── HTML escaping ────────────────────────────────────
function escHtml(str) {
  return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function escAttr(str) {
  return String(str).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

// ── Toast ────────────────────────────────────────────
function showToast(msg, type) {
  var container = document.getElementById('toastContainer');
  var toast = document.createElement('div');
  toast.className = 'toast ' + (type || 'success');
  toast.textContent = msg;
  container.appendChild(toast);
  setTimeout(function() { toast.remove(); }, 2500);
}

// ── Device list rendering ────────────────────────────
function renderDeviceList(known, newDevices) {
  var html = '';

  if (known.length > 0) {
    html += '<div class="section-title">已保存的设备</div>';
    known.forEach(function(dev) {
      var saved = dev._saved || {};
      html += '<div class="device-card' + (isPortInAnyTab(dev.path) ? ' active' : '') + '">';
      html += '<div class="device-name">' + escHtml(saved.name || dev.device);
      if (isPortInAnyTab(dev.path)) {
        html += '<span class="badge badge-connected">已连接</span>';
      }
      html += '</div>';
      html += '<div class="device-meta">';
      html += '<span>' + escHtml(dev.path) + '</span>';
      html += '<span>@ ' + (saved.baudrate || 115200) + '</span>';
      if (dev.description) html += '<span>' + escHtml(dev.description) + '</span>';
      html += '</div>';
      html += '<div class="device-actions">';
      if (isPortInAnyTab(dev.path)) {
        html += '<button class="btn btn-danger" onclick="disconnectTabByPath(\'' + escAttr(dev.path) + '\')">断开连接</button>';
      } else {
        html += '<button class="btn btn-primary" onclick="connectDevice(\'' + escAttr(dev.path) + '\', ' + (saved.baudrate || 115200) + ', ' + (saved.data_bits || 8) + ', \'' + escAttr(saved.parity || 'N') + '\', ' + (saved.stop_bits || 1) + ', ' + (saved.dtr !== undefined ? saved.dtr : true) + ', ' + (saved.rts !== undefined ? saved.rts : true) + ', \'' + escAttr(saved.name || '') + '\')">连接</button>';
      }
      var savedJson = JSON.stringify(saved).replace(/"/g, '&quot;').replace(/'/g, "&#39;");
      html += '<button class="btn" onclick="editDevice(\'' + escAttr(dev._saved_key) + '\', ' + savedJson + ')">编辑</button>';
      html += '<button class="btn btn-danger" onclick="deleteDevice(\'' + escAttr(dev._saved_key) + '\', \'' + escAttr(saved.name || dev.device) + '\')">删除</button>';
      html += '</div></div>';
    });
  }

  if (newDevices.length > 0) {
    html += '<div class="section-title">新设备</div>';
    newDevices.forEach(function(dev) {
      html += '<div class="device-card new">';
      html += '<div class="device-name">' + escHtml(dev.device);
      html += '<span class="badge badge-new">NEW</span></div>';
      html += '<div class="device-meta">';
      html += '<span>' + escHtml(dev.path) + '</span>';
      if (dev.description) html += '<span>' + escHtml(dev.description) + '</span>';
      if (dev.product) html += '<span>' + escHtml(dev.product) + '</span>';
      html += '</div>';
      html += '<div class="device-actions">';
      var devJson = JSON.stringify(dev).replace(/"/g, '&quot;').replace(/'/g, "&#39;");
      html += '<button class="btn btn-warn" onclick="configureDevice(' + devJson + ')">配置新设备</button>';
      html += '<button class="btn btn-sm" onclick="hideDevice(\'' + escAttr(dev.path) + '\')">隐藏</button>';
      html += '</div></div>';
    });
  }

  if (!html) {
    html = '<div style="padding:20px;text-align:center;color:#484f58;">未检测到串口设备</div>';
  }

  document.getElementById('deviceList').innerHTML = html;
}

// ── Connection management ────────────────────────────
function connectDevice(path, baudrate, dataBits, parity, stopBits, dtr, rts, name) {
  // If already connected in a tab, just switch to it
  for (var cid in tabs) {
    if (tabs[cid].port === path && !tabs[cid].isDisconnectedByUser) {
      switchToTab(cid);
      showToast('设备已在标签页中打开', 'warn');
      return;
    }
  }

  api('POST', '/api/connect', {
    path: path, baudrate: baudrate, data_bits: dataBits,
    parity: parity, stop_bits: stopBits,
    dtr: dtr !== undefined ? dtr : true,
    rts: rts !== undefined ? rts : true
  }).then(function(data) {
    if (data.error) {
      showToast(data.error, 'error');
      return;
    }
    var connId = data.conn_id;
    var params = {
      path: data.path, baudrate: data.baudrate,
      data_bits: data.data_bits, parity: data.parity,
      stop_bits: data.stop_bits, dtr: data.dtr, rts: data.rts
    };

    var tab = createTab(connId, data.path, params, name || data.path.split('/').pop());
    tabs[connId] = tab;
    tabOrder.push(connId);

    document.getElementById('terminalPlaceholder').style.display = 'none';
    document.getElementById('terminalContainer').style.display = 'flex';
    document.getElementById('terminalMenu').style.display = 'flex';

    appendOutputToTab(tab, '已连接到 ' + data.path + '\n', 'info');
    appendOutputToTab(tab, '波特率: ' + data.baudrate + ' | 数据位: ' + data.data_bits +
      ' | 校验: ' + data.parity + ' | 停止位: ' + data.stop_bits + '\n', 'info');
    appendOutputToTab(tab, '输入命令后按 Enter 发送\n', 'info');
    appendOutputToTab(tab, '─'.repeat(50) + '\n', 'info');

    switchToTab(connId);

    if (!pollTimer) startPolling();
    refreshPorts();
  });
}

function disconnectDevice() {
  if (!activeTabId) return;
  disconnectTab(activeTabId);
}

function manualReconnect() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab) { showToast('没有可重连的设备', 'warn'); return; }
  manualReconnectForTab(tab);
}

function manualReconnectForTab(tab) {
  var p = tab.connectParams;
  if (!p) { showToast('没有可重连的设备信息', 'warn'); return; }
  api('POST', '/api/connect', {
    path: p.path, baudrate: p.baudrate,
    data_bits: p.data_bits, parity: p.parity, stop_bits: p.stop_bits,
    dtr: p.dtr !== undefined ? p.dtr : true,
    rts: p.rts !== undefined ? p.rts : true
  }).then(function(data) {
    if (data.error) {
      scheduleReconnectRetryForTab(tab);
      return;
    }
    tab.conn_id = data.conn_id;
    tab.isDisconnectedByUser = false;
    tab.reconnectAttemptCount = 0;
    tab.connectParams = {
      path: data.path, baudrate: data.baudrate,
      data_bits: data.data_bits, parity: data.parity,
      stop_bits: data.stop_bits, dtr: data.dtr, rts: data.rts
    };
    tab.dtr = data.dtr;
    tab.rts = data.rts;
    appendOutputToTab(tab, '已重新连接到 ' + data.path + '\n', 'info');
    appendOutputToTab(tab, '─'.repeat(50) + '\n', 'info');
    // Update menu controls if this tab is active
    if (activeTabId === tab.conn_id) {
      document.getElementById('dtrToggle').checked = tab.dtr;
      document.getElementById('rtsToggle').checked = tab.rts;
      document.getElementById('connPort').textContent = tab.label;
    }
    renderTabBar();
    refreshPorts();
    showToast('重连成功', 'success');
  });
}

function scheduleReconnectRetryForTab(tab) {
  if (tab.reconnectAttemptCount < tab.reconnectMaxAttempts) {
    tab.reconnectAttemptCount++;
    showToast('重连失败，等待重试 (' + tab.reconnectAttemptCount + '/' + tab.reconnectMaxAttempts + ')...', 'warn');
    tab.reconnectTimer = setTimeout(function() {
      manualReconnectForTab(tab);
    }, tab.reconnectInterval * 1000);
  } else {
    showToast('已达最大重连次数 (' + tab.reconnectMaxAttempts + ')，已停止重连', 'error');
    appendOutputToTab(tab, '\n[重连失败] 已达最大重连次数 (' + tab.reconnectMaxAttempts + ')\n', 'error');
  }
}

// ── Polling ──────────────────────────────────────────
function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollAllTabs, pollInterval);
}

function stopPolling() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

function pollAllTabs() {
  var activeIds = tabOrder.filter(function(connId) {
    return tabs[connId] && !tabs[connId].isDisconnectedByUser;
  });
  if (activeIds.length === 0) return;
  activeIds.forEach(function(connId) {
    pollTab(tabs[connId]);
  });
}

function pollTab(tab) {
  api('GET', '/api/read?conn_id=' + encodeURIComponent(tab.conn_id)).then(function(data) {
    if (tab.hexMode && data.hex) {
      appendOutputToTab(tab, data.hex + ' ', 'rx');
    } else if (data.text && !tab.hexMode) {
      appendOutputToTab(tab, stripAnsiForTab(tab, data.text), 'rx');
    }
    if (!data.connected) {
      if (!tab.isDisconnectedByUser && tab.autoReconnectEnabled) {
        appendOutputToTab(tab, '\n[DISCONNECTED] ' + (data.reason || '串口连接已断开') + '\n', 'error');
        showToast(data.reason || '串口连接已断开', 'warn');
        tab.reconnectAttemptCount = 1;
        manualReconnectForTab(tab);
      }
    }
  });
}

// ── ANSI escape sequence stripping ──────────────────
function stripAnsiForTab(tab, text) {
  text = tab._ansiTail + text;
  tab._ansiTail = '';
  text = text.replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, '');
  text = text.replace(/\x1b\][^\x07]*\x07/g, '');
  text = text.replace(/\x1b./g, '');
  var escIdx = text.lastIndexOf('\x1b');
  if (escIdx !== -1 && escIdx >= text.length - 4) {
    tab._ansiTail = text.substring(escIdx);
    text = text.substring(0, escIdx);
  }
  return text;
}

// ── Output ───────────────────────────────────────────
function appendOutputToTab(tab, data, cls) {
  if (!data || !tab.rxBufferEl || !tab.cursorEl) return;
  var buffer = tab.rxBufferEl;
  var cursor = tab.cursorEl;
  var cssClass = cls || 'rx';
  var i = 0;
  while (i < data.length) {
    if (data[i] === '\x08') {
      removeLastDisplayedCharFrom(buffer, cursor);
      i++;
    } else {
      var start = i;
      while (i < data.length && data[i] !== '\x08') { i++; }
      var text = data.substring(start, i);
      var spanEl = document.createElement('span');
      spanEl.className = cssClass;
      spanEl.textContent = text;
      buffer.insertBefore(spanEl, cursor);
    }
  }
  trimTerminalBufferFrom(buffer, cursor);
  scheduleScrollFor(tab.outputEl);
}

function removeLastDisplayedCharFrom(buffer, cursor) {
  var children = buffer.childNodes;
  for (var i = children.length - 1; i >= 0; i--) {
    var child = children[i];
    if (child === cursor) continue;
    var text = child.textContent || '';
    if (text.length > 0) {
      child.textContent = text.slice(0, -1);
      if (child.textContent.length === 0 && child.nodeType === 1) {
        buffer.removeChild(child);
      }
      return;
    } else if (child.nodeType === 1) {
      buffer.removeChild(child);
    }
  }
}

function trimTerminalBufferFrom(buffer, cursor) {
  var children = buffer.children;
  while (children.length > maxTerminalElements + 1) {
    if (children[0] !== cursor) {
      buffer.removeChild(children[0]);
    } else if (children[1]) {
      buffer.removeChild(children[1]);
    } else break;
  }
}

function scheduleScrollFor(outputEl) {
  requestAnimationFrame(function() {
    if (outputEl) outputEl.scrollTop = outputEl.scrollHeight;
  });
}

// ── Terminal focus / keyboard ────────────────────────
function focusTerminal() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab || tab.isDisconnectedByUser) return;
  for (var cid in tabs) {
    tabs[cid].outputEl.classList.remove('focused');
  }
  tab.outputEl.classList.add('focused');
  keyboardCapture.focus();
}

var keyboardCapture = document.getElementById('keyboardCapture');

keyboardCapture.addEventListener('blur', function() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (tab) tab.outputEl.classList.remove('focused');
});

keyboardCapture.addEventListener('keydown', function(e) {
  e.preventDefault();
  handleKeyInput(e);
});

// Global keyboard shortcut: 'R' to reconnect when terminal not focused
document.addEventListener('keydown', function(e) {
  if (e.key === 'r' || e.key === 'R') {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var activeEl = document.activeElement;
    if (activeEl && (activeEl.tagName === 'INPUT' || activeEl.tagName === 'TEXTAREA' || activeEl.tagName === 'SELECT')) return;
    var tab = activeTabId ? tabs[activeTabId] : null;
    if (tab && !tab.isDisconnectedByUser && !tab.outputEl.classList.contains('focused')) {
      manualReconnect();
      e.preventDefault();
    }
  }
});

function handleKeyInput(e) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab || tab.isDisconnectedByUser) return;
  if (e.altKey || e.metaKey) return;

  if (e.key === 'Enter') { e.preventDefault(); sendSerial('\r'); return; }
  if (e.key === 'Tab') { e.preventDefault(); sendSerial('\t'); return; }
  if (e.key === 'Backspace') { e.preventDefault(); sendSerial('\x08'); return; }
  if (e.key === 'Delete') { e.preventDefault(); sendSerial('\x1b[3~'); return; }
  if (e.key === 'Escape') { e.preventDefault(); sendSerial('\x1b'); return; }
  if (e.key === 'Home') { e.preventDefault(); sendSerial('\x1b[H'); return; }
  if (e.key === 'End') { e.preventDefault(); sendSerial('\x1b[F'); return; }
  if (e.key === 'PageUp') { e.preventDefault(); sendSerial('\x1b[5~'); return; }
  if (e.key === 'PageDown') { e.preventDefault(); sendSerial('\x1b[6~'); return; }
  if (e.key === 'Insert') { e.preventDefault(); sendSerial('\x1b[2~'); return; }
  if (e.key === 'ArrowUp') { e.preventDefault(); sendSerial('\x1b[A'); return; }
  if (e.key === 'ArrowDown') { e.preventDefault(); sendSerial('\x1b[B'); return; }
  if (e.key === 'ArrowRight') { e.preventDefault(); sendSerial('\x1b[C'); return; }
  if (e.key === 'ArrowLeft') { e.preventDefault(); sendSerial('\x1b[D'); return; }

  if (e.key === 'F1') { e.preventDefault(); sendSerial('\x1bOP'); return; }
  if (e.key === 'F2') { e.preventDefault(); sendSerial('\x1bOQ'); return; }
  if (e.key === 'F3') { e.preventDefault(); sendSerial('\x1bOR'); return; }
  if (e.key === 'F4') { e.preventDefault(); sendSerial('\x1bOS'); return; }
  if (e.key === 'F5') { e.preventDefault(); sendSerial('\x1b[15~'); return; }
  if (e.key === 'F6') { e.preventDefault(); sendSerial('\x1b[17~'); return; }
  if (e.key === 'F7') { e.preventDefault(); sendSerial('\x1b[18~'); return; }
  if (e.key === 'F8') { e.preventDefault(); sendSerial('\x1b[19~'); return; }
  if (e.key === 'F9') { e.preventDefault(); sendSerial('\x1b[20~'); return; }
  if (e.key === 'F10') { e.preventDefault(); sendSerial('\x1b[21~'); return; }
  if (e.key === 'F11') { e.preventDefault(); sendSerial('\x1b[23~'); return; }
  if (e.key === 'F12') { e.preventDefault(); sendSerial('\x1b[24~'); return; }

  if (e.ctrlKey) {
    var ch = e.key;
    if (ch.length === 1) {
      var upper = ch.toUpperCase();
      var code = upper.charCodeAt(0);
      if (code >= 65 && code <= 90) {
        e.preventDefault();
        sendSerial(String.fromCharCode(code - 64));
        return;
      }
    }
    if (ch === '[') { e.preventDefault(); sendSerial('\x1b'); return; }
    if (ch === '\\') { e.preventDefault(); sendSerial('\x1c'); return; }
    if (ch === ']') { e.preventDefault(); sendSerial('\x1d'); return; }
    if (ch === '^') { e.preventDefault(); sendSerial('\x1e'); return; }
    if (ch === '_') { e.preventDefault(); sendSerial('\x1f'); return; }
    return;
  }

  if (e.key.length === 1) {
    e.preventDefault();
    sendSerial(e.key);
    return;
  }
}

function sendSerial(text) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab || tab.isDisconnectedByUser) return;
  if (tab.localEcho && text.length === 1 && text >= ' ') {
    appendOutputToTab(tab, text, 'echo');
  } else if (tab.localEcho && text === '\r') {
    appendOutputToTab(tab, '\n', 'echo');
  }
  api('POST', '/api/send', {conn_id: tab.conn_id, data: text}).then(function(r) {
    if (r.error) {
      appendOutputToTab(tab, '[Error] ' + r.error + '\n', 'warn');
    }
  });
}

// ── Hex mode ─────────────────────────────────────────
function toggleHexMode() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab) return;
  tab.hexMode = !tab.hexMode;
  var btn = document.getElementById('hexToggle');
  btn.style.background = tab.hexMode ? '#2ea043' : '';
  btn.style.borderColor = tab.hexMode ? '#2ea043' : '';
}

// ── DTR / RTS ────────────────────────────────────────
function setDtr(state) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab) return;
  tab.dtr = state;
  api('POST', '/api/dtr', {conn_id: tab.conn_id, state: state});
}

function setRts(state) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab) return;
  tab.rts = state;
  api('POST', '/api/rts', {conn_id: tab.conn_id, state: state});
}

// ── Local echo ───────────────────────────────────────
function toggleLocalEcho(enabled) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (tab) tab.localEcho = enabled;
}

// ── Copy helper ──────────────────────────────────────
function copyTextToClipboard(text) {
  // execCommand('copy') works synchronously in user-gesture handlers
  // without requiring secure context (works via IP address)
  var ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed'; ta.style.left = '-9999px'; ta.style.top = '0';
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  try {
    document.execCommand('copy');
    document.body.removeChild(ta);
    return true;
  } catch (ex) {
    document.body.removeChild(ta);
    return false;
  }
}

// ── Paste helpers ────────────────────────────────────
function _tryPasteToSerial() {
  // Method 1: execCommand('paste') on contenteditable (works with user gesture)
  var pt = document.getElementById('pasteTarget');
  if (pt) {
    pt.focus();
    pt.textContent = '';
    try {
      document.execCommand('paste');
      var pasted = pt.textContent || pt.innerText || '';
      if (pasted.trim()) {
        sendSerial(pasted);
        showToast('已粘贴', 'success');
        focusTerminal();
        return true;
      }
    } catch (ex) {}
  }

  // Method 2: Async Clipboard API (secure context only)
  if (navigator.clipboard && navigator.clipboard.readText) {
    navigator.clipboard.readText().then(function(t) {
      if (t && t.trim()) {
        sendSerial(t);
        showToast('已粘贴', 'success');
        focusTerminal();
      }
    }).catch(function() {});
    return true;  // Promise is pending, toast handled async
  }

  return false;
}

// ── Global Ctrl+V paste ──────────────────────────────
document.addEventListener('paste', function(e) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab || tab.isDisconnectedByUser) return;
  var tag = e.target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
  if (e.target.isContentEditable) return;
  var text = (e.clipboardData || window.clipboardData).getData('text/plain');
  if (text) {
    e.preventDefault();
    sendSerial(text);
    showToast('已粘贴', 'success');
    focusTerminal();
  }
});

// ── Toolbar copy / paste ─────────────────────────────
function copySelection() {
  var sel = window.getSelection();
  var text = sel && !sel.isCollapsed ? sel.toString() : '';
  if (!text) {
    showToast('请先在终端中拖选文本', 'warn');
    return;
  }
  if (copyTextToClipboard(text)) {
    showToast('已复制', 'success');
  } else {
    showToast('复制失败，请手动 Ctrl+C', 'error');
  }
}

function pasteToTerminal() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab || tab.isDisconnectedByUser) return;
  _tryPasteToSerial();
  focusTerminal();
}

// ── Scratchpad ───────────────────────────────────────
function saveScratchpad() {
  var sp = document.getElementById('scratchpad');
  if (!sp) return;
  api('PUT', '/api/scratchpad', {content: sp.value});
}

function renderScratchpadLines() {
  var sp = document.getElementById('scratchpad');
  var btnContainer = document.getElementById('scratchpadButtons');
  if (!sp || !btnContainer) return;

  var lines = sp.value.split('\n');
  btnContainer.innerHTML = '';

  for (var i = 0; i < lines.length; i++) {
    var btn = document.createElement('button');
    btn.className = 'scratchpad-line-btn';
    btn.textContent = '▶';
    btn.title = '发送第 ' + (i + 1) + ' 行';
    if (lines[i].trim() === '') {
      btn.classList.add('hidden');
    } else {
      (function(idx) {
        btn.onclick = function() { sendScratchpadLine(idx); };
      })(i);
    }
    btnContainer.appendChild(btn);
  }
}

function sendScratchpadLine(idx) {
  var sp = document.getElementById('scratchpad');
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!sp || !tab || tab.isDisconnectedByUser) return;
  var lines = sp.value.split('\n');
  if (idx >= 0 && idx < lines.length) {
    sendSerial(lines[idx]);
  }
}

function loadScratchpad() {
  var sp = document.getElementById('scratchpad');
  if (!sp) return;
  api('GET', '/api/scratchpad').then(function(data) {
    if (data && data.content !== undefined) {
      sp.value = data.content;
      renderScratchpadLines();
    }
  });
}

document.getElementById('scratchpad').addEventListener('input', function() {
  clearTimeout(this._debounce);
  this._debounce = setTimeout(function() {
    saveScratchpad();
    renderScratchpadLines();
  }, 500);
});

loadScratchpad();

// ── Modal helpers ────────────────────────────────────
function buildDeviceFormHtml(defaults) {
  var html = '';
  html += '<label>显示名称</label>';
  html += '<input id="cfgName" value="' + escAttr(defaults.name || '') + '">';

  html += '<label>波特率</label>';
  html += '<select id="cfgBaud">';
  [9600,14400,19200,38400,57600,115200,230400,460800,921600].forEach(function(b) {
    html += '<option value="' + b + '"' + (b === (defaults.baudrate || 115200) ? ' selected' : '') + '>' + b + '</option>';
  });
  html += '</select>';

  html += '<label>数据位</label>';
  html += '<select id="cfgDataBits">';
  [5,6,7,8].forEach(function(d) {
    html += '<option value="' + d + '"' + (d === (defaults.data_bits || 8) ? ' selected' : '') + '>' + d + '</option>';
  });
  html += '</select>';

  html += '<label>校验位</label>';
  html += '<select id="cfgParity">';
  [{v:'N',t:'None'},{v:'E',t:'Even'},{v:'O',t:'Odd'},{v:'M',t:'Mark'},{v:'S',t:'Space'}].forEach(function(p) {
    html += '<option value="' + p.v + '"' + (p.v === (defaults.parity || 'N') ? ' selected' : '') + '>' + p.v + ' - ' + p.t + '</option>';
  });
  html += '</select>';

  html += '<label>停止位</label>';
  html += '<select id="cfgStopBits">';
  [1,1.5,2].forEach(function(s) {
    html += '<option value="' + s + '"' + (s === (defaults.stop_bits || 1) ? ' selected' : '') + '>' + s + '</option>';
  });
  html += '</select>';

  return html;
}

function configureDevice(dev) {
  var defaultName = (dev.product || dev.description || dev.device).replace(/[\\\/ ]/g, '_').substring(0, 40);

  var html = '<div class="modal"><h3>配置新设备</h3>';
  html += '<p style="font-size:12px;color:#8b949e;">设备路径: ' + escHtml(dev.path) + '</p>';
  if (dev.description) html += '<p style="font-size:12px;color:#8b949e;">描述: ' + escHtml(dev.description) + '</p>';
  if (dev.product) html += '<p style="font-size:12px;color:#8b949e;">产品: ' + escHtml(dev.product) + '</p>';

  html += buildDeviceFormHtml({ name: defaultName, baudrate: 115200, data_bits: 8, parity: 'N', stop_bits: 1 });

  html += '<div class="modal-actions">';
  html += '<button class="btn" onclick="closeModal()">取消</button>';
  var devJson = JSON.stringify(dev).replace(/"/g, '&quot;').replace(/'/g, "&#39;");
  html += '<button class="btn btn-primary" onclick="saveNewDevice(\'' + escAttr(dev.uid) + '\', \'' + escAttr(dev.path) + '\', \'' + escAttr(dev.device) + '\', ' + devJson + ')">保存并连接</button>';
  html += '</div></div>';

  showModal(html);
}

function saveNewDevice(uid, path, device, info) {
  var name = document.getElementById('cfgName').value.trim() || device;
  var data = {
    uid: uid, path: path, device: device, name: name,
    usb_port: info.usb_port || '',
    baudrate: parseInt(document.getElementById('cfgBaud').value),
    data_bits: parseInt(document.getElementById('cfgDataBits').value),
    parity: document.getElementById('cfgParity').value,
    stop_bits: parseFloat(document.getElementById('cfgStopBits').value),
    serial_number: info.serial_number || '',
    vid: info.vid || '', pid: info.pid || '',
    dtr: true, rts: true
  };
  api('POST', '/api/save_device', data).then(function() {
    closeModal();
    showToast('设备已保存', 'success');
    setTimeout(function() {
      connectDevice(path, data.baudrate, data.data_bits, data.parity, data.stop_bits, true, true, name);
    }, 300);
  });
}

function editDevice(key, saved) {
  var html = '<div class="modal"><h3>编辑设备: ' + escHtml(saved.name || key) + '</h3>';
  html += '<p style="font-size:12px;color:#8b949e;">设备路径: ' + escHtml(saved.path || 'N/A') + '</p>';

  html += buildDeviceFormHtml(saved);

  html += '<div class="modal-actions">';
  html += '<button class="btn" onclick="closeModal()">取消</button>';
  html += '<button class="btn btn-primary" onclick="updateDevice(\'' + escAttr(key) + '\')">保存</button>';
  html += '</div></div>';

  showModal(html);
}

function updateDevice(key) {
  api('POST', '/api/update_device', {
    key: key,
    name: document.getElementById('cfgName').value.trim(),
    baudrate: parseInt(document.getElementById('cfgBaud').value),
    data_bits: parseInt(document.getElementById('cfgDataBits').value),
    parity: document.getElementById('cfgParity').value,
    stop_bits: parseFloat(document.getElementById('cfgStopBits').value),
  }).then(function() {
    closeModal();
    showToast('设备已更新', 'success');
    setTimeout(refreshPorts, 300);
  });
}

function deleteDevice(key, name) {
  if (!confirm('确定要删除设备 "' + name + '" 吗？')) return;
  api('POST', '/api/delete_device', {key: key}).then(function() {
    showToast('设备已删除', 'warn');
    setTimeout(refreshPorts, 300);
  });
}

// ── Modal overlay ────────────────────────────────────
function showModal(html) {
  document.getElementById('modalOverlay').innerHTML = html;
  document.getElementById('modalOverlay').style.display = 'flex';
  var firstInput = document.getElementById('modalOverlay').querySelector('input');
  if (firstInput) firstInput.focus();
}

function closeModal() {
  document.getElementById('modalOverlay').style.display = 'none';
  document.getElementById('modalOverlay').innerHTML = '';
}

document.getElementById('modalOverlay').addEventListener('click', function(e) {
  if (e.target === this) closeModal();
});

// ── Font size ────────────────────────────────────────
function adjustFontSize(delta) {
  fontSize = Math.max(8, Math.min(24, fontSize + delta));
  for (var cid in tabs) {
    tabs[cid].outputEl.style.fontSize = fontSize + 'px';
  }
}

// ── Save terminal log ────────────────────────────────
function saveTerminalLog() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab) { showToast('没有活跃的终端', 'warn'); return; }
  var content = tab.outputEl.innerText;
  if (!content.trim()) {
    showToast('终端内容为空', 'warn');
    return;
  }
  var blob = new Blob([content], {type: 'text/plain;charset=utf-8'});
  var url = URL.createObjectURL(blob);
  var a = document.createElement('a');
  var ts = new Date().toISOString().replace(/[:.]/g, '-').substring(0, 19);
  a.href = url;
  a.download = 'terminal_' + tab.label + '_' + ts + '.txt';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  showToast('日志已下载', 'success');
}

// ── Auto reconnect ───────────────────────────────────
function toggleAutoReconnect(enabled) {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (!tab) return;
  tab.autoReconnectEnabled = enabled;
  if (!enabled && tab.reconnectTimer) {
    clearTimeout(tab.reconnectTimer);
    tab.reconnectTimer = null;
  }
}

document.getElementById('reconnectInterval').addEventListener('change', function() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (tab) tab.reconnectInterval = parseInt(this.value) || 5;
});
document.getElementById('reconnectMaxAttempts').addEventListener('change', function() {
  var tab = activeTabId ? tabs[activeTabId] : null;
  if (tab) tab.reconnectMaxAttempts = parseInt(this.value) || 10;
});

// ── Page unload: auto-disconnect ─────────────────────
window.addEventListener('beforeunload', function() {
  var activeIds = tabOrder.filter(function(connId) {
    return tabs[connId] && !tabs[connId].isDisconnectedByUser;
  });
  if (activeIds.length > 0) {
    navigator.sendBeacon('/api/disconnect_all', JSON.stringify({}));
  }
});

// ── Init ─────────────────────────────────────────────
loadHiddenPaths();
refreshPorts();

setTimeout(function() {
  if (activeTabId && tabs[activeTabId]) focusTerminal();
}, 100);
</script>
</body>
</html>
"""


# ╔══════════════════════════════════════════════════════╗
# ║                Security Headers                    ║
# ╚══════════════════════════════════════════════════════╝

@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    return response


# ╔══════════════════════════════════════════════════════╗
# ║                API Routes                          ║
# ╚══════════════════════════════════════════════════════╝

def _parse_json():
    """Safely parse JSON request body. Returns dict or None."""
    data = request.get_json(silent=True)
    if data is None:
        # Try force=True as fallback for malformed-but-json bodies
        try:
            data = request.get_json(force=True)
        except Exception:
            pass
    return data


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE, version=VERSION)


# ── Port scanning ─────────────────────────────────────

@app.route("/api/ports", methods=["GET"])
def api_ports():
    config = load_config()
    ports = scan_serial_ports()
    known = []
    new_devices = []
    for info in ports:
        saved_key, saved = find_saved_device(info, config)
        if saved:
            info["_saved_key"] = saved_key
            info["_saved"] = saved
            known.append(info)
        else:
            new_devices.append(info)
    return jsonify({"known": known, "new_devices": new_devices})


# ── Connection ────────────────────────────────────────

@app.route("/api/connect", methods=["POST"])
def api_connect():
    data = _parse_json()
    if data is None:
        return jsonify({"error": "请求数据格式错误"}), 400

    path = data.get("path")
    if not path:
        return jsonify({"error": "缺少设备路径"}), 400

    if path in active_connections and active_connections[path].is_connected:
        return jsonify({"error": f"设备 {path} 已连接"}), 409

    baudrate = data.get("baudrate", DEFAULT_BAUDRATE)
    data_bits = data.get("data_bits", 8)
    parity = data.get("parity", "N")
    stop_bits = data.get("stop_bits", 1)
    dtr = data.get("dtr", True)
    rts = data.get("rts", True)

    mgr = SerialManager()
    success, err = mgr.connect(
        path=path, baudrate=baudrate, data_bits=data_bits,
        parity=parity, stop_bits=stop_bits, dtr=dtr, rts=rts,
    )
    if not success:
        return jsonify({"error": f"无法打开串口 {path}: {err}"}), 500

    active_connections[path] = mgr
    return jsonify({
        "conn_id": path, "path": path, "baudrate": baudrate,
        "data_bits": data_bits, "parity": parity,
        "stop_bits": stop_bits, "dtr": dtr, "rts": rts,
    })


@app.route("/api/disconnect", methods=["POST"])
def api_disconnect():
    data = _parse_json() or {}
    conn_id = data.get("conn_id")
    if not conn_id:
        return jsonify({"error": "缺少conn_id"}), 400
    mgr = active_connections.pop(conn_id, None)
    if mgr:
        mgr.disconnect()
    return jsonify({"ok": True})


# ── Data I/O ──────────────────────────────────────────

@app.route("/api/send", methods=["POST"])
def api_send():
    data = _parse_json()
    if data is None:
        return jsonify({"error": "请求数据格式错误"}), 400

    conn_id = data.get("conn_id")
    text = data.get("data", "")
    if not text:
        return jsonify({"sent": False})

    mgr = active_connections.get(conn_id)
    if mgr is None or not mgr.is_connected:
        return jsonify({"error": "连接不存在或已断开"}), 404

    success, err = mgr.send(text)
    if not success:
        return jsonify({"error": err}), 503
    return jsonify({"sent": True})


@app.route("/api/read", methods=["GET"])
def api_read():
    conn_id = request.args.get("conn_id", "")
    mgr = active_connections.get(conn_id)
    if mgr is None or not mgr.is_connected:
        return jsonify({"connected": False, "text": "", "hex": "", "reason": "连接不存在或已断开"})

    try:
        entries = mgr.drain_rx()
        text = "".join(e.text for e in entries)
        hex_str = " ".join(e.hex for e in entries)
        return jsonify({"connected": True, "text": text, "hex": hex_str})
    except Exception as e:
        log.error("api_read error: %s", e)
        return jsonify({"connected": False, "text": "", "hex": "", "reason": str(e)})


# ── DTR / RTS control ────────────────────────────────

@app.route("/api/dtr", methods=["POST"])
def api_dtr():
    data = _parse_json() or {}
    conn_id = data.get("conn_id")
    mgr = active_connections.get(conn_id) if conn_id else None
    if mgr is None:
        return jsonify({"ok": False})
    state = data.get("state", True)
    ok = mgr.set_dtr(state)
    return jsonify({"ok": ok})


@app.route("/api/rts", methods=["POST"])
def api_rts():
    data = _parse_json() or {}
    conn_id = data.get("conn_id")
    mgr = active_connections.get(conn_id) if conn_id else None
    if mgr is None:
        return jsonify({"ok": False})
    state = data.get("state", True)
    ok = mgr.set_rts(state)
    return jsonify({"ok": ok})


@app.route("/api/disconnect_all", methods=["POST"])
def api_disconnect_all():
    closed = 0
    for mgr in active_connections.values():
        try:
            mgr.disconnect()
            closed += 1
        except Exception:
            pass
    active_connections.clear()
    return jsonify({"ok": True, "closed": closed})


# ── Device CRUD ───────────────────────────────────────

@app.route("/api/save_device", methods=["POST"])
def api_save_device():
    data = _parse_json()
    if data is None:
        return jsonify({"error": "请求数据格式错误"}), 400

    config = load_config()
    uid = data.get("uid")
    path = data.get("path", "")
    device = data.get("device", "")
    usb_port = data.get("usb_port", "")

    # Detect UID collision: two different physical devices with the same UID
    # (common with identical USB-serial adapters). Disambiguate by USB port.
    config_key = uid
    for saved in config.get("devices", {}).values():
        if saved.get("uid") == uid and saved.get("path") and saved["path"] != path:
            if usb_port and saved.get("usb_port") and saved["usb_port"] != usb_port:
                # Different physical ports → genuine collision, disambiguate by port
                config_key = f"{uid}__port_{usb_port.replace('.', '_')}"
                log.info("UID collision for %s (port %s vs %s) → key %s",
                         uid, saved.get("usb_port"), usb_port, config_key)
            else:
                config_key = f"{uid}__{device}"
                log.info("UID collision for %s → using key %s", uid, config_key)
            break

    config["devices"][config_key] = {
        "name": data.get("name", ""),
        "baudrate": data.get("baudrate", DEFAULT_BAUDRATE),
        "data_bits": data.get("data_bits", 8),
        "parity": data.get("parity", "N"),
        "stop_bits": data.get("stop_bits", 1),
        "dtr": data.get("dtr", True),
        "rts": data.get("rts", True),
        "uid": uid,
        "path": path,
        "device": device,
        "usb_port": usb_port,
        "serial_number": data.get("serial_number", ""),
        "vid": data.get("vid", ""),
        "pid": data.get("pid", ""),
        "created_at": datetime.datetime.now().isoformat(),
        "updated_at": datetime.datetime.now().isoformat(),
    }
    save_config(config)
    return jsonify({"ok": True})


@app.route("/api/update_device", methods=["POST"])
def api_update_device():
    data = _parse_json()
    if data is None:
        return jsonify({"error": "请求数据格式错误"}), 400

    config = load_config()
    key = data.get("key")
    if key not in config.get("devices", {}):
        return jsonify({"error": "设备不存在"}), 404

    saved = config["devices"][key]
    if data.get("name"):
        saved["name"] = data["name"]
    saved["baudrate"] = data.get("baudrate", saved.get("baudrate", DEFAULT_BAUDRATE))
    saved["data_bits"] = data.get("data_bits", saved.get("data_bits", 8))
    saved["parity"] = data.get("parity", saved.get("parity", "N"))
    saved["stop_bits"] = data.get("stop_bits", saved.get("stop_bits", 1))
    saved["updated_at"] = datetime.datetime.now().isoformat()
    save_config(config)
    return jsonify({"ok": True})


@app.route("/api/delete_device", methods=["POST"])
def api_delete_device():
    data = _parse_json()
    if data is None:
        return jsonify({"error": "请求数据格式错误"}), 400

    config = load_config()
    key = data.get("key")
    if key in config.get("devices", {}):
        del config["devices"][key]
        save_config(config)
    return jsonify({"ok": True})


# ── Scratchpad ────────────────────────────────────────

@app.route("/api/scratchpad", methods=["GET"])
def api_scratchpad_get():
    try:
        content = SCRATCHPAD_FILE.read_text(encoding="utf-8") if SCRATCHPAD_FILE.exists() else ""
        return jsonify({"content": content})
    except Exception as e:
        log.error("Failed to read scratchpad: %s", e)
        return jsonify({"content": ""})


@app.route("/api/scratchpad", methods=["PUT"])
def api_scratchpad_put():
    data = _parse_json()
    if data is None:
        return jsonify({"error": "请求数据格式错误"}), 400
    content = data.get("content", "")
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SCRATCHPAD_FILE.write_text(content, encoding="utf-8")
    except Exception as e:
        log.error("Failed to write scratchpad: %s", e)
    return jsonify({"ok": True})


# ╔══════════════════════════════════════════════════════╗
# ║                   Main                             ║
# ╚══════════════════════════════════════════════════════╝

def main():
    print(f"""
╔════════════════════════════════════════════╗
║   SERIAL PORT MANAGER WEB v{VERSION:<15}║
║   串口设备管理工具 - Web 版                ║
╚════════════════════════════════════════════╝
""")
    print(f"  访问地址: http://{WEB_HOST}:{WEB_PORT}")
    print(f"  配置文件: {CONFIG_FILE}")
    if WEB_HOST == "0.0.0.0":
        print("  \033[93m[WARNING] 监听所有网络接口，请注意网络安全\033[0m")
    print()
    app.run(host=WEB_HOST, port=WEB_PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
