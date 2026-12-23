"""Tuya Beacon P1 frame construction, parsing, and BlueZ advertising transport."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import socket
import struct
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

DELTA = 0x9E3779B9
MASK32 = 0xFFFFFFFF

TUYA_BEACON_P1_COMPANY_ID = 0xD007  # 07 d0 LE on air (53255 in Tuya SDK)
TUYA_BEACON_P1_CMD_REPLY_GROUP = 0x04
TUYA_BEACON_P1_SUBCMD_SN_REPLY = 0x00
TUYA_BEACON_P1_CMD_DP_UPLOAD = (0x05, 0x06)

MGMT_EV_CMD_COMPLETE = 0x0001
MGMT_EV_CMD_STATUS = 0x0002
MGMT_OP_READ_COMMANDS = 0x0002
MGMT_OP_READ_INDEX_LIST = 0x0003
MGMT_OP_READ_INFO = 0x0004
MGMT_SETTING_POWERED = 1 << 0
MGMT_SETTING_LE = 1 << 9
MGMT_OP_READ_ADV_FEATURES = 0x003D
MGMT_OP_REMOVE_ADVERTISING = 0x003F
MGMT_OP_ADD_EXT_ADV_PARAMS = 0x0054
MGMT_OP_ADD_EXT_ADV_DATA = 0x0055
MGMT_ADV_PARAM_TIMEOUT = 1 << 13
MGMT_ADV_PARAM_INTERVALS = 1 << 14
# 0x00A0..0x00C0 in BLE 0.625 ms slots = 100..120 ms (valid for non-connectable
# advertising on both BLE 4.x and 5.x controllers).
ADV_MIN_INTERVAL = 0x00A0
ADV_MAX_INTERVAL = 0x00C0
FALLBACK_MIN_FRAME_SECONDS = 1.6
HCI_CHANNEL_CONTROL = 3
HCI_DEV_NONE = 0xFFFF
_LOGGER = logging.getLogger(__name__)


def normalize_mac(mac: str) -> bytes:
    """Parse a 6-byte Bluetooth MAC address into raw bytes."""
    cleaned = mac.replace(":", "").replace("-", "").replace(" ", "").lower()
    raw = bytes.fromhex(cleaned)
    if len(raw) != 6:
        raise ValueError("MAC address must contain exactly 6 bytes (12 hex digits)")
    return raw


def format_mac(mac_bytes: bytes) -> str:
    """Format a 6-byte MAC address as uppercase colon-separated hex."""
    if len(mac_bytes) != 6:
        raise ValueError("MAC address must be exactly 6 bytes")
    return ":".join(f"{byte:02X}" for byte in mac_bytes)


def crc8(data: bytes) -> int:
    """Return Tuya P1 CRC-8 (polynomial 0x07, init 0x00)."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) & 0xFF) ^ 0x07 if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def adv_name_from_mac(mac_bytes: bytes) -> str:
    """Return the 8-byte ASCII advertised local name derived from a bulb MAC."""
    if len(mac_bytes) != 6:
        raise ValueError("MAC address must be exactly 6 bytes")
    return base64.b64encode(mac_bytes)[:8].decode("ascii")


def prefix_from_mac(mac_bytes: bytes) -> str:
    """Return the normal P1 2-byte header (0x07 + CRC-8(MAC)) as hex."""
    if len(mac_bytes) != 6:
        raise ValueError("MAC address must be exactly 6 bytes")
    return f"07{crc8(mac_bytes):02x}"


def _tag(frame: bytes) -> int:
    """Return the Tuya P1 CRC-8 for one unencrypted Beacon frame.

    The command byte is deliberately excluded.  This is how the Tuya client
    builds its 16-byte encrypted P1 payload: CRC-8/poly-0x07 over bytes 1..13.
    """
    if len(frame) != 14:
        raise ValueError("P1 CRC input must be exactly 14 bytes")
    return crc8(frame[1:])


