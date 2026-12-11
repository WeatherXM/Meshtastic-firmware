#!/usr/bin/env python3
"""WeatherXM WG1200 Meshtastic firmware in Espressif's ESP32-S3 QEMU.

Boots a WG1200 build in `qemu-system-xtensa -M esp32s3 -m 8M` (8 MB octal PSRAM, ESP32-S3 rev
v0.3 eFuses), keeps UART0's output, checks how far the boot got, and saves what the firmware
draws on the 480x480 panel as PNG files.

    boot       compose the 16 MB flash and check the boot stages of a build
    capture    boot the QEMU build and save the screens its UI walks through
    live       the same, in a window (SDL), until it is closed
    check-log  check a saved UART log again (no QEMU needed)

The flash image is laid out as variants/esp32s3/weatherxm-wg1200/partition-table-wg1200.csv says:
the build's bootloader at 0x0, the partition table at 0xC000, otadata at 0x13000 choosing the
slot, and the app in `ota_0` (default), `ota_1` or `factory`. The build's partition table is
compared with that CSV before anything is booted.

Two builds, two depths:

  weatherxm-wg1200-tft       the hardware image, unmodified. The emulator has no LCD_CAM, PCA9535,
                             SX1262 or FT6336U, and reads every GPIO as 0, so this boot is checked
                             to the app's start (`--until app`): ROM, bootloader, the load from
                             the chosen slot, and the WG1200 variant's first code.
  weatherxm-wg1200-tft-qemu  the same firmware built with -DWG1200_QEMU (a virtual panel, a
                             simulated mesh, a scripted operator). Boots into the Meshtastic UI;
                             `capture` saves its frames.

    wg1200_qemu.py boot --env weatherxm-wg1200-tft --until app --log out/boot_hardware_image.log
    wg1200_qemu.py capture --out out/screens --log out/boot_qemu_image.log
    wg1200_qemu.py live

Nothing here touches hardware: no serial port, no esptool, no eFuse. The QEMU process this script
starts is always stopped when the script ends; no other process is signalled.
"""

from __future__ import annotations

import argparse
import binascii
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

VARIANT_DIR = Path(__file__).resolve().parent
REPO_ROOT = VARIANT_DIR.parents[2]
PARTITIONS_CSV = VARIANT_DIR / "partition-table-wg1200.csv"

HARDWARE_ENV = "weatherxm-wg1200-tft"
QEMU_ENV = "weatherxm-wg1200-tft-qemu"

QEMU_PROG = "qemu-system-xtensa"
QEMU_MACHINE = "esp32s3"
QEMU_PSRAM = "8M"  # the WG1200's ESP32-S3R8: 8 MB octal PSRAM
FLASH_SIZE = 16 * 1024 * 1024
# A 1024-byte eFuse image of an ESP32-S3 revision v0.3, as ESP-IDF's
# tools/idf_py_actions/qemu_ext.py makes it (zero but for byte 38, WAFER_VERSION_MINOR = 3), plus:
#   - BLK_VERSION_MAJOR = 1 ("ADC calib V1", BLOCK2 bit 128), which every production ESP32-S3 has.
#     Without it ESP-IDF's startup self-calibrates the ADC and waits for a conversion the emulator
#     never finishes.
#   - a base MAC (BLOCK1 bits 0..47, last byte first). Meshtastic takes its node number from the
#     MAC, so a zero MAC would give the node a new random number on every boot. This one is a
#     locally administered address, not a WG1200's.
EFUSE_SIZE = 1024
EFUSE_BITS = ((38, 0x0C), (64, 0x01))
EFUSE_MAC_OFFSET = 24
EMULATED_MAC = bytes.fromhex("0257584d1200")  # 02:57:58:4D:12:00 -> node !584d1200

BOOTLOADER_OFFSET = 0x0
PARTITION_TABLE_OFFSET = 0xC000  # CONFIG_PARTITION_TABLE_OFFSET of every WG1200 env
PARTITION_TABLE_SIZE = 0x1000
# Where the bootloader of a PlatformIO Arduino build looks for the table: the framework links its
# prebuilt second-stage bootloader, which has ESP-IDF's default offset built in. A WG1200 keeps
# WeatherXM's own bootloader at 0x0 (it reads the table at 0xC000, and no WG1200 tool ever writes
# 0x0), so on hardware that prebuilt bootloader is never used. Here it is the only one there is.
STANDIN_BOOTLOADER_TABLE_OFFSET = 0x8000
SECTOR = 0x1000
LCD_SIZE = (480, 480)

EXIT_FAIL = 1
EXIT_ENV = 2


class QemuError(Exception):
    """A failure with a message meant for the user (no traceback)."""

    def __init__(self, message: str, code: int = EXIT_FAIL):
        super().__init__(message)
        self.code = code


