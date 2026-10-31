import socket
from unittest.mock import MagicMock, patch
import pytest
from src.adapters.echonet.client import (EchonetClient, encode_packet, decode_packet, AIRCON, SEOJ, NODE_PROFILE)


def test_packet_bytes():
    packet = encode_packet(1, AIRCON, 0x62, {0x80: b""})
    assert packet.hex() == "1081000105ff0101300162018000"
    assert decode_packet(packet)["properties"] == {0x80: b""}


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
    sock = udp_socket([(b"bad", ("192.0.2.1", 3610)), (response, ("192.0.2.1", 3610))])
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


def test_set_ack_and_payload():
    response = encode_packet(1, SEOJ, 0x71, {0x80: b"", 0xB3: b""}, seoj=AIRCON)
    sock = udp_socket([(response, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient().set_aircon_state("192.0.2.1", power="on", temp=25)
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
        0xBB: bytes([temperature]), 0xC1: b"A"}, seoj=AIR_PURIFIER)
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
        assert EchonetClient().set_aircon_state("192.0.2.1", power="off")


def test_get_sna_from_real_sharp_units():
    # Captured 2026-10-31: aircon in auto mode (B3=0xFD, A4 unsupported) and purifier without sensors.
    from src.adapters.echonet.client import AIR_PURIFIER
    aircon = encode_packet(1, SEOJ, 0x52, {0x80: b"\x30", 0xB0: b"\x41", 0xB3: b"\xfd", 0xA0: b"\x41",
                                           0xA4: b"", 0xBB: b"\x1a", 0xBE: b"\x12"}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(aircon, ("192.0.2.1", 3610))])):
        state = EchonetClient().get_aircon_state("192.0.2.1")
    assert (state.operation_mode, state.target_temperature, state.air_direction) == ("auto", None, None)
    assert (state.internal_temperature, state.outdoor_temperature) == (26, 18)
    purifier = encode_packet(2, SEOJ, 0x52, {0x80: b"\x30", 0xA0: b"\x41", 0xBA: b"", 0xBB: b"", 0xC1: b""},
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
        assert EchonetClient().set_aircon_state("192.0.2.1", power="off")
    sock.bind.assert_called_once_with(("", 3610))


def test_bind_waits_while_port_is_busy():
    import errno
    busy, free = MagicMock(), udp_socket([(encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON),
                                           ("192.0.2.1", 3610))])
    busy.bind.side_effect = OSError(errno.EADDRINUSE, "in use")
    with patch("socket.socket", side_effect=[busy, free]), patch("time.sleep"):
        assert EchonetClient().set_aircon_state("192.0.2.1", power="off")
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
        assert client.set_aircon_state("192.0.2.1", power="off")
    assert real_time.monotonic() - started >= 0.35


def test_bind_port_zero_skips_bind():
    response = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    sock = udp_socket([(response, ("192.0.2.1", 3610))])
    with patch("socket.socket", return_value=sock):
        assert EchonetClient(bind_port=0).set_aircon_state("192.0.2.1", power="off")
    sock.bind.assert_not_called()


def test_incomplete_ack():
    packet = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(packet, ("192.0.2.1", 3610))])), pytest.raises(ValueError):
        EchonetClient().set_aircon_state("192.0.2.1", power="on", temp=25)
