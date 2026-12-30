"""Parse a synthetic mode response without opening a serial device."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from protocol import command_mode, frame

raw = frame(0x30, bytes(4) + bytes.fromhex("00 01 32 03 00"))
reply = command_mode(raw)
print(f"mode={reply.mode:02X}h, buzzer={reply.buzzer_on}, raw={reply.raw.hex(' ')}")
