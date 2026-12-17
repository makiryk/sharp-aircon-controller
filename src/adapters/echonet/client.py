"""Small synchronous ECHONET Lite UDP adapter."""
import errno
import math
import socket
import time
from threading import Lock
from src.core.write_result import PREVIOUS, WriteResult
from src.domain.climate import AirconState, AirPurifierState

EHD = bytes.fromhex("1081")
SEOJ = bytes.fromhex("05ff01")
AIRCON = bytes.fromhex("013001")
AIR_PURIFIER = bytes.fromhex("013501")
PURIFIER_MODES = {name: bytes.fromhex("01010000" + code + "00" * 22)
                  for name, code in {"auto": "10", "sleep": "11", "pollen": "13",
                                     "quiet": "14", "medium": "15", "high": "16", "effective": "40"}.items()}
HUMIDIFICATION = {"on": bytes.fromhex("000900000000000000000000000000FF0000000000000000000000"),
                  "off": bytes.fromhex("000900000000000000000000000000000000000000000000000000")}
NODE_PROFILE = bytes.fromhex("0ef001")
MODES = {"other": 0x40, "auto": 0x41, "cool": 0x42, "heat": 0x43, "dry": 0x44, "fan": 0x45}
VOLUMES = {"auto": 0x41, "silent": 0x31, "low": 0x32, "med": 0x33, "high": 0x35}
# Reading supports all eight levels; writing keeps the existing representative codes.
VOLUME_LEVELS = dict(zip(range(0x31, 0x39),
                         ("silent", "low", "med", "med", "high", "high", "high", "high")))
DIRECTIONS = {"auto": 0x41, "horizontal": 0x42, "lower": 0x43}


# Byte offsets confirmed against an actual KI-LS50 device 0xF1 dump.
F1_ILLUMINANCE_OFFSET = 1
F1_TEMPERATURE_OFFSET = 3
F1_HUMIDITY_OFFSET = 4
F1_PM25_OFFSET = 28
F1_MIN_LENGTH = F1_PM25_OFFSET + 1


def encode_packet(tid, deoj, esv, properties, seoj=SEOJ):
    if len(deoj) != 3 or len(seoj) != 3 or not 1 <= len(properties) <= 255:
        raise ValueError("Invalid object or property count")
    return EHD + tid.to_bytes(2, "big") + seoj + deoj + bytes([esv, len(properties)]) + b"".join(
        bytes([epc, len(data)]) + data for epc, data in properties.items())


def decode_packet(data):
    if len(data) < 12 or data[:2] != EHD:
        raise ValueError("Invalid ECHONET header")
    properties = {}
    offset = 12
    for _ in range(data[11]):
        if offset + 2 > len(data):
            raise ValueError("Truncated property header")
        epc, size = data[offset:offset + 2]
        offset += 2
        if offset + size > len(data) or epc in properties:
            raise ValueError("Invalid property data")
        properties[epc] = data[offset:offset + size]
        offset += size
    if offset != len(data):
        raise ValueError("Trailing packet data")
    return dict(tid=int.from_bytes(data[2:4], "big"), seoj=data[4:7], deoj=data[7:10],
                esv=data[10], properties=properties)


def _value(properties, epc, mapping=None, optional=False, signed=False, default=None):
    data = properties.get(epc, b"")
    if len(data) != 1:
        if optional:
            return None
        raise ValueError(f"Missing property {epc:02x}")
    value = int.from_bytes(data, "big", signed=signed)
    if signed and not -127 <= value <= 125:
        if optional:
            return None
        raise ValueError("Unavailable temperature")
    if mapping is not None:
        codes = {v: k for k, v in mapping.items()}
        if mapping is VOLUMES:
            codes.update(VOLUME_LEVELS)
        if value in codes:
            return codes[value]
        if default is not None or optional:
            return default
        raise ValueError(f"Unknown property {epc:02x} value: {value:02x}")
    return value


