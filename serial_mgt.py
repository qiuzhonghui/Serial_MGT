#!/usr/bin/env python3
"""
串口管理 CLI 工具
支持 ARM/X86 处理器，兼容 Armbian、Debian、Ubuntu、RHEL 等 Linux 系统。
功能：扫描USB串口设备 → 交互式菜单选择 → 连接串口CLI → Ctrl+X退出。
支持持久化修改串口名称、波特率等参数，新设备自动提示配置。
"""

import os
import sys
import json
import glob
import time
import signal
import termios
import select
import hashlib
import datetime
import subprocess
from pathlib import Path

VERSION = "1.0.0"
CONFIG_DIR = Path.home() / ".config" / "serial_mgt"
CONFIG_FILE = CONFIG_DIR / "devices.json"
DEFAULT_BAUDRATE = 115200

BAUD_RATES = [9600, 14400, 19200, 38400, 57600, 115200, 230400, 460800, 921600]
DATA_BITS_OPTS = [5, 6, 7, 8]
PARITY_OPTS = {
    "N": "None",
    "E": "Even",
    "O": "Odd",
    "M": "Mark",
    "S": "Space",
}
STOP_BITS_OPTS = [1, 1.5, 2]


class ANSI:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    BG_RED = "\033[41m"
    BG_GREEN = "\033[42m"
    BG_YELLOW = "\033[43m"
    BG_BLUE = "\033[44m"

    @staticmethod
    def clear_screen():
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()

    @staticmethod
    def cursor_hide():
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()

    @staticmethod
    def cursor_show():
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

    @staticmethod
    def move_to(row, col):
        sys.stdout.write(f"\033[{row};{col}H")
        sys.stdout.flush()


def print_banner():
    print(f"{ANSI.CYAN}{ANSI.BOLD}")
    print("════════════════════════════════════════════")
    print("  SERIAL PORT MANAGER v" + VERSION)
    print("  串口设备管理工具")
    print("════════════════════════════════════════════")
    print(f"{ANSI.RESET}")


def print_info(msg):
    print(f"{ANSI.BLUE}[*]{ANSI.RESET} {msg}")


def print_success(msg):
    print(f"{ANSI.GREEN}[+]{ANSI.RESET} {msg}")


def print_warning(msg):
    print(f"{ANSI.YELLOW}[!]{ANSI.RESET} {msg}")


def print_error(msg):
    print(f"{ANSI.RED}[✗]{ANSI.RESET} {msg}")


def import_serial():
    try:
        import serial
        import serial.tools.list_ports
        return serial
    except ImportError:
        print_error("Python 'pyserial' 模块未安装。")
        print()
        print("请使用以下命令安装：")
        print(f"  {ANSI.CYAN}pip3 install pyserial{ANSI.RESET}")
        print("  或")
        print(f"  {ANSI.CYAN}apt install python3-serial{ANSI.RESET}")
        print()
        input("按 Enter 键退出...")
        sys.exit(1)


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
        print_warning(f"配置文件读取失败: {e}，将使用默认配置。")
        return {"devices": {}}


def save_config(config):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        os.chmod(CONFIG_FILE, 0o600)
    except IOError as e:
        print_error(f"配置文件保存失败: {e}")


