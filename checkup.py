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
from textual.events import Click
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Offset
from textual.screen import ModalScreen, Screen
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


class OverviewCard(Vertical, can_focus=True):
    """Focusable Overview card so it can open its full-screen detail view."""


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


class OverviewFocusScreen(Screen):
    """A navigable, animated detail view for an Overview card."""

    BINDINGS = [
        ("left", "previous_panel", "Previous panel"),
        ("right", "next_panel", "Next panel"),
        ("escape", "close_focus", "Back to overview"),
    ]

    PANEL_ORDER = (
        "cpu_card", "gpu_card", "memory_card", "storage_card",
        "system_card", "network_card", "partitions_card", "usb_card",
        "bluetooth_card", "temperature_card", "battery_card", "uptime_card",
    )

    def __init__(self, owner: CheckUp, panel_id: str) -> None:
        super().__init__()
        self.owner = owner
        self.panel_id = panel_id
        self.transitioning = False

    def compose(self) -> ComposeResult:
        with Vertical(id="focus_content"):
            yield Static("", id="focus_title", classes="card_title")
            yield ProgressBar(total=100, show_eta=False, id="focus_bar")
            yield Static("", id="focus_body", markup=False)
            with Horizontal(id="focus_controls"):
                yield Button("← Previous", id="focus_previous")
                yield Button("Next →", id="focus_next")
                yield Button("Back to Overview · Esc", id="focus_close", variant="primary")

    def on_mount(self) -> None:
        self.refresh_panel()
        self.set_interval(5, self.refresh_panel)
        content = self.query_one("#focus_content")
        content.styles.offset = (max(8, self.size.width), 0)
        content.animate("offset", Offset(0, 0), duration=0.24, easing="out_cubic")

    def refresh_panel(self) -> None:
        title, body, progress = self.owner.overview_panel_data(self.panel_id)
        if self.panel_id in {"cpu_card", "gpu_card", "battery_card", "uptime_card"}:
            title += "  ·  LIVE DETAILS"
        self.query_one("#focus_title", Static).update(title)
        self.query_one("#focus_body", Static).update(body)
        bar = self.query_one("#focus_bar", ProgressBar)
        if progress is None:
            bar.display = False
        else:
            bar.display = True
            bar.update(total=100, progress=progress)

    def move_panel(self, direction: int) -> None:
        if self.transitioning:
            return
        self.transitioning = True
        outgoing_offset = -8 if direction > 0 else 8
        self.query_one("#focus_content").animate(
            "offset",
            Offset(outgoing_offset, 0),
            duration=0.14,
            easing="in_cubic",
            on_complete=lambda: self._finish_panel_move(direction, outgoing_offset),
        )

    def _finish_panel_move(self, direction: int, outgoing_offset: int) -> None:
        current = self.PANEL_ORDER.index(self.panel_id)
        self.panel_id = self.PANEL_ORDER[(current + direction) % len(self.PANEL_ORDER)]
        self.refresh_panel()
        content = self.query_one("#focus_content")
        content.styles.offset = Offset(-outgoing_offset, 0)
        content.animate(
            "offset", Offset(0, 0), duration=0.2, easing="out_cubic",
            on_complete=lambda: setattr(self, "transitioning", False),
        )

    def action_previous_panel(self) -> None:
        self.move_panel(-1)

    def action_next_panel(self) -> None:
        self.move_panel(1)

    def action_close_focus(self) -> None:
        content = self.query_one("#focus_content")
        content.animate(
            "offset", Offset(0, self.size.height), duration=0.18, easing="in_cubic",
            on_complete=self.app.pop_screen,
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "focus_previous":
            self.action_previous_panel()
        elif event.button.id == "focus_next":
            self.action_next_panel()
        elif event.button.id == "focus_close":
            self.action_close_focus()


class CheckUp(App):
    VERSION = "1.0.2"
    TITLE = "CheckUp"
    SUB_TITLE = f"System dashboard · v{VERSION}"
    CSS = """
    Screen {
        background: #050505;
        color: #e6e6e6;
        scrollbar-color: #b89432;
        scrollbar-color-hover: #d4af37;
        scrollbar-color-active: #ffe08a;
        scrollbar-background: #17130a;
        scrollbar-background-hover: #241d0d;
        scrollbar-background-active: #30250d;
    }
    Header { background: #050505; color: #f2f2f2; }
    Footer { background: #050505; }
    TabbedContent, TabPane, Vertical, Horizontal, VerticalScroll, Static,
    TextArea, DataTable, RichLog, DirectoryTree, OptionList, ProgressBar {
        background: #050505;
    }
    #welcome { height: 2; padding: 0 1; color: #b7a36b; background: #050505; }
    TabbedContent { background: #050505; }
    TabPane { padding: 1 2; }
    .row { height: auto; margin-bottom: 1; }
    .grow { width: 1fr; }
    #overview_scroll { height: 1fr; }
    .overview_row { height: auto; margin-bottom: 1; }
    .overview_separator { width: 1fr; height: 1; margin: 0 1 1 1; border-top: solid #b89432; }
    .overview_card:focus { border: round #d4af37; }
    .metric_card { width: 1fr; height: auto; min-height: 9; margin: 0 1; padding: 1; border: none; background: transparent; }
    .info_card { width: 1fr; height: auto; min-height: 7; margin: 0 1; padding: 1; border: none; background: transparent; }
    .framed_card { border: round #8e7026; }
    .metric_card ProgressBar { margin-top: 1; }
    ProgressBar > .bar--bar { color: #d4af37; background: #28200e; }
    ProgressBar > .bar--complete { color: #ffe08a; background: #28200e; }
    .metric_detail { color: #9fb7d0; }
    .metric_caption { height: 1; color: #858585; }
    Input { border: tall #8e7026; background: #090909; }
    Input:focus { border: tall #d4af37; }
    Button { background: #050505; border: none; color: #e6e6e6; }
    Button:hover { background: #b89432 18%; color: #ffe08a; }
    Button:focus { border: tall #d4af37; }
    DataTable { height: 1fr; border: none; background: transparent; }
    RichLog { height: 1fr; border: none; background: transparent; }
    DirectoryTree { width: 1fr; border: none; background: transparent; }
    #file_panel { width: 2fr; height: 1fr; padding-left: 1; border-left: tall #8e7026; }
    #file_browser { width: 1fr; height: 1fr; padding-right: 1; border-right: tall #8e7026; }
    .file_panel_heading { height: 1; color: #a0a0a0; text-style: bold; }
    #file_results { height: 8; display: none; border: none; background: transparent; }
    #file_results.visible { display: block; }
    #file_name, #editor_mode { height: 2; padding: 0 1; color: #9fb7d0; }
    #file_toolbar { height: auto; }
    #file_toolbar Button { min-width: 10; margin-right: 1; }
    #file_editor { height: 1fr; border: none; background: transparent; }
    #service_list_panel { width: 1fr; height: 1fr; }
    #service_details_panel { width: 1fr; height: 1fr; padding-left: 1; border-left: tall #8e7026; }
    #service_table { height: 1fr; }
    #service_detail { height: auto; min-height: 7; padding: 1; }
    #service_logs { height: 1fr; }
    #service_logs_title { height: 1; color: #a0a0a0; text-style: bold; }
    #logs_split { height: 1fr; }
    #log_list_panel { width: 3fr; height: 1fr; }
    #log_details_panel { width: 2fr; height: 1fr; padding-left: 1; border-left: tall #8e7026; }
    #log_table { height: 1fr; }
    #log_detail { height: 1fr; overflow-y: auto; padding: 1; }
    #log_filter, #log_unit_filter { width: 1fr; }
    #log_priority { width: 22; }
    #dialog { width: 64; height: auto; padding: 1 2; border: tall #d4af37; background: #090909; }
    #dialog Horizontal { height: 3; align-horizontal: right; }
    #dialog Button { margin-left: 1; }
    #focus_content { width: 1fr; height: 1fr; margin: 2 4; padding: 2 3; border: round #8e7026; background: #090909; }
    #focus_title { height: auto; padding: 0 1 1 1; color: #ffe08a; text-style: bold; }
    #focus_body { height: 1fr; overflow-y: auto; padding: 1 2; color: #e6e6e6; }
    #focus_bar { margin: 1 1; }
    #focus_controls { height: 3; align-horizontal: center; }
    #focus_controls Button { margin: 0 1; border: tall #8e7026; }
    """
    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("q", "quit", "Quit"),
        ("enter", "open_focused_panel", "Open panel"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("A calm place to check your machine. Service controls affect your user session.", id="welcome")
        with TabbedContent(initial="overview", id="main_tabs"):
            with TabPane("Overview", id="overview"):
                with VerticalScroll(id="overview_scroll"):
                    yield Static("Live snapshot · Tab to focus a card · Enter or click for details", id="snapshot_title")
                    with Horizontal(classes="overview_row"):
                        with OverviewCard(id="cpu_card", classes="metric_card overview_card"):
                            yield Static("CPU", classes="card_title")
                            yield Static("Overall load across all CPU cores", classes="metric_caption")
                            yield ProgressBar(total=100, show_eta=False, id="cpu_bar")
                            yield Static("Reading processor…", id="cpu_detail", classes="metric_detail")
                        with OverviewCard(id="gpu_card", classes="metric_card overview_card"):
                            yield Static("GPU", classes="card_title")
                            yield Static("Graphics engine busy time", classes="metric_caption")
                            yield ProgressBar(total=100, show_eta=False, id="gpu_bar")
                            yield Static("Reading graphics…", id="gpu_detail", classes="metric_detail")
                    yield Static("", classes="overview_separator")
                    with Horizontal(classes="overview_row"):
                        with OverviewCard(id="memory_card", classes="metric_card overview_card"):
                            yield Static("Memory", classes="card_title")
                            yield ProgressBar(total=100, show_eta=False, id="memory_bar")
                            yield Static("Reading memory…", id="memory_detail", classes="metric_detail")
                        with OverviewCard(id="storage_card", classes="metric_card overview_card"):
                            yield Static("Home storage", classes="card_title")
                            yield ProgressBar(total=100, show_eta=False, id="storage_bar")
                            yield Static("Reading storage…", id="storage_detail", classes="metric_detail")
                    yield Static("", classes="overview_separator")
                    with Horizontal(classes="overview_row"):
                        with OverviewCard(id="system_card", classes="info_card framed_card overview_card"):
                            yield Static("Reading OS and firmware…", id="system_info", markup=False)
                        with OverviewCard(id="network_card", classes="info_card framed_card overview_card"):
                            yield Static("Reading network adapters…", id="network_info", markup=False)
                    yield Static("", classes="overview_separator")
                    with Horizontal(classes="overview_row"):
                        with OverviewCard(id="partitions_card", classes="info_card framed_card overview_card"):
                            yield Static("PARTITIONS", classes="card_title")
                            yield Static("Reading partitions…", id="partitions_info", markup=False)
                        with OverviewCard(id="usb_card", classes="info_card framed_card overview_card"):
                            yield Static("EXTERNAL USB", classes="card_title")
                            yield Static("Checking USB storage…", id="usb_info", markup=False)
                    yield Static("", classes="overview_separator")
                    with Horizontal(classes="overview_row"):
                        with OverviewCard(id="bluetooth_card", classes="info_card framed_card overview_card"):
                            yield Static("Reading Bluetooth status…", id="bluetooth_info", markup=False)
                        with OverviewCard(id="temperature_card", classes="info_card framed_card overview_card"):
                            yield Static("Temperatures", classes="card_title")
                            yield Static("Reading sensors…", id="temperature_info", markup=False)
                    yield Static("", classes="overview_separator")
                    with Horizontal(classes="overview_row"):
                        with OverviewCard(id="battery_card", classes="metric_card framed_card overview_card"):
                            yield Static("Battery · LIVE", classes="card_title")
                            yield Static("Charge level and state", classes="metric_caption")
                            yield ProgressBar(total=100, show_eta=False, id="battery_bar")
                            yield Static("Reading battery…", id="battery_detail", classes="metric_detail")
                        with OverviewCard(id="uptime_card", classes="metric_card framed_card overview_card"):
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
        self.overview_screen = self.screen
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
        self.cpu_core_usages: list[tuple[int, int]] = []
        self.partition_detail_text = "Partition details are loading."
        self.refresh_status()
        self.set_interval(5, self.refresh_metrics)
        self.set_interval(15, self.refresh_storage_devices)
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
    def read_cpu_counters() -> dict[str, tuple[int, int]] | None:
        try:
            counters = {}
            for line in Path("/proc/stat").read_text().splitlines():
                fields = line.split()
                if not fields or not re.fullmatch(r"cpu\d*", fields[0]):
                    if fields and fields[0].startswith("cpu"):
                        break
                    continue
                values = [int(value) for value in fields[1:]]
                idle = values[3] + (values[4] if len(values) > 4 else 0)
                counters[fields[0]] = (sum(values), idle)
            return counters or None
        except (OSError, ValueError, IndexError):
            return None

    @classmethod
    def cpu_usage_details(cls) -> tuple[int | None, list[tuple[int, int]]]:
        before = cls.read_cpu_counters()
        if before is None:
            return None, []
        time.sleep(0.08)
        after = cls.read_cpu_counters()
        if after is None:
            return None, []

        def calculate(name: str) -> int | None:
            if name not in before or name not in after:
                return None
            total = after[name][0] - before[name][0]
            idle = after[name][1] - before[name][1]
            return max(0, min(100, round(100 * (total - idle) / total))) if total > 0 else 0

        core_usages = [
            (int(name[3:]), usage)
            for name in after
            if name.startswith("cpu") and name != "cpu"
            if (usage := calculate(name)) is not None
        ]
        return calculate("cpu"), core_usages

    @classmethod
    def cpu_usage(cls) -> int | None:
        return cls.cpu_usage_details()[0]

    def refresh_metrics(self) -> None:
        cpu, self.cpu_core_usages = self.cpu_usage_details()
        if cpu is not None:
            self.query_one("#cpu_bar", ProgressBar).update(total=100, progress=cpu)
            self.query_one("#cpu_detail", Static).update(self.cpu_details(cpu))
        gpu = self.gpu_load()
        gpu_bar = self.query_one("#gpu_bar", ProgressBar)
        if gpu[1] is not None:
            gpu_bar.update(total=100, progress=gpu[1])
            gpu_text = f"{gpu[1]}% load · {gpu[0]}\n{self.gpu_memory_text()}"
        else:
            gpu_bar.update(total=100, progress=0)
            gpu_text = f"Load unavailable · {gpu[0]}\n{self.gpu_memory_text()}"
        self.query_one("#gpu_detail", Static).update(gpu_text)

        try:
            memory = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, value = line.split(":", 1)
                memory[key] = int(value.split()[0]) * 1024
            total = memory["MemTotal"]
            used = total - memory.get("MemAvailable", total)
            available = memory.get("MemAvailable", total - used)
            cached = memory.get("Cached", 0) + memory.get("SReclaimable", 0) - memory.get("Shmem", 0)
            swap_total = memory.get("SwapTotal", 0)
            swap_used = swap_total - memory.get("SwapFree", swap_total)
            percent = round(100 * used / total) if total else 0
            self.query_one("#memory_bar", ProgressBar).update(total=100, progress=percent)
            memory_text = (
                f"{percent}% used · {self.format_bytes(used)} / {self.format_bytes(total)}\n"
                f"{self.format_bytes(available)} available · {self.format_bytes(max(0, cached))} cache\n"
                f"Swap · {self.format_bytes(swap_used)} / {self.format_bytes(swap_total)}"
            )
            self.query_one("#memory_detail", Static).update(memory_text)
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            self.query_one("#memory_detail", Static).update("Memory usage unavailable")

        try:
            usage = shutil.disk_usage(Path.home())
            percent = round(100 * usage.used / usage.total) if usage.total else 0
            self.query_one("#storage_bar", ProgressBar).update(total=100, progress=percent)
            filesystem = run_command(["findmnt", "-T", str(Path.home()), "-n", "-o", "FSTYPE,SOURCE"])
            if filesystem.startswith("Could not run command:") or filesystem == "No output.":
                filesystem = "Filesystem details unavailable"
            self.query_one("#storage_detail", Static).update(
                f"{percent}% used · {self.format_bytes(usage.used)} / {self.format_bytes(usage.total)}\n"
                f"{self.format_bytes(usage.free)} available in {Path.home()}\n"
                f"{filesystem}"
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
        self.refresh_temperatures()

    def refresh_temperatures(self) -> None:
        temperatures = []
        for sensor in Path("/sys/class/hwmon").glob("hwmon*"):
            try:
                name = (sensor / "name").read_text().strip()
            except OSError:
                continue
            for temp_path in sorted(sensor.glob("temp*_input")):
                label_path = temp_path.with_name(temp_path.name.replace("_input", "_label"))
                try:
                    label = label_path.read_text().strip() if label_path.exists() else "sensor"
                    celsius = int(temp_path.read_text().strip()) / 1000
                    temperatures.append(f"{name} · {label} · {celsius:.0f}°C")
                except (OSError, ValueError):
                    continue
        self.query_one("#temperature_info", Static).update(
            "TEMPERATURES · LIVE\n" + ("\n".join(temperatures[:6]) or "No temperature sensors available")
        )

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
    def battery_full_details() -> str:
        supplies = Path("/sys/class/power_supply")
        try:
            batteries = [
                supply for supply in sorted(supplies.iterdir())
                if (supply / "type").is_file()
                and (supply / "type").read_text().strip().casefold() == "battery"
            ]
        except OSError:
            return "Battery hardware details are unavailable."
        if not batteries:
            return "No battery detected."

        def read_number(supply: Path, filename: str) -> int | None:
            try:
                return int((supply / filename).read_text().strip())
            except (OSError, ValueError):
                return None

        def read_text(supply: Path, filename: str) -> str | None:
            try:
                value = (supply / filename).read_text().strip()
                return value or None
            except OSError:
                return None

        def display_duration(hours: float) -> str:
            total_minutes = max(0, round(hours * 60))
            whole_hours, minutes = divmod(total_minutes, 60)
            return f"{whole_hours}h {minutes:02d}m"

        power_sources = []
        for source in sorted(supplies.iterdir()):
            source_type = read_text(source, "type")
            online = read_number(source, "online")
            if source_type and source_type.casefold() != "battery" and online is not None:
                power_sources.append(
                    f"Power source · {source.name} ({source_type}) · "
                    f"{'connected' if online else 'disconnected'}"
                )
        details: list[str] = []
        if power_sources:
            details.extend(["POWER SOURCE", *power_sources, ""])
        for index, battery in enumerate(batteries):
            if index:
                details.append("")
            details.extend([f"BATTERY · {battery.name.upper()}", "STATUS"])
            status = read_text(battery, "status")
            capacity = read_number(battery, "capacity")
            if status:
                details.append(f"Power state · {status}")
            if capacity is not None:
                details.append(f"Charge · {max(0, min(100, capacity))}%")

            manufacturer = read_text(battery, "manufacturer")
            model = read_text(battery, "model_name")
            technology = read_text(battery, "technology")
            serial = read_text(battery, "serial_number")
            details.extend(["", "BATTERY DETAILS"])
            for label, value in (
                ("Manufacturer", manufacturer),
                ("Model", model),
                ("Technology", technology),
                ("Serial number", serial),
            ):
                if value:
                    details.append(f"{label} · {value}")

            energy_now = read_number(battery, "energy_now")
            energy_full = read_number(battery, "energy_full")
            energy_design = read_number(battery, "energy_full_design")
            voltage_now = read_number(battery, "voltage_now")
            charge_now = read_number(battery, "charge_now")
            charge_full = read_number(battery, "charge_full")
            charge_design = read_number(battery, "charge_full_design")
            if energy_now is None and charge_now is not None and voltage_now:
                energy_now = charge_now * voltage_now // 1_000_000
            if energy_full is None and charge_full is not None and voltage_now:
                energy_full = charge_full * voltage_now // 1_000_000
            if energy_design is None and charge_design is not None and voltage_now:
                energy_design = charge_design * voltage_now // 1_000_000

            details.extend(["", "CAPACITY & HEALTH"])
            if charge_now is not None:
                details.append(f"Charge now · {charge_now / 1_000_000:.2f} Ah")
            if charge_full is not None:
                details.append(f"Full charge capacity · {charge_full / 1_000_000:.2f} Ah")
            if energy_now is not None:
                details.append(f"Energy remaining · {energy_now / 1_000_000:.2f} Wh")
            if energy_full is not None:
                details.append(f"Current full capacity · {energy_full / 1_000_000:.2f} Wh")
            if energy_design is not None and energy_design > 0:
                details.append(f"Design capacity · {energy_design / 1_000_000:.2f} Wh")
                if energy_full is not None:
                    health = round(100 * energy_full / energy_design)
                    details.append(f"Estimated battery health · {health}% of design capacity")
            cycle_count = read_number(battery, "cycle_count")
            if cycle_count is not None:
                details.append(f"Charge cycles · {cycle_count}")

            voltage = voltage_now
            current = read_number(battery, "current_now")
            power = read_number(battery, "power_now")
            if power is not None:
                power = abs(power)
            if power is None and voltage is not None and current is not None:
                power = voltage * abs(current) // 1_000_000
            battery_temp = read_number(battery, "temp")
            details.extend(["", "ELECTRICAL & TIME"])
            if voltage is not None:
                details.append(f"Voltage · {voltage / 1_000_000:.2f} V")
            if current is not None:
                details.append(f"Current · {current / 1_000_000:.2f} A")
            if power is not None:
                details.append(f"Power · {power / 1_000_000:.2f} W")
            if battery_temp is not None:
                details.append(f"Battery temperature · {battery_temp / 10:.1f}°C")
            if energy_now is not None and power is not None and power > 0:
                if status and status.casefold() == "charging" and energy_full is not None:
                    remaining_hours = max(0, energy_full - energy_now) / power
                    details.append(f"Estimated time to full · {display_duration(remaining_hours)}")
                elif status and status.casefold() == "discharging":
                    remaining_hours = energy_now / power
                    details.append(f"Estimated time remaining · {display_duration(remaining_hours)}")
        return "\n".join(details)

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
    def uptime_full_details() -> str:
        try:
            uptime_fields = Path("/proc/uptime").read_text().split()
            elapsed = float(uptime_fields[0])
        except (OSError, ValueError, IndexError):
            return "Uptime details are unavailable from /proc/uptime."

        total_seconds = int(elapsed)
        days, remainder = divmod(total_seconds, 86_400)
        hours, remainder = divmod(remainder, 3_600)
        minutes, seconds = divmod(remainder, 60)
        duration_parts = []
        if days:
            duration_parts.append(f"{days} day" + ("s" if days != 1 else ""))
        if hours or days:
            duration_parts.append(f"{hours} hour" + ("s" if hours != 1 else ""))
        duration_parts.append(f"{minutes} minute" + ("s" if minutes != 1 else ""))
        duration_parts.append(f"{seconds} second" + ("s" if seconds != 1 else ""))
        now = datetime.now().astimezone()
        booted = datetime.fromtimestamp(now.timestamp() - elapsed).astimezone()

        lines = [
            "SYSTEM RUNTIME",
            f"Uptime · {', '.join(duration_parts)}",
            f"Uptime seconds · {total_seconds:,}",
            "",
            "BOOT",
            f"Last boot · {booted.strftime('%A, %Y-%m-%d %H:%M:%S %Z')}",
            f"Current local time · {now.strftime('%Y-%m-%d %H:%M:%S %Z')}",
            "",
            "SYSTEM LOAD",
        ]
        try:
            load_averages = os.getloadavg()
            for period, average in zip(("1 minute", "5 minutes", "15 minutes"), load_averages):
                per_cpu = average / (os.cpu_count() or 1)
                lines.append(f"Load · {period} · {average:.2f} · {per_cpu:.2f} per logical CPU")
        except (OSError, AttributeError):
            lines.append("Load averages · unavailable")
        try:
            running, total_processes = Path("/proc/loadavg").read_text().split()[3].split("/", 1)
            lines.append(f"Tasks · {running} running / {total_processes} total")
        except (OSError, ValueError, IndexError):
            pass
        lines.append(f"Logical CPUs · {os.cpu_count() or 'unavailable'}")
        return "\n".join(lines)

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

    @classmethod
    def cpu_details(cls, usage: int) -> str:
        cores = os.cpu_count() or 1
        frequency = ""
        for path in (
            Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"),
            Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_cur_freq"),
        ):
            try:
                mhz = int(path.read_text().strip()) / 1000
                frequency = f" · {mhz:.0f} MHz"
                break
            except (OSError, ValueError):
                continue
        try:
            load = os.getloadavg()[0]
            load_text = f"1 min load · {load:.2f}"
        except (OSError, AttributeError):
            load_text = "Load average unavailable"
        return f"{usage}% total load · {cores} logical CPUs{frequency}\n{cls.cpu_model()}\n{load_text}"

    def cpu_full_details(self) -> str:
        records: list[dict[str, str]] = []
        try:
            for block in Path("/proc/cpuinfo").read_text().strip().split("\n\n"):
                record = {}
                for line in block.splitlines():
                    if ":" in line:
                        key, value = line.split(":", 1)
                        record[key.strip().casefold()] = value.strip()
                if record:
                    records.append(record)
        except OSError:
            pass

        models = next(
            (record.get("model name") or record.get("hardware") for record in records
             if record.get("model name") or record.get("hardware")),
            self.cpu_model(),
        )
        vendors = next((record.get("vendor_id") for record in records if record.get("vendor_id")), None)
        core_pairs = {
            (record.get("physical id"), record.get("core id"))
            for record in records
            if record.get("physical id") is not None and record.get("core id") is not None
        }
        logical_cores = os.cpu_count() or len(self.cpu_core_usages) or 1
        topology = f"{len(core_pairs)} physical · {logical_cores} logical cores" if core_pairs else f"{logical_cores} logical cores · physical count unavailable"

        frequency_path = Path("/sys/devices/system/cpu/cpu0/cpufreq")
        current_mhz = None
        max_mhz = None
        governor = None
        for filename in ("scaling_cur_freq", "cpuinfo_cur_freq"):
            try:
                current_mhz = int((frequency_path / filename).read_text().strip()) / 1000
                break
            except (OSError, ValueError):
                continue
        for filename in ("cpuinfo_max_freq", "scaling_max_freq"):
            try:
                max_mhz = int((frequency_path / filename).read_text().strip()) / 1000
                break
            except (OSError, ValueError):
                continue
        try:
            governor = (frequency_path / "scaling_governor").read_text().strip()
        except OSError:
            pass

        frequency_parts = []
        if current_mhz is not None:
            frequency_parts.append(f"core 0 · {current_mhz:.0f} MHz")
        if max_mhz is not None:
            frequency_parts.append(f"max · {max_mhz:.0f} MHz")
        if governor:
            frequency_parts.append(f"governor · {governor}")
        frequency_text = " · ".join(frequency_parts) or "Frequency details unavailable"

        cache = next((record.get("cache size") for record in records if record.get("cache size")), None)
        cache_text = f"Reported cache · {cache}" if cache else "Cache size unavailable"
        try:
            load_text = " · ".join(f"{value:.2f}" for value in os.getloadavg())
        except (OSError, AttributeError):
            load_text = "unavailable"

        core_lines = []
        for core, usage in sorted(self.cpu_core_usages):
            filled = round(usage / 10)
            bar = "#" * filled + "-" * (10 - filled)
            core_lines.append(f"CPU {core:02}  [{bar}]  {usage:>3}%")
        if not core_lines:
            core_lines.append("Per-core readings unavailable")

        details = [
            "PROCESSOR",
            f"Model · {models}",
            f"Architecture · {platform.machine()}",
        ]
        if vendors:
            details.append(f"Vendor · {vendors}")
        details.extend([
            f"Topology · {topology}",
            f"Frequency · {frequency_text}",
            cache_text,
            f"Load average (1 / 5 / 15 min) · {load_text}",
            "",
            "CORE UTILIZATION",
            *core_lines,
        ])
        return "\n".join(details)

    @staticmethod
    def style_hardware_details(content: str) -> Text:
        styled = Text()
        for line in content.splitlines():
            if not line:
                styled.append("\n")
            elif line.startswith("CPU ") and "[" in line and "]" in line:
                label, remainder = line.split("  [", 1)
                bar, ending = remainder.split("]", 1)
                filled, empty = bar.count("#"), bar.count("-")
                usage_match = re.search(r"(\d+)%", ending)
                usage = int(usage_match.group(1)) if usage_match else 0
                value_color = "#ffcf5c" if usage >= 75 else "#d4af37" if usage >= 40 else "#b8b8b8"
                styled.append(f"{label}  ", style="#e8c96a")
                styled.append("[", style="#77705b")
                styled.append("█" * filled, style=value_color)
                styled.append("·" * empty, style="#45413a")
                styled.append(f"]{ending}\n", style=value_color)
            elif line.startswith("PARTITION · "):
                styled.append(f"\n{line}\n", style="bold #f0c45a")
                styled.append(f"{'─' * min(len(line), 56)}\n", style="#594719")
            elif line.isupper():
                styled.append(f"{line}\n", style="bold #d4af37")
                styled.append(f"{'─' * len(line)}\n", style="#594719")
            elif " · " in line:
                label, value = line.split(" · ", 1)
                styled.append(f"{label:<25}", style="#aaa18a")
                styled.append(f"{value}\n", style="#eeeeea")
            else:
                styled.append(f"{line}\n", style="#eeeeea")
        return styled

    @staticmethod
    def gpu_memory_text() -> str:
        if shutil.which("nvidia-smi"):
            output = run_command([
                "nvidia-smi", "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ])
            if "," in output:
                used, total = output.splitlines()[0].split(",", 1)
                return f"VRAM · {used.strip()} / {total.strip()} MiB"
        for path in sorted(Path("/sys/class/drm").glob("card[0-9]*/device")):
            try:
                used = int((path / "mem_info_vram_used").read_text().strip())
                total = int((path / "mem_info_vram_total").read_text().strip())
                if total:
                    return f"VRAM · {CheckUp.format_bytes(used)} / {CheckUp.format_bytes(total)}"
            except (OSError, ValueError):
                continue
        return "Dedicated VRAM details unavailable"

    def gpu_full_details(self, summary: str) -> str:
        lines = ["GPU STATUS", summary.splitlines()[0] if summary else "GPU load unavailable"]
        if len(summary.splitlines()) > 1:
            lines.append(summary.splitlines()[1])

        devices = sorted(Path("/sys/class/drm").glob("card[0-9]*/device"))
        device = next(
            (candidate for candidate in devices if (candidate / "gpu_busy_percent").exists()),
            devices[0] if devices else None,
        )
        temperature_line = None
        if device is not None:
            try:
                vendor_id = (device / "vendor").read_text().strip().casefold()
            except OSError:
                vendor_id = ""
            vendor_names = {
                "0x10de": "NVIDIA",
                "0x1002": "AMD",
                "0x8086": "Intel",
            }
            vendor = vendor_names.get(vendor_id, vendor_id or "Unknown")
            pci_address = device.resolve().name
            driver_path = device / "driver"
            driver = driver_path.resolve().name if driver_path.exists() else "unavailable"
            lines.extend(["", "DEVICE", 
                f"Vendor · {vendor}",
                f"PCI device · {pci_address}",
                f"Kernel driver · {driver}",
            ])

            for sensor in sorted(device.glob("hwmon/hwmon*")):
                try:
                    sensor_name = (sensor / "name").read_text().strip()
                except OSError:
                    sensor_name = vendor
                for temp_path in sorted(sensor.glob("temp*_input")):
                    label_path = temp_path.with_name(temp_path.name.replace("_input", "_label"))
                    try:
                        label = label_path.read_text().strip() if label_path.exists() else sensor_name
                        temperature = int(temp_path.read_text().strip()) / 1000
                        temperature_line = f"Temperature · {label} · {temperature:.0f}°C"
                        break
                    except (OSError, ValueError):
                        continue

        thermal_power_lines = []
        if temperature_line:
            thermal_power_lines.append(temperature_line)
        if shutil.which("nvidia-smi"):
            output = run_command([
                "nvidia-smi",
                "--query-gpu=driver_version,temperature.gpu,power.draw,power.limit,pstate",
                "--format=csv,noheader,nounits",
            ])
            if output and "," in output and not output.startswith("Could not run command:"):
                values = [value.strip() for value in output.splitlines()[0].split(",")]
                if len(values) >= 5:
                    if values[0] not in ("[Not Supported]", "N/A"):
                        thermal_power_lines.append(f"Driver version · {values[0]}")
                    if values[1] not in ("[Not Supported]", "N/A"):
                        if temperature_line is None:
                            thermal_power_lines.append(f"Temperature · {values[1]}°C")
                    if values[2] not in ("[Not Supported]", "N/A"):
                        power = f"Power · {values[2]} W"
                        if values[3] not in ("[Not Supported]", "N/A"):
                            power += f" / {values[3]} W limit"
                        thermal_power_lines.append(power)
                    if values[4] not in ("[Not Supported]", "N/A"):
                        thermal_power_lines.append(f"Performance state · {values[4]}")

        if not any(line.startswith("Temperature ·") for line in thermal_power_lines):
            thermal_power_lines.append("Temperature · unavailable from the current driver")
        lines.extend(["", "THERMALS & POWER", *thermal_power_lines])
        return "\n".join(lines)

    def memory_full_details(self) -> str:
        memory: dict[str, int] = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, value = line.split(":", 1)
                memory[key] = int(value.split()[0]) * 1024
        except (OSError, ValueError, IndexError):
            return "Memory details are unavailable from /proc/meminfo."

        total = memory.get("MemTotal", 0)
        available = memory.get(
            "MemAvailable",
            memory.get("MemFree", 0) + memory.get("Buffers", 0) + memory.get("Cached", 0),
        )
        used = max(0, total - available)
        percent = round(100 * used / total) if total else 0
        swap_total = memory.get("SwapTotal", 0)
        swap_free = memory.get("SwapFree", swap_total)
        swap_used = max(0, swap_total - swap_free)
        lines = [
            "PHYSICAL MEMORY",
            f"RAM · {percent}% used · {self.format_bytes(used)} / {self.format_bytes(total)}",
            f"Available · {self.format_bytes(available)}",
            f"Free · {self.format_bytes(memory.get('MemFree', 0))}",
            f"Buffers · {self.format_bytes(memory.get('Buffers', 0))}",
            f"Cached · {self.format_bytes(memory.get('Cached', 0))}",
            f"Reclaimable kernel memory · {self.format_bytes(memory.get('SReclaimable', 0))}",
            f"Shared memory · {self.format_bytes(memory.get('Shmem', 0))}",
            "",
            "SWAP",
            f"Swap · {self.format_bytes(swap_used)} used / {self.format_bytes(swap_total)} total",
            "",
            "MEMORY ACTIVITY",
        ]
        for key, label in (("Active", "Active"), ("Inactive", "Inactive"), ("Dirty", "Dirty"), ("Writeback", "Writeback")):
            if key in memory:
                lines.append(f"{label} · {self.format_bytes(memory[key])}")
        return "\n".join(lines)

    def storage_full_details(self) -> str:
        home = Path.home()
        try:
            usage = shutil.disk_usage(home)
            percent = round(100 * usage.used / usage.total) if usage.total else 0
            lines = [
                "HOME VOLUME",
                f"Home · {home}",
                f"Usage · {percent}% · {self.format_bytes(usage.used)} used",
                f"Capacity · {self.format_bytes(usage.total)}",
                f"Available to this user · {self.format_bytes(usage.free)}",
            ]
        except OSError as exc:
            return f"Home storage details unavailable · {exc}"

        try:
            stats = os.statvfs(home)
            inode_total = stats.f_files
            inode_free = stats.f_favail
            if inode_total:
                inode_used = max(0, inode_total - inode_free)
                inode_percent = round(100 * inode_used / inode_total)
                lines.extend([
                    "",
                    "INODE USAGE",
                    f"Inodes · {inode_percent}% · {inode_used:,} used / {inode_total:,}",
                ])
        except OSError:
            lines.extend(["", "INODE USAGE", "Inodes · unavailable"])

        mount_info = run_command([
            "findmnt", "--target", str(home), "--noheadings", "--output",
            "TARGET,SOURCE,FSTYPE,OPTIONS",
        ])
        if mount_info not in ("No output.",) and not mount_info.startswith("Could not run command:"):
            fields = mount_info.split()
            if len(fields) >= 3:
                lines.extend([
                    "",
                    "FILESYSTEM",
                    f"Mount point · {fields[0]}",
                    f"Device / source · {fields[1]}",
                    f"Filesystem · {fields[2]}",
                ])
                if len(fields) >= 4:
                    lines.append(f"Mount options · {fields[3]}")
        return "\n".join(lines)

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
        bios_fields = []
        try:
            bios_vendor = Path("/sys/class/dmi/id/bios_vendor").read_text().strip()
            bios_version = Path("/sys/class/dmi/id/bios_version").read_text().strip()
            bios_date = Path("/sys/class/dmi/id/bios_date").read_text().strip()
            if bios_vendor:
                bios_fields.append(f"Vendor · {bios_vendor}")
            if bios_version:
                bios_fields.append(f"Version · {bios_version}")
            if bios_date:
                bios_fields.append(f"Release date · {bios_date}")
        except OSError:
            pass
        self.query_one("#system_info", Static).update(
            "SYSTEM & FIRMWARE\n"
            f"OPERATING SYSTEM\nOS · {os_name}\nKernel · {platform.release()} ({platform.machine()})\n"
            "\nFIRMWARE\n"
            + ("\n".join(bios_fields) if bios_fields else "BIOS/UEFI · details unavailable")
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
            try:
                mac_address = (interface / "address").read_text().strip()
            except OSError:
                mac_address = "unavailable"
            try:
                speed = (interface / "speed").read_text().strip()
                speed_text = f"{speed} Mb/s" if int(speed) > 0 else "unavailable"
            except (OSError, ValueError):
                speed_text = "unavailable"
            adapters.append(
                "\n".join([
                    f"Adapter · {interface.name}",
                    f"Model · {card_name}",
                    f"Link state · {state}",
                    f"Link speed · {speed_text}",
                    f"Driver · {driver}",
                    f"Firmware · {firmware.removeprefix('firmware ')}",
                    f"MAC address · {mac_address}",
                    f"PCI address · {device.name}",
                ])
            )
        self.query_one("#network_info", Static).update(
            "NETWORK ADAPTERS\nADAPTER DETAILS\n"
            + ("\n\n".join(adapters) if adapters else "No physical network adapters found")
        )
        self.refresh_storage_devices()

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

    def refresh_storage_devices(self) -> None:
        base_columns = "NAME,SIZE,FSTYPE,MOUNTPOINTS,LABEL,TYPE,RM,TRAN"
        detailed_columns = (
            "NAME,PATH,MAJ:MIN,SIZE,TYPE,FSTYPE,FSVER,LABEL,UUID,PARTUUID,"
            "PARTTYPE,PARTLABEL,MOUNTPOINTS,PKNAME,RO,RM,TRAN,MODEL,SERIAL,WWN,PTTYPE"
        )
        try:
            result = subprocess.run(
                ["lsblk", "--json", "--bytes", "--output", detailed_columns],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if result.returncode:
                result = subprocess.run(
                    ["lsblk", "--json", "--bytes", "--output", base_columns],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    check=False,
                )
            if result.returncode:
                raise OSError(result.stderr.strip() or "lsblk failed")
            devices = json.loads(result.stdout).get("blockdevices", [])
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            message = f"Storage details unavailable · {exc}"
            self.partition_detail_text = message
            self.query_one("#partitions_info", Static).update(message)
            self.query_one("#usb_info", Static).update(message)
            return

        partitions: list[str] = []
        detailed_partitions: list[str] = []
        usb_devices: list[str] = []

        def visit(device: dict[str, object], parent_disk: dict[str, str] | None = None) -> None:
            name = str(device.get("name") or "unknown")
            kind = str(device.get("type") or "")
            size = int(device.get("size") or 0)
            filesystem = str(device.get("fstype") or "unknown filesystem")
            label = str(device.get("label") or "")
            transport = str(device.get("tran") or "").casefold()
            disk_info = parent_disk
            if kind == "disk":
                disk_info = {
                    key: str(device.get(key) or "")
                    for key in ("name", "model", "serial", "wwn", "tran", "pttype")
                }
            mountpoints = device.get("mountpoints") or []
            if isinstance(mountpoints, str):
                mountpoints = [mountpoints]
            mounts = ", ".join(str(path) for path in mountpoints if path) or "not mounted"

            if kind == "part":
                label_text = f" · {label}" if label else ""
                partitions.append(
                    f"/dev/{name} · {CheckUp.format_bytes(size)} · {filesystem}{label_text}\n  {mounts}"
                )
                parent = disk_info or {}
                detail_lines = [
                    f"PARTITION · /dev/{device.get('path') or name}",
                    "DEVICE",
                    f"Size · {CheckUp.format_bytes(size)} ({size:,} bytes)",
                    f"Major / minor · {device.get('maj:min') or 'unavailable'}",
                    f"Parent disk · /dev/{device.get('pkname') or parent.get('name') or 'unavailable'}",
                ]
                for field, title in (("model", "Disk model"), ("serial", "Disk serial"), ("wwn", "World wide name")):
                    if parent.get(field):
                        detail_lines.append(f"{title} · {parent[field].strip()}")
                detail_lines.extend([
                    f"Transport · {device.get('tran') or parent.get('tran') or 'unknown'}",
                    f"Partition table · {parent.get('pttype') or 'unavailable'}",
                    "",
                    "FILESYSTEM & IDENTIFIERS",
                    f"Filesystem · {filesystem}",
                    f"Filesystem version · {device.get('fsver') or 'unavailable'}",
                    f"Label · {label or 'none'}",
                    f"UUID · {device.get('uuid') or 'unavailable'}",
                    f"Partition UUID · {device.get('partuuid') or 'unavailable'}",
                    f"Partition type · {device.get('parttype') or 'unavailable'}",
                    f"Partition label · {device.get('partlabel') or 'none'}",
                    "",
                    "MOUNT & FLAGS",
                    f"Mount point · {mounts}",
                    f"Read only · {'yes' if str(device.get('ro', '0')).casefold() in ('1', 'true') else 'no'}",
                    f"Removable · {'yes' if str(device.get('rm', '0')).casefold() in ('1', 'true') else 'no'}",
                ])
                for mountpoint in mountpoints:
                    if not mountpoint:
                        continue
                    try:
                        mounted_usage = shutil.disk_usage(str(mountpoint))
                        used_percent = round(100 * mounted_usage.used / mounted_usage.total) if mounted_usage.total else 0
                        detail_lines.append(
                            f"Usage at {mountpoint} · {used_percent}% · "
                            f"{CheckUp.format_bytes(mounted_usage.used)} used, "
                            f"{CheckUp.format_bytes(mounted_usage.free)} available"
                        )
                    except OSError:
                        detail_lines.append(f"Usage at {mountpoint} · unavailable")
                detailed_partitions.append("\n".join(detail_lines))
            if transport == "usb" and kind in ("disk", "part"):
                usb_devices.append(f"/dev/{name} · {CheckUp.format_bytes(size)}\n  {mounts}")

            children = device.get("children") or []
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, dict):
                        visit(child, disk_info)

        for device in devices:
            if isinstance(device, dict):
                visit(device)

        self.query_one("#partitions_info", Static).update(
            "\n".join(partitions) or "No partitions detected"
        )
        self.partition_detail_text = (
            "\n\n".join(detailed_partitions) or "No partitions detected"
        )
        self.query_one("#usb_info", Static).update(
            "\n".join(usb_devices[:8]) or "No external USB storage detected"
        )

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
        if self.screen is not getattr(self, "overview_screen", None):
            return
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

    def overview_panel_data(self, panel_id: str) -> tuple[str, str | Text, int | None]:
        panel_map = {
            "cpu_card": ("CPU", "cpu_detail", "cpu_bar"),
            "gpu_card": ("GPU", "gpu_detail", "gpu_bar"),
            "memory_card": ("Memory", "memory_detail", "memory_bar"),
            "storage_card": ("Home storage", "storage_detail", "storage_bar"),
            "system_card": ("System & Firmware", "system_info", None),
            "network_card": ("Network Adapters", "network_info", None),
            "partitions_card": ("Partitions", "partitions_info", None),
            "usb_card": ("External USB", "usb_info", None),
            "bluetooth_card": ("Bluetooth", "bluetooth_info", None),
            "temperature_card": ("Temperature", "temperature_info", None),
            "battery_card": ("Battery", "battery_detail", "battery_bar"),
            "uptime_card": ("Uptime", "uptime_detail", None),
        }
        title, content_id, progress_id = panel_map[panel_id]
        content = self.overview_screen.query_one(f"#{content_id}", Static).content
        body = str(content)
        if panel_id == "cpu_card":
            body = self.style_hardware_details(self.cpu_full_details())
        elif panel_id == "gpu_card":
            body = self.style_hardware_details(self.gpu_full_details(body))
        elif panel_id == "memory_card":
            body = self.style_hardware_details(self.memory_full_details())
        elif panel_id == "storage_card":
            body = self.style_hardware_details(self.storage_full_details())
        elif panel_id == "partitions_card":
            body = self.style_hardware_details(self.partition_detail_text)
        elif panel_id == "battery_card":
            body = self.style_hardware_details(self.battery_full_details())
        elif panel_id == "uptime_card":
            body = self.style_hardware_details(self.uptime_full_details())
        if panel_id in {"system_card", "network_card", "bluetooth_card", "temperature_card"}:
            _, _, body = body.partition("\n")
        if panel_id in {"system_card", "network_card"}:
            body = self.style_hardware_details(body)
        progress = None
        if progress_id:
            progress = round(self.overview_screen.query_one(f"#{progress_id}", ProgressBar).progress)
        return title, body, progress

    def open_overview_panel(self, panel_id: str) -> None:
        if self.screen is not self.overview_screen:
            return
        tabs = self.overview_screen.query_one("#main_tabs", TabbedContent)
        if tabs.active == "overview":
            self.push_screen(OverviewFocusScreen(self, panel_id))

    def open_focused_overview_panel(self) -> None:
        if self.screen is not getattr(self, "overview_screen", None):
            return
        widget = self.focused
        while widget is not None:
            if widget.id in OverviewFocusScreen.PANEL_ORDER:
                self.open_overview_panel(widget.id)
                return
            widget = widget.parent

    def on_click(self, event: Click) -> None:
        if self.screen is not getattr(self, "overview_screen", None):
            return
        widget = event.widget
        while widget is not None:
            if widget.id in OverviewFocusScreen.PANEL_ORDER:
                self.open_overview_panel(widget.id)
                return
            widget = widget.parent

    def action_open_focused_panel(self) -> None:
        self.open_focused_overview_panel()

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