def _xxtea_encrypt(data: bytes, key: bytes) -> bytes:
    """Encrypt with the big-endian XXTEA variant used by Tuya Beacon P1."""
    words = [int.from_bytes(data[offset : offset + 4], "big") for offset in range(0, 16, 4)]
    key_words = [int.from_bytes(key[offset : offset + 4], "big") for offset in range(0, 16, 4)]
    total = 0
    z = words[-1]
    for _ in range(6 + 52 // len(words)):
        total = (total + DELTA) & MASK32
        e = (total >> 2) & 3
        for position in range(len(words) - 1):
            y = words[position + 1]
            mix = (
                ((z >> 5 ^ y << 2) + (y >> 3 ^ z << 4))
                ^ ((total ^ y) + (key_words[(position & 3) ^ e] ^ z))
            ) & MASK32
            words[position] = (words[position] + mix) & MASK32
            z = words[position]
        y = words[0]
        position = len(words) - 1
        mix = (
            ((z >> 5 ^ y << 2) + (y >> 3 ^ z << 4))
            ^ ((total ^ y) + (key_words[(position & 3) ^ e] ^ z))
        ) & MASK32
        words[position] = (words[position] + mix) & MASK32
        z = words[position]
    return b"".join(word.to_bytes(4, "big") for word in words)


def _xxtea_decrypt(data: bytes, key: bytes) -> bytes:
    """Decrypt with the big-endian XXTEA variant used by Tuya Beacon P1."""
    words = [int.from_bytes(data[offset : offset + 4], "big") for offset in range(0, 16, 4)]
    key_words = [int.from_bytes(key[offset : offset + 4], "big") for offset in range(0, 16, 4)]
    n = len(words)
    rounds = 6 + 52 // n
    total = (rounds * DELTA) & MASK32
    y = words[0]
    while total != 0:
        e = (total >> 2) & 3
        for position in range(n - 1, 0, -1):
            z = words[position - 1]
            mix = (
                ((z >> 5 ^ y << 2) + (y >> 3 ^ z << 4))
                ^ ((total ^ y) + (key_words[(position & 3) ^ e] ^ z))
            ) & MASK32
            words[position] = (words[position] - mix) & MASK32
            y = words[position]
        z = words[n - 1]
        position = 0
        mix = (
            ((z >> 5 ^ y << 2) + (y >> 3 ^ z << 4))
            ^ ((total ^ y) + (key_words[(position & 3) ^ e] ^ z))
        ) & MASK32
        words[0] = (words[0] - mix) & MASK32
        y = words[0]
        total = (total - DELTA) & MASK32
    return b"".join(word.to_bytes(4, "big") for word in words)


def parse_beacon_packet(
    manufacturer_data: bytes,
    key: str,
    expected_mac_crc: int,
    expected_mac: bytes | None = None,
) -> dict[str, object] | None:
    """Decode and authenticate a Tuya Beacon P1 0xD007 advertisement.

    Layout after the 2-byte little-endian company ID (0xD007 -> 07 d0):
      [0]     (version << 6) | cmd  (version must be 0)
      [1:7]   6-byte bulb MAC (CRC-8 must match expected_mac_crc)
      [7:11]  4-byte big-endian response SN
      [11:27] 16-byte XXTEA ciphertext (plaintext[0:4] == response SN)

    Decoded packet kinds:
      - cmd == 4, plaintext[4] == 0x00: {"kind": "sn_reply", "mac", "recv_sn", "bulb_sn"}
      - cmd in (5, 6):                  {"kind": "dp_upload", "mac", "cmd", "recv_sn",
                                         "dp_id", "dp_type", "dp_data"}
      - any other authenticated frame:  {"kind": "other", "mac", "cmd", "recv_sn", "payload"}
    """
    if len(manufacturer_data) != 27:
        return None
    header = manufacturer_data[0]
    if ((header >> 6) & 0x03) != 0:
        return None
    cmd = header & 0x3F
    mac = manufacturer_data[1:7]
    if expected_mac is not None and mac != expected_mac:
        return None
    if crc8(mac) != expected_mac_crc:
        return None
    key_bytes = key.encode("ascii")
    if len(key_bytes) != 16:
        return None
    recv_sn_bytes = manufacturer_data[7:11]
    ciphertext = manufacturer_data[11:27]
    plain = _xxtea_decrypt(ciphertext, key_bytes)
    if plain[0:4] != recv_sn_bytes:
        return None
    recv_sn = int.from_bytes(recv_sn_bytes, "big")
    body = plain[4:14]

    if cmd == TUYA_BEACON_P1_CMD_REPLY_GROUP and body[0] == TUYA_BEACON_P1_SUBCMD_SN_REPLY:
        bulb_sn = int.from_bytes(body[1:4], "big")
        return {"kind": "sn_reply", "mac": mac, "recv_sn": recv_sn, "bulb_sn": bulb_sn}

    if cmd in TUYA_BEACON_P1_CMD_DP_UPLOAD:
        dp_id = body[0]
        dp_type = body[1]
        dp_len = body[2]
        if dp_len <= 7:
            return {
                "kind": "dp_upload",
                "mac": mac,
                "cmd": cmd,
                "recv_sn": recv_sn,
                "dp_id": dp_id,
                "dp_type": dp_type,
                "dp_data": body[3 : 3 + dp_len],
            }

    return {"kind": "other", "mac": mac, "cmd": cmd, "recv_sn": recv_sn, "payload": body}


def parse_sn_reply(
    manufacturer_data: bytes,
    key: str,
    expected_mac_crc: int,
    expected_mac: bytes | None = None,
) -> tuple[int, int] | None:
    """Decode a Tuya Beacon P1 SnReplyResp from 0xD007 manufacturer data."""
    parsed = parse_beacon_packet(manufacturer_data, key, expected_mac_crc, expected_mac)
    if parsed is None or parsed["kind"] != "sn_reply":
        return None
    return int(parsed["recv_sn"]), int(parsed["bulb_sn"])


def parse_tx_uuid_frame(
    uuid_str: str, key: str, expected_mac_crc: int
) -> dict[str, int | bytes] | None:
    """Decode a Tuya Beacon P1 command frame advertised as a 128-bit Service UUID.

    BlueZ presents the 16 raw bytes from AD type 0x07 in reversed order as a
    standard UUID string (UUID.bytes[::-1] restores the exact transmitted bytes).
    """
    try:
        parsed_uuid = uuid.UUID(uuid_str)
    except ValueError:
        return None
    key_bytes = key.encode("ascii")
    if len(key_bytes) != 16:
        return None
    for candidate in (parsed_uuid.bytes[::-1], parsed_uuid.bytes_le, parsed_uuid.bytes):
        plain = _xxtea_decrypt(candidate, key_bytes)
        if (
            plain[1] == expected_mac_crc
            and crc8(plain[1:14]) == plain[14]
            and plain[15] in (0x00, 0x80)
        ):
            return {
                "cmd": plain[0],
                "counter": int.from_bytes(plain[2:5], "big"),
                "flag": plain[15],
                "body": plain[5:14],
            }
    return None


def _klv(command: str, value: int | tuple[int, int, int] | None) -> bytes:
    if command == "bootstrap":
        # Tuya P1 ping frame sent before regular 0x07 control after power loss
        # or to request a SnReplyResp with the bulb's current 24-bit counter.
        return bytes((2, 0, 0))
    if command == "on":
        return bytes((1, 1, 1, 1))
    if command == "off":
        return bytes((1, 1, 1, 0))
    if command == "work_mode":
        if not isinstance(value, int) or not 0 <= value <= 3:
            raise ValueError("work_mode must be 0..3 (0=white, 1=colour, 2=scene, 3=music)")
        return bytes((2, 4, 1, value))
    if command == "brightness":
        if not isinstance(value, int) or not 10 <= value <= 1000:
            raise ValueError("brightness must be 10..1000")
        return bytes((3, 2, 4)) + value.to_bytes(4, "big")
    if command == "temperature":
        if not isinstance(value, int) or not 0 <= value <= 1000:
            raise ValueError("temperature must be 0..1000")
        return bytes((4, 2, 4)) + value.to_bytes(4, "big")
    if command == "time_sync":
        if not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
            raise ValueError("time_sync must be a Unix timestamp in seconds")
        return bytes((18, 0, 6, 0, 100)) + value.to_bytes(4, "big")
    if command == "countdown":
        if not isinstance(value, int) or not 0 <= value <= 86400:
            raise ValueError("countdown must be 0..86400 seconds")
        return bytes((7, 2, 4)) + value.to_bytes(4, "big")
    if command == "color":
        if not isinstance(value, tuple) or len(value) != 3:
            raise ValueError("color must be a (hue, sat, val) tuple")
        hue, sat, val = value
        if not (0 <= hue <= 360 and 0 <= sat <= 100 and 0 <= val <= 100):
            raise ValueError("color must be hue 0..360, sat 0..100, val 0..100")
        return bytes((11, 0, 4)) + hue.to_bytes(2, "big") + bytes((sat, val))
    raise ValueError(f"unsupported command: {command}")


def build_advertising_data(
    key: str,
    prefix: str,
    counter: int,
    command: str,
    value: int | tuple[int, int, int] | None = None,
    *,
    adv_name: str,
) -> bytes:
    """Build one complete 31-byte BLE advertising payload for a P1 command."""
    key_bytes = key.encode("ascii")
    prefix_bytes = bytes.fromhex(prefix)
    name_bytes = adv_name.encode("ascii")
    if len(key_bytes) != 16:
        raise ValueError("Beacon key must contain exactly 16 ASCII characters")
    if len(prefix_bytes) != 2:
        raise ValueError("prefix must contain exactly four hexadecimal digits")
    if len(name_bytes) != 8:
        raise ValueError("advertised local name must contain exactly 8 ASCII characters")
    if not 0 <= counter <= 0xFFFFFF:
        raise ValueError("counter must be 0..16777215")

    raw = (prefix_bytes + counter.to_bytes(3, "big") + _klv(command, value)).ljust(14, b"\0")
    plaintext = raw + _tag(raw).to_bytes(1, "big") + b"\0"
    encrypted = _xxtea_encrypt(plaintext, key_bytes)
    return b"\x02\x01\x01\x09\x09" + name_bytes + b"\x11\x07" + encrypted


class ManagementError(RuntimeError):
    """BlueZ rejected a specific management command."""

    def __init__(self, opcode: int, status: int) -> None:
        self.opcode = opcode
        self.status = status
        super().__init__(f"BlueZ Management 0x{opcode:04x} failed: 0x{status:02x}")


def _management_command(sock: socket.socket, adapter: int, opcode: int, params: bytes) -> bytes:
    deadline = time.monotonic() + 3.0
    sock.settimeout(3.0)
    sock.send(struct.pack("<HHH", opcode, adapter, len(params)) + params)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Bluetooth management reply timed out")
        sock.settimeout(remaining)
        packet = sock.recv(4096)
        if not packet:
            raise ConnectionError("Bluetooth management socket closed")
        if len(packet) < 9:
            continue
        event, index, length, response_opcode, status = struct.unpack_from("<HHHHB", packet)
        if index != adapter or response_opcode != opcode or len(packet) != 6 + length:
            continue
        if event not in (MGMT_EV_CMD_COMPLETE, MGMT_EV_CMD_STATUS):
            continue
        if status:
            raise ManagementError(opcode, status)
        if event == MGMT_EV_CMD_COMPLETE:
            return packet[9:]


@contextmanager
def _management_socket() -> Iterator[socket.socket]:
    if os.name != "posix" or not hasattr(socket, "AF_BLUETOOTH"):
        raise RuntimeError("Tuya Beacon P1 transmission requires Linux Bluetooth support")
    with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI) as sock:
        sock.bind((HCI_DEV_NONE, HCI_CHANNEL_CONTROL))
        yield sock


