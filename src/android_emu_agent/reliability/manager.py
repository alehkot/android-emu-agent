"""Reliability manager - ADB diagnostics and forensics commands."""

from __future__ import annotations

import asyncio
import re
import shlex
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import structlog

from android_emu_agent.device.su import run_as_root
from android_emu_agent.errors import (
    AgentError,
    adb_command_error,
    adb_not_found_error,
    invalid_artifact_name_error,
    permission_error,
    process_not_found_error,
    timeout_error,
)
from android_emu_agent.security import ensure_private_directory, ensure_private_file

if TYPE_CHECKING:
    from adbutils import AdbDevice

logger = structlog.get_logger()

DEFAULT_EVENTS_PATTERN = r"am_proc_died|am_anr|am_crash|am_low_memory|wm_on_paused|wm_on_resumed"
JOBSCHEDULER_MAX_LINES = 240
JOBSCHEDULER_MAX_CHARS = 48_000

_PROC_STATUS_FIELDS = frozenset(
    {
        "Name",
        "State",
        "Tgid",
        "Pid",
        "PPid",
        "TracerPid",
        "Uid",
        "Gid",
        "VmRSS",
        "VmSwap",
        "Threads",
    }
)

# Host-side adb runs must be bounded so a wedged adb server cannot pin a worker thread.
# Bugreports legitimately take many minutes, so they get their own larger budget.
ADB_COMMAND_TIMEOUT_S = 300.0
BUGREPORT_TIMEOUT_S = 900.0

TRIM_LEVELS = {
    "RUNNING_MODERATE",
    "RUNNING_LOW",
    "RUNNING_CRITICAL",
    "UI_HIDDEN",
    "BACKGROUND",
    "MODERATE",
    "COMPLETE",
}


@dataclass(frozen=True)
class CommandOutput:
    output: str
    line_count: int
    total_lines: int


