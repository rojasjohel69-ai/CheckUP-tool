#!/usr/bin/env python3
"""CheckUp: a small Textual dashboard for system status, logs, services, and files."""

from __future__ import annotations

import os
import json
import platform
import re
import shutil
import stat
import subprocess
import time
import asyncio
from datetime import datetime
from pathlib import Path
from collections.abc import Callable

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    DirectoryTree,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    ProgressBar,
    RichLog,
    Select,
    Static,
    TextArea,
    TabbedContent,
    TabPane,
)


def run_command(args: list[str], timeout: int = 8) -> str:
    """Run a fixed argument vector without a shell and return readable output."""
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=False
        )
        output = result.stdout.strip() or result.stderr.strip()
        if result.returncode and not output:
            output = f"Command finished with exit code {result.returncode}."
        return output or "No output."
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Could not run command: {exc}"


def directory_icon(path: Path, is_directory: bool = True) -> str:
    """Choose a compact symbol for common folders and ordinary files."""
    if not is_directory:
        return "📄"
    if path == Path("/"):
        return "🖥️"
    if path == Path.home():
        return "🏠"
    return {
        "root": "🔒",
        "Documents": "📚",
        "Downloads": "⬇️",
        "Desktop": "🖥️",
        "Pictures": "🖼️",
        "Music": "🎵",
        "Videos": "🎬",
        "Public": "🌐",
        "Templates": "📋",
    }.get(path.name, "📁")


class CheckUpDirectoryTree(DirectoryTree):
    """DirectoryTree with path-aware icons while retaining Textual's tree markers."""

    def render_label(self, node, base_style, style) -> Text:
        rendered = super().render_label(node, base_style, style)
        path = getattr(node.data, "path", None)
        if path is None:
            return rendered
        label = node.label
        label_text = label.plain if isinstance(label, Text) else str(label)
        index = rendered.plain.find(label_text)
        if index < 0:
            return rendered
        icon = directory_icon(path, node.allow_expand)
        return Text.assemble(rendered[:index], f"{icon} ", rendered[index:])


class ConfirmAction(ModalScreen[bool]):
    """A clear confirmation before changing a user service."""

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.message)
            with Horizontal():
                yield Button("Cancel", id="cancel")
                yield Button("Confirm", variant="warning", id="confirm")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm")


