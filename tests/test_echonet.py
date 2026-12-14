import socket
from unittest.mock import MagicMock, patch
import pytest
from src.adapters.echonet.client import (EchonetClient, encode_packet, decode_packet, AIRCON, AIR_PURIFIER, SEOJ, NODE_PROFILE)


@pytest.mark.parametrize("reply,field", [({0xF3: b"x"}, "failed"), (TimeoutError(), "unknown")])
def test_purifier_partial_write(reply, field):
    client = EchonetClient()
    client._request = MagicMock(side_effect=[{0xA0: b""}, reply])
    report = client.set_air_purifier_state("127.0.0.1", "low", "on", "sleep").report()
    assert client._request.call_count == 2
    assert report["applied"] == ["volume"] and report[field] == ["humidification"]
    assert report["dropped"] == {"mode": "前の項目の失敗"}


def test_packet_bytes():
    packet = encode_packet(1, AIRCON, 0x62, {0x80: b""})
    assert packet.hex() == "1081000105ff0101300162018000"
    assert decode_packet(packet)["properties"] == {0x80: b""}


@pytest.mark.parametrize("length", [0, 1, 4, 5, 28, 29])
def test_purifier_f1_partial_payload(length):
    data = bytearray(29)
    data[1], data[3], data[4], data[28] = 1, 251, 65, 23
    client = EchonetClient()
    client._request = MagicMock(return_value={0x80: b"0", 0xA0: b"A", 0xF1: bytes(data[:length])})
    state = client.get_air_purifier_state("192.0.2.1")
    assert state.illuminance == ("dark" if length >= 29 else None)
    assert state.temperature == (-5 if length >= 29 else None)
    assert state.humidity == (65 if length >= 29 else None)
    assert state.pm25 == (23 if length >= 29 else None)
    assert 0xF1 in client._request.call_args.args[3]


def test_purifier_f1_standard_priority_and_invalid_humidity():
    client = EchonetClient()
    data = bytearray(29)
    data[1], data[3], data[4] = 2, 20, 255
    properties = {0x80: b"0", 0xA0: b"A", 0xBB: b"\x19", 0xBA: b"\x32", 0xF1: bytes(data)}
    client._request = MagicMock(return_value=properties)
    state = client.get_air_purifier_state("192.0.2.1")
    assert (state.temperature, state.humidity, state.illuminance) == (25, 50, None)
    properties[0xBA] = b""
    assert client.get_air_purifier_state("192.0.2.1").humidity is None


@pytest.mark.parametrize("error", [ValueError("unsupported")])
def test_purifier_f1_unsupported_fallback(error):
    client = EchonetClient()
    client._request = MagicMock(side_effect=[error, {0x80: b"0", 0xA0: b"A"}])
    state = client.get_air_purifier_state("192.0.2.1")
    assert state.is_on and state.pm25 is None
    assert 0xF1 not in client._request.call_args.args[3]


@pytest.mark.parametrize("packet", [b"", bytes.fromhex("1081000105ff0101300172018002ff"), bytes.fromhex("1081000105ff01013001720180"), bytes.fromhex("1081000105ff01013001720000")])
def test_invalid_packets(packet):
    with pytest.raises(ValueError):
        decode_packet(packet)


def udp_socket(responses):
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.recvfrom.side_effect = responses
    return sock