class ReliabilityManager:
    """Runs reliability diagnostics via ADB."""

    _SHELL_EXIT_MARKER = "__AEA_EXIT_CODE__:"

    def __init__(self, output_dir: Path | None = None) -> None:
        default_dir = Path.home() / ".android-emu-agent" / "artifacts" / "reliability"
        self.output_dir = output_dir or default_dir
        if output_dir is None:
            ensure_private_directory(self.output_dir)
        else:
            self.output_dir.mkdir(parents=True, exist_ok=True)

    async def exit_info(self, device: AdbDevice, package: str) -> str:
        return await self._shell(device, f"dumpsys activity exit-info {shlex.quote(package)}")

    async def bugreport(self, serial: str, filename: str | None = None) -> Path:
        timestamp = self._timestamp()
        name = self._artifact_name(filename, f"bugreport_{serial}_{timestamp}", ".zip")
        output_path = self.output_dir / name
        await self._run_adb(serial, ["bugreport", str(output_path)], timeout_s=BUGREPORT_TIMEOUT_S)
        ensure_private_file(output_path)
        logger.info("bugreport_saved", serial=serial, path=str(output_path))
        return output_path

    async def logcat_events(
        self, device: AdbDevice, pattern: str | None, since: str | None
    ) -> CommandOutput:
        cmd = "logcat -b events -d"
        if since:
            cmd += f" -t {shlex.quote(since)}"
        output = await self._shell(device, cmd)
        lines = output.splitlines()
        if pattern:
            try:
                regex = re.compile(pattern)
            except re.error as exc:  # pragma: no cover - depends on user input
                raise AgentError(
                    code="ERR_INVALID_PATTERN",
                    message=f"Invalid regex pattern: {pattern}",
                    context={"pattern": pattern},
                    remediation="Provide a valid regex for --pattern",
                ) from exc
            filtered = [line for line in lines if regex.search(line)]
        else:
            filtered = lines
        return CommandOutput(
            output="\n".join(filtered),
            line_count=len(filtered),
            total_lines=len(lines),
        )

    async def dropbox_list(self, device: AdbDevice, package: str | None) -> str:
        if not package:
            return await self._shell(device, "dumpsys dropbox")
        # The plain list does not say which app an entry is about; the entries themselves do.
        contents = await self._shell(device, "dumpsys dropbox --print")
        about_package = re.compile(rf"^(Process|Package): {re.escape(package)}(?![\w.])", re.M)
        entries = [entry.strip() for entry in contents.split("=" * 40)]
        return "\n".join(entry.splitlines()[0] for entry in entries if about_package.search(entry))

    async def dropbox_print(self, device: AdbDevice, tag: str) -> str:
        return await self._shell(device, f"dumpsys dropbox --print {shlex.quote(tag)}")

    async def background_restrictions(self, device: AdbDevice, package: str) -> dict[str, str]:
        safe_package = shlex.quote(package)
        appops = await self._shell(device, f"cmd appops get {safe_package} RUN_IN_BACKGROUND")
        standby = await self._shell(device, f"am get-standby-bucket {safe_package}")
        return {"appops": appops, "standby_bucket": standby}

    async def last_anr(self, device: AdbDevice) -> str:
        output = await self._shell(device, "dumpsys activity lastanr")
        if not output.strip() or "Unknown command" in output:
            output = await self._shell(device, "dumpsys activity anr")
        return output

    async def jobscheduler(self, device: AdbDevice, package: str) -> str:
        output = await self._shell(device, f"dumpsys jobscheduler {shlex.quote(package)}")
        return self._format_jobscheduler_package(output, package)

    async def process_info(self, device: AdbDevice, package: str) -> dict[str, str | int]:
        pid = await self._pidof(device, package)
        pid_str = str(pid)
        ps = await self._shell(
            device,
            f"ps -p {pid_str} -o USER,PID,PPID,VSZ,RSS,WCHAN,ADDR,S,NAME",
        )
        oom_adj = await self._shell(device, f"cat /proc/{pid_str}/oom_score_adj")
        proc_status = await self._shell(device, f"cat /proc/{pid_str}/status")
        return {
            "pid": pid,
            "oom_score_adj": oom_adj.strip(),
            "ps": ps,
            "process_state": self._format_proc_status(proc_status),
        }

    @classmethod
    def _format_jobscheduler_package(cls, output: str, package: str) -> str:
        """Return only registered job blocks belonging to one package."""
        matching_blocks: list[list[str]] = []
        current_block: list[str] | None = None

        def append_current() -> None:
            if current_block is None:
                return
            if any(
                f" {package}/" in line or line.rstrip().endswith(f"pkg={package}")
                for line in current_block
            ):
                matching_blocks.append(current_block)

        for line in output.splitlines():
            if re.match(r"^\s*JOB\s+", line):
                append_current()
                current_block = [line]
                continue
            if current_block is None:
                continue
            if line and not line[0].isspace():
                append_current()
                current_block = None
                continue
            current_block.append(line)
        append_current()

        if not matching_blocks:
            return f"No registered jobs found for {package}."

        lines = [f"Registered jobs for {package}: {len(matching_blocks)}"]
        for block in matching_blocks:
            lines.extend(block)
        return cls._bounded_diagnostic_lines(lines)

    @staticmethod
    def _bounded_diagnostic_lines(lines: list[str]) -> str:
        """Bound diagnostic text by line and character count with a visible marker."""
        visible: list[str] = []
        used_chars = 0
        marker_reserve = 120
        truncated = False

        for line in lines:
            if len(visible) >= JOBSCHEDULER_MAX_LINES - 1:
                truncated = True
                break
            separator_chars = 1 if visible else 0
            remaining = JOBSCHEDULER_MAX_CHARS - marker_reserve - used_chars - separator_chars
            if len(line) > remaining:
                if remaining > 24:
                    visible.append(f"{line[: remaining - 20]}... [line truncated]")
                truncated = True
                break
            visible.append(line)
            used_chars += separator_chars + len(line)

        if truncated:
            visible.append(
                f"[truncated by android-emu-agent: showing {len(visible)} of {len(lines)} lines]"
            )
        return "\n".join(visible)

    @staticmethod
    def _format_proc_status(output: str) -> str:
        """Keep stable, actionable fields from one process's proc status."""
        return "\n".join(
            line for line in output.splitlines() if line.partition(":")[0] in _PROC_STATUS_FIELDS
        )

    async def meminfo(self, device: AdbDevice, package: str) -> str:
        return await self._shell(device, f"dumpsys meminfo {shlex.quote(package)}")

    async def gfxinfo(self, device: AdbDevice, package: str) -> str:
        return await self._shell(device, f"dumpsys gfxinfo {shlex.quote(package)}")

    async def profile(
        self,
        device: AdbDevice,
        package: str,
        *,
        since: str | None = None,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Collect a bounded app performance and reliability profile."""
        process = await self._profile_section(
            lambda: self._process_profile(device, package, include_raw)
        )
        memory = await self._profile_section(
            lambda: self._memory_profile(device, package, include_raw)
        )
        graphics = await self._profile_section(
            lambda: self._graphics_profile(device, package, include_raw)
        )
        background = await self._profile_section(
            lambda: self.background_restrictions(device, package)
        )
        exit_info = await self._profile_section(
            lambda: self._exit_info_profile(device, package, include_raw)
        )
        events = await self._profile_section(
            lambda: self._events_profile(device, package, since, include_raw)
        )
        sections = {
            "process": process,
            "memory": memory,
            "graphics": graphics,
            "background": background,
            "exit_info": exit_info,
            "events": events,
        }
        return {
            "package": package,
            "since": since,
            "include_raw": include_raw,
            "sections": sections,
            "output": self._format_profile(package, sections),
        }

    async def compile_package(
        self, device: AdbDevice, package: str, mode: str, *, is_rooted: bool = False
    ) -> str:
        safe_package = shlex.quote(package)
        if mode == "reset":
            # Before Android 14 only root may do this.
            shell = self._shell_su if is_rooted else self._shell
            return await shell(device, f"cmd package compile --reset {safe_package}")
        if mode == "speed":
            return await self._shell(device, f"cmd package compile -m speed -f {safe_package}")
        raise AgentError(
            code="ERR_INVALID_MODE",
            message=f"Invalid compile mode: {mode}",
            context={"mode": mode},
            remediation="Use 'reset' or 'speed'",
        )

    async def always_finish_activities(self, device: AdbDevice, enabled: bool) -> str:
        value = "1" if enabled else "0"
        return await self._shell(device, f"settings put global always_finish_activities {value}")

    async def run_as_ls(self, device: AdbDevice, package: str, path: str) -> str:
        safe_package = shlex.quote(package)
        safe_path = shlex.quote(path)
        return await self._shell(device, f"run-as {safe_package} ls -R {safe_path}")

    async def dump_heap(
        self,
        device: AdbDevice,
        serial: str,
        package: str,
        keep_remote: bool,
    ) -> Path:
        timestamp = self._timestamp()
        safe_pkg = package.replace(".", "_")
        remote_path = f"/data/local/tmp/{safe_pkg}_{timestamp}.hprof"
        local_path = self.output_dir / f"heap_{safe_pkg}_{timestamp}.hprof"
        try:
            await self._shell(
                device,
                f"am dumpheap {shlex.quote(package)} {shlex.quote(remote_path)}",
            )
            await self._run_adb(serial, ["pull", remote_path, str(local_path)])
            ensure_private_file(local_path)
        finally:
            if not keep_remote:
                await self._cleanup_remote(device, remote_path)

        logger.info("heap_dump_saved", serial=serial, path=str(local_path))
        return local_path

    async def perfetto_trace(
        self,
        device: AdbDevice,
        serial: str,
        *,
        duration_seconds: int,
        categories: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Capture a bounded Perfetto trace and pull it locally."""
        self._validate_duration(duration_seconds)
        timestamp = self._timestamp()
        local_name = self._artifact_name(
            filename, f"perfetto_{serial}_{timestamp}", ".perfetto-trace"
        )
        remote_path = f"/data/misc/perfetto-traces/{local_name}"
        local_path = self.output_dir / local_name
        trace_categories = (
            categories or "sched freq idle am wm gfx view binder_driver hal dalvik input res"
        )
        category_tokens = shlex.split(trace_categories)
        command = (
            f"perfetto -o {shlex.quote(remote_path)} "
            f"-t {duration_seconds}s "
            f"{' '.join(shlex.quote(token) for token in category_tokens)}"
        )
        cleanup_error: str | None = None
        try:
            await self._shell(device, command)
            await self._run_adb(serial, ["pull", remote_path, str(local_path)])
            ensure_private_file(local_path)
        finally:
            cleanup_error = await self._cleanup_remote(device, remote_path)
        logger.info("perfetto_trace_saved", serial=serial, path=str(local_path))
        result = {
            "path": str(local_path),
            "remote_path": remote_path,
            "duration_seconds": duration_seconds,
            "categories": trace_categories,
        }
        if cleanup_error:
            result["warning"] = cleanup_error
        return result

    async def simpleperf_record(
        self,
        device: AdbDevice,
        serial: str,
        package: str,
        *,
        duration_seconds: int,
        filename: str | None = None,
        is_rooted: bool = False,
        is_emulator: bool = False,
    ) -> dict[str, Any]:
        """Capture a bounded simpleperf CPU profile and pull data plus report artifacts."""
        self._validate_duration(duration_seconds)
        timestamp = self._timestamp()
        safe_pkg = package.replace(".", "_")
        base_name = self._artifact_name(filename, f"simpleperf_{safe_pkg}_{timestamp}", ".data")
        if base_name.endswith(".data"):
            stem = base_name[: -len(".data")]
        else:
            stem = base_name
            base_name = f"{stem}.data"
        pid = await self._pidof(device, package)
        remote_data = f"/data/local/tmp/{base_name}"
        local_data = self.output_dir / base_name
        local_report = self.output_dir / f"{stem}.txt"
        # Without root, shell can't profile another app's process by pid; --app records from
        # inside a debuggable or profileable app instead. Emulators have no hardware counters
        # for simpleperf's default cpu-cycles event.
        target = f"-p {pid}" if is_rooted else f"--app {shlex.quote(package)}"
        shell = self._shell_su if is_rooted else self._shell
        event = " -e cpu-clock" if is_emulator else ""

        cleanup_error: str | None = None
        try:
            await shell(
                device,
                (
                    f"simpleperf record {target}{event} --duration {duration_seconds} "
                    f"-o {shlex.quote(remote_data)} && chmod a+r {shlex.quote(remote_data)}"
                ),
            )
            report = await self._shell(device, f"simpleperf report -i {shlex.quote(remote_data)}")
            local_report.write_text(report, encoding="utf-8")
            ensure_private_file(local_report)
            await self._run_adb(serial, ["pull", remote_data, str(local_data)])
            ensure_private_file(local_data)
        finally:
            cleanup_error = await self._cleanup_remote(device, remote_data)
        logger.info("simpleperf_saved", serial=serial, package=package, path=str(local_data))
        result = {
            "path": str(local_data),
            "report_path": str(local_report),
            "remote_path": remote_data,
            "package": package,
            "pid": pid,
            "duration_seconds": duration_seconds,
        }
        if cleanup_error:
            result["warning"] = cleanup_error
        return result

    async def screenrecord(
        self,
        device: AdbDevice,
        serial: str,
        *,
        duration_seconds: int,
        bit_rate: int | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Capture a bounded Android screen recording and pull it locally."""
        self._validate_duration(duration_seconds, max_seconds=180)
        timestamp = self._timestamp()
        local_name = self._artifact_name(filename, f"screenrecord_{serial}_{timestamp}", ".mp4")
        remote_path = f"/sdcard/{local_name}"
        local_path = self.output_dir / local_name
        command_parts = ["screenrecord", "--time-limit", str(duration_seconds)]
        if bit_rate is not None:
            command_parts.extend(["--bit-rate", str(bit_rate)])
        command_parts.append(remote_path)
        cleanup_error: str | None = None
        try:
            await self._shell(device, " ".join(shlex.quote(part) for part in command_parts))
            await self._run_adb(serial, ["pull", remote_path, str(local_path)])
            ensure_private_file(local_path)
        finally:
            cleanup_error = await self._cleanup_remote(device, remote_path)
        logger.info("screenrecord_saved", serial=serial, path=str(local_path))
        result = {
            "path": str(local_path),
            "remote_path": remote_path,
            "duration_seconds": duration_seconds,
            "bit_rate": bit_rate,
        }
        if cleanup_error:
            result["warning"] = cleanup_error
        return result

    async def sigquit(self, device: AdbDevice, package: str) -> int:
        pid = await self._pidof(device, package)
        await self._shell_su(device, f"kill -3 {pid}")
        return pid

    async def oom_score_adj(self, device: AdbDevice, package: str, score: int) -> int:
        pid = await self._pidof(device, package)
        await self._shell_su(device, f"echo {score} > /proc/{pid}/oom_score_adj")
        return pid

    async def trim_memory(self, device: AdbDevice, package: str, level: str) -> str:
        return await self._shell(
            device,
            f"am send-trim-memory {shlex.quote(package)} {shlex.quote(level)}",
        )

    async def _memory_profile(
        self,
        device: AdbDevice,
        package: str,
        include_raw: bool,
    ) -> dict[str, Any]:
        output = await self.meminfo(device, package)
        payload: dict[str, Any] = {
            "status": "done",
            "summary": self.parse_meminfo_summary(output),
            "line_count": len(output.splitlines()),
        }
        if include_raw:
            payload["output"] = output
        return payload

    async def _process_profile(
        self,
        device: AdbDevice,
        package: str,
        include_raw: bool,
    ) -> dict[str, Any]:
        data = await self.process_info(device, package)
        payload: dict[str, Any] = {
            "status": "done",
            "pid": data.get("pid"),
            "oom_score_adj": data.get("oom_score_adj"),
        }
        if include_raw:
            payload["ps"] = data.get("ps")
            payload["process_state"] = data.get("process_state")
        return payload

    async def _graphics_profile(
        self,
        device: AdbDevice,
        package: str,
        include_raw: bool,
    ) -> dict[str, Any]:
        output = await self.gfxinfo(device, package)
        payload: dict[str, Any] = {
            "status": "done",
            "summary": self.parse_gfxinfo_summary(output),
            "line_count": len(output.splitlines()),
        }
        if include_raw:
            payload["output"] = output
        return payload

    async def _exit_info_profile(
        self,
        device: AdbDevice,
        package: str,
        include_raw: bool,
    ) -> dict[str, Any]:
        output = await self.exit_info(device, package)
        lines = [line for line in output.splitlines() if line.strip()]
        payload: dict[str, Any] = {
            "status": "done",
            "line_count": len(lines),
            "has_recent_exit": "ApplicationExitInfo #" in output,
        }
        if include_raw:
            payload["output"] = output
        return payload

    async def _events_profile(
        self,
        device: AdbDevice,
        package: str,
        since: str | None,
        include_raw: bool,
    ) -> dict[str, Any]:
        events = await self.logcat_events(device, DEFAULT_EVENTS_PATTERN, since)
        filtered = [line for line in events.output.splitlines() if package in line]
        output = "\n".join(filtered)
        payload: dict[str, Any] = {
            "status": "done",
            "line_count": len(filtered),
            "total_lines": events.total_lines,
            "pattern": DEFAULT_EVENTS_PATTERN,
        }
        if include_raw:
            payload["output"] = output
        return payload

    @staticmethod
    async def _profile_section(
        collector: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        try:
            result = await collector()
        except AgentError as exc:
            return {"status": "unavailable", "error": exc.to_dict()}
        except Exception as exc:  # pragma: no cover - defensive around adb/device failures
            error = AgentError(
                code="ERR_PROFILE_SECTION_FAILED",
                message=str(exc),
                remediation="Retry the profile or run the individual reliability command.",
            )
            return {"status": "unavailable", "error": error.to_dict()}

        if isinstance(result, dict):
            return {"status": "done", **result}
        return {"status": "done", "value": result}

    async def pull_root_dir(
        self,
        device: AdbDevice,
        serial: str,
        remote_dir: str,
        name: str,
    ) -> Path:
        # A per-pull parent keeps overlapping pulls of one directory from deleting each
        # other's copy, and the same token keeps their local results apart. Root's copy
        # keeps the source's private modes, so hand it to the shell user (AID 2000) that
        # a non-root adbd pulls as. Its parent is root's, so only root can remove it.
        token = uuid4().hex
        transfer_dir = f"/data/local/tmp/android-emu-agent/{token}"
        stage_dir = f"{transfer_dir}/{name}"
        stage_cmd = (
            f"mkdir -p {shlex.quote(transfer_dir)}"
            f" && cp -r {shlex.quote(remote_dir)} {shlex.quote(transfer_dir)}"
            f" && chown -R 2000:2000 {shlex.quote(stage_dir)}"
        )
        local_path = self.output_dir / f"{serial}_{self._timestamp()}_{token}_{name}"
        try:
            await self._shell_su(device, stage_cmd)
            await self._run_adb(serial, ["pull", stage_dir, str(local_path)])
        finally:
            await self._cleanup_remote(device, transfer_dir, recursive=True, as_root=True)
        logger.info("root_dir_pulled", serial=serial, remote=remote_dir, local=str(local_path))
        return local_path

    async def _cleanup_remote(
        self,
        device: AdbDevice,
        remote_path: str,
        *,
        recursive: bool = False,
        as_root: bool = False,
    ) -> str | None:
        """Best-effort cleanup that never replaces the capture or pull result."""
        flag = "-rf" if recursive else "-f"
        shell = self._shell_su if as_root else self._shell
        try:
            await shell(device, f"rm {flag} {shlex.quote(remote_path)}")
        except Exception as exc:  # pragma: no cover - exact transport errors vary
            warning = f"Unable to remove remote artifact {remote_path}: {exc}"
            logger.warning(
                "remote_artifact_cleanup_failed",
                remote_path=remote_path,
                reason=str(exc),
            )
            return warning
        return None

    @staticmethod
    def parse_meminfo_summary(output: str) -> dict[str, int]:
        """Extract stable headline memory counters from dumpsys meminfo output."""
        summary: dict[str, int] = {}
        patterns = {
            "total_pss_kb": r"TOTAL\s+PSS:\s*([\d,]+)",
            "total_rss_kb": r"TOTAL\s+RSS:\s*([\d,]+)",
            "native_heap_kb": r"Native Heap\s+([\d,]+)",
            "dalvik_heap_kb": r"Dalvik Heap\s+([\d,]+)",
        }
        for key, pattern in patterns.items():
            match = re.search(pattern, output, flags=re.IGNORECASE)
            if match:
                summary[key] = int(match.group(1).replace(",", ""))

        if "total_pss_kb" not in summary:
            match = re.search(r"^\s*TOTAL\s+([\d,]+)", output, flags=re.IGNORECASE | re.MULTILINE)
            if match:
                summary["total_pss_kb"] = int(match.group(1).replace(",", ""))
        return summary

    @staticmethod
    def parse_gfxinfo_summary(output: str) -> dict[str, Any]:
        """Extract stable headline frame metrics from dumpsys gfxinfo output."""
        summary: dict[str, Any] = {}
        total_match = re.search(r"Total frames rendered:\s*(\d+)", output, flags=re.IGNORECASE)
        if total_match:
            summary["total_frames"] = int(total_match.group(1))

        janky_match = re.search(
            r"Janky frames:\s*(\d+)\s*\(([^)]+)\)",
            output,
            flags=re.IGNORECASE,
        )
        if janky_match:
            summary["janky_frames"] = int(janky_match.group(1))
            summary["janky_percent"] = janky_match.group(2).strip()

        percentiles: dict[str, float] = {}
        for match in re.finditer(
            r"(\d+)th percentile:\s*([\d.]+)ms",
            output,
            flags=re.IGNORECASE,
        ):
            percentiles[f"p{match.group(1)}_ms"] = float(match.group(2))
        if percentiles:
            summary["percentiles"] = percentiles
        return summary

    @staticmethod
    def _format_profile(package: str, sections: dict[str, dict[str, Any]]) -> str:
        lines = [f"PROFILE {package}"]

        process = sections.get("process", {})
        if process.get("status") == "done":
            lines.append(
                f"PROCESS pid={process.get('pid', 'unknown')} "
                f"oom_score_adj={process.get('oom_score_adj', 'unknown')}"
            )
        else:
            lines.append("PROCESS unavailable")

        memory_summary = sections.get("memory", {}).get("summary", {})
        if isinstance(memory_summary, dict) and memory_summary:
            memory_parts = " ".join(f"{key}={value}" for key, value in memory_summary.items())
            lines.append(f"MEMORY {memory_parts}")
        else:
            lines.append("MEMORY unavailable")

        graphics_summary = sections.get("graphics", {}).get("summary", {})
        if isinstance(graphics_summary, dict) and graphics_summary:
            graphics_parts = []
            if "total_frames" in graphics_summary:
                graphics_parts.append(f"frames={graphics_summary['total_frames']}")
            if "janky_frames" in graphics_summary:
                graphics_parts.append(
                    f"janky={graphics_summary['janky_frames']}"
                    f" ({graphics_summary.get('janky_percent', 'unknown')})"
                )
            lines.append(
                f"GRAPHICS {' '.join(graphics_parts) if graphics_parts else graphics_summary}"
            )
        else:
            lines.append("GRAPHICS unavailable")

        events = sections.get("events", {})
        if events.get("status") == "done":
            lines.append(
                f"EVENTS matched={events.get('line_count', 0)} total={events.get('total_lines', 0)}"
            )
        else:
            lines.append("EVENTS unavailable")

        exit_info = sections.get("exit_info", {})
        if exit_info.get("status") == "done":
            lines.append(
                f"EXIT_INFO lines={exit_info.get('line_count', 0)} "
                f"recent={exit_info.get('has_recent_exit', False)}"
            )
        else:
            lines.append("EXIT_INFO unavailable")

        return "\n".join(lines)

    async def _shell(self, device: AdbDevice, command: str) -> str:
        def _run() -> str:
            wrapped = (
                f"{command}; _aea_exit_code=$?; "
                f"printf '\\n{self._SHELL_EXIT_MARKER}%s' \"$_aea_exit_code\""
            )
            result = device.shell(wrapped)
            output = getattr(result, "output", None)
            if isinstance(output, str):
                raw_output = output
            elif isinstance(result, bytes):
                raw_output = result.decode("utf-8", errors="replace")
            else:
                raw_output = str(result)

            body, marker, raw_exit_code = raw_output.rpartition(self._SHELL_EXIT_MARKER)
            if not marker or not raw_exit_code.strip().isdigit():
                raise adb_command_error(command, "Device shell did not report an exit status")
            exit_code = int(raw_exit_code.strip())
            body = body.rstrip("\r\n")
            if exit_code != 0:
                reason = body.strip() or f"exit status {exit_code}"
                raise adb_command_error(command, reason)
            return body

        return await asyncio.to_thread(_run)

    async def _shell_su(self, device: AdbDevice, command: str) -> str:
        return await run_as_root(lambda root_command: self._shell(device, root_command), command)

    async def _pidof(self, device: AdbDevice, package: str) -> int:
        # pidof exits with 1 when nothing matches, which is not a failed command.
        output = await self._shell(device, f"pidof {shlex.quote(package)} || true")
        pid = output.strip().split(" ")[0] if output.strip() else ""
        if not pid.isdigit():
            raise process_not_found_error(package)
        return int(pid)

    async def _run_adb(
        self,
        serial: str,
        args: list[str],
        *,
        timeout_s: float = ADB_COMMAND_TIMEOUT_S,
    ) -> subprocess.CompletedProcess[str]:
        def _run() -> subprocess.CompletedProcess[str]:
            adb_path = shutil.which("adb")
            if not adb_path:
                raise adb_not_found_error()
            return subprocess.run(
                [adb_path, "-s", serial, *args],
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )

        try:
            return await asyncio.to_thread(_run)
        except AgentError:
            raise
        except FileNotFoundError as exc:
            raise adb_not_found_error() from exc
        except subprocess.TimeoutExpired as exc:
            raise timeout_error(
                f"adb {' '.join(args)}", timeout_s * 1000, {"serial": serial}
            ) from exc
        except subprocess.CalledProcessError as exc:
            reason = (exc.stderr or exc.stdout or str(exc)).strip()
            raise adb_command_error(" ".join(args), reason) from exc

    @staticmethod
    def _timestamp() -> str:
        return datetime.now().strftime("%Y%m%d_%H%M%S")

    @staticmethod
    def _artifact_name(filename: str | None, default_stem: str, suffix: str) -> str:
        name = filename or f"{default_stem}{suffix}"
        normalized = name if name.endswith(suffix) else f"{name}{suffix}"
        if (
            normalized in {".", ".."}
            or len(normalized.encode("utf-8")) > 200
            or Path(normalized).name != normalized
            or "/" in normalized
            or "\\" in normalized
            or any(ord(character) < 32 for character in normalized)
        ):
            raise invalid_artifact_name_error(name)
        return normalized

    @staticmethod
    def _validate_duration(duration_seconds: int, *, max_seconds: int = 120) -> None:
        if duration_seconds < 1 or duration_seconds > max_seconds:
            raise AgentError(
                code="ERR_INVALID_DURATION",
                message=f"Invalid duration_seconds: {duration_seconds}",
                context={"duration_seconds": duration_seconds, "max_seconds": max_seconds},
                remediation=f"Use a duration from 1 to {max_seconds} seconds.",
            )


def require_root(is_rooted: bool, operation: str) -> None:
    if not is_rooted:
        raise permission_error(operation)