class EchonetClient:
    """ECHONET Lite client.

    Real devices (SHARP aircon/purifier, verified 2026-10-31) send every response to UDP port 3610
    rather than to the request's source port, so requests are sent from a socket bound to 3610.
    Only one socket per host can own that port: if another process (e.g. the web UI while the
    daemon is polling) holds it, binding is retried until the request deadline.
    """

    def __init__(self, timeout=2.0, retries=2, mock_mode=False, bind_port=3610):
        if timeout <= 0 or not 0 <= retries <= 2:
            raise ValueError("Invalid timeout or retries")
        self.timeout, self.retries, self.mock_mode = timeout, retries, mock_mode
        self.bind_port = bind_port
        self._tid = 0
        self._lock = Lock()
        self._sock_lock = Lock()

    def _socket(self, deadline):
        """UDP socket bound to bind_port (0 = any port), waiting while another process holds it."""
        while True:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                if self.bind_port:
                    sock.bind(("", self.bind_port))
                return sock
            except OSError as e:
                sock.close()
                if e.errno not in (errno.EADDRINUSE, 10048) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def _next_tid(self):
        with self._lock:
            self._tid = (self._tid + 1) % 65536
            return self._tid

    def _request(self, ip, deoj, esv, properties):
        if not ip:
            raise ValueError("Device IP is not configured")
        tid = self._next_tid()
        packet = encode_packet(tid, deoj, esv, properties)
        for attempt in range(self.retries + 1):
            try:
                # Deadlines start only after this thread owns the port: time spent queued behind
                # another request must not eat into this request's response window.
                with self._sock_lock, self._socket(time.monotonic() + self.timeout) as sock:
                    sock.sendto(packet, (ip, 3610))
                    deadline = time.monotonic() + self.timeout
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("ECHONET response timed out")
                        sock.settimeout(remaining)
                        data, address = sock.recvfrom(65535)
                        try:
                            result = decode_packet(data)
                        except ValueError:
                            continue
                        if address != (ip, 3610) or result['tid'] != tid or result['seoj'] != deoj or result['deoj'] != SEOJ:
                            continue
                        # Get_SNA (0x52): the device answered but left unsupported properties empty.
                        if result['esv'] not in {0x62: (0x72, 0x52), 0x61: (0x71,)}[esv]:
                            raise ValueError("Device rejected ECHONET request")
                        if set(result['properties']) != set(properties):
                            raise ValueError("Incomplete ECHONET response")
                        return result['properties']
            except OSError:
                if attempt == self.retries:
                    raise

    def discover_devices(self, timeout=2.0):
        if self.mock_mode:
            return {"127.0.0.1": [AIRCON.hex(), AIR_PURIFIER.hex()]}
        if timeout <= 0:
            raise ValueError("Timeout must be positive")
        tid = self._next_tid()
        devices = {}
        with self._sock_lock, self._socket(time.monotonic() + timeout) as sock:
            sock.sendto(encode_packet(tid, NODE_PROFILE, 0x62, {0xD6: b""}), ("224.0.23.0", 3610))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                try:
                    data, address = sock.recvfrom(65535)
                except socket.timeout:
                    break
                try:
                    result = decode_packet(data)
                    if result['tid'] != tid or result['deoj'] != SEOJ or result['seoj'] != NODE_PROFILE or result['esv'] != 0x72 or address[1] != 3610:
                        continue
                    instances = result['properties'][0xD6]
                    if not instances or len(instances) != 1 + instances[0] * 3:
                        continue
                    objects = [instances[i:i+3].hex() for i in range(1, len(instances), 3)]
                    devices[address[0]] = sorted(set(devices.get(address[0], []) + objects))
                except (ValueError, KeyError):
                    continue
        return devices

    def get_aircon_state(self, ip):
        if self.mock_mode:
            return AirconState(True, "cool", 25, "auto", "auto", 27, 30, ip)
        p = self._request(ip, AIRCON, 0x62, dict.fromkeys([0x80, 0xB0, 0xB3, 0xA0, 0xA4, 0xBB, 0xBE], b""))
        # SHARP units leave A4 (vertical direction) empty, and report B3=0xFD (undefined) in auto mode.
        try:
            cf = self._request(ip, AIRCON, 0x62, {0xCF: b""}).get(0xCF)
        except (ValueError, OSError):
            cf = None
        target = _value(p, 0xB3, optional=True)
        return AirconState(_value(p, 0x80, {True: 0x30, False: 0x31}), _value(p, 0xB0, MODES, default="other"),
                           target if target is not None and 0 <= target <= 50 else None,
                           _value(p, 0xA0, VOLUMES, default="auto"), _value(p, 0xA4, DIRECTIONS, optional=True),
                           _value(p, 0xBB, signed=True), _value(p, 0xBE, signed=True, optional=True), ip,
                           plasmacluster={b"\x41": True, b"\x42": False}.get(cf))

    def set_aircon_state(self, ip, power=None, mode=None, temp=None, volume=None, direction=None, plasmacluster=None):
        p = {}
        for epc, value, mapping in [(0x80, power, {"on": 0x30, "off": 0x31}), (0xB0, mode, MODES),
                                    (0xA0, volume, VOLUMES), (0xA4, direction, DIRECTIONS),
                                    (0xCF, plasmacluster, {"on": 0x41, "off": 0x42})]:
            if value is not None:
                if value not in mapping:
                    raise ValueError(f"Unsupported property value: {value}")
                p[epc] = bytes([mapping[value]])
        if temp is not None:
            if not math.isfinite(temp) or not 0 <= temp <= 50 or int(temp) != temp:
                raise ValueError("ECHONET B3 requires integer Celsius in 0..50")
            p[0xB3] = bytes([int(temp)])
        fields = [k for k, v in dict(power=power, mode=mode, temp=temp, volume=volume,
                                      direction=direction, plasmacluster=plasmacluster).items() if v is not None]
        if p and not self.mock_mode:
            result = self._request(ip, AIRCON, 0x61, p)
            if any(data != b"" for data in result.values()):
                return WriteResult(failed=fields)
        return WriteResult(applied=fields)

    def set_air_purifier_state(self, ip, volume=None, humidification=None, mode=None):
        writes = []
        if volume is not None:
            if volume not in ("auto", "low", "med", "high"):
                raise ValueError("Unsupported air purifier volume")
            writes.append({0xA0: bytes([VOLUMES[volume]])})
        for value, mapping in ((humidification, HUMIDIFICATION), (mode, PURIFIER_MODES)):
            if value is not None:
                if value not in mapping:
                    raise ValueError("Unsupported air purifier setting")
                writes.append({0xF3: mapping[value]})
        fields = [k for k, v in dict(volume=volume, humidification=humidification, mode=mode).items() if v is not None]
        result = WriteResult()
        if writes and not self.mock_mode and not ip:
            raise ValueError("Device IP is not configured")
        for index, (field, properties) in enumerate(zip(fields, writes)):
            try:
                reply = {} if self.mock_mode else self._request(ip, AIR_PURIFIER, 0x61, properties)
            except ValueError:
                result.failed.append(field)
            except OSError:
                # A missing reply does not establish whether the device acted.
                result.unknown.append(field)
            else:
                if all(data == b"" for data in reply.values()):
                    result.applied.append(field)
                    continue
                result.failed.append(field)
            result.dropped.update(dict.fromkeys(fields[index + 1:], PREVIOUS))
            break
        return result

    def get_air_purifier_state(self, ip):
        if self.mock_mode:
            return AirPurifierState(True, "auto", 24, 55, "clean", ip, illuminance="bright", pm25=5)
        standard = dict.fromkeys([0x80, 0xA0, 0xBA, 0xBB, 0xC1], b"")
        try:
            p = self._request(ip, AIR_PURIFIER, 0x62, {**standard, 0xF1: b"", 0xF3: b""})
        except ValueError:
            p = self._request(ip, AIR_PURIFIER, 0x62, standard)
        data = p.get(0xF1, b"")
        temperature = _value(p, 0xBB, signed=True, optional=True)
        humidity = _value(p, 0xBA, optional=True)
        if humidity is not None and humidity > 100:
            humidity = None
        illuminance = pm25 = None
        # Partial/unsupported vendor payloads must not supply sensor readings.
        if len(data) >= F1_MIN_LENGTH:
            if temperature is None:
                temp = int.from_bytes(data[F1_TEMPERATURE_OFFSET:F1_TEMPERATURE_OFFSET + 1], "big", signed=True)
                temperature = temp if -127 <= temp <= 125 else None
            if humidity is None:
                value = data[F1_HUMIDITY_OFFSET]
                humidity = value if 0 <= value <= 100 else None
            illuminance = {0: "bright", 1: "dark"}.get(data[F1_ILLUMINANCE_OFFSET])
            value = data[F1_PM25_OFFSET]
            pm25 = value if 0 <= value <= 255 else None
        return AirPurifierState(_value(p, 0x80, {True: 0x30, False: 0x31}), _value(p, 0xA0, VOLUMES, default="auto"),
            temperature, humidity,
            _value(p, 0xC1, {"dirty": 0x41, "clean": 0x42}, optional=True) or "clean", ip, illuminance=illuminance, pm25=pm25,
            humidifying={HUMIDIFICATION["on"]: True, HUMIDIFICATION["off"]: False}.get(p.get(0xF3)))