def _adapter_indexes(sock: socket.socket) -> tuple[int, ...]:
    data = _management_command(sock, HCI_DEV_NONE, MGMT_OP_READ_INDEX_LIST, b"")
    count = int.from_bytes(data[:2], "little")
    if len(data) != 2 + 2 * count:
        raise RuntimeError("Invalid BlueZ controller list")
    return tuple(sorted(struct.unpack_from(f"<{count}H", data, 2)))


def detect_adapters() -> tuple[int, ...]:
    """List local Linux controllers without changing their settings."""
    with _management_socket() as sock:
        return _adapter_indexes(sock)


def _advertising_slots(sock: socket.socket, adapter: int) -> tuple[int, int, list[int]]:
    """Return flags, total slots and free instance numbers."""
    data = _management_command(sock, adapter, MGMT_OP_READ_ADV_FEATURES, b"")
    if len(data) < 8 or len(data) != 8 + data[7]:
        raise RuntimeError("Invalid BlueZ advertising capabilities")
    flags, max_length, _, capacity, _ = struct.unpack_from("<IBBBB", data)
    if max_length < 31 or not capacity:
        raise ManagementError(MGMT_OP_READ_ADV_FEATURES, 0x0C)
    free = [slot for slot in range(1, capacity + 1) if slot not in data[8:]]
    return flags, capacity, free