def get_device_uid(device_path, serial_instance):
    uid = None

    if os.path.exists(device_path):
        try:
            syspath = f"/sys/class/tty/{os.path.basename(device_path)}"
            if os.path.exists(syspath):
                serial_file = os.path.join(syspath, "serial")
                if os.path.exists(serial_file):
                    with open(serial_file, "r") as f:
                        uid = f.read().strip()

                if not uid:
                    for candidate in ["device/serial", "device/../serial"]:
                        candidate_path = os.path.join(syspath, candidate)
                        if os.path.exists(candidate_path):
                            with open(candidate_path, "r") as f:
                                uid = f.read().strip()
                            if uid:
                                break
        except (IOError, OSError):
            pass

    if not uid:
        try:
            result = subprocess.run(
                ["udevadm", "info", "--query=property", "--name=" + device_path],
                capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.splitlines():
                if line.startswith("ID_SERIAL_SHORT="):
                    uid = line.split("=", 1)[1]
                    break
                if line.startswith("ID_SERIAL="):
                    uid = line.split("=", 1)[1]
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass

    if not uid:
        try:
            stat = os.stat(device_path)
            dev_id = f"{os.major(stat.st_rdev)}:{os.minor(stat.st_rdev)}"
            uid = hashlib.md5(dev_id.encode()).hexdigest()[:12]
        except OSError:
            pass

    if not uid:
        uid = os.path.basename(device_path)

    return uid


def get_device_info(device_path, serial_instance):
    info = {
        "path": device_path,
        "device": os.path.basename(device_path),
        "uid": get_device_uid(device_path, serial_instance),
        "description": "",
        "manufacturer": "",
        "product": "",
        "is_usb": False,
    }

    info["is_usb"] = ("ttyUSB" in info["device"]) or ("ttyACM" in info["device"])

    try:
        ports = list(serial_instance.tools.list_ports.grep(device_path))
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
    except Exception:
        pass

    if not info["description"] and os.path.exists(device_path):
        syspath = f"/sys/class/tty/{os.path.basename(device_path)}"
        try:
            product_file = os.path.join(syspath, "device", "product")
            if not os.path.exists(product_file):
                product_file = os.path.join(syspath, "device/..", "product")
            if os.path.exists(product_file):
                with open(product_file, "r") as f:
                    info["product"] = f.read().strip()

            manufacturer_file = os.path.join(syspath, "device", "manufacturer")
            if not os.path.exists(manufacturer_file):
                manufacturer_file = os.path.join(syspath, "device/..", "manufacturer")
            if os.path.exists(manufacturer_file):
                with open(manufacturer_file, "r") as f:
                    info["manufacturer"] = f.read().strip()
        except (IOError, OSError):
            pass

    return info


def scan_serial_ports(serial_instance):
    ports = []
    patterns = [
        "/dev/ttyUSB*",
        "/dev/ttyACM*",
        "/dev/ttyS*",
        "/dev/ttyAMA*",
    ]

    seen = set()
    for pattern in patterns:
        for device_path in sorted(glob.glob(pattern)):
            if device_path not in seen:
                seen.add(device_path)
                info = get_device_info(device_path, serial_instance)
                ports.append(info)

    return ports


def matches_device(info, saved):
    sid = saved.get("uid", "")

    if sid and sid == info["uid"]:
        return True

    if info["path"] == saved.get("path", ""):
        return True

    if "serial_number" in info and saved.get("serial_number") == info["serial_number"]:
        return True

    if "vid" in info and "pid" in info:
        svid = saved.get("vid", "")
        spid = saved.get("pid", "")
        if svid and spid and svid == info["vid"] and spid == info["pid"]:
            if not saved.get("serial_number") or saved.get("serial_number") == info.get("serial_number"):
                return True

    return False


def find_saved_device(info, config):
    devices = config.get("devices", {})
    # Priority 1: exact path match (prevents duplicate-UID adapters colliding)
    for key, saved in devices.items():
        if saved.get("path") == info["path"]:
            return key, saved
    # Priority 2: UID match only if the saved path no longer exists
    # (device moved to a new port). If the saved path still exists, the
    # device at that port owns this config entry — avoids duplicate-UID confusion.
    if info.get("uid"):
        for key, saved in devices.items():
            if matches_device(info, saved):
                saved_path = saved.get("path", "")
                if saved_path and not os.path.exists(saved_path):
                    return key, saved
    return None, None


def select_from_list(prompt, options, default_index=0):
    print()
    for i, (label, _) in enumerate(options):
        marker = " →" if i == default_index else "  "
        print(f"  {marker} [{i + 1}] {label}")

    print()
    while True:
        try:
            choice = input(f"{prompt} [1-{len(options)}，默认 {default_index + 1}]: ").strip()
            if choice == "":
                return options[default_index][1]
            idx = int(choice) - 1
            if 0 <= idx < len(options):
                return options[idx][1]
            print_error(f"请输入 1 到 {len(options)} 之间的数字。")
        except (ValueError, KeyboardInterrupt):
            return None


def select_baudrate(current=None):
    print()
    print(f"{ANSI.BOLD}选择波特率:{ANSI.RESET}")
    options = []
    default_idx = 0
    for i, rate in enumerate(BAUD_RATES):
        label = f"{rate}"
        if current and rate == current:
            label += " (当前)"
            default_idx = i
        options.append((label, rate))

    for i, (label, _) in enumerate(options):
        marker = " →" if i == default_idx else "  "
        print(f"  {marker} [{i + 1}] {label}")
    custom_marker = " →" if default_idx == len(options) else "  "
    print(f"  {custom_marker} [{len(options) + 1}] 自定义")

    while True:
        try:
            choice = input(f"请选择 [1-{len(options) + 1}，默认 {default_idx + 1}]: ").strip()
            if choice == "":
                return BAUD_RATES[default_idx]
            idx = int(choice) - 1
            if 0 <= idx < len(options):
                return BAUD_RATES[idx]
            elif idx == len(options):
                custom = input("请输入自定义波特率: ").strip()
                try:
                    return int(custom)
                except ValueError:
                    print_error("无效的波特率。")
        except (ValueError, KeyboardInterrupt):
            return current or DEFAULT_BAUDRATE


def select_option(prompt, options, default_value=None):
    print()
    print(f"{ANSI.BOLD}{prompt}{ANSI.RESET}")
    opts = [(f"{k} - {v}", k) for k, v in options]
    default_idx = 0
    if default_value:
        keys = [k for k, _ in options]
        if default_value in keys:
            default_idx = keys.index(default_value)

    for i, (label, _) in enumerate(opts):
        marker = " →" if i == default_idx else "  "
        print(f"  {marker} [{i + 1}] {label}")

    while True:
        try:
            choice = input(f"请选择 [1-{len(opts)}，默认 {default_idx + 1}]: ").strip()
            if choice == "":
                return opts[default_idx][1]
            idx = int(choice) - 1
            if 0 <= idx < len(opts):
                return opts[idx][1]
            print_error(f"请输入 1 到 {len(opts)} 之间的数字。")
        except (ValueError, KeyboardInterrupt):
            return default_value or options[0][0]


def configure_new_device(info, config):
    ANSI.clear_screen()
    print_banner()
    print()
    print(f"{ANSI.YELLOW}{ANSI.BOLD}  ★ 检测到新串口设备 ★{ANSI.RESET}")
    print()
    print(f"  设备路径:     {ANSI.CYAN}{info['path']}{ANSI.RESET}")
    print(f"  设备名称:     {info['device']}")
    if info.get("description"):
        print(f"  描述:         {info['description']}")
    if info.get("manufacturer"):
        print(f"  制造商:       {info['manufacturer']}")
    if info.get("product"):
        print(f"  产品:         {info['product']}")
    if info.get("serial_number"):
        print(f"  序列号:       {info['serial_number']}")
    if info.get("vid") and info.get("pid"):
        print(f"  USB ID:       {info['vid']}:{info['pid']}")
    print()

    default_name = info.get("product") or info.get("description") or info["device"]
    default_name = default_name.replace(" ", "_").replace("/", "_")[:40]

    print(f"{ANSI.BOLD}请为新设备配置参数（直接回车使用默认值）:{ANSI.RESET}")
    print()

    name = input(f"  显示名称 [{ANSI.CYAN}{default_name}{ANSI.RESET}]: ").strip()
    if not name:
        name = default_name

    baudrate = select_baudrate(DEFAULT_BAUDRATE)

    parity = select_option(
        "选择校验位:",
        list(PARITY_OPTS.items()),
        "N",
    )

    data_bits_opts = [(str(d), d) for d in DATA_BITS_OPTS]
    data_bits = select_from_list("选择数据位:", data_bits_opts, 3)

    stop_bits_opts = [(str(s), s) for s in STOP_BITS_OPTS]
    stop_bits = select_from_list("选择停止位:", stop_bits_opts, 0)

    uid = info["uid"]
    # Detect UID collision: two different devices with the same UID
    # (common with identical USB-serial adapters sharing the same serial number)
    config_key = uid
    for saved in config.get("devices", {}).values():
        if saved.get("uid") == uid and saved.get("path") and saved["path"] != info["path"]:
            config_key = f"{uid}__{info['device']}"
            break

    config["devices"][config_key] = {
        "name": name,
        "baudrate": baudrate,
        "data_bits": data_bits,
        "parity": parity,
        "stop_bits": stop_bits if isinstance(stop_bits, (int, float)) else 1,
        "uid": uid,
        "path": info["path"],
        "device": info["device"],
        "serial_number": info.get("serial_number", ""),
        "vid": info.get("vid", ""),
        "pid": info.get("pid", ""),
        "created_at": datetime.datetime.now().isoformat(),
        "updated_at": datetime.datetime.now().isoformat(),
    }
    save_config(config)
    print()
    print_success(f"设备 '{name}' 已保存到配置文件。")
    time.sleep(1)
    return config


class SerialTerminal:
    def __init__(self, port, baudrate, data_bits=8, parity="N", stop_bits=1):
        self.port = port
        self.baudrate = baudrate
        self.data_bits = data_bits
        self.parity = parity
        self.stop_bits = stop_bits
        self.ser = None
        self.old_termios = None
        self.running = False
        self._serial_mod = None

    def _get_serial(self):
        if self._serial_mod is None:
            import serial as ser_mod
            self._serial_mod = ser_mod
        return self._serial_mod

    def open(self):
        s = self._get_serial()
        data_bits_map = {5: s.FIVEBITS, 6: s.SIXBITS, 7: s.SEVENBITS, 8: s.EIGHTBITS}
        parity_map = {
            "N": s.PARITY_NONE,
            "E": s.PARITY_EVEN,
            "O": s.PARITY_ODD,
            "M": s.PARITY_MARK,
            "S": s.PARITY_SPACE,
        }
        stop_bits_map = {1: s.STOPBITS_ONE, 1.5: s.STOPBITS_ONE_POINT_FIVE, 2: s.STOPBITS_TWO}
        try:
            self.ser = s.Serial(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=data_bits_map.get(self.data_bits, s.EIGHTBITS),
                parity=parity_map.get(self.parity, s.PARITY_NONE),
                stopbits=stop_bits_map.get(
                    self.stop_bits if isinstance(self.stop_bits, int) else int(self.stop_bits),
                    s.STOPBITS_ONE,
                ),
                timeout=0,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
            )
        except Exception as e:
            print_error(f"无法打开串口 {self.port}: {e}")
            return False
        return True

    def close(self):
        if self.ser and self.ser.is_open:
            try:
                self.ser.close()
            except Exception:
                pass

    def _set_raw_mode(self):
        try:
            fd = sys.stdin.fileno()
            self.old_termios = termios.tcgetattr(fd)
            new = termios.tcgetattr(fd)
            new[3] = new[3] & ~(
                termios.ICANON | termios.ECHO | termios.ISIG |
                termios.IEXTEN | termios.ECHONL | termios.ECHOE |
                termios.ECHOK | termios.ECHOKE
            )
            new[0] = new[0] & ~(
                termios.IGNBRK | termios.BRKINT | termios.PARMRK |
                termios.ISTRIP | termios.INLCR | termios.IGNCR |
                termios.ICRNL | termios.IXON
            )
            new[1] = new[1] & ~(termios.OPOST)
            new[2] = new[2] & ~(termios.CSIZE | termios.PARENB)
            new[2] = new[2] | termios.CS8
            new[6][termios.VMIN] = 1
            new[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, new)
        except (termios.error, IOError) as e:
            if hasattr(self, 'old_termios'):
                self.old_termios = None

    def _restore_terminal(self):
        if self.old_termios is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, self.old_termios)
            except (termios.error, IOError):
                pass
            self.old_termios = None

    def run(self):
        if not self.open():
            print()
            input("按 Enter 键返回主菜单...")
            return

        ANSI.clear_screen()
        print_banner()
        print()
        print(f"  {ANSI.GREEN}已连接到 {self.port}{ANSI.RESET}")
        print(f"  {ANSI.DIM}波特率: {self.baudrate} | 数据位: {self.data_bits} | 校验: {self.parity} | 停止位: {self.stop_bits}{ANSI.RESET}")
        print()
        print(f"  {ANSI.YELLOW}按 Ctrl+X 退出串口终端{ANSI.RESET}")
        print(f"  {ANSI.DIM}{'─' * 42}{ANSI.RESET}")
        print()
        sys.stdout.flush()

        self._set_raw_mode()

        self.running = True
        stdin_fd = sys.stdin.fileno()
        serial_fd = self.ser.fileno()

        try:
            while self.running:
                try:
                    rlist, _, _ = select.select([stdin_fd, serial_fd], [], [], 0.1)
                except (select.error, ValueError, OSError):
                    break

                for fd in rlist:
                    if fd == stdin_fd:
                        try:
                            data = os.read(stdin_fd, 4096)
                        except OSError:
                            self.running = False
                            break

                        if not data:
                            self.running = False
                            break

                        if data == b'\x18':
                            self.running = False
                            break

                        try:
                            self.ser.write(data)
                            self.ser.flush()
                        except self._get_serial().SerialException:
                            self.running = False
                            break

                    elif fd == serial_fd:
                        try:
                            data = self.ser.read(4096)
                        except self._get_serial().SerialException:
                            self.running = False
                            break

                        if data:
                            try:
                                os.write(sys.stdout.fileno(), data)
                            except OSError:
                                pass
        except KeyboardInterrupt:
            pass
        finally:
            self._restore_terminal()
            self.close()

        ANSI.clear_screen()
        print()
        print_info("已断开串口连接。")
        time.sleep(0.5)

    def __del__(self):
        self.close()