def log(msg: str) -> None:
    print(f"[wg1200-qemu] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Partition table, otadata, flash image
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Partition:
    label: str
    type: int
    subtype: int
    offset: int
    size: int


_TYPES = {"app": 0x00, "data": 0x01}
_SUBTYPES = {
    0x00: {"factory": 0x00, "test": 0x20, **{f"ota_{i}": 0x10 + i for i in range(16)}},
    0x01: {
        "ota": 0x00,
        "phy": 0x01,
        "nvs": 0x02,
        "coredump": 0x03,
        "nvs_keys": 0x04,
        "efuse": 0x05,
        "undefined": 0x06,
        "fat": 0x81,
        "spiffs": 0x82,
        "littlefs": 0x83,
    },
}


def _int(text: str) -> int:
    text = text.strip()
    mult = 1
    if text[-1:] in "Kk":
        mult, text = 1024, text[:-1]
    elif text[-1:] in "Mm":
        mult, text = 1024 * 1024, text[:-1]
    return int(text, 0) * mult


def parse_partitions_csv(path: Path) -> list[Partition]:
    parts: list[Partition] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        fields = [f.strip() for f in raw.split("#", 1)[0].split(",")]
        if len(fields) < 5 or not fields[0]:
            continue
        ptype = _TYPES[fields[1]] if fields[1] in _TYPES else _int(fields[1])
        known = _SUBTYPES.get(ptype, {})
        subtype = known[fields[2]] if fields[2] in known else _int(fields[2])
        parts.append(
            Partition(fields[0], ptype, subtype, _int(fields[3]), _int(fields[4]))
        )
    if not parts:
        raise QemuError(f"{path}: no partitions")
    return parts


def parse_partition_table(table: bytes) -> list[Partition]:
    """Parse a binary ESP-IDF partition table into its entries, checking its MD5."""
    parts: list[Partition] = []
    md5 = hashlib.md5()
    for at in range(0, len(table), 32):
        entry = table[at : at + 32]
        if len(entry) < 32:
            break
        if entry[:2] == b"\xaa\x50":
            ptype, subtype, offset, size = struct.unpack_from("<BBII", entry, 2)
            label = entry[12:28].split(b"\0", 1)[0].decode("ascii", "replace")
            parts.append(Partition(label, ptype, subtype, offset, size))
            md5.update(entry)
        elif entry[:2] == b"\xeb\xeb":
            if entry[16:] != md5.digest():
                raise QemuError("partition table: its MD5 does not match its entries")
        else:
            break  # the 0xFF end, or not a partition table
    if not parts:
        raise QemuError("partition table: no entries (is this partitions.bin?)")
    return parts


def check_layout(parts: list[Partition]) -> None:
    """Require the build's partition table to be the WG1200's, entry for entry."""
    want = parse_partitions_csv(PARTITIONS_CSV)
    if parts != want:

        def show(ps: list[Partition]) -> str:
            return "\n".join(
                f"    {p.label:16s} type {p.type:#04x} subtype {p.subtype:#04x} "
                f"offset {p.offset:#08x} size {p.size:#08x}"
                for p in ps
            )

        raise QemuError(
            f"the build's partition table is not {PARTITIONS_CSV.name}:\n  build:\n{show(parts)}\n"
            f"  expected:\n{show(want)}"
        )


def find_partition(parts: list[Partition], label: str) -> Partition:
    for p in parts:
        if p.label == label:
            return p
    raise QemuError(f"partition table: no `{label}` partition")


def make_otadata(slot: int) -> bytes:
    """Build the two otadata sectors, selecting ota_<slot> of two OTA slots.

    An entry is esp_ota_select_entry_t: ota_seq, a 20-byte label, ota_state, and the CRC32 of
    ota_seq. The bootloader boots slot (ota_seq - 1) % 2 of the entry with the larger valid ota_seq.
    """

    def entry(seq: int) -> bytes:
        crc = binascii.crc32(struct.pack("<I", seq), 0xFFFFFFFF) & 0xFFFFFFFF
        return struct.pack(
            "<I20sII", seq, b"\xff" * 20, 0xFFFFFFFF, crc
        )  # ota_state: ESP_OTA_IMG_UNDEFINED

    first = entry(slot + 1).ljust(SECTOR, b"\xff")
    return first + b"\xff" * SECTOR


def compose_flash(
    bootloader: bytes, table: bytes, app: bytes, slot: str
) -> tuple[bytes, Partition]:
    parts = parse_partition_table(table)
    check_layout(parts)
    target = find_partition(parts, slot)
    if target.type != 0x00:
        raise QemuError(f"`{slot}` is not an app partition")
    if len(app) > target.size:
        raise QemuError(
            f"the app ({len(app):,} B) does not fit `{slot}` ({target.size:,} B)"
        )
    if app[:1] != b"\xe9" or bootloader[:1] != b"\xe9":
        raise QemuError("the bootloader or the app is not an ESP image (no 0xE9 magic)")
    if BOOTLOADER_OFFSET + len(bootloader) > PARTITION_TABLE_OFFSET:
        raise QemuError(
            f"the bootloader ({len(bootloader):,} B) overlaps the partition table at "
            f"{PARTITION_TABLE_OFFSET:#x}"
        )
    if len(table) > PARTITION_TABLE_SIZE:
        raise QemuError("the partition table is larger than its 4 KB sector")

    flash = bytearray(b"\xff" * FLASH_SIZE)
    flash[BOOTLOADER_OFFSET : BOOTLOADER_OFFSET + len(bootloader)] = bootloader
    flash[PARTITION_TABLE_OFFSET : PARTITION_TABLE_OFFSET + len(table)] = table
    # The same table once more, for the stand-in bootloader only. The firmware itself reads the
    # table at 0xC000 (CONFIG_PARTITION_TABLE_OFFSET), as on a WG1200.
    if BOOTLOADER_OFFSET + len(bootloader) > STANDIN_BOOTLOADER_TABLE_OFFSET:
        raise QemuError(
            f"the bootloader ({len(bootloader):,} B) overlaps {STANDIN_BOOTLOADER_TABLE_OFFSET:#x}"
        )
    flash[
        STANDIN_BOOTLOADER_TABLE_OFFSET : STANDIN_BOOTLOADER_TABLE_OFFSET + len(table)
    ] = table
    flash[target.offset : target.offset + len(app)] = app
    if (
        target.subtype != 0x00
    ):  # an OTA slot: otadata has to choose it; erased otadata means `factory`
        otadata = find_partition(parts, "otadata")
        data = make_otadata(target.subtype - 0x10)
        flash[otadata.offset : otadata.offset + len(data)] = data
    return bytes(flash), target


def make_efuse() -> bytes:
    efuse = bytearray(EFUSE_SIZE)
    for offset, bits in EFUSE_BITS:
        efuse[offset] |= bits
    efuse[EFUSE_MAC_OFFSET : EFUSE_MAC_OFFSET + 6] = EMULATED_MAC[::-1]
    return bytes(efuse)


def find_build(build_dir: Path) -> tuple[Path, Path, Path]:
    """(bootloader.bin, partitions.bin, the unsigned app image) of a PlatformIO build directory."""
    bootloader, table = build_dir / "bootloader.bin", build_dir / "partitions.bin"
    apps = [
        Path(p)
        for p in glob.glob(str(build_dir / "firmware*.bin"))
        if not p.endswith(("-signed.bin", ".factory.bin"))
    ]
    missing = [str(p) for p in (bootloader, table) if not p.is_file()]
    if missing or not apps:
        raise QemuError(
            f"{build_dir}: not a finished build ({', '.join(missing) or 'no firmware*.bin'}).\n"
            f"Build it first: pio run -e {build_dir.name}",
            EXIT_ENV,
        )
    if len(apps) > 1:
        apps.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return bootloader, table, apps[0]


# ---------------------------------------------------------------------------
# Boot stages
# ---------------------------------------------------------------------------
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def plain(line: str) -> str:
    return _ANSI.sub("", line).rstrip("\r")


# name, what it shows, the UART line that proves it
STAGES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "rom",
        "the ROM started and chose SPI flash boot",
        re.compile(r"boot:0x[0-9a-f]+ \(SPI_(FAST_)?FLASH_BOOT\)"),
    ),
    (
        "bootloader",
        "the ROM loaded and entered the second-stage bootloader",
        re.compile(r"^entry 0x[0-9a-f]+"),
    ),
    (
        "app",
        "the bootloader started the app and the WG1200 variant's first code ran",
        re.compile(r"\[WG1200\] |WG1200_QEMU: emulator detected"),
    ),
    (
        "meshtastic",
        "Meshtastic's setup() ran to its banner",
        re.compile(r"//\\ E S H T /\\ S T / C"),
    ),
    (
        "ui",
        "the Meshtastic UI is up and the simulated stations were heard",
        re.compile(r"WG1200_QEMU: UI ready"),
    ),
]
STAGE_NAMES = [name for name, _, _ in STAGES]

