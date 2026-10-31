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


def test_incomplete_ack():
    packet = encode_packet(1, SEOJ, 0x71, {0x80: b""}, seoj=AIRCON)
    with patch("socket.socket", return_value=udp_socket([(packet, ("192.0.2.1", 3610))])), pytest.raises(ValueError):
        EchonetClient().set_aircon_state("192.0.2.1", power="on", temp=25)
