#!/usr/bin/env python3
"""Passively capture and display common Modbus RTU transactions."""

import datetime
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional


READ_FUNCTIONS = {1, 2, 3, 4}
SINGLE_WRITES = {5, 6}
MULTIPLE_WRITES = {15, 16}
FUNCTION_NAMES = {
    1: "Read coils",
    2: "Read discrete inputs",
    3: "Read holding registers",
    4: "Read input registers",
    5: "Write coil",
    6: "Write register",
    15: "Write coils",
    16: "Write registers",
}
CLOCK_REGISTERS = {46: "year", 47: "month/day", 48: "hour/minute", 49: "seconds"}
RESPONSE_TIMEOUT = 0.1
PARTIAL_FRAME_TIMEOUT = 0.5


def modbus_crc(data):
    """Return the Modbus RTU CRC-16."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def word(data):
    return int.from_bytes(data, "big")


def request_details(frame):
    function = frame[1]
    address = word(frame[2:4])
    value = word(frame[4:6])
    name = FUNCTION_NAMES[function]
    if function in READ_FUNCTIONS or function in MULTIPLE_WRITES:
        return f"{name}: address {address}, count {value}"
    clock = f" ({CLOCK_REGISTERS[address]})" if function == 6 and address in CLOCK_REGISTERS else ""
    return f"{name}: address {address}{clock}, value {value}"


@dataclass
class Transaction:
    number: int
    timestamp: datetime.datetime
    device: int
    details: str
    request: bytes
    status: str
    response: bytes = b""
    response_details: str = ""
    started: float = 0.0
    request_started: float = 0.0
    response_ms: Optional[float] = None


class RtuDecoder:
    """Decode supported RTU frames without relying on USB byte timing."""

    def __init__(self, on_transaction, on_warning, timeout=RESPONSE_TIMEOUT):
        self.on_transaction = on_transaction
        self.on_warning = on_warning
        self.timeout = timeout
        self.buffer = bytearray()
        self.timestamps = []
        self.arrival_times = []
        self.last_byte_at = None
        self.discarded = bytearray()
        self.pending = None
        self.number = 0

    def emit(self, transaction):
        self.on_transaction(replace(transaction))

    def feed(self, byte, timestamp, now):
        self.buffer.append(byte)
        self.timestamps.append(timestamp)
        self.arrival_times.append(now)
        self.last_byte_at = now
        self._drain(now)

    def tick(self, now):
        if self.buffer and self.last_byte_at is not None and now - self.last_byte_at >= PARTIAL_FRAME_TIMEOUT:
            self._drain(now, final=True)
            self._report_discarded()
        if self.pending and self.pending.status == "PENDING" and now - self.pending.started >= self.timeout:
            self.pending.status = "NO RESPONSE SEEN"
            self.pending.response_details = f"No matching response within {self.timeout:g} seconds"
            self.emit(self.pending)

    def finish(self, now):
        self._drain(now, final=True)
        self._report_discarded()
        if self.pending and self.pending.status == "PENDING":
            self.pending.status = "CAPTURE ENDED"
            self.pending.response_details = "Stopped before response or timeout"
            self.emit(self.pending)
        self.pending = None

    def _report_discarded(self):
        if self.discarded:
            self.on_warning(
                f"Unparsed/incomplete bytes (possible unsupported function, corruption or capture boundary): "
                f"{self.discarded.hex(' ')}"
            )
            self.discarded.clear()

    def _sizes(self):
        if len(self.buffer) < 2:
            return [], True
        unit, function = self.buffer[:2]
        if unit > 247:
            return [], False
        if function in READ_FUNCTIONS:
            sizes = [(8, "request")]
            if len(self.buffer) >= 3:
                count = self.buffer[2]
                if 1 <= count <= 250 and (function not in (3, 4) or count % 2 == 0):
                    sizes.append((5 + count, "response"))
            return sizes, len(self.buffer) < 3
        if function in SINGLE_WRITES:
            return [(8, "single")], False
        if function in MULTIPLE_WRITES:
            sizes = [(8, "response")]
            if len(self.buffer) >= 7:
                count = self.buffer[6]
                if 1 <= count <= 246:
                    sizes.append((9 + count, "request"))
            return sizes, len(self.buffer) < 7
        if function & 0x80 and function & 0x7F in FUNCTION_NAMES:
            return [(5, "exception")], False
        return [], False

    def _valid(self, frame, kind):
        if modbus_crc(frame) != 0:
            return False
        function = frame[1]
        if kind == "request" and function in READ_FUNCTIONS:
            return frame[0] != 0 and 1 <= word(frame[4:6]) <= (2000 if function in (1, 2) else 125)
        if kind == "request" and function in MULTIPLE_WRITES:
            quantity, count = word(frame[4:6]), frame[6]
            return (1 <= quantity <= (1968 if function == 15 else 123)
                    and count == ((quantity + 7) // 8 if function == 15 else quantity * 2))
        return True

    def _matches(self, frame, kind):
        if not self.pending:
            return False
        request = self.pending.request
        if frame[0] != request[0]:
            return False
        if kind == "exception":
            return frame[1] == (request[1] | 0x80)
        if frame[1] != request[1]:
            return False
        if kind == "single":
            return frame == request
        if kind == "response" and frame[1] in READ_FUNCTIONS:
            count = word(request[4:6])
            expected = (count + 7) // 8 if frame[1] in (1, 2) else count * 2
            return frame[2] == expected
        return kind == "response" and frame[1] in MULTIPLE_WRITES and frame[:6] == request[:6]

    def _drain(self, now, final=False):
        while self.buffer:
            sizes, header_incomplete = self._sizes()
            candidates = []
            for size, kind in sizes:
                if len(self.buffer) >= size:
                    frame = bytes(self.buffer[:size])
                    if self._valid(frame, kind):
                        candidates.append((size, kind, frame))
            if candidates:
                matching = [candidate for candidate in candidates if self._matches(candidate[2], candidate[1])]
                size, kind, frame = (matching or candidates)[0]
                timestamp = self.timestamps[0]
                frame_started = self.arrival_times[0]
                del self.buffer[:size]
                del self.timestamps[:size]
                del self.arrival_times[:size]
                self._report_discarded()
                self._frame(frame, kind, timestamp, frame_started, now)
            elif not final and (header_incomplete or any(len(self.buffer) < size for size, _ in sizes)):
                break
            else:
                self.discarded.append(self.buffer.pop(0))
                del self.timestamps[0]
                del self.arrival_times[0]
                if len(self.discarded) >= 64:
                    self._report_discarded()

    def _frame(self, frame, kind, timestamp, frame_started, now):
        if self._matches(frame, kind):
            transaction = self.pending
            transaction.response = frame
            transaction.response_ms = (frame_started - transaction.request_started) * 1000
            late = transaction.status == "NO RESPONSE SEEN"
            if kind == "exception":
                transaction.status = "EXCEPTION"
                transaction.response_details = f"Modbus exception code {frame[2]}"
            else:
                transaction.status = "LATE RESPONSE" if late else "RESPONSE SEEN"
                if frame[1] in (3, 4):
                    values = [word(frame[i:i + 2]) for i in range(3, len(frame) - 2, 2)]
                    transaction.response_details = "Values: " + ", ".join(map(str, values))
                elif frame[1] in SINGLE_WRITES:
                    transaction.response_details = "Identical echo; response direction cannot be verified"
                else:
                    transaction.response_details = "Matching response"
            self.emit(transaction)
            self.pending = None
            return

        if kind in ("response", "exception"):
            self.number += 1
            self.emit(Transaction(
                self.number, timestamp, frame[0], f"Unmatched function {frame[1]:02X}",
                b"", "UNMATCHED FRAME", response=frame,
                response_details="No matching request observed",
            ))
            return

        if self.pending:
            if self.pending.status == "PENDING":
                self.pending.status = "NO RESPONSE SEEN"
                self.pending.response_details = "Another request was observed first"
                self.emit(self.pending)
            self.pending = None
        self.number += 1
        broadcast = frame[0] == 0
        transaction = Transaction(
            self.number, timestamp, frame[0], request_details(frame), frame,
            "BROADCAST" if broadcast else "PENDING", started=now, request_started=frame_started,
            response_details="No response expected" if broadcast else "",
        )
        self.emit(transaction)
        if not broadcast:
            self.pending = transaction


def capture(port_name, events, stop):
    try:
        import serial
    except ImportError:
        events.put(("error", "pyserial is not installed. Run: python -m pip install pyserial"))
        events.put(("stopped", None))
        return

    decoder = RtuDecoder(
        lambda transaction: events.put(("transaction", transaction)),
        lambda warning: events.put(("warning", warning)),
    )
    filename = (
        f"rs485-capture-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%S.%fZ}"
        f"-{uuid.uuid4().hex[:8]}.log"
    )
    path = Path.cwd() / filename
    try:
        with serial.Serial(port_name, 9600, bytesize=8, parity="N", stopbits=1, timeout=0.01) as port:
            with path.open("x", encoding="utf-8", buffering=1) as log:
                events.put(("started", str(path)))
                while not stop.is_set():
                    byte = port.read(1)
                    now = time.monotonic()
                    if byte:
                        timestamp = datetime.datetime.now(datetime.timezone.utc)
                        print(timestamp.isoformat(), byte.hex(), file=log)
                        decoder.feed(byte[0], timestamp, now)
                    decoder.tick(now)
    except (OSError, ValueError, serial.SerialException) as error:
        events.put(("error", f"Capture failed: {error}"))
    finally:
        decoder.finish(time.monotonic())
        events.put(("stopped", None))


def main():
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError:
        print("Tkinter is required to run the graphical monitor.", file=sys.stderr)
        return 1

    try:
        root = tk.Tk()
    except tk.TclError as error:
        print(f"Unable to open the graphical display: {error}", file=sys.stderr)
        return 1
    root.title("Passive RS-485 Modbus monitor")
    root.geometry("1250x650")
    port = tk.StringVar(value=sys.argv[1] if len(sys.argv) > 1 else "")
    status = tk.StringVar(value="Enter the serial port and start capture. No data is sent.")
    log_path = tk.StringVar(value="Raw log: not started")
    events = queue.Queue()
    stop = threading.Event()
    worker = None
    closing = False
    warning_number = 0

    controls = ttk.Frame(root, padding=8)
    controls.pack(fill="x")
    ttk.Label(controls, text="Serial port:").pack(side="left")
    port_entry = ttk.Entry(controls, textvariable=port, width=35)
    port_entry.pack(side="left", padx=5)

    columns = ("time", "device", "operation", "status", "response_ms", "response", "request_hex", "response_hex")
    tree = ttk.Treeview(root, columns=columns, show="headings")
    for name, title, width in (
        ("time", "Time (UTC)", 180), ("device", "ID", 45),
        ("operation", "Request", 300), ("status", "Status", 150),
        ("response_ms", "Response time (ms)", 130),
        ("response", "Response / note", 260), ("request_hex", "Request bytes", 220),
        ("response_hex", "Response bytes", 220),
    ):
        tree.heading(name, text=title)
        tree.column(name, width=width, minwidth=40)
    tree.tag_configure("PENDING", background="#fff2b3")
    tree.tag_configure("NO RESPONSE SEEN", background="#ffb5b5")
    tree.tag_configure("EXCEPTION", background="#ffb5b5")
    tree.tag_configure("LATE RESPONSE", background="#ffdfaa")
    tree.tag_configure("CAPTURE ENDED", background="#ffdfaa")
    tree.tag_configure("UNMATCHED FRAME", background="#ffdfaa")
    tree.tag_configure("RESPONSE SEEN", background="#d7f2d3")
    scroll_y = ttk.Scrollbar(root, orient="vertical", command=tree.yview)
    scroll_x = ttk.Scrollbar(root, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
    scroll_y.pack(side="right", fill="y")
    scroll_x.pack(side="bottom", fill="x")
    tree.pack(fill="both", expand=True, padx=8)
    ttk.Label(root, textvariable=log_path, padding=(8, 2)).pack(fill="x")
    ttk.Label(root, textvariable=status, padding=(8, 4)).pack(fill="x")

    def start_capture():
        nonlocal worker
        if not port.get().strip():
            messagebox.showerror("Serial port required", "Enter the serial port name.")
            return
        stop.clear()
        tree.delete(*tree.get_children())
        start_button.config(state="disabled")
        stop_button.config(state="normal")
        port_entry.config(state="disabled")
        status.set("Opening serial port...")
        worker = threading.Thread(target=capture, args=(port.get().strip(), events, stop), daemon=True)
        worker.start()

    def stop_capture():
        stop.set()
        stop_button.config(state="disabled")
        status.set("Stopping capture...")

    start_button = ttk.Button(controls, text="Start", command=start_capture)
    start_button.pack(side="left", padx=3)
    stop_button = ttk.Button(controls, text="Stop", command=stop_capture, state="disabled")
    stop_button.pack(side="left", padx=3)
    ttk.Label(controls, text=f"9600 8N1 | {RESPONSE_TIMEOUT:g} s response timeout | passive receive only").pack(side="left", padx=12)

    def process_events():
        nonlocal warning_number
        while True:
            try:
                kind, item = events.get_nowait()
            except queue.Empty:
                break
            if kind == "transaction":
                values = (
                    item.timestamp.isoformat(timespec="milliseconds"), item.device, item.details,
                    item.status, f"{item.response_ms:.1f}" if item.response_ms is not None else "",
                    item.response_details, item.request.hex(" "), item.response.hex(" "),
                )
                row = str(item.number)
                if tree.exists(row):
                    tree.item(row, values=values, tags=(item.status,))
                else:
                    tree.insert("", "end", iid=row, values=values, tags=(item.status,))
                    children = tree.get_children()
                    if len(children) > 5000:
                        tree.delete(children[0])
                tree.see(row)
            elif kind == "started":
                log_path.set(f"Raw log: {item}")
                status.set("Capturing. Red means no matching response was observed.")
            elif kind == "warning":
                status.set(item)
                warning_number += 1
                tree.insert("", "end", iid=f"warning-{warning_number}", tags=("UNMATCHED FRAME",),
                            values=("", "", "Unparsed bytes", "CHECK CAPTURE", "", item, "", ""))
                children = tree.get_children()
                if len(children) > 5000:
                    tree.delete(children[0])
            elif kind == "error":
                status.set(item)
                messagebox.showerror("Capture error", item)
            elif kind == "stopped":
                start_button.config(state="normal")
                stop_button.config(state="disabled")
                port_entry.config(state="normal")
                if not status.get().startswith("Capture failed") and "not installed" not in status.get():
                    status.set("Capture stopped. See the raw log path above.")
        if closing:
            if worker and worker.is_alive():
                root.after(100, process_events)
            else:
                root.destroy()
        else:
            root.after(100, process_events)

    def close():
        nonlocal closing
        closing = True
        stop.set()
        start_button.config(state="disabled")
        stop_button.config(state="disabled")
        status.set("Stopping capture...")

    root.protocol("WM_DELETE_WINDOW", close)
    root.after(100, process_events)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