def edit_device(uid, saved, config):
    while True:
        ANSI.clear_screen()
        print_banner()
        print()
        print(f"{ANSI.BOLD}编辑设备: {ANSI.CYAN}{saved.get('name', uid)}{ANSI.RESET}")
        print()
        print(f"  设备路径:     {saved.get('path', 'N/A')}")
        print(f"  波特率:       {saved.get('baudrate', DEFAULT_BAUDRATE)}")
        print(f"  数据位:       {saved.get('data_bits', 8)}")
        print(f"  校验位:       {saved.get('parity', 'N')}")
        print(f"  停止位:       {saved.get('stop_bits', 1)}")
        print()

        print(f"  {ANSI.BOLD}选择要修改的参数:{ANSI.RESET}")
        print()
        print(f"  [1] 显示名称: {ANSI.CYAN}{saved.get('name', 'N/A')}{ANSI.RESET}")
        print(f"  [2] 波特率:   {ANSI.CYAN}{saved.get('baudrate', DEFAULT_BAUDRATE)}{ANSI.RESET}")
        print(f"  [3] 数据位:   {ANSI.CYAN}{saved.get('data_bits', 8)}{ANSI.RESET}")
        print(f"  [4] 校验位:   {ANSI.CYAN}{saved.get('parity', 'N')}{ANSI.RESET}")
        print(f"  [5] 停止位:   {ANSI.CYAN}{saved.get('stop_bits', 1)}{ANSI.RESET}")
        print(f"  [6] 删除此设备")
        print(f"  [0] 返回")
        print()

        choice = input("请选择 [0-6]: ").strip()

        if choice == "1":
            new_name = input(f"  新名称 [{saved.get('name', '')}]: ").strip()
            if new_name:
                saved["name"] = new_name
                saved["updated_at"] = datetime.datetime.now().isoformat()
                save_config(config)
                print_success("名称已更新。")
                time.sleep(0.5)

        elif choice == "2":
            saved["baudrate"] = select_baudrate(saved.get("baudrate"))
            saved["updated_at"] = datetime.datetime.now().isoformat()
            save_config(config)
            print_success("波特率已更新。")
            time.sleep(0.5)

        elif choice == "3":
            opts = [(str(d), d) for d in DATA_BITS_OPTS]
            default_idx = DATA_BITS_OPTS.index(saved.get("data_bits", 8)) if saved.get("data_bits", 8) in DATA_BITS_OPTS else 3
            saved["data_bits"] = select_from_list("选择数据位:", opts, default_idx)
            saved["updated_at"] = datetime.datetime.now().isoformat()
            save_config(config)
            print_success("数据位已更新。")
            time.sleep(0.5)

        elif choice == "4":
            saved["parity"] = select_option(
                "选择校验位:",
                list(PARITY_OPTS.items()),
                saved.get("parity", "N"),
            )
            saved["updated_at"] = datetime.datetime.now().isoformat()
            save_config(config)
            print_success("校验位已更新。")
            time.sleep(0.5)

        elif choice == "5":
            opts = [(str(s), s) for s in STOP_BITS_OPTS]
            default_idx = STOP_BITS_OPTS.index(saved.get("stop_bits", 1)) if saved.get("stop_bits", 1) in STOP_BITS_OPTS else 0
            saved["stop_bits"] = select_from_list("选择停止位:", opts, default_idx)
            saved["updated_at"] = datetime.datetime.now().isoformat()
            save_config(config)
            print_success("停止位已更新。")
            time.sleep(0.5)

        elif choice == "6":
            confirm = input(f"{ANSI.RED}确定要删除设备 '{saved.get('name', uid)}' 吗？(y/N): {ANSI.RESET}").strip().lower()
            if confirm in ("y", "yes"):
                del config["devices"][uid]
                save_config(config)
                print_success("设备已删除。")
                time.sleep(0.5)
                return config

        elif choice == "0" or choice == "":
            return config
        else:
            print_error("无效选项。")
            time.sleep(0.5)