@dataclass(frozen=True)
class AdapterInfo:
    """Non-identifying local controller capabilities and availability."""

    status: str
    indexes: tuple[int, ...] | None = None
    powered: bool | None = None
    low_energy: bool | None = None
    slots: int | None = None
    free_slots: int | None = None
    interval_control: bool | None = None
    selected: int | None = None
    identity: str | None = field(default=None, repr=False)


def error_reason(error: Exception) -> str:
    """Use the same failure categories for actions and diagnostics."""
    if isinstance(error, ManagementError):
        return {
            0x01: "unsupported",
            0x07: "adapter_busy",
            0x08: "adapter_timeout",
            0x0A: "adapter_busy",
            0x0C: "unsupported",
            0x0F: "adapter_off",
            0x11: "adapter_missing",
            0x12: "adapter_off",
            0x14: "permission_denied",
        }.get(error.status, "send_failed")
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, TimeoutError):
        return "adapter_timeout"
    return "send_failed"


def _controller_id(info: bytes) -> str | None:
    """Keep a local fingerprint of the controller address out of diagnostics."""
    if len(info) < 17:
        raise RuntimeError("Invalid BlueZ controller information")
    address = info[:6]
    return hashlib.sha256(address).hexdigest() if any(address) else None


def _select_controller(
    sock: socket.socket,
    indexes: tuple[int, ...],
    preferred: int,
    automatic: bool,
    identity: str | None,
) -> tuple[int, bytes] | None:
    """Follow a known local controller. Never guess between multiple alternatives."""
    if automatic and identity:
        for index in sorted(indexes, key=lambda n: n != preferred):
            info = _management_command(sock, index, MGMT_OP_READ_INFO, b"")
            if _controller_id(info) == identity:
                return index, info
        return None
    if preferred not in indexes:
        if not automatic or len(indexes) != 1:
            return None
        preferred = indexes[0]
    return preferred, _management_command(sock, preferred, MGMT_OP_READ_INFO, b"")