def test_get_aircon_and_ignore_unrelated():
    properties = {0x80: b"0", 0xB0: b"B", 0xB3: b"\x19", 0xA0: b"A", 0xA4: b"B", 0xBB: b"\x1b", 0xBE: b"\xfb"}
    response = encode_packet(1, SEOJ, 0x72, properties, seoj=AIRCON)
    sock = udp_socket([(b"bad", ("192.0.2.1", 3610)), (response, ("192.0.2.1", 3610)),
        (encode_packet(2, SEOJ, 0x72, {0xCF: b"A"}, seoj=AIRCON), ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        state = EchonetClient().get_aircon_state("192.0.2.1")
    assert state.operation_mode == "cool"
    assert state.internal_temperature == 27
    assert state.outdoor_temperature == -5


def test_timeout_retries():
    sock = udp_socket([socket.timeout()] * 3)
    with patch("socket.socket", return_value=sock), pytest.raises(TimeoutError):
        EchonetClient().get_aircon_state("192.0.2.1")
    assert sock.sendto.call_count == 3


@pytest.mark.parametrize("mode,volume,expected_mode,expected_volume", [
    (0x40, 0x31, "other", "silent"),
    (0x40, 0x32, "other", "low"),
    (0x40, 0x33, "other", "med"),
    (0x40, 0x34, "other", "med"),
    (0x40, 0x35, "other", "high"),
    (0x40, 0x36, "other", "high"),
    (0x40, 0x37, "other", "high"),
    (0x40, 0x38, "other", "high"),
    (0xFF, 0x38, "other", "high"),
    (0x42, 0xFF, "cool", "auto"),
    (0xFF, 0xFF, "other", "auto"),
])
def test_sharp_aircon_modes_and_volume_levels(mode, volume, expected_mode, expected_volume):
    # Values reported by AC-R56ATC / AC-R22AW, including unsupported A4 and BE.
    packet = encode_packet(1, SEOJ, 0x52, {
        0x80: b"\x30", 0xB0: bytes([mode]), 0xB3: b"\x19",
        0xA0: bytes([volume]), 0xA4: b"", 0xBB: b"\x18", 0xBE: b"\x7e",
    }, seoj=AIRCON)
    cf = encode_packet(2, SEOJ, 0x52, {0xCF: b""}, seoj=AIRCON)
    sock = udp_socket([(packet, ("192.0.2.1", 3610)), (cf, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        state = EchonetClient().get_aircon_state("192.0.2.1")
    assert state.is_on
    assert (state.operation_mode, state.air_volume) == (expected_mode, expected_volume)
    assert (state.target_temperature, state.internal_temperature) == (25, 24)
    assert (state.air_direction, state.outdoor_temperature) == (None, None)


@pytest.mark.parametrize("volume,code", [("auto", 0x41), ("silent", 0x31),
    ("low", 0x32), ("med", 0x33), ("high", 0x35)])
def test_set_other_mode_and_representative_volume(volume, code):
    client = EchonetClient()
    client._request = MagicMock(return_value={0xB0: b"", 0xA0: b""})
    assert client.set_aircon_state("192.0.2.1", mode="other", volume=volume).applied
    assert client._request.call_args.args[3] == {0xB0: b"\x40", 0xA0: bytes([code])}


def test_purifier_unknown_volume_falls_back_to_auto():
    client = EchonetClient()
    client._request = MagicMock(return_value={0x80: b"0", 0xA0: b"\xff"})
    assert client.get_air_purifier_state("192.0.2.1").air_volume == "auto"


def test_set_ack_and_payload():
    response = encode_packet(1, SEOJ, 0x71, {0x80: b"", 0xB3: b""}, seoj=AIRCON)
    sock = udp_socket([(response, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient().set_aircon_state("192.0.2.1", power="on", temp=25).applied
    assert decode_packet(sock.sendto.call_args.args[0])["properties"] == {0x80: b"0", 0xB3: b"\x19"}


def test_discovery():
    packet = encode_packet(1, SEOJ, 0x72, {0xD6: b"\x01" + AIRCON}, seoj=NODE_PROFILE)
    sock = udp_socket([(packet, ("192.0.2.1", 3610)), socket.timeout()])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient().discover_devices() == {"192.0.2.1": ["013001"]}


@pytest.mark.parametrize("kwargs", [{"temp": 24.5}, {"temp": float("nan")}, {"mode": "invalid"}, {"direction": "upper"}])
def test_invalid_set(kwargs):
    with pytest.raises(ValueError):
        EchonetClient(mock_mode=True).set_aircon_state("", **kwargs)


def test_rejected_response():
    packet = encode_packet(1, SEOJ, 0x51, {0x80: b""}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(packet, ("192.0.2.1", 3610))])), pytest.raises(ValueError):
        EchonetClient().set_aircon_state("192.0.2.1", power="on")


@pytest.mark.parametrize("humidity,temperature,expected_humidity,expected_temp", [(55, 24, 55, 24), (255, 128, None, None)])
def test_purifier_response(humidity, temperature, expected_humidity, expected_temp):
    from src.adapters.echonet.client import AIR_PURIFIER
    packet = encode_packet(1, SEOJ, 0x72, {0x80: b"0", 0xA0: b"A", 0xBA: bytes([humidity]),
        0xBB: bytes([temperature]), 0xC1: b"A", 0xF1: b"", 0xF3: b""}, seoj=AIR_PURIFIER)
    with patch("socket.socket", return_value=udp_socket([(packet, ("192.0.2.1", 3610))])):
        state = EchonetClient().get_air_purifier_state("192.0.2.1")
    assert state.humidity == expected_humidity
    assert state.temperature == expected_temp
    assert state.air_quality == "dirty"


def test_wrong_tid_and_source_are_ignored():
    wrong_tid = encode_packet(2, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    valid = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    sock = udp_socket([(wrong_tid, ("192.0.2.1", 3610)), (valid, ("192.0.2.2", 3610)), (valid, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient().set_aircon_state("192.0.2.1", power="off").applied


def test_get_sna_from_real_sharp_units():
    # Captured 2026-10-31: aircon in auto mode (B3=0xFD, A4 unsupported) and purifier without sensors.
    from src.adapters.echonet.client import AIR_PURIFIER
    aircon = encode_packet(1, SEOJ, 0x52, {0x80: b"\x30", 0xB0: b"\x41", 0xB3: b"\xfd", 0xA0: b"\x41",
                                           0xA4: b"", 0xBB: b"\x1a", 0xBE: b"\x12"}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(aircon, ("192.0.2.1", 3610)),
        (encode_packet(2, SEOJ, 0x52, {0xCF: b""}, seoj=AIRCON), ("192.0.2.1", 3610))])):
        state = EchonetClient().get_aircon_state("192.0.2.1")
    assert (state.operation_mode, state.target_temperature, state.air_direction) == ("auto", None, None)
    assert (state.internal_temperature, state.outdoor_temperature) == (26, 18)
    purifier = encode_packet(2, SEOJ, 0x52, {0x80: b"\x30", 0xA0: b"\x41", 0xBA: b"", 0xBB: b"", 0xC1: b"", 0xF1: b"", 0xF3: b""},
                             seoj=AIR_PURIFIER)
    client = EchonetClient()
    client._tid = 1
    with patch("socket.socket", return_value=udp_socket([(purifier, ("192.0.2.1", 3610))])):
        p = client.get_air_purifier_state("192.0.2.1")
    assert (p.is_on, p.air_volume, p.temperature, p.humidity, p.air_quality) == (True, "auto", None, None, "clean")


def test_set_sna_is_rejected():
    packet = encode_packet(1, SEOJ, 0x51, {0xA4: b"\x41"}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(packet, ("192.0.2.1", 3610))])), pytest.raises(ValueError):
        EchonetClient().set_aircon_state("192.0.2.1", direction="auto")


def test_requests_are_sent_from_port_3610():
    # Real devices answer to UDP 3610, not to the request's source port.
    response = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    sock = udp_socket([(response, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient().set_aircon_state("192.0.2.1", power="off").applied
    sock.bind.assert_called_once_with(("", 3610))


def test_bind_waits_while_port_is_busy():
    import errno
    busy, free = MagicMock(), udp_socket([(encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON),
                                           ("192.0.2.1", 3610))])
    busy.bind.side_effect = OSError(errno.EADDRINUSE, "in use")
    with patch("socket.socket", side_effect=[busy, free]), patch("time.sleep"):
        assert EchonetClient().set_aircon_state("192.0.2.1", power="off").applied
    busy.close.assert_called_once()


def test_waiting_for_the_port_does_not_consume_the_response_window():
    import threading
    import time as real_time
    response = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    sock = udp_socket([(response, ("192.0.2.1", 3610))])
    client = EchonetClient(timeout=0.2, retries=0)
    client._sock_lock.acquire()
    threading.Timer(0.4, client._sock_lock.release).start()  # another request holds the port for 2x timeout
    started = real_time.monotonic()
    with patch("socket.socket", return_value=sock):
        assert client.set_aircon_state("192.0.2.1", power="off").applied
    assert real_time.monotonic() - started >= 0.35


def test_bind_port_zero_skips_bind():
    response = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    sock = udp_socket([(response, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient(bind_port=0).set_aircon_state("192.0.2.1", power="off").applied
    sock.bind.assert_not_called()


def test_incomplete_ack():
    packet = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(packet, ("192.0.2.1", 3610))])), pytest.raises(ValueError):
        EchonetClient().set_aircon_state("192.0.2.1", power="on", temp=25)


@pytest.mark.parametrize("length", [0, 1, 4, 5, 28, 29, 40])
def test_purifier_vendor_payload_minimum_length(length):
    data = bytearray(length)
    for offset, value in ((1, 1), (3, 24), (4, 55), (28, 255)):
        if offset < length:
            data[offset] = value
    client = EchonetClient()
    with patch.object(client, "_request", return_value={0x80: b"0", 0xA0: b"A", 0xF1: bytes(data)}):
        state = client.get_air_purifier_state("192.0.2.1")
    readings = state.temperature, state.humidity, state.illuminance, state.pm25
    assert readings == ((24, 55, "dark", 255) if length >= 29 else (None, None, None, None))


@pytest.mark.parametrize("temp,expected", [(128, None), (129, -127), (125, 125), (126, None), (127, None)])
def test_purifier_vendor_temperature_range(temp, expected):
    data = bytearray(29)
    data[3], data[4] = temp, 101
    client = EchonetClient()
    with patch.object(client, "_request", return_value={0x80: b"0", 0xA0: b"A", 0xF1: bytes(data)}):
        state = client.get_air_purifier_state("192.0.2.1")
    assert state.temperature == expected
    assert state.humidity is None


def test_purifier_standard_values_take_precedence_over_vendor_data():
    client = EchonetClient()
    with patch.object(client, "_request", return_value={
        0x80: b"0", 0xA0: b"A", 0xBB: bytes([25]), 0xBA: bytes([60]), 0xF1: bytes(29)}):
        state = client.get_air_purifier_state("192.0.2.1")
    assert (state.temperature, state.humidity) == (25, 60)


@pytest.mark.parametrize("error", [ValueError("unsupported"), OSError("offline"), TimeoutError("timeout")])
def test_purifier_vendor_fallback_only_for_value_error(error):
    client = EchonetClient()
    with patch.object(client, "_request", side_effect=[error, {0x80: b"0", 0xA0: b"A"}]) as request:
        if isinstance(error, ValueError):
            state = client.get_air_purifier_state("192.0.2.1")
            assert state.temperature is None
            assert request.call_count == 2
            assert 0xF1 not in request.call_args.args[3]
        else:
            with pytest.raises(type(error)) as caught:
                client.get_air_purifier_state("192.0.2.1")
            assert caught.value is error
            assert request.call_count == 1
        assert 0xF1 in request.call_args_list[0].args[3]


@pytest.mark.parametrize("raw,expected", [(b"A", True), (b"B", False), (b"", None), (b"x", None)])
def test_plasmacluster_read(raw, expected):
    client = EchonetClient()
    client._request = MagicMock(side_effect=[{0x80: b"0", 0xB0: b"B", 0xB3: b"\x19",
        0xA0: b"A", 0xBB: b"\x1b"}, {0xCF: raw}])
    assert client.get_aircon_state("192.0.2.1").plasmacluster is expected
    assert client._request.call_args.args[3] == {0xCF: b""}


@pytest.mark.parametrize("action,raw", [("on", b"A"), ("off", b"B")])
def test_plasmacluster_write(action, raw):
    client = EchonetClient()
    client._request = MagicMock(return_value={0xCF: b""})
    assert client.set_aircon_state("192.0.2.1", plasmacluster=action).applied
    assert client._request.call_args.args[2:] == (0x61, {0xCF: raw})


@pytest.mark.parametrize("mode,code", [("auto", "10"), ("sleep", "11"), ("pollen", "13"),
    ("quiet", "14"), ("medium", "15"), ("high", "16"), ("effective", "40")])
def test_purifier_modes(mode, code):
    client = EchonetClient()
    client._request = MagicMock(return_value={0xF3: b""})
    assert client.set_air_purifier_state("192.0.2.1", mode=mode).applied
    assert client._request.call_args.args[2:] == (0x61, {0xF3: bytes.fromhex("01010000" + code + "00" * 22)})


@pytest.mark.parametrize("action", ["on", "off"])
def test_humidification_write_and_read(action):
    client = EchonetClient()
    payload = bytes.fromhex("000900000000000000000000000000" + ("FF" if action == "on" else "00") + "0000000000000000000000")
    client._request = MagicMock(return_value={0xF3: b""})
    assert client.set_air_purifier_state("192.0.2.1", humidification=action).applied
    assert client._request.call_args.args[2:] == (0x61, {0xF3: payload})
    client._request.return_value = {0x80: b"0", 0xA0: b"A", 0xF3: payload}
    assert client.get_air_purifier_state("192.0.2.1").humidifying is (action == "on")


def test_purifier_all_settings_validate_before_write():
    client = EchonetClient()
    client._request = MagicMock()
    with pytest.raises(ValueError):
        client.set_air_purifier_state("192.0.2.1", volume="auto", humidification="on", mode="invalid")
    client._request.assert_not_called()
    client._request.return_value = {0xF3: b""}
    assert client.set_air_purifier_state("192.0.2.1", humidification="on", mode="effective").applied
    assert client._request.call_count == 2


def test_plasmacluster_optional_timeout():
    client = EchonetClient()
    client._request = MagicMock(side_effect=[{0x80: b"0", 0xB0: b"B", 0xB3: b"\x19",
        0xA0: b"A", 0xBB: b"\x1b"}, TimeoutError()])
    assert client.get_aircon_state("192.0.2.1").plasmacluster is None


def test_purifier_setc_sna():
    packet = encode_packet(1, SEOJ, 0x51, {0xA0: b""}, seoj=AIR_PURIFIER)
    sock = udp_socket([(packet, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        result = EchonetClient().set_air_purifier_state("192.0.2.1", "low", "on")
    assert result.failed == ["volume"] and not result.unknown
    assert list(result.dropped) == ["humidification"]
    sock.sendto.assert_called_once()


def test_purifier_missing_ip():
    with pytest.raises(ValueError, match="IP"):
        EchonetClient().set_air_purifier_state("", "low")
    assert not EchonetClient().set_air_purifier_state("").failed
    assert EchonetClient(mock_mode=True).set_air_purifier_state("", "low").applied == ["volume"]