def show_main_menu(serial_instance):
    config = load_config()

    while True:
        ANSI.clear_screen()
        print_banner()
        print()

        ports = scan_serial_ports(serial_instance)

        if not ports:
            print(f"  {ANSI.YELLOW}未检测到任何串口设备。{ANSI.RESET}")
            print()
            print(f"  请确保USB串口设备已正确连接。")
            print(f"  常见设备路径: /dev/ttyUSB0, /dev/ttyACM0")
            print()
            print(f"  [R] 刷新  [Q] 退出")
            print()
            choice = input("请选择: ").strip().lower()
            if choice in ("q", "quit", "exit"):
                print()
                print_info("再见！")
                sys.exit(0)
            time.sleep(0.5)
            continue

        new_devices = []
        known_devices = []

        for info in ports:
            saved_key, saved = find_saved_device(info, config)
            if saved:
                info["_saved_key"] = saved_key
                info["_saved"] = saved
                info["_is_new"] = False
                known_devices.append(info)
            else:
                info["_is_new"] = True
                new_devices.append(info)

        if new_devices:
            print(f"  {ANSI.YELLOW}{ANSI.BOLD}★ 检测到 {len(new_devices)} 个新设备需要配置 ★{ANSI.RESET}")
            print()

        if known_devices:
            print(f"  {ANSI.BOLD}已保存的设备 ({len(known_devices)}):{ANSI.RESET}")
            print()
            for i, info in enumerate(known_devices, 1):
                saved = info["_saved"]
                name = saved.get("name", info["device"])
                baud = saved.get("baudrate", DEFAULT_BAUDRATE)
                path_display = info["path"]
                marker = f"  [{i}] {ANSI.GREEN}{name}{ANSI.RESET}"
                detail = f"{ANSI.DIM}({path_display} @ {baud}){ANSI.RESET}"
                print(f"  {marker}  {detail}")
            print()

        if new_devices:
            print(f"  {ANSI.YELLOW}新设备 ({len(new_devices)}):{ANSI.RESET}")
            base_idx = len(known_devices)
            for i, info in enumerate(new_devices, 1):
                idx = base_idx + i
                desc = info.get("description") or info.get("product") or ""
                path_display = info["path"]
                marker = f"  [{idx}] {ANSI.YELLOW}{ANSI.BOLD}NEW{ANSI.RESET} {info['device']}"
                detail = f"{ANSI.DIM}({path_display}{' - ' + desc if desc else ''}){ANSI.RESET}"
                print(f"  {marker}  {detail}")
            print()

        all_ports = known_devices + new_devices
        print(f"  ─────────────────────────────────────────────")
        print(f"  [E] 编辑已知设备  [R] 刷新列表  [Q] 退出")
        print()

        choice = input(f"{ANSI.BOLD}请选择设备编号或操作: {ANSI.RESET}").strip()

        if choice.lower() in ("q", "quit", "exit"):
            print()
            print_info("再见！")
            sys.exit(0)

        if choice.lower() == "r":
            continue

        if choice.lower() == "e":
            if not known_devices:
                print_error("没有已保存的设备可供编辑。")
                time.sleep(1)
                continue

            print()
            print(f"{ANSI.BOLD}选择要编辑的设备:{ANSI.RESET}")
            for i, info in enumerate(known_devices, 1):
                saved = info["_saved"]
                print(f"  [{i}] {saved.get('name', info['device'])} ({info['path']})")
            print(f"  [0] 返回")

            try:
                edit_choice = input(f"\n请选择 [1-{len(known_devices)}]: ").strip()
                if edit_choice == "0" or edit_choice == "":
                    continue
                idx = int(edit_choice) - 1
                if 0 <= idx < len(known_devices):
                    info = known_devices[idx]
                    config = edit_device(info["_saved_key"], info["_saved"], config)
                    continue
                else:
                    print_error("无效选择。")
                    time.sleep(0.5)
            except (ValueError, KeyboardInterrupt):
                continue
            continue

        try:
            idx = int(choice) - 1
            if 0 <= idx < len(all_ports):
                selected = all_ports[idx]

                if selected["_is_new"]:
                    config = configure_new_device(selected, config)
                    saved_key = selected["uid"]
                    saved = config["devices"].get(saved_key, {})
                else:
                    saved_key = selected["_saved_key"]
                    saved = selected["_saved"]

                ANSI.clear_screen()
                print_banner()
                print()
                print(f"  准备连接: {ANSI.GREEN}{saved.get('name', selected['device'])}{ANSI.RESET}")
                print(f"  设备路径: {selected['path']}")
                print(f"  波特率:   {saved.get('baudrate', DEFAULT_BAUDRATE)}")
                print(f"  数据位:   {saved.get('data_bits', 8)}")
                print(f"  校验位:   {saved.get('parity', 'N')}")
                print(f"  停止位:   {saved.get('stop_bits', 1)}")
                print()

                terminal = SerialTerminal(
                    port=selected["path"],
                    baudrate=saved.get("baudrate", DEFAULT_BAUDRATE),
                    data_bits=saved.get("data_bits", 8),
                    parity=saved.get("parity", "N"),
                    stop_bits=saved.get("stop_bits", 1),
                )
                terminal.run()
            else:
                print_error("无效的设备编号。")
                time.sleep(0.5)
        except (ValueError, KeyboardInterrupt):
            continue


def check_dependencies():
    missing = []
    try:
        import serial
    except ImportError:
        missing.append("pyserial (pip3 install pyserial 或 apt install python3-serial)")
    return missing


def main():
    missing = check_dependencies()
    if missing:
        print_error("缺少必要的依赖:")
        for m in missing:
            print(f"  - {m}")
        print()
        print("请安装缺失的依赖后重新运行。")
        sys.exit(1)

    serial = import_serial()

    signal.signal(signal.SIGINT, lambda sig, frame: None)

    try:
        show_main_menu(serial)
    except KeyboardInterrupt:
        print()
        print()
        print_info("再见！")
        sys.exit(0)
    except Exception as e:
        print_error(f"程序异常: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