def probe_adapter(
    adapter: int, automatic: bool = False, identity: str | None = None
) -> AdapterInfo:
    """Check readiness using read-only management operations. Never advertise."""
    indexes = None
    powered = low_energy = None
    try:
        with _management_socket() as sock:
            indexes = _adapter_indexes(sock)
            selected = _select_controller(sock, indexes, adapter, automatic, identity)
            if selected is None:
                return AdapterInfo("adapter_missing", indexes)
            adapter, info = selected
            controller = _controller_id(info)
            supported, current = struct.unpack_from("<II", info, 9)
            powered = bool(current & MGMT_SETTING_POWERED)
            low_energy = bool(current & MGMT_SETTING_LE)
            if not supported & MGMT_SETTING_LE:
                return AdapterInfo("unsupported", indexes, powered, low_energy)
            if not powered:
                return AdapterInfo("adapter_off", indexes, powered, low_energy)
            if not low_energy:
                return AdapterInfo("le_disabled", indexes, powered, low_energy)

            data = _management_command(sock, HCI_DEV_NONE, MGMT_OP_READ_COMMANDS, b"")
            if len(data) < 4:
                raise RuntimeError("Invalid BlueZ command list")
            count, events = struct.unpack_from("<HH", data)
            if len(data) != 4 + 2 * (count + events):
                raise RuntimeError("Invalid BlueZ command list")
            commands = struct.unpack_from(f"<{count}H", data, 4)
            if not {
                MGMT_OP_READ_ADV_FEATURES,
                MGMT_OP_ADD_EXT_ADV_PARAMS,
                MGMT_OP_ADD_EXT_ADV_DATA,
                MGMT_OP_REMOVE_ADVERTISING,
            }.issubset(commands):
                return AdapterInfo("unsupported", indexes, powered, low_energy)
            flags, capacity, free = _advertising_slots(sock, adapter)
            return AdapterInfo(
                "ready" if free else "adapter_busy",
                indexes,
                powered,
                low_energy,
                capacity,
                len(free),
                bool(flags & MGMT_ADV_PARAM_INTERVALS),
                adapter if automatic else None,
                controller if automatic else None,
            )
    except (OSError, RuntimeError) as error:
        return AdapterInfo(error_reason(error), indexes, powered, low_energy)