# Where the app says it runs from: the bootloader's own line when its log is enabled (the
# stand-in bootloader's is not), and the QEMU image's first line.
BOOTLOADER_SLOT_RE = re.compile(
    r"boot: Loaded app from partition at offset (0x[0-9a-f]+)"
    r"|WG1200_QEMU: emulator detected.* running from \S+ @ (0x[0-9a-f]+)"
)

# The first line of a panic / abort / assert report or of a restart.
PANIC_RE = re.compile(
    r"Guru Meditation Error|abort\(\) was called|assert failed|Stack smashing protect failure|"
    r"Stack canary watchpoint|Backtrace:|^Rebooting\.\.\.|rst:0x[0-9a-f]+ \((?!POWERON)"
)

SHOT_RE = re.compile(r"WG1200_QEMU: SHOT ([A-Za-z0-9_.-]+)")
DONE_RE = re.compile(r"WG1200_QEMU: DONE shots=(\d+)")


@dataclass
class BootResult:
    reached: list[str]
    panic: str = ""
    slot_offset: str = ""

    @property
    def last(self) -> str:
        return self.reached[-1] if self.reached else "nothing"


def check_boot_log(text: str, until: str) -> BootResult:
    """How far the boot in a UART log got. Stages count only in order, and only before a panic."""
    if until not in STAGE_NAMES:
        raise QemuError(
            f"unknown stage `{until}` (stages: {', '.join(STAGE_NAMES)})", EXIT_ENV
        )
    result = BootResult([])
    nxt = 0
    for raw in text.splitlines():
        line = plain(raw)
        if not result.slot_offset:
            m = BOOTLOADER_SLOT_RE.search(line)
            if m:
                result.slot_offset = m.group(1) or m.group(2)
        if nxt > 0 and PANIC_RE.search(
            line
        ):  # the ROM's own first `rst:` line is not a restart
            result.panic = line.strip()
            break
        while nxt < len(STAGES) and STAGES[nxt][2].search(line):
            result.reached.append(STAGES[nxt][0])
            nxt += 1
    return result