class NamePrompt(ModalScreen[str | None]):
    """Ask for a simple file or folder name."""

    def __init__(self, title: str, placeholder: str) -> None:
        super().__init__()
        self.prompt_title = title
        self.placeholder = placeholder

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt_title)
            yield Input(placeholder=self.placeholder, id="name_input")
            with Horizontal():
                yield Button("Cancel", id="cancel")
                yield Button("Create", variant="primary", id="create")

    def on_mount(self) -> None:
        self.query_one("#name_input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        value = self.query_one("#name_input", Input).value.strip()
        self.dismiss(value if event.button.id == "create" and value else None)


class CheckUp(App):
    TITLE = "CheckUp"
    SUB_TITLE = "System dashboard"
    CSS = """
    Screen { background: transparent; color: #e6e6e6; }
    Header { background: transparent; color: #ffffff; }
    Footer { background: transparent; }
    TabbedContent, TabPane, Vertical, Horizontal, VerticalScroll, Static,
    TextArea, DataTable, RichLog, DirectoryTree, OptionList, ProgressBar {
        background: transparent;
    }
    #welcome { height: 2; padding: 0 1; color: #a0a0a0; background: transparent; }
    TabbedContent { background: transparent; }
    TabPane { padding: 1 2; }
    .row { height: auto; margin-bottom: 1; }
    .grow { width: 1fr; }
    #overview_scroll { height: 1fr; }
    .overview_row { height: auto; margin-bottom: 1; }
    .metric_card { width: 1fr; height: 9; margin: 0 1; padding: 1; border: none; background: transparent; }
    .info_card { width: 1fr; height: auto; min-height: 7; margin: 0 1; padding: 1; border: none; background: transparent; }
    .metric_card ProgressBar { margin-top: 1; }
    .metric_detail { color: #9fb7d0; }
    .metric_caption { height: 1; color: #858585; }
    Input { border: tall #333333; background: transparent; }
    Button { background: transparent; border: none; color: #e6e6e6; }
    Button:hover { background: #ffffff 12%; }
    Button:focus { border: tall #777777; }
    DataTable { height: 1fr; border: none; background: transparent; }
    RichLog { height: 1fr; border: none; background: transparent; }
    DirectoryTree { width: 1fr; border: none; background: transparent; }
    #file_panel { width: 2fr; height: 1fr; padding-left: 1; border-left: tall #303030; }
    #file_browser { width: 1fr; height: 1fr; padding-right: 1; border-right: tall #303030; }
    .file_panel_heading { height: 1; color: #a0a0a0; text-style: bold; }
    #file_results { height: 8; display: none; border: none; background: transparent; }
    #file_results.visible { display: block; }
    #file_name, #editor_mode { height: 2; padding: 0 1; color: #9fb7d0; }
    #file_toolbar { height: auto; }
    #file_toolbar Button { min-width: 10; margin-right: 1; }
    #file_editor { height: 1fr; border: none; background: transparent; }
    #service_list_panel { width: 1fr; height: 1fr; }
    #service_details_panel { width: 1fr; height: 1fr; padding-left: 1; border-left: tall #303030; }
    #service_table { height: 1fr; }
    #service_detail { height: auto; min-height: 7; padding: 1; }
    #service_logs { height: 1fr; }
    #service_logs_title { height: 1; color: #a0a0a0; text-style: bold; }
    #logs_split { height: 1fr; }
    #log_list_panel { width: 3fr; height: 1fr; }
    #log_details_panel { width: 2fr; height: 1fr; padding-left: 1; border-left: tall #303030; }
    #log_table { height: 1fr; }
    #log_detail { height: 1fr; overflow-y: auto; padding: 1; }
    #log_filter, #log_unit_filter { width: 1fr; }
    #log_priority { width: 22; }
    #dialog { width: 64; height: auto; padding: 1 2; border: tall #777777; background: transparent; }
    #dialog Horizontal { height: 3; align-horizontal: right; }
    #dialog Button { margin-left: 1; }
    """
    BINDINGS = [("r", "refresh", "Refresh"), ("q", "quit", "Quit")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("A calm place to check your machine. Service controls affect your user session.", id="welcome")
        with TabbedContent(initial="overview"):
            with TabPane("Overview", id="overview"):
                with VerticalScroll(id="overview_scroll"):
                    yield Static("Live system snapshot", id="snapshot_title")
                    with Horizontal(classes="overview_row"):
                        with Vertical(classes="metric_card"):
                            yield Static("CPU", classes="card_title")
                            yield Static("Overall load across all CPU cores", classes="metric_caption")
                            yield ProgressBar(total=100, show_eta=False, id="cpu_bar")
                            yield Static("Reading processor…", id="cpu_detail", classes="metric_detail")
                        with Vertical(classes="metric_card"):
                            yield Static("GPU", classes="card_title")
                            yield Static("Graphics engine busy time", classes="metric_caption")
                            yield ProgressBar(total=100, show_eta=False, id="gpu_bar")
                            yield Static("Reading graphics…", id="gpu_detail", classes="metric_detail")
                    with Horizontal(classes="overview_row"):
                        with Vertical(classes="metric_card"):
                            yield Static("Memory", classes="card_title")
                            yield ProgressBar(total=100, show_eta=False, id="memory_bar")
                            yield Static("Reading memory…", id="memory_detail", classes="metric_detail")
                        with Vertical(classes="metric_card"):
                            yield Static("Home storage", classes="card_title")
                            yield ProgressBar(total=100, show_eta=False, id="storage_bar")
                            yield Static("Reading storage…", id="storage_detail", classes="metric_detail")
                    with Horizontal(classes="overview_row"):
                        yield Static("Reading OS and firmware…", id="system_info", classes="info_card", markup=False)
                        yield Static("Reading network adapters…", id="network_info", classes="info_card", markup=False)
                    with Horizontal(classes="overview_row"):
                        yield Static("Reading Bluetooth status…", id="bluetooth_info", classes="info_card", markup=False)
                        with Vertical(classes="info_card"):
                            yield Static("Temperatures", classes="card_title")
                            yield Static("Reading sensors…", id="temperature_info", markup=False)
                    with Horizontal(classes="overview_row"):
                        with Vertical(classes="metric_card"):
                            yield Static("Battery", classes="card_title")
                            yield Static("Charge level and state", classes="metric_caption")
                            yield ProgressBar(total=100, show_eta=False, id="battery_bar")
                            yield Static("Reading battery…", id="battery_detail", classes="metric_detail")
                        with Vertical(classes="metric_card"):
                            yield Static("Uptime", classes="card_title")
                            yield Static("Time since the last boot", classes="metric_caption")
                            yield Static("Reading uptime…", id="uptime_detail", markup=False)
                    with Horizontal(classes="row"):
                        yield Button("Refresh now", id="refresh_status")
            with TabPane("Services", id="services"):
                with Horizontal():
                    with Vertical(id="service_list_panel"):
                        yield Static("Manage user services · actions ask for confirmation")
                        yield Input(placeholder="Search services by name, state, or description", id="service_filter")
                        yield DataTable(id="service_table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Button("Start", id="start")
                            yield Button("Stop", id="stop")
                            yield Button("Restart", id="restart")
                            yield Button("Refresh", id="service_refresh")
                    with Vertical(id="service_details_panel"):
                        yield Static("Select a service to see its details", id="service_detail", markup=False)
                        yield Static("RECENT SERVICE LOGS", id="service_logs_title")
                        yield RichLog(id="service_logs", markup=False, wrap=True, max_lines=1000)
            with TabPane("Processes", id="processes"):
                yield Static("Processes running under your account.")
                with Horizontal(classes="row"):
                    yield Input(placeholder="Search PID, command, or state", id="process_filter", classes="grow")
                    yield Button("Refresh", id="process_refresh")
                yield DataTable(id="process_table")
            with TabPane("Logs", id="logs"):
                with Horizontal(classes="row"):
                    yield Input(placeholder="Search message · Enter to apply", id="log_filter", classes="grow")
                    yield Input(placeholder="Unit, e.g. sshd.service", id="log_unit_filter")
                with Horizontal(classes="row"):
                    yield Select(
                        [("All priorities", "all"), ("Emergency", "0"), ("Alert", "1"),
                         ("Critical", "2"), ("Error", "3"), ("Warning", "4"),
                         ("Notice", "5"), ("Info", "6"), ("Debug", "7")],
                        value="all",
                        id="log_priority",
                    )
                    yield Button("Pause live", id="toggle_live")
                yield Static("Live journal · starting…", id="log_status")
                with Horizontal(id="logs_split"):
                    with Vertical(id="log_list_panel"):
                        yield DataTable(id="log_table", cursor_type="row")
                    with Vertical(id="log_details_panel"):
                        yield Static("Select a log entry to inspect its details.", id="log_detail", markup=False)
            with TabPane("Files", id="files"):
                yield Input(value="/", placeholder="Path · e.g. /etc or /home", id="file_path")
                with Horizontal():
                    with Vertical(id="file_browser"):
                        yield Static("NAVIGATION", classes="file_panel_heading")
                        yield CheckUpDirectoryTree("/", id="file_tree")
                    with Vertical(id="file_panel"):
                        yield Static("FOLDER CONTENTS", classes="file_panel_heading")
                        yield OptionList(id="file_results")
                        yield Static("Choose a file", id="file_name")
                        with Horizontal(id="file_toolbar"):
                            yield Button("New file", id="new_file")
                            yield Button("New folder", id="new_folder")
                            yield Button("Copy", id="copy_file")
                            yield Button("Move", id="move_file")
                            yield Button("Paste", id="paste_file")
                            yield Button("Remove", id="remove_file", variant="error")
                        yield TextArea("Select a file to view it. Press i or Ctrl+I to edit, Esc for normal mode, Ctrl+S to save.", id="file_editor", read_only=True, show_line_numbers=True)
                        yield Static("NORMAL · read only", id="editor_mode")
                yield Input(placeholder="Search names in the current folder · press Enter", id="file_search")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#service_table", DataTable)
        table.add_columns("Service", "State", "Description")
        process_table = self.query_one("#process_table", DataTable)
        process_table.add_columns("PID", "CPU %", "Memory %", "State", "Command", "Arguments")
        log_table = self.query_one("#log_table", DataTable)
        log_table.add_columns("Time", "Priority", "Unit / Source", "PID", "Message")
        self.services: list[tuple[str, str, str, str, str]] = []
        self.selected_service: str | None = None
        self.processes: list[tuple[str, ...]] = []
        self.current_file: Path | None = None
        self.selected_path: Path | None = None
        self.selected_is_directory = False
        self.current_dir = Path("/")
        self.clipboard_path: Path | None = None
        self.clipboard_is_directory = False
        self.clipboard_move = False
        self.file_search_paths: list[Path] = []
        self.file_search_dirs: list[bool] = []
        self.directory_entries: list[tuple[Path, bool]] = []
        self.privileged_directory: Path | None = None
        self.journal_process: asyncio.subprocess.Process | None = None
        self.journal_reader_task: asyncio.Task | None = None
        self.journal_start_lock = asyncio.Lock()
        self.live_logs = True
        self.log_entries: list[dict[str, object]] = []
        self.log_entry_counter = 0
        self.refresh_status()
        self.set_interval(5, self.refresh_metrics)
        self.refresh_services()
        self.refresh_processes()
        asyncio.create_task(self.start_live_logs())
        self.open_directory(Path("/"))

    def on_unmount(self) -> None:
        self.live_logs = False
        process = self.journal_process
        if process and process.returncode is None:
            process.terminate()
        if self.journal_reader_task and not self.journal_reader_task.done():
            self.journal_reader_task.cancel()

    def refresh_status(self) -> None:
        self.refresh_metrics()
        self.refresh_hardware_info()

    @staticmethod
    def read_cpu_counters() -> tuple[int, int] | None:
        try:
            values = [int(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            return sum(values), idle
        except (OSError, ValueError, IndexError):
            return None

    @classmethod
    def cpu_usage(cls) -> int | None:
        before = cls.read_cpu_counters()
        if before is None:
            return None
        time.sleep(0.08)
        after = cls.read_cpu_counters()
        if after is None:
            return None
        total = after[0] - before[0]
        idle = after[1] - before[1]
        return max(0, min(100, round(100 * (total - idle) / total))) if total > 0 else 0

    def refresh_metrics(self) -> None:
        cpu = self.cpu_usage()
        if cpu is not None:
            self.query_one("#cpu_bar", ProgressBar).update(total=100, progress=cpu)
            self.query_one("#cpu_detail", Static).update(f"{cpu}% · {self.cpu_model()}")
        gpu = self.gpu_load()
        gpu_bar = self.query_one("#gpu_bar", ProgressBar)
        if gpu[1] is not None:
            gpu_bar.update(total=100, progress=gpu[1])
            gpu_text = f"{gpu[1]}% · {gpu[0]}"
        else:
            gpu_bar.update(total=100, progress=0)
            gpu_text = f"Load unavailable · {gpu[0]}"
        self.query_one("#gpu_detail", Static).update(gpu_text)

        try:
            memory = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, value = line.split(":", 1)
                memory[key] = int(value.split()[0]) * 1024
            total = memory["MemTotal"]
            used = total - memory.get("MemAvailable", total)
            percent = round(100 * used / total) if total else 0
            self.query_one("#memory_bar", ProgressBar).update(total=100, progress=percent)
            self.query_one("#memory_detail", Static).update(f"{percent}% · {self.format_bytes(used)} / {self.format_bytes(total)}")
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            self.query_one("#memory_detail", Static).update("Memory usage unavailable")

        try:
            usage = shutil.disk_usage(Path.home())
            percent = round(100 * usage.used / usage.total) if usage.total else 0
            self.query_one("#storage_bar", ProgressBar).update(total=100, progress=percent)
            self.query_one("#storage_detail", Static).update(
                f"{percent}% used · {self.format_bytes(usage.free)} free of {self.format_bytes(usage.total)}"
            )
        except OSError:
            self.query_one("#storage_detail", Static).update("Storage usage unavailable")
        self.query_one("#snapshot_title", Static).update(
            f"Live system snapshot · updated {datetime.now().astimezone().strftime('%H:%M:%S %Z')}"
        )
        battery_percent, battery_text = self.battery_status()
        battery_bar = self.query_one("#battery_bar", ProgressBar)
        if battery_percent is None:
            battery_bar.update(total=100, progress=0)
        else:
            battery_bar.update(total=100, progress=battery_percent)
        self.query_one("#battery_detail", Static).update(battery_text)
        self.query_one("#uptime_detail", Static).update(self.uptime_text())

    @staticmethod
    def battery_status() -> tuple[int | None, str]:
        batteries = []
        try:
            supplies = Path("/sys/class/power_supply")
            for supply in supplies.iterdir():
                try:
                    if (supply / "type").read_text().strip().casefold() != "battery":
                        continue
                    capacity = int((supply / "capacity").read_text().strip())
                    status = (supply / "status").read_text().strip()
                    name = ""
                    for filename in ("model_name", "manufacturer", "name"):
                        value_path = supply / filename
                        if value_path.is_file():
                            name = value_path.read_text().strip()
                            if name:
                                break
                    batteries.append((max(0, min(100, capacity)), status, name))
                except (OSError, ValueError):
                    continue
        except OSError:
            return None, "Battery information unavailable"
        if not batteries:
            return None, "No battery detected"
        percent = round(sum(item[0] for item in batteries) / len(batteries))
        states = ", ".join(dict.fromkeys(item[1] for item in batteries if item[1])) or "State unavailable"
        names = ", ".join(dict.fromkeys(item[2] for item in batteries if item[2]))
        suffix = f" · {names}" if names else ""
        return percent, f"{percent}% · {states}{suffix}"

    @staticmethod
    def uptime_text() -> str:
        try:
            elapsed = float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return "Uptime information unavailable"
        total_minutes = int(elapsed // 60)
        days, remaining_minutes = divmod(total_minutes, 24 * 60)
        hours, minutes = divmod(remaining_minutes, 60)
        parts = []
        if days:
            parts.append(f"{days} day" + ("s" if days != 1 else ""))
        if hours or days:
            parts.append(f"{hours} hour" + ("s" if hours != 1 else ""))
        parts.append(f"{minutes} minute" + ("s" if minutes != 1 else ""))
        booted = datetime.fromtimestamp(time.time() - elapsed).astimezone().strftime("%Y-%m-%d %H:%M %Z")
        return f"{', '.join(parts)}\nBooted · {booted}"

    @staticmethod
    def format_bytes(value: int) -> str:
        amount = float(value)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if amount < 1024 or unit == "TB":
                return f"{amount:.1f} {unit}"
            amount /= 1024
        return f"{amount:.1f} TB"

    @staticmethod
    def cpu_model() -> str:
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.lower().startswith(("model name", "hardware")):
                    return line.split(":", 1)[1].strip()
        except (OSError, IndexError):
            pass
        return "Processor"

    @staticmethod
    def gpu_load() -> tuple[str, int | None]:
        for device in sorted(Path("/sys/class/drm").glob("card[0-9]*/device")):
            load_path = device / "gpu_busy_percent"
            try:
                load = max(0, min(100, int(load_path.read_text().strip())))
                address = device.resolve().name
                slot = address.split(":", 1)[-1]
                description = run_command(["lspci", "-s", slot]) if shutil.which("lspci") else address
                name = description.split(": ", 1)[-1].strip() if description else address
                return name, load
            except (OSError, ValueError):
                continue
        if shutil.which("nvidia-smi"):
            output = run_command(["nvidia-smi", "--query-gpu=name,utilization.gpu", "--format=csv,noheader,nounits"])
            parts = output.split(",", 1)
            if len(parts) == 2:
                try:
                    return parts[0].strip(), max(0, min(100, int(parts[1].strip())))
                except ValueError:
                    return parts[0].strip(), None
        return "No readable GPU load sensor", None

    def refresh_hardware_info(self) -> None:
        os_name = "Unknown OS"
        try:
            for line in Path("/etc/os-release").read_text().splitlines():
                if line.startswith("PRETTY_NAME="):
                    os_name = line.split("=", 1)[1].strip().strip('"')
                    break
        except OSError:
            pass
        bios = "Firmware details unavailable"
        try:
            bios_vendor = Path("/sys/class/dmi/id/bios_vendor").read_text().strip()
            bios_version = Path("/sys/class/dmi/id/bios_version").read_text().strip()
            bios_date = Path("/sys/class/dmi/id/bios_date").read_text().strip()
            bios = " · ".join(value for value in (bios_vendor, bios_version, bios_date) if value)
        except OSError:
            pass
        self.query_one("#system_info", Static).update(
            f"SYSTEM & FIRMWARE\nOS · {os_name}\nKernel · {platform.release()} ({platform.machine()})\nBIOS/UEFI · {bios}"
        )

        adapters = []
        for interface in sorted(Path("/sys/class/net").iterdir()):
            if interface.name == "lo" or not (interface / "device").exists():
                continue
            device = (interface / "device").resolve()
            driver_link = device / "driver"
            driver = driver_link.resolve().name if driver_link.exists() else "unknown driver"
            slot = device.name.split(":", 1)[-1]
            description = run_command(["lspci", "-s", slot]) if shutil.which("lspci") else ""
            card_name = description.split(": ", 1)[-1].strip() if description else interface.name
            firmware = "firmware unavailable"
            if shutil.which("ethtool"):
                details = run_command(["ethtool", "-i", interface.name])
                match = re.search(r"^firmware-version:\s*(.+)$", details, re.MULTILINE)
                if match and match.group(1).strip():
                    firmware = f"firmware {match.group(1).strip()}"
            try:
                state = (interface / "operstate").read_text().strip()
            except OSError:
                state = "unknown state"
            adapters.append(f"{interface.name} · {card_name}\n  {state} · driver {driver} · {firmware}")
        self.query_one("#network_info", Static).update(
            "NETWORK ADAPTERS\n" + ("\n".join(adapters) if adapters else "No physical network adapters found")
        )

        bluetooth = sorted(Path("/sys/class/bluetooth").glob("hci*"))
        rfkill_states = []
        for entry in Path("/sys/class/rfkill").glob("rfkill*"):
            try:
                if (entry / "type").read_text().strip() == "bluetooth":
                    state = (entry / "state").read_text().strip()
                    rfkill_states.append("on" if state == "1" else "blocked")
            except OSError:
                continue
        if bluetooth:
            bluetooth_text = f"Adapter · {', '.join(path.name for path in bluetooth)}"
            bluetooth_text += f"\nPower · {', '.join(rfkill_states) if rfkill_states else 'status unavailable'}"
            bluetooth_text += "\nFirmware version · not exposed by this driver"
        else:
            bluetooth_text = "No Bluetooth adapter detected"
        self.query_one("#bluetooth_info", Static).update("BLUETOOTH\n" + bluetooth_text)

        temperatures = []
        for sensor in Path("/sys/class/hwmon").glob("hwmon*"):
            try:
                name = (sensor / "name").read_text().strip()
            except OSError:
                continue
            for temp_path in sorted(sensor.glob("temp*_input")):
                label_path = temp_path.with_name(temp_path.name.replace("_input", "_label"))
                try:
                    label = label_path.read_text().strip() if label_path.exists() else name
                    celsius = int(temp_path.read_text().strip()) / 1000
                    temperatures.append(f"{label} · {celsius:.0f}°C")
                    break
                except (OSError, ValueError):
                    continue
        self.query_one("#temperature_info", Static).update("\n".join(temperatures[:4]) or "No temperature sensors available")

    def refresh_services(self) -> None:
        table = self.query_one("#service_table", DataTable)
        self.services.clear()
        output = run_command([
            "systemctl", "--user", "list-units", "--type=service", "--all",
            "--no-legend", "--no-pager",
        ])
        for line in output.splitlines():
            fields = line.split(None, 4)
            if len(fields) >= 4 and fields[0].endswith(".service"):
                self.services.append((
                    fields[0],
                    fields[1],
                    fields[2],
                    fields[3],
                    fields[4] if len(fields) > 4 else "",
                ))
        self.show_services()

    def show_services(self, update_details: bool = True) -> None:
        table = self.query_one("#service_table", DataTable)
        table.clear()
        query = self.query_one("#service_filter", Input).value.casefold().strip()
        matches = [service for service in self.services if query in " ".join(service).casefold()]
        for name, _load, active, sub, description in matches:
            table.add_row(name, f"{active} ({sub})", description, key=name)
        if not matches:
            table.add_row("No matching user services", "", "Clear the search or refresh.", key="empty")
            self.query_one("#service_detail", Static).update("No service selected.")
            log = self.query_one("#service_logs", RichLog)
            log.clear()
        else:
            service_names = [service[0] for service in matches]
            if self.selected_service not in service_names:
                self.selected_service = service_names[0]
                if not update_details:
                    self.query_one("#service_detail", Static).update(
                        "Highlight a service to view its status and recent logs."
                    )
                    self.query_one("#service_logs", RichLog).clear()
            if update_details:
                self.show_service_details(self.selected_service)

    def show_service_details(self, service: str) -> None:
        output = run_command([
            "systemctl", "--user", "show", service, "--no-pager",
            "--property=Id,Description,LoadState,ActiveState,SubState,UnitFileState,FragmentPath,ExecMainStatus,ActiveEnterTimestamp",
        ])
        details = {}
        for line in output.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                details[key] = value or "—"
        detail_text = (
            f"{details.get('Description', service)}\n"
            f"Unit · {details.get('Id', service)}\n"
            f"Status · {details.get('ActiveState', 'unknown')} ({details.get('SubState', 'unknown')})\n"
            f"Loaded · {details.get('LoadState', 'unknown')} · {details.get('UnitFileState', 'unknown')}\n"
            f"Since · {details.get('ActiveEnterTimestamp', '—')}\n"
            f"Last exit · {details.get('ExecMainStatus', '—')}\n"
            f"Unit file · {details.get('FragmentPath', '—')}"
        )
        self.query_one("#service_detail", Static).update(detail_text)

        logs = run_command([
            "journalctl", "--user", "-u", service, "-n", "40", "--no-pager",
            "--output=short-iso",
        ], timeout=15)
        log_view = self.query_one("#service_logs", RichLog)
        log_view.clear()
        log_view.write(logs)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "service_filter":
            self.show_services(update_details=False)
        elif event.input.id == "process_filter":
            self.show_processes()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("log_filter", "log_unit_filter"):
            if self.live_logs:
                asyncio.create_task(self.start_live_logs())
            else:
                self.load_logs()
        elif event.input.id == "file_search":
            self.search_files(event.value)
        elif event.input.id == "file_path":
            raw_path = Path(event.value.strip()).expanduser()
            self.open_path(raw_path if raw_path.is_absolute() else self.current_dir / raw_path)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "log_priority":
            return
        if self.live_logs:
            asyncio.create_task(self.start_live_logs())
        else:
            self.load_logs()

    def open_path(self, path: Path) -> None:
        try:
            mode = path.stat().st_mode
            is_dir = stat.S_ISDIR(mode)
            if is_dir:
                self.open_directory(path)
            elif stat.S_ISREG(mode):
                self.open_file(path)
            else:
                self.notify("Only regular files can be previewed.", title="Unsupported file type")
        except OSError as exc:
            if isinstance(exc, PermissionError):
                self.request_sudo(path, "open this path", lambda: self.open_path_privileged(path))
            else:
                self.notify(str(exc), title="Cannot open path", severity="error")

    def open_path_privileged(self, path: Path) -> None:
        stat_script = "import os,stat,sys; m=os.stat(sys.argv[1]).st_mode; print('dir' if stat.S_ISDIR(m) else 'file' if stat.S_ISREG(m) else 'other')"
        code, stdout, stderr = self.run_sudo(["/usr/bin/python3", "-I", "-S", "-c", stat_script, str(path)])
        if code:
            self.notify(stderr.decode(errors="replace").strip() or "Could not access this path.", title="sudo access failed", severity="error")
        elif stdout.strip() == b"dir":
            self.browse_privileged(path)
        elif stdout.strip() == b"file":
            self.open_privileged_file(path)
        else:
            self.notify("Only regular files can be previewed.", title="Unsupported file type")

    def search_files(self, query: str) -> None:
        results = self.query_one("#file_results", OptionList)
        results.clear_options()
        self.file_search_paths = []
        self.file_search_dirs = []
        query = query.casefold().strip()
        if not query:
            self.show_file_entries(self.directory_entries)
            return
        try:
            if self.privileged_directory == self.current_dir:
                entries = self.directory_entries
            else:
                entries = [(path, path.is_dir()) for path in self.current_dir.iterdir()]
            matches = sorted(
                ((path, is_dir) for path, is_dir in entries if query in path.name.casefold()),
                key=lambda item: (not item[1], item[0].name.casefold()),
            )[:100]
        except OSError as exc:
            if isinstance(exc, PermissionError):
                self.request_sudo(self.current_dir, "list this folder", lambda: self.browse_privileged(self.current_dir))
            else:
                self.notify(str(exc), title="Search failed", severity="error")
            results.remove_class("visible")
            return
        self.file_search_paths = [path for path, _ in matches]
        self.file_search_dirs = [is_dir for _, is_dir in matches]
        if matches:
            results.add_options([
                (f"{directory_icon(path, is_dir)} {path.name}")
                for path, is_dir in matches
            ])
            results.add_class("visible")
        else:
            results.add_option("No matching files in this folder")
            results.add_class("visible")
        results.focus()

    def clear_file_search(self) -> None:
        self.query_one("#file_search", Input).value = ""
        results = self.query_one("#file_results", OptionList)
        results.clear_options()
        results.remove_class("visible")
        self.file_search_paths = []
        self.file_search_dirs = []

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "file_results" or event.option_index >= len(self.file_search_paths):
            return
        path = self.file_search_paths[event.option_index]
        self.selected_path = path
        is_dir = self.file_search_dirs[event.option_index]
        self.selected_is_directory = is_dir
        if is_dir:
            if self.privileged_directory == self.current_dir:
                self.browse_privileged(path)
            else:
                self.open_directory(path)
        else:
            self.open_file(path)

    def request_sudo(self, path: Path, action: str, callback: Callable[[], None]) -> None:
        if not shutil.which("sudo"):
            self.notify("sudo is not installed; the protected item stays unavailable.", title="No sudo command", severity="error")
            return
        self.push_screen(
            ConfirmAction(f"Use sudo to {action}? The terminal will request your password if needed.\n{path}"),
            callback=lambda confirmed: callback() if confirmed else None,
        )

    def run_sudo(self, args: list[str], input_data: bytes | None = None) -> tuple[int, bytes, bytes]:
        """Run a fixed command after temporarily returning the terminal to sudo."""
        if not shutil.which("sudo"):
            return 127, b"", b"sudo is not installed"
        try:
            with self.suspend():
                result = subprocess.run(
                    ["sudo", *args], capture_output=True, input=input_data, timeout=120, check=False
                )
            return result.returncode, result.stdout, result.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, b"", str(exc).encode()

    def request_sudo_command(
        self,
        path: Path,
        action: str,
        args: list[str],
        on_success=None,
        input_data: bytes | None = None,
    ) -> None:
        self.request_sudo(
            path,
            action,
            lambda: self.finish_sudo_command(path, action, args, on_success, input_data),
        )

    def finish_sudo_command(
        self,
        path: Path,
        action: str,
        args: list[str],
        on_success: Callable[[], None] | None,
        input_data: bytes | None,
    ) -> None:
        code, _stdout, stderr = self.run_sudo(args, input_data)
        if code:
            self.notify(stderr.decode(errors="replace").strip() or f"Could not {action}.", title="sudo action failed", severity="error")
            return
        self.notify(f"Completed: {path}", title="sudo action")
        if on_success:
            on_success()

    def browse_privileged(self, path: Path) -> None:
        list_script = (
            "import json,os,sys; "
            "print(json.dumps([{'name':e.name,'directory':e.is_dir(follow_symlinks=True)} "
            "for e in os.scandir(sys.argv[1])]))"
        )
        code, stdout, stderr = self.run_sudo(["/usr/bin/python3", "-I", "-S", "-c", list_script, str(path)])
        if code:
            self.notify(stderr.decode(errors="replace").strip() or "Could not read this folder.", title="sudo browse failed", severity="error")
            return
        try:
            entries = json.loads(stdout.decode())
            self.directory_entries = [
                (path / entry["name"], bool(entry["directory"])) for entry in entries
            ]
        except (ValueError, KeyError, TypeError) as exc:
            self.notify(f"Could not read folder listing: {exc}", title="Browse failed", severity="error")
            return
        self.current_dir = path
        self.selected_path = path
        self.selected_is_directory = True
        self.current_file = None
        self.privileged_directory = path
        self.clear_file_search()
        self.query_one("#file_path", Input).value = str(path)
        self.query_one("#file_name", Static).update(f"Protected folder · {path}")
        self.query_one("#file_editor", TextArea).text = "Select a listed file to preview it; use the path field to navigate."
        self.query_one("#file_editor", TextArea).read_only = True
        self.query_one("#editor_mode", Static).update("PRIVILEGED VIEW · i / Ctrl+I edit · Ctrl+S save")
        self.show_file_entries(self.directory_entries)

    def show_file_entries(self, entries: list[tuple[Path, bool]]) -> None:
        results = self.query_one("#file_results", OptionList)
        results.clear_options()
        self.file_search_paths = [path for path, _ in entries[:100]]
        self.file_search_dirs = [is_dir for _, is_dir in entries[:100]]
        if not self.file_search_paths:
            results.add_option("This folder is empty")
        else:
            results.add_options([
                f"{directory_icon(path, is_dir)} {path.name}"
                for path, is_dir in entries[:100]
            ])
        results.add_class("visible")

    def open_privileged_file(self, path: Path) -> None:
        read_script = (
            "import os,stat,sys; p=sys.argv[1]; "
            "(sys.stderr.write('Not a regular file\\n'),sys.exit(4)) "
            "if not stat.S_ISREG(os.stat(p).st_mode) else None; "
            "data=open(p,'rb').read(256001); "
            "sys.stderr.write('File exceeds the 256 KB preview limit\\n') if len(data)>256000 "
            "else sys.stdout.buffer.write(data); sys.exit(3 if len(data)>256000 else 0)"
        )
        code, stdout, stderr = self.run_sudo(
            ["/usr/bin/python3", "-I", "-S", "-c", read_script, str(path)]
        )
        if code:
            self.notify(stderr.decode(errors="replace").strip() or "Could not read this file.", title="sudo read failed", severity="error")
            return
        self.current_file = path
        self.current_dir = path.parent
        self.selected_path = path
        self.selected_is_directory = False
        editor = self.query_one("#file_editor", TextArea)
        editor.text = stdout.decode(errors="replace")
        editor.read_only = True
        self.query_one("#file_path", Input).value = str(path.parent)
        self.query_one("#file_name", Static).update(f"Protected file · {path}")
        self.query_one("#editor_mode", Static).update("NORMAL · read only · i / Ctrl+I edit · Ctrl+S save")
        editor.focus()

    def load_logs(self) -> None:
        args = self.log_command_args(follow=False)
        output = run_command(args, timeout=20)
        self.clear_log_rows()
        for line in output.splitlines():
            self.add_log_record(self.decode_log_record(line))
        if self.log_entries:
            self.show_log_record(self.log_entries[-1])

    def log_command_args(self, follow: bool) -> list[str]:
        args = ["journalctl", "--user"]
        if follow:
            args.extend(["--follow", "--lines=200"])
        else:
            args.extend(["-n", "200"])
        args.extend(["--no-pager", "--output=json"])
        query = self.query_one("#log_filter", Input).value.strip()
        if query:
            args.extend(["--grep", query])
        unit = self.query_one("#log_unit_filter", Input).value.strip()
        if unit:
            args.append(f"--unit={unit}")
        priority = self.query_one("#log_priority", Select).value
        if priority != "all":
            args.append(f"--priority={priority}")
        return args

    def clear_log_rows(self) -> None:
        self.query_one("#log_table", DataTable).clear()
        self.log_entries.clear()
        self.query_one("#log_detail", Static).update("Waiting for matching log entries…")

    @staticmethod
    def decode_log_record(line: str) -> dict[str, object]:
        try:
            record = json.loads(line)
            return record if isinstance(record, dict) else {"MESSAGE": line}
        except (json.JSONDecodeError, TypeError):
            return {"MESSAGE": line}

    @staticmethod
    def log_value(value: object) -> str:
        if isinstance(value, list) and all(isinstance(item, int) and 0 <= item <= 255 for item in value):
            return bytes(value).decode(errors="replace")
        if value is None:
            return "—"
        if isinstance(value, (str, int, float)):
            return str(value)
        return json.dumps(value, ensure_ascii=False)

    def add_log_record(self, record: dict[str, object]) -> None:
        priorities = {
            "0": "Emergency", "1": "Alert", "2": "Critical", "3": "Error",
            "4": "Warning", "5": "Notice", "6": "Info", "7": "Debug",
        }
        timestamp = self.log_value(record.get("__REALTIME_TIMESTAMP"))
        try:
            time_label = datetime.fromtimestamp(int(timestamp) / 1_000_000).astimezone().strftime("%m-%d %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            time_label = self.log_value(record.get("__MONOTONIC_TIMESTAMP", "—"))
        raw_priority = self.log_value(record.get("PRIORITY", "?"))
        priority = priorities.get(raw_priority, raw_priority)
        unit = next((self.log_value(record[key]) for key in ("_SYSTEMD_UNIT", "_SYSTEMD_USER_UNIT", "SYSLOG_IDENTIFIER", "_COMM") if record.get(key)), "—")
        pid = self.log_value(record.get("_PID", "—"))
        message = self.log_value(record.get("MESSAGE", ""))
        self.log_entry_counter += 1
        row_key = f"journal-{self.log_entry_counter}"
        entry = dict(record)
        entry["_CHECKUP_ROW_KEY"] = row_key
        self.log_entries.append(entry)
        self.query_one("#log_table", DataTable).add_row(
            time_label, priority, unit, pid, message.replace("\n", " ")[:90], key=row_key
        )
        if len(self.log_entries) > 1000:
            oldest = self.log_entries.pop(0)
            self.query_one("#log_table", DataTable).remove_row(str(oldest["_CHECKUP_ROW_KEY"]))
        if len(self.log_entries) == 1:
            self.show_log_record(entry)

    def show_log_record(self, record: dict[str, object]) -> None:
        priorities = {
            "0": "Emergency", "1": "Alert", "2": "Critical", "3": "Error",
            "4": "Warning", "5": "Notice", "6": "Info", "7": "Debug",
        }
        timestamp = self.log_value(record.get("__REALTIME_TIMESTAMP"))
        try:
            timestamp = datetime.fromtimestamp(int(timestamp) / 1_000_000).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        except (ValueError, OSError, OverflowError):
            pass
        priority_code = self.log_value(record.get("PRIORITY", "?"))
        message = self.log_value(record.get("MESSAGE", ""))
        unit = next((self.log_value(record[key]) for key in ("_SYSTEMD_UNIT", "_SYSTEMD_USER_UNIT", "SYSLOG_IDENTIFIER", "_COMM") if record.get(key)), "—")
        detail = (
            f"MESSAGE\n{message}\n\n"
            f"Time · {timestamp}\nPriority · {priorities.get(priority_code, priority_code)}\n"
            f"Unit / source · {unit}\nPID · {self.log_value(record.get('_PID'))}\n"
            f"User ID · {self.log_value(record.get('_UID'))}\nHost · {self.log_value(record.get('_HOSTNAME'))}\n"
            f"Command · {self.log_value(record.get('_COMM'))}\nExecutable · {self.log_value(record.get('_EXE'))}\n"
            f"Transport · {self.log_value(record.get('_TRANSPORT'))}"
        )
        self.query_one("#log_detail", Static).update(detail)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "service_table":
            try:
                service = str(event.data_table.get_row_at(event.cursor_row)[0])
            except (IndexError, TypeError):
                return
            if service.endswith(".service"):
                self.selected_service = service
                self.show_service_details(service)
        elif event.data_table.id == "log_table":
            self.show_log_by_key(event.row_key)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "log_table":
            self.show_log_by_key(event.row_key)

    def show_log_by_key(self, row_key) -> None:
        key = str(row_key)
        for record in reversed(self.log_entries):
            if record.get("_CHECKUP_ROW_KEY") == key:
                self.show_log_record(record)
                return

    async def start_live_logs(self) -> None:
        async with self.journal_start_lock:
            if not self.live_logs:
                return
            await self.stop_live_logs()
            if not self.live_logs:
                return
            args = self.log_command_args(follow=True)
            self.clear_log_rows()
            self.query_one("#log_status", Static).update("Live journal · connecting…")
            self.query_one("#toggle_live", Button).label = "Pause live"
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            except OSError as exc:
                self.live_logs = False
                self.query_one("#toggle_live", Button).label = "Resume live"
                self.query_one("#log_status", Static).update(f"Live journal unavailable · {exc}")
                return
            if not self.live_logs:
                process.terminate()
                await process.wait()
                return
            self.journal_process = process
            self.query_one("#log_status", Static).update("Live journal · receiving entries")
            self.journal_reader_task = asyncio.create_task(self.read_live_logs(process))

    async def read_live_logs(self, process: asyncio.subprocess.Process) -> None:
        if process.stdout is None:
            return
        try:
            async for line in process.stdout:
                self.add_log_record(self.decode_log_record(line.decode(errors="replace").rstrip()))
        except (asyncio.CancelledError, OSError):
            pass
        finally:
            if process.returncode is None:
                try:
                    await process.wait()
                except asyncio.CancelledError:
                    pass
            if self.journal_process is process:
                self.journal_process = None
                self.journal_reader_task = None
                if self.live_logs:
                    self.live_logs = False
                    self.query_one("#toggle_live", Button).label = "Resume live"
                    self.query_one("#log_status", Static).update(
                        f"Live journal stopped · exit code {process.returncode}"
                    )

    async def stop_live_logs(self) -> None:
        process = self.journal_process
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        reader_task = self.journal_reader_task
        if reader_task and reader_task is not asyncio.current_task() and not reader_task.done():
            try:
                await reader_task
            except asyncio.CancelledError:
                pass
        self.journal_process = None
        self.journal_reader_task = None

    def refresh_processes(self) -> None:
        output = run_command([
            "ps", "-u", str(os.getuid()), "-o",
            "pid=,pcpu=,pmem=,stat=,comm=,args=", "--no-headers",
        ])
        self.processes = []
        for line in output.splitlines():
            fields = line.split(None, 5)
            if len(fields) >= 5:
                self.processes.append(tuple(fields + ([""] if len(fields) == 5 else [])))
        self.show_processes()

    def show_processes(self) -> None:
        table = self.query_one("#process_table", DataTable)
        table.clear()
        query = self.query_one("#process_filter", Input).value.casefold().strip()
        matches = [row for row in self.processes if query in " ".join(row).casefold()]
        for row in matches:
            table.add_row(*row, key=row[0])
        if not matches:
            table.add_row("—", "", "", "", "No matching processes", "", key="empty")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id in ("refresh_status",):
            self.refresh_status()
        elif button_id == "service_refresh":
            self.refresh_services()
        elif button_id in ("start", "stop", "restart"):
            table = self.query_one("#service_table", DataTable)
            row = table.cursor_row
            if row is None or not table.row_count:
                return
            service = str(table.get_row_at(row)[0])
            if not service.endswith(".service"):
                return
            action = button_id
            self.push_screen(
                ConfirmAction(f"{action.title()} {service} in your user session?"),
                callback=lambda confirmed: self.finish_service_action(confirmed, action, service),
            )
        elif button_id == "toggle_live":
            if self.live_logs:
                self.live_logs = False
                asyncio.create_task(self.stop_live_logs())
                event.button.label = "Resume live"
                self.query_one("#log_status", Static).update("Live journal paused")
            else:
                asyncio.create_task(self.start_live_logs())
        elif button_id == "process_refresh":
            self.refresh_processes()
        elif button_id in ("new_file", "new_folder"):
            self.push_screen(
                NamePrompt("Create a new file" if button_id == "new_file" else "Create a new folder", "Name"),
                callback=lambda name: self.create_path(name, is_dir=button_id == "new_folder") if name else None,
            )
        elif button_id in ("copy_file", "move_file"):
            if not self.selected_path:
                self.notify("Select a file or folder in the tree first.", title="Nothing selected")
                return
            self.clipboard_path = self.selected_path
            self.clipboard_is_directory = self.selected_is_directory
            self.clipboard_move = button_id == "move_file"
            verb = "Ready to move" if self.clipboard_move else "Copied"
            self.notify(f"{verb}: {self.clipboard_path.name}. Choose a destination folder and press Paste.", title="File operation")
        elif button_id == "paste_file":
            self.paste_path()
        elif button_id == "remove_file":
            self.remove_selected()

    def finish_service_action(self, confirmed: bool | None, action: str, service: str) -> None:
        if not confirmed:
            return
        result = run_command(["systemctl", "--user", action, service], timeout=20)
        self.notify(result[:200], title=f"{action.title()} service")
        self.refresh_services()

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.open_file(event.path)

    def open_file(self, path: Path) -> None:
        if path.parent != self.current_dir:
            self.open_directory(path.parent)
        self.selected_path = path
        self.selected_is_directory = False
        editor = self.query_one("#file_editor", TextArea)
        try:
            mode = path.stat().st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("Only regular files can be previewed.")
            if path.stat().st_size > 256_000:
                raise ValueError("Preview and editing are limited to files under 256 KB.")
            else:
                contents = path.read_text()
            self.current_file = path
            editor.text = contents
            editor.read_only = True
            self.query_one("#file_name", Static).update(str(path))
            self.query_one("#editor_mode", Static).update("NORMAL · read only · i / Ctrl+I edit · Ctrl+S save")
            editor.focus()
        except (OSError, UnicodeError, ValueError) as exc:
            self.current_file = None
            editor.text = f"Cannot open {path}: {exc}"
            editor.read_only = True
            self.query_one("#file_name", Static).update(str(path))
            self.query_one("#editor_mode", Static).update("NORMAL · read only")
            if isinstance(exc, PermissionError):
                self.request_sudo(path, "read this file", lambda: self.open_privileged_file(path))

    def on_directory_tree_directory_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        self.open_directory(event.path)

    def open_directory(self, path: Path) -> None:
        self.selected_path = path
        self.selected_is_directory = True
        self.current_dir = path
        self.current_file = None
        self.privileged_directory = None
        self.clear_file_search()
        self.query_one("#file_name", Static).update(f"Folder: {path}")
        self.query_one("#file_editor", TextArea).text = "Select a file to view or edit it."
        self.query_one("#file_editor", TextArea).read_only = True
        self.query_one("#editor_mode", Static).update("NORMAL · read only")
        self.query_one("#file_path", Input).value = str(path)
        try:
            self.directory_entries = [(child, child.is_dir()) for child in path.iterdir()]
            self.show_file_entries(self.directory_entries)
        except PermissionError:
            self.request_sudo(path, "list this folder", lambda: self.browse_privileged(path))
        except OSError as exc:
            self.notify(str(exc), title="Cannot read folder", severity="error")

    def remove_selected(self) -> None:
        path = self.selected_path
        if not path:
            self.notify("Select a file or folder in the tree first.", title="Nothing selected")
            return
        normalized = Path(os.path.abspath(path))
        if normalized == Path(os.path.abspath(Path.home())):
            self.notify("The file manager root cannot be removed.", title="Protected folder", severity="error")
            return
        if normalized == Path("/"):
            self.notify("The filesystem root cannot be removed.", title="Protected folder", severity="error")
            return
        if self.is_virtual_system_path(path):
            self.notify("Changes in /proc, /sys, /dev, and /run are disabled.", title="Protected system path", severity="error")
            return
        self.push_screen(
            ConfirmAction(f"Permanently remove {path.name}? This cannot be undone."),
            callback=lambda confirmed: self.finish_remove(confirmed, path),
        )

    def finish_remove(self, confirmed: bool | None, path: Path) -> None:
        if not confirmed:
            return
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            self.notify(f"Removed {path.name}", title="File removed")
            self.selected_path = None
            self.current_file = None
            self.refresh_after_file_change()
        except OSError as exc:
            if isinstance(exc, PermissionError):
                if self.selected_is_directory:
                    self.notify("Protected folders cannot be removed recursively here. Remove a specific file instead.", title="Folder removal blocked", severity="error")
                    return
                self.request_sudo_command(path, "remove this file", ["rm", "--", str(path)], lambda: self.finish_remove_success(path))
            else:
                self.notify(str(exc), title="Could not remove", severity="error")

    def finish_remove_success(self, path: Path) -> None:
        self.notify(f"Removed {path.name}", title="File removed")
        self.selected_path = None
        self.current_file = None
        self.refresh_after_file_change()

    def create_path(self, name: str, is_dir: bool) -> None:
        candidate = Path(name)
        if candidate.name != name or name in (".", ".."):
            self.notify("Enter a name, not a path.", title="Invalid name", severity="error")
            return
        target = self.current_dir / name
        if self.is_virtual_system_path(target):
            self.notify("Creating files in /proc, /sys, /dev, and /run is disabled.", title="Protected system path", severity="error")
            return
        try:
            target.mkdir() if is_dir else target.touch(exist_ok=False)
            self.notify(f"Created {target.name}", title="Created")
            self.selected_path = target
            self.selected_is_directory = is_dir
            self.current_dir = target.parent
            self.current_file = None
            self.refresh_after_file_change()
        except FileExistsError:
            self.notify(f"{target.name} already exists.", title="Already exists", severity="error")
        except PermissionError:
            if is_dir:
                command = ["mkdir", "--", str(target)]
            else:
                create_script = "import os,sys; fd=os.open(sys.argv[1],os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o666); os.close(fd)"
                command = ["/usr/bin/python3", "-I", "-S", "-c", create_script, str(target)]
            self.request_sudo_command(target, "create this item", command, lambda: self.finish_create_success(target, is_dir))
        except OSError as exc:
            self.notify(str(exc), title="Could not create", severity="error")

    def finish_create_success(self, target: Path, is_dir: bool) -> None:
        self.notify(f"Created {target.name}", title="Created")
        self.selected_path = target
        self.selected_is_directory = is_dir
        self.current_file = None
        self.refresh_after_file_change()

    def paste_path(self) -> None:
        source = self.clipboard_path
        if source is None:
            self.notify("Use Copy or Move on a selected item first.", title="Clipboard is empty")
            return
        destination = self.current_dir / source.name
        if self.is_virtual_system_path(destination) or self.is_virtual_system_path(source):
            self.notify("Copying or moving files in /proc, /sys, /dev, and /run is disabled.", title="Protected system path", severity="error")
            return
        source_absolute = Path(os.path.abspath(source))
        destination_absolute = Path(os.path.abspath(destination))
        source_is_dir = self.clipboard_is_directory
        if source_absolute == destination_absolute:
            self.notify("Choose a different destination folder first.", title="Same location")
            return
        if source_is_dir and source_absolute in destination_absolute.parents:
            self.notify("A folder cannot be moved or copied into itself.", title="Invalid destination", severity="error")
            return
        if self.privileged_directory == self.current_dir:
            destination_exists = any(entry_path.name == destination.name for entry_path, _ in self.directory_entries)
        else:
            destination_exists = destination.exists()
        if destination_exists:
            self.notify(f"{destination.name} already exists there; nothing was overwritten.", title="Destination exists", severity="error")
            return
        try:
            if self.clipboard_move:
                shutil.move(str(source), str(destination))
                self.clipboard_path = None
                self.clipboard_is_directory = False
                self.clipboard_move = False
            elif source_is_dir and not source.is_symlink():
                shutil.copytree(source, destination)
            else:
                shutil.copy2(source, destination)
            self.notify(f"Placed {destination.name} in {destination.parent}", title="Paste complete")
            self.selected_path = destination
            self.selected_is_directory = source_is_dir
            self.current_file = None
            if self.clipboard_move:
                self.clipboard_path = None
                self.clipboard_is_directory = False
                self.clipboard_move = False
            self.refresh_after_file_change()
        except OSError as exc:
            if isinstance(exc, PermissionError):
                command = ["mv", "--no-clobber", "--", str(source), str(destination)] if self.clipboard_move else ["cp", "-a", "--no-clobber", "--", str(source), str(destination)]
                is_move = self.clipboard_move
                self.request_sudo_command(
                    destination,
                    "copy or move this item",
                    command,
                    lambda: self.finish_paste_success(destination, source, is_move, source_is_dir),
                )
            else:
                self.notify(str(exc), title="Could not paste", severity="error")

    def finish_paste_success(self, destination: Path, source: Path, is_move: bool, source_is_dir: bool) -> None:
        self.notify(f"Placed {destination.name} in {destination.parent}", title="Paste complete")
        self.selected_path = destination
        self.selected_is_directory = source_is_dir
        self.current_file = None
        if is_move:
            self.clipboard_path = None
            self.clipboard_is_directory = False
            self.clipboard_move = False
        self.refresh_after_file_change()

    def refresh_after_file_change(self) -> None:
        if self.privileged_directory == self.current_dir:
            self.browse_privileged(self.current_dir)
        else:
            self.reload_file_tree()

    @staticmethod
    def is_virtual_system_path(path: Path) -> bool:
        """Avoid changing live kernel/device/runtime pseudo-filesystems."""
        absolute = Path(os.path.abspath(path))
        protected = (Path("/proc"), Path("/sys"), Path("/dev"), Path("/run"))
        return any(root == absolute or root in absolute.parents for root in protected)

    def reload_file_tree(self) -> None:
        tree = self.query_one("#file_tree", DirectoryTree)
        try:
            tree.reload()
        except (AttributeError, TypeError):
            pass
        self.open_directory(self.current_dir)

    def on_key(self, event) -> None:
        editor = self.query_one("#file_editor", TextArea)
        if self.focused is not editor:
            return
        if event.key in ("i", "ctrl+i") and editor.read_only and self.current_file:
            editor.read_only = False
            self.query_one("#editor_mode", Static).update("INSERT · Esc returns to normal mode · Ctrl+S saves")
            event.prevent_default()
            event.stop()
        elif event.key == "escape" and not editor.read_only:
            editor.read_only = True
            self.query_one("#editor_mode", Static).update("NORMAL · read only · i / Ctrl+I edit · Ctrl+S save")
            event.prevent_default()
            event.stop()
        elif event.key == "ctrl+s" and not editor.read_only:
            self.save_file()
            event.prevent_default()
            event.stop()

    def save_file(self) -> None:
        if not self.current_file:
            return
        if self.is_virtual_system_path(self.current_file):
            self.notify("Editing files in /proc, /sys, /dev, and /run is disabled.", title="Protected system path", severity="error")
            return
        try:
            self.current_file.write_text(self.query_one("#file_editor", TextArea).text)
            self.notify(f"Saved {self.current_file}", title="File saved")
        except OSError as exc:
            if isinstance(exc, PermissionError):
                content = self.query_one("#file_editor", TextArea).text.encode()
                self.request_sudo_command(
                    self.current_file,
                    "save changes to this file",
                    ["tee", "--", str(self.current_file)],
                    input_data=content,
                )
            else:
                self.notify(str(exc), title="Could not save", severity="error")

    def action_refresh(self) -> None:
        self.refresh_status()
        self.refresh_services()
        self.refresh_processes()


if __name__ == "__main__":
    CheckUp().run()