def transmit(
    adapter: int, advertising_data: bytes, seconds: float, identity: str | None = None
) -> bool:
    """Advertise one legacy P1 frame and report whether cleanup succeeded."""
    if not 0 <= adapter < HCI_DEV_NONE or len(advertising_data) != 31 or not 0 < seconds <= 2:
        raise ValueError("Invalid Bluetooth adapter, frame or duration")

    with _management_socket() as sock:
        if identity is not None:
            info = _management_command(sock, adapter, MGMT_OP_READ_INFO, b"")
            if _controller_id(info) != identity:
                raise ManagementError(MGMT_OP_READ_INFO, 0x11)
        flags, _, free = _advertising_slots(sock, adapter)
        if not free:
            raise ManagementError(MGMT_OP_READ_ADV_FEATURES, 0x0A)
        # Other clients commonly allocate from the bottom.
        instance = free[-1]
        fast = bool(flags & MGMT_ADV_PARAM_INTERVALS)
        timeout_flag = flags & MGMT_ADV_PARAM_TIMEOUT

        def configure(use_intervals: bool) -> bytes:
            # Limit the lifetime in the kernel even if the process exits mid-command.
            params = struct.pack(
                "<BIHHIIb",
                instance,
                timeout_flag | (MGMT_ADV_PARAM_INTERVALS if use_intervals else 0),
                0,
                5 if timeout_flag else 0,
                ADV_MIN_INTERVAL if use_intervals else 0,
                ADV_MAX_INTERVAL if use_intervals else 0,
                0,
            )
            return _management_command(sock, adapter, MGMT_OP_ADD_EXT_ADV_PARAMS, params)

        try:
            result = configure(fast)
        except ManagementError as error:
            # Only unsupported/invalid interval parameters justify this fallback.
            if not fast or error.status not in (0x0C, 0x0D):
                raise
            fast = False
            result = configure(False)
        if not result or result[0] != instance:
            raise RuntimeError("BlueZ did not confirm the requested advertising instance")

        released = True
        try:
            data = bytes((instance, len(advertising_data), 0)) + advertising_data
            _management_command(sock, adapter, MGMT_OP_ADD_EXT_ADV_DATA, data)
            time.sleep(seconds if fast else max(seconds, FALLBACK_MIN_FRAME_SECONDS))
        finally:
            try:
                _management_command(sock, adapter, MGMT_OP_REMOVE_ADVERTISING, bytes((instance,)))
            except (RuntimeError, OSError) as error:
                released = False
                _LOGGER.warning("Could not release advertising instance %d: %s", instance, error)
        return released