def report(result: BootResult, until: str, slot: Partition | None = None) -> int:
    ok = True
    for name, what, _ in STAGES[: STAGE_NAMES.index(until) + 1]:
        hit = name in result.reached
        ok &= hit
        log(f"  {'ok  ' if hit else 'MISS'} {name:11s} {what}")
    if result.slot_offset:
        match = slot is None or int(result.slot_offset, 16) == slot.offset
        ok &= match
        log(
            f"  {'ok  ' if match else 'MISS'} {'slot':11s} the bootloader loaded the app from {result.slot_offset}"
            + (
                f" (`{slot.label}`)"
                if slot and match
                else f", expected {slot.offset:#x}" if slot else ""
            )
        )
    if result.panic:
        log(f"  FAIL a CPU exception / restart: {result.panic}")
        ok = False
    log(
        f"{'PASS' if ok else 'FAIL'}: boot reached `{result.last}`"
        + ("" if ok else f", wanted `{until}`")
    )
    return 0 if ok else EXIT_FAIL


# ---------------------------------------------------------------------------
# QEMU
# ---------------------------------------------------------------------------
def find_qemu(explicit: str | None) -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    elif os.environ.get("WG1200_QEMU"):
        candidates.append(os.environ["WG1200_QEMU"])
    else:
        on_path = shutil.which(QEMU_PROG)
        if on_path:
            candidates.append(on_path)
        tools = os.environ.get("IDF_TOOLS_PATH", str(Path.home() / ".espressif"))
        candidates += sorted(
            glob.glob(
                os.path.join(
                    tools, "tools", "qemu-xtensa", "*", "qemu", "bin", QEMU_PROG
                )
            ),
            reverse=True,
        )
    rejected: list[str] = []
    for cand in candidates:
        if not (os.path.isfile(cand) and os.access(cand, os.X_OK)):
            rejected.append(f"{cand}: not an executable file")
            continue
        try:
            machines = subprocess.run(
                [cand, "-M", "help"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=20,
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            rejected.append(f"{cand}: cannot run ({exc})")
            continue
        if re.search(rf"^{QEMU_MACHINE}\s", machines, re.MULTILINE):
            return cand
        rejected.append(f"{cand}: no `{QEMU_MACHINE}` machine (not Espressif's fork)")
    detail = ("\n  " + "\n  ".join(rejected)) if rejected else ""
    raise QemuError(
        f"no usable `{QEMU_PROG}` found.{detail}\nInstall Espressif's QEMU (upstream QEMU has no ESP32-S3 machine): "
        "https://github.com/espressif/qemu/releases, then pass --qemu PATH or set WG1200_QEMU.",
        EXIT_ENV,
    )


def _qopt(path: Path) -> str:
    """Return a path as a QEMU option value (a literal comma is written `,,`)."""
    return str(path).replace(",", ",,")


def qemu_command(
    qemu: str, flash: Path, efuse: Path, sock_dir: Path, uart_log: Path, live: bool
) -> list[str]:
    return [
        qemu,
        "-M",
        QEMU_MACHINE,
        "-m",
        QEMU_PSRAM,
        "-name",
        "WeatherXM WG1200 (Meshtastic)",
        "-drive",
        f"file={_qopt(flash)},if=mtd,format=raw",
        "-drive",
        f"file={_qopt(efuse)},if=none,format=raw,id=efuse",
        "-global",
        f"driver=nvram.{QEMU_MACHINE}.efuse,property=drive,value=efuse",
        # Emulated time is not real time: no timer-group watchdog resets.
        "-global",
        f"driver=timer.{QEMU_MACHINE}.timg,property=wdt_disable,value=true",
        "-global",
        "driver=ssi_psram,property=is_octal,value=true",
        "-nic",
        "none",
        "-display",
        "sdl" if live else "none",
        "-monitor",
        "none",
        # UART0: the firmware's log. Everything it prints is also kept in the log file.
        "-chardev",
        f"socket,id=uart0,path={_qopt(sock_dir / 'uart.sock')},server=on,wait=off,"
        f"logfile={_qopt(uart_log)},logappend=off",
        "-serial",
        "chardev:uart0",
        "-qmp",
        f"unix:{_qopt(sock_dir / 'qmp.sock')},server=on,wait=off",
        "-S",  # start halted; the runner connects both sockets, then resumes the CPU
    ]


class Qmp:
    """Minimal QMP client (stop, cont, screendump)."""

    def __init__(self, path: Path, timeout: float = 15.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.buf = b""
        if "QMP" not in self._read():
            raise QemuError("unexpected QMP greeting")
        self.execute("qmp_capabilities")

    def _read(self) -> dict:
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise QemuError("QEMU closed the QMP connection (did QEMU exit?)")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def execute(
        self, command: str, arguments: dict | None = None, timeout: float = 30.0
    ) -> dict:
        msg: dict = {"execute": command}
        if arguments:
            msg["arguments"] = arguments
        self.sock.settimeout(timeout)
        try:
            self.sock.sendall(json.dumps(msg).encode() + b"\n")
            while True:
                reply = self._read()
                if "return" in reply:
                    return reply["return"]
                if "error" in reply:
                    raise QemuError(
                        f"QMP {command} failed: {reply['error'].get('desc', reply['error'])}"
                    )
                # anything else is an asynchronous event
        except socket.timeout:
            raise QemuError(
                f"QMP {command}: no answer from QEMU within {timeout:.0f} s"
            ) from None
        except OSError as exc:
            raise QemuError(f"QMP {command}: {exc}") from None

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class Uart:
    """UART0 of the guest over a unix socket: a reader thread that keeps the lines."""

    def __init__(self, path: Path, echo: bool):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(15.0)
        self.sock.connect(str(path))
        self.sock.settimeout(None)
        self.echo = echo
        self.lines: list[str] = []
        self.cond = threading.Condition()
        self.closed = False
        self.thread = threading.Thread(
            target=self._reader, name="uart-reader", daemon=True
        )
        self.thread.start()

    def _reader(self) -> None:
        pending = b""
        while True:
            try:
                chunk = self.sock.recv(4096)
            except OSError:
                chunk = b""
            if not chunk:
                break
            pending += chunk
            while b"\n" in pending:
                raw, pending = pending.split(b"\n", 1)
                line = plain(raw.decode("utf-8", errors="replace"))
                if self.echo:
                    print(line, flush=True)
                with self.cond:
                    self.lines.append(line)
                    self.cond.notify_all()
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def next_line(self, index: int, deadline: float) -> str | None:
        """Line `index`, waiting for it until `deadline`; None on timeout or a closed UART."""
        with self.cond:
            while index >= len(self.lines):
                remaining = deadline - time.monotonic()
                if self.closed or remaining <= 0:
                    return None
                self.cond.wait(remaining)
            return self.lines[index]

    def close(self) -> None:
        for step in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.sock.close):
            try:
                step()
            except OSError:
                pass


class Session:
    """Owns the QEMU process this script started and everything attached to it."""

    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        self.proc: subprocess.Popen | None = None
        self.uart: Uart | None = None
        self.qmp: Qmp | None = None
        self.sock_dir: Path | None = None
        self.qemu_log = run_dir / "qemu.log"
        self.uart_log = run_dir / "uart.log"
        self._qemu_log_file = None

    def start(
        self, qemu: str, flash: Path, efuse: Path, live: bool, echo: bool
    ) -> None:
        # Unix socket paths are short (104 bytes on macOS): keep them out of deep build directories.
        self.sock_dir = Path(
            tempfile.mkdtemp(
                prefix="wg1200q-", dir="/tmp" if os.path.isdir("/tmp") else None
            )
        )
        cmd = qemu_command(qemu, flash, efuse, self.sock_dir, self.uart_log, live)
        log("QEMU command: " + " ".join(shlex.quote(c) for c in cmd))
        self._qemu_log_file = open(self.qemu_log, "wb")
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=self._qemu_log_file,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 20
        uart_sock, qmp_sock = self.sock_dir / "uart.sock", self.sock_dir / "qmp.sock"
        while not (uart_sock.exists() and qmp_sock.exists()):
            if self.proc.poll() is not None:
                raise QemuError(
                    f"QEMU exited immediately (code {self.proc.returncode}):\n{self.qemu_output()}"
                )
            if time.monotonic() > deadline:
                raise QemuError(
                    f"QEMU did not create its control sockets:\n{self.qemu_output()}"
                )
            time.sleep(0.05)
        self.uart = Uart(uart_sock, echo)
        self.qmp = Qmp(qmp_sock)
        self.qmp.execute("cont")

    def qemu_output(self) -> str:
        try:
            if self._qemu_log_file:
                self._qemu_log_file.flush()
            return self.qemu_log.read_text(errors="replace")[-4000:]
        except OSError:
            return ""

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        """Terminate OUR QEMU (and only it). Safe to call more than once."""
        if self.qmp:
            self.qmp.close()
            self.qmp = None
        if self.uart:
            self.uart.close()
            self.uart = None
        proc, self.proc = self.proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            log(f"QEMU pid {proc.pid} stopped")
        if self._qemu_log_file:
            self._qemu_log_file.close()
            self._qemu_log_file = None
        if self.sock_dir is not None:
            shutil.rmtree(self.sock_dir, ignore_errors=True)
            self.sock_dir = None


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------
def read_ppm(path: Path) -> tuple[int, int, bytes]:
    """Binary PPM (P6, maxval 255) as written by QEMU's screendump -> (w, h, RGB bytes)."""
    data = path.read_bytes()
    tokens: list[bytes] = []
    pos = 0
    while len(tokens) < 4:
        while pos < len(data) and data[pos : pos + 1].isspace():
            pos += 1
        if data[pos : pos + 1] == b"#":
            while pos < len(data) and data[pos : pos + 1] != b"\n":
                pos += 1
            continue
        end = pos
        while end < len(data) and not data[end : end + 1].isspace():
            end += 1
        if end == pos:
            raise QemuError(f"{path}: truncated PPM header")
        tokens.append(data[pos:end])
        pos = end
    pos += 1  # the single whitespace byte after maxval
    if tokens[0] != b"P6" or tokens[3] != b"255":
        raise QemuError(f"{path}: not an 8-bit binary PPM")
    width, height = int(tokens[1]), int(tokens[2])
    pixels = data[pos : pos + width * height * 3]
    if len(pixels) != width * height * 3:
        raise QemuError(f"{path}: PPM pixel data is truncated")
    return width, height, pixels


def write_png(path: Path, width: int, height: int, rgb: bytes) -> None:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload))
        )

    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(height))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def read_png_rgb(path: Path) -> tuple[int, int, bytes]:
    """Read an 8-bit RGB, non-interlaced PNG (what write_png writes) as (w, h, RGB bytes)."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise QemuError(f"{path}: not a PNG")
    pos, idat, header = 8, b"", None
    while pos + 8 <= len(data):
        length, tag = struct.unpack(">I4s", data[pos : pos + 8])
        payload = data[pos + 8 : pos + 8 + length]
        if (
            zlib.crc32(tag + payload)
            != struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])[0]
        ):
            raise QemuError(
                f"{path}: bad CRC in the {tag.decode('ascii', 'replace')} chunk"
            )
        if tag == b"IHDR":
            header = struct.unpack(">IIBBBBB", payload)
        elif tag == b"IDAT":
            idat += payload
        pos += 12 + length
    if header is None or header[2:] != (8, 2, 0, 0, 0):
        raise QemuError(f"{path}: not an 8-bit RGB non-interlaced PNG")
    width, height = header[0], header[1]
    raw = zlib.decompress(idat)
    stride = width * 3
    if len(raw) != (stride + 1) * height or any(
        raw[y * (stride + 1)] for y in range(height)
    ):
        raise QemuError(f"{path}: unexpected PNG scanline data")
    return (
        width,
        height,
        b"".join(
            raw[y * (stride + 1) + 1 : (y + 1) * (stride + 1)] for y in range(height)
        ),
    )


def frame_stats(width: int, height: int, rgb: bytes) -> tuple[int, float]:
    """(distinct colours, share of the most common colour) of a frame."""
    counts: dict[bytes, int] = {}
    for i in range(0, len(rgb), 3):
        px = rgb[i : i + 3]
        counts[px] = counts.get(px, 0) + 1
    return len(counts), max(counts.values()) / float(width * height)


def verify_frame(name: str, width: int, height: int, rgb: bytes) -> str:
    if (width, height) != LCD_SIZE:
        raise QemuError(
            f"{name}: the frame is {width}x{height}, not the {LCD_SIZE[0]}x{LCD_SIZE[1]} panel "
            "(the firmware did not set up the virtual panel)"
        )
    colours, dominant = frame_stats(width, height, rgb)
    if colours < 16 or dominant > 0.995:
        raise QemuError(
            f"{name}: a blank frame ({colours} colours, {dominant * 100:.1f}% one colour)"
        )
    return f"{width}x{height}, {colours} colours, {dominant * 100:.0f}% background"


def screendump(qmp: Qmp, out_png: Path) -> str:
    ppm = out_png.with_suffix(".ppm")
    ppm.unlink(missing_ok=True)
    qmp.execute("screendump", {"filename": str(ppm)})
    if not ppm.is_file():
        raise QemuError(f"QEMU did not write {ppm}")
    width, height, rgb = read_ppm(ppm)
    ppm.unlink()
    write_png(
        out_png, width, height, rgb
    )  # kept for inspection even when it fails the check below
    return verify_frame(out_png.name, width, height, rgb)


def contact_sheet(pngs: list[Path], out: Path, columns: int = 4) -> None:
    """All frames side by side, each with its name. Needs Pillow."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise QemuError(
            "the contact sheet needs Pillow (pip install pillow); the PNG files are complete",
            EXIT_ENV,
        ) from None
    pad, label_h = 16, 34
    w, h = LCD_SIZE
    rows = (len(pngs) + columns - 1) // columns
    sheet = Image.new(
        "RGB",
        (pad + columns * (w + pad), pad + rows * (h + label_h + pad)),
        (16, 20, 28),
    )
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.load_default(size=22)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    for i, png in enumerate(pngs):
        x = pad + (i % columns) * (w + pad)
        y = pad + (i // columns) * (h + label_h + pad)
        sheet.paste(Image.open(png).convert("RGB"), (x, y))
        draw.text(
            (x + 2, y + h + 4),
            png.stem.removeprefix("wg1200_"),
            fill=(220, 230, 240),
            font=font,
        )
    sheet.save(out, format="PNG", optimize=True)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def prepare(args: argparse.Namespace) -> tuple[str, Path, Path, Path, Partition]:
    qemu = find_qemu(args.qemu)
    build_dir = args.build_dir or (REPO_ROOT / ".pio" / "build" / args.env)
    bootloader, table, app = find_build(build_dir)
    flash, slot = compose_flash(
        bootloader.read_bytes(), table.read_bytes(), app.read_bytes(), args.slot
    )
    run_dir = args.run_dir or (build_dir / "qemu_run")
    run_dir.mkdir(parents=True, exist_ok=True)
    flash_path, efuse_path = run_dir / "flash.bin", run_dir / "efuse.bin"
    flash_path.write_bytes(flash)
    efuse_path.write_bytes(make_efuse())
    log(
        f"flash image: {bootloader.name} @ {BOOTLOADER_OFFSET:#x}, {table.name} @ {PARTITION_TABLE_OFFSET:#x} "
        f"(matches {PARTITIONS_CSV.name}), {app.name} ({app.stat().st_size:,} B) in `{slot.label}` @ {slot.offset:#x}"
    )
    return qemu, flash_path, efuse_path, run_dir, slot


def save_log(session: Session, dest: Path | None) -> str:
    text = (
        session.uart_log.read_text(errors="replace")
        if session.uart_log.is_file()
        else ""
    )
    if dest:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            "\n".join(plain(line) for line in text.splitlines()) + "\n",
            encoding="utf-8",
        )
        log(f"UART0 log: {dest}")
    return text


def run(args: argparse.Namespace, capture: bool, live: bool = False) -> int:
    qemu, flash, efuse, run_dir, slot = prepare(args)
    until = args.until
    out_dir: Path | None = getattr(args, "out", None)
    if capture and out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    session = Session(run_dir)

    def on_signal(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    pngs: list[Path] = []
    failure = ""
    try:
        session.start(qemu, flash, efuse, live, echo=args.verbose or live)
        assert session.uart is not None and session.qmp is not None
        log(
            f"booting (up to {args.timeout:.0f} s"
            + (
                ", until the UI has shown every scene)"
                if capture
                else f", until `{until}`)"
            )
        )
        deadline = time.monotonic() + args.timeout
        target = STAGE_NAMES.index(until)
        nxt, index, done = 0, 0, False
        while True:
            if live and not session.alive():
                log("QEMU exited (window closed)")
                break
            line = session.uart.next_line(
                index, min(deadline, time.monotonic() + 0.5) if live else deadline
            )
            if line is None:
                if live and time.monotonic() < deadline:
                    continue
                if not live:
                    failure = (
                        f"timeout after {args.timeout:.0f} s"
                        if not session.uart.closed
                        else "QEMU exited"
                    ) + f"\n--- QEMU ---\n{session.qemu_output()}"
                break
            index += 1
            if nxt > 0 and PANIC_RE.search(line):
                # Let the register dump and the backtrace arrive, then stop.
                time.sleep(1.0)
                failure = f"the firmware crashed: {line.strip()}"
                break
            while nxt < len(STAGES) and STAGES[nxt][2].search(line):
                log(f"stage `{STAGES[nxt][0]}`")
                nxt += 1
            shot = SHOT_RE.search(line)
            if shot and capture and out_dir:
                # Freeze the guest, so the frame saved is the one the firmware announced.
                session.qmp.execute("stop")
                png = out_dir / f"wg1200_{len(pngs) + 1:02d}_{shot.group(1)}.png"
                try:
                    info = screendump(session.qmp, png)
                finally:
                    session.qmp.execute("cont")
                log(f"captured {png}  ({info})")
                pngs.append(png)
            if DONE_RE.search(line):
                done = True
                if not live:
                    break
            if not capture and not live and nxt > target:
                break
        text = save_log(session, args.log)
    except QemuError as exc:
        save_log(session, args.log)
        raise exc
    finally:
        session.stop()

    if live:
        return 0
    status = report(check_boot_log(text, until), until, slot)
    if failure:
        log(f"FAIL: {failure}")
        status = EXIT_FAIL
    if capture:
        if not done and not failure:
            log(
                "FAIL: the firmware did not finish its scenes (`WG1200_QEMU: DONE` not seen)"
            )
            status = EXIT_FAIL
        if pngs and out_dir:
            sheet = out_dir / "wg1200_preview_sheet.png"
            contact_sheet(pngs, sheet)
            log(f"{len(pngs)} screen(s) in {out_dir}, preview sheet {sheet}")
        elif status == 0:
            log("FAIL: no screen was captured")
            status = EXIT_FAIL
    return status


def cmd_check_log(args: argparse.Namespace) -> int:
    return report(
        check_boot_log(args.file.read_text(errors="replace"), args.until), args.until
    )


def cmd_verify_png(args: argparse.Namespace) -> int:
    status = 0
    for path in args.files:
        try:
            width, height, rgb = read_png_rgb(path)
            log(f"ok   {path.name}: {verify_frame(path.name, width, height, rgb)}")
        except QemuError as exc:
            log(f"FAIL {exc}")
            status = EXIT_FAIL
    return status


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="command", required=True)

    def common(
        p: argparse.ArgumentParser, env: str, until: str, timeout: float
    ) -> None:
        p.add_argument(
            "--env",
            default=env,
            help=f"PlatformIO env whose build is booted (default {env})",
        )
        p.add_argument(
            "--build-dir",
            type=Path,
            help="its build directory (default .pio/build/<env>)",
        )
        p.add_argument(
            "--slot",
            default="ota_0",
            choices=["factory", "ota_0", "ota_1"],
            help="app partition the image is placed in and booted from (default ota_0)",
        )
        p.add_argument(
            "--until",
            default=until,
            choices=STAGE_NAMES,
            help=f"stage the boot must reach (default {until})",
        )
        p.add_argument(
            "--timeout",
            type=float,
            default=timeout,
            metavar="SEC",
            help=f"default {timeout:.0f}",
        )
        p.add_argument(
            "--log", type=Path, metavar="FILE", help="save UART0's output here"
        )
        p.add_argument(
            "--run-dir",
            type=Path,
            help="where flash.bin / efuse.bin go (default <build-dir>/qemu_run)",
        )
        p.add_argument(
            "--qemu",
            metavar="PATH",
            help="qemu-system-xtensa (default: WG1200_QEMU, PATH, ~/.espressif)",
        )
        p.add_argument(
            "-v", "--verbose", action="store_true", help="show the guest's UART output"
        )

    p = sub.add_parser("boot", help="check the boot stages of a build")
    common(p, HARDWARE_ENV, "app", 120)
    p = sub.add_parser(
        "capture", help="boot the QEMU build and save its screens as PNG"
    )
    common(p, QEMU_ENV, "ui", 600)
    p.add_argument(
        "--out", type=Path, required=True, metavar="DIR", help="PNG output directory"
    )
    p = sub.add_parser("live", help="the QEMU build in an SDL window")
    common(p, QEMU_ENV, "ui", 86400)
    p = sub.add_parser("check-log", help="check a saved UART log")
    p.add_argument("file", type=Path)
    p.add_argument("--until", default="app", choices=STAGE_NAMES)
    p = sub.add_parser(
        "verify-png", help="check that saved screens are non-blank 480x480 frames"
    )
    p.add_argument("files", type=Path, nargs="+")

    args = ap.parse_args(argv)
    try:
        if args.command == "boot":
            return run(args, capture=False)
        if args.command == "capture":
            return run(args, capture=True)
        if args.command == "live":
            return run(args, capture=False, live=True)
        if args.command == "check-log":
            return cmd_check_log(args)
        return cmd_verify_png(args)
    except QemuError as exc:
        print(f"[wg1200-qemu] ERROR: {exc}", file=sys.stderr, flush=True)
        return exc.code
    except KeyboardInterrupt as exc:
        print(
            f"\n[wg1200-qemu] interrupted ({exc or 'Ctrl-C'})",
            file=sys.stderr,
            flush=True,
        )
        return 130


if __name__ == "__main__":
    sys.exit(main())
