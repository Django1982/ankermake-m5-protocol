import socket

from socket import AF_INET
from types import SimpleNamespace

import pytest

from libflagship.cyclic import CyclicU16
from libflagship.pppp import (
    Aabb,
    Duid,
    FileTransfer,
    Host,
    Message,
    P2PCmdType,
    PktDevLgnCrc,
    PktDrw,
    PktDrwAck,
    PktLanSearch,
    PktPunchPkt,
    PktSessionReady,
    Type,
    Version,
    Xzyh,
)
from libflagship.ppppapi import (
    AnkerPPPPBaseApi,
    Channel,
    FileUploadInfo,
    PPPP_LAN_PORT,
    PPPP_SOCKET_RCVBUF,
    PPPP_SOCKET_SNDBUF,
    PPPPState,
)


def _host(addr="192.168.1.25", port=32108):
    return Host(afam=AF_INET, port=port, addr=addr)


def _duid():
    return Duid(prefix="ABCDEF1", serial=123456, check="CHK01")


def test_host_and_duid_round_trip():
    host = _host()
    duid = _duid()

    parsed_host, rest = Host.parse(host.pack())
    parsed_duid, rest_duid = Duid.parse(duid.pack())

    assert rest == b""
    assert rest_duid == b""
    assert parsed_host.addr == "192.168.1.25"
    assert parsed_host.port == 32108
    assert str(parsed_duid) == "ABCDEF1-123456-CHK01"


def test_xzyh_round_trip():
    pkt = Xzyh(
        cmd=P2PCmdType.P2P_JSON_CMD,
        len=4,
        unk0=1,
        unk1=2,
        chan=3,
        sign_code=4,
        unk3=5,
        dev_type=6,
        data=b"ping",
    )

    parsed, rest = Xzyh.parse(pkt.pack())

    assert rest == b""
    assert parsed.cmd == P2PCmdType.P2P_JSON_CMD
    assert parsed.chan == 3
    assert parsed.data == b"ping"


def test_aabb_crc_round_trip():
    header = Aabb(frametype=FileTransfer.DATA, sn=7, pos=1024, len=4)
    packet = header.pack_with_crc(b"data")

    parsed_header, parsed_data, rest = Aabb.parse_with_crc(packet)

    assert rest == b""
    assert parsed_header.frametype == FileTransfer.DATA
    assert parsed_header.sn == 7
    assert parsed_header.pos == 1024
    assert parsed_data == b"data"


def test_message_parse_round_trip_for_basic_packets():
    lan = PktLanSearch()
    drw = PktDrw(chan=1, index=42, data=b"chunk")
    ack = PktDrwAck(chan=1, count=2, acks=[1, 2])

    parsed_lan, lan_rest = Message.parse(lan.pack())
    parsed_drw, drw_rest = Message.parse(drw.pack())
    parsed_ack, ack_rest = Message.parse(ack.pack())

    assert isinstance(parsed_lan, PktLanSearch)
    assert lan_rest == b""
    assert isinstance(parsed_drw, PktDrw)
    assert drw_rest == b""
    assert parsed_drw.index == 42
    assert parsed_drw.data == b"chunk"
    assert isinstance(parsed_ack, PktDrwAck)
    assert ack_rest == b""
    assert parsed_ack.acks == [1, 2]


def test_encrypted_pppp_packets_round_trip():
    dev_login = PktDevLgnCrc(
        duid=_duid(),
        nat_type=1,
        version=Version(major=1, minor=2, patch=3),
        host=_host(),
    )
    session_ready = PktSessionReady(
        duid=_duid(),
        handle=12,
        max_handles=16,
        active_handles=3,
        startup_ticks=99,
        b1=1,
        b2=2,
        b3=3,
        b4=4,
        addr_local=_host("192.168.1.10", 32108),
        addr_wan=_host("10.0.0.25", 32100),
        addr_relay=_host("8.8.8.8", 32100),
    )

    parsed_login, login_rest = Message.parse(dev_login.pack())
    parsed_ready, ready_rest = Message.parse(session_ready.pack())

    assert isinstance(parsed_login, PktDevLgnCrc)
    assert login_rest == b""
    assert parsed_login.version.patch == 3
    assert parsed_login.host.addr == "192.168.1.25"
    assert isinstance(parsed_ready, PktSessionReady)
    assert ready_rest == b""
    assert parsed_ready.handle == 12
    assert parsed_ready.addr_relay.addr == "8.8.8.8"


def test_file_upload_info_sanitizes_filename_and_generates_md5():
    info = FileUploadInfo.from_data(
        b"gcode-data",
        "../../dangerous file?.gcode",
        user_name="alice",
        user_id="user-1",
        machine_id="machine-1",
    )

    assert info.name == "dangerous_file_.gcode"
    assert info.size == 10
    assert info.md5 == "8a53afd35aeb10af9bbadd86cc711138"
    assert bytes(info).endswith(b"\x00")


def test_channel_write_poll_and_acknowledge():
    chan = Channel(index=2, max_in_flight=2)

    start, done = chan.write(b"a" * 1500, block=False)
    packets = chan.poll()

    assert start == CyclicU16(0)
    assert done == CyclicU16(2)
    assert len(packets) == 2
    assert packets[0].chan == 2
    assert len(packets[0].data) == 1024
    assert len(packets[1].data) == 476

    chan.rx_ack({CyclicU16(0), CyclicU16(1)})

    assert chan.tx_ack == CyclicU16(2)
    assert chan.txqueue == []


def test_channel_write_raises_timeout_instead_of_blocking_forever_when_never_acked():
    # Regression: Channel.write(block=True) with timeout=None waits on a bare
    # Event.wait() with no deadline (see the `else: self.wait()` branch), so a
    # silently-dropped outgoing packet blocks forever. Passing an explicit
    # timeout must take the bounded-deadline branch instead and raise.
    chan = Channel(index=0)

    with pytest.raises(TimeoutError, match="PPPP DRW ACK"):
        chan.write(b"payload", block=True, timeout=0.2)


def test_channel_can_skip_stale_receive_gap_for_realtime_streams():
    chan = Channel(index=1)

    chan.rx_drw(CyclicU16(1), b"middle")
    chan.rx_drw(CyclicU16(2), b"end")

    assert chan.peek(1, timeout=0.0) is None
    assert chan.skip_rx_gap(max_queued=2) is True
    assert chan.read(9, timeout=0.0) == b"middleend"
    assert chan.rx_ctr == CyclicU16(3)


def test_pppp_open_configures_udp_socket_buffers(monkeypatch):
    created = []

    class FakeSocket:
        def __init__(self):
            self.calls = []
            self.binds = []

        def setsockopt(self, level, optname, value):
            self.calls.append((level, optname, value))

        def bind(self, addr):
            self.binds.append(addr)

    monkeypatch.setattr(
        "libflagship.ppppapi.socket.socket",
        lambda family, kind: created.append(FakeSocket()) or created[-1],
    )

    lan_api = AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1")
    broadcast_api = AnkerPPPPBaseApi.open_broadcast()

    assert lan_api.addr == ("127.0.0.1", 32108)
    assert broadcast_api.addr == ("255.255.255.255", 32108)
    assert (socket.SOL_SOCKET, socket.SO_RCVBUF, PPPP_SOCKET_RCVBUF) in created[0].calls
    assert (socket.SOL_SOCKET, socket.SO_SNDBUF, PPPP_SOCKET_SNDBUF) in created[0].calls
    assert (socket.SOL_SOCKET, socket.SO_BROADCAST, 1) in created[1].calls
    assert created[0].binds == [("", 0)]
    assert created[1].binds == [("", 0)]
    assert all(opt != socket.SO_REUSEADDR for _, opt, _ in created[0].calls)


def test_concurrent_lan_sessions_and_discovery_receive_only_their_own_packets():
    # Use real UDP sockets, without contacting a printer. The former shared
    # bind routed both camera and upload replies to just one of these sockets.
    apis = []
    try:
        apis.append(AnkerPPPPBaseApi.open_lan(_duid(), "127.0.0.1"))
        apis.append(AnkerPPPPBaseApi.open_lan(_duid(), "127.0.0.1"))
        apis.append(AnkerPPPPBaseApi.open_broadcast())
        apis.append(AnkerPPPPBaseApi.open_broadcast())
        ports = [api.sock.getsockname()[1] for api in apis]
        assert len(set(ports)) == len(apis)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as printer:
            for index, api in enumerate(apis):
                api.state = PPPPState.Connected
                packet = PktDrw(chan=1, index=index, data=f"reply-{index}".encode())
                printer.sendto(packet.pack(), ("127.0.0.1", ports[index]))
            for index, api in enumerate(apis):
                packet = api.recv(timeout=1.0)
                assert packet.index == index
                assert packet.data == f"reply-{index}".encode()
                with pytest.raises(TimeoutError):
                    api.recv(timeout=0)
    finally:
        for api in apis:
            api.sock.close()


class _PacketSocket:
    def __init__(self, packets):
        self.packets = iter(packets)
        self.timeout = 7.0
        self.timeouts = []

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout
        self.timeouts.append(timeout)

    def recvfrom(self, size):
        try:
            return next(self.packets)
        except StopIteration:
            raise TimeoutError from None


def test_lan_recv_ignores_other_printer_before_parsing_or_redirecting(monkeypatch):
    peer = "192.168.1.20"
    sock = _PacketSocket(
        [
            (b"not even a PPPP packet", ("192.168.1.21", 32108)),
            (PktLanSearch().pack(), (peer, 32100)),
        ]
    )
    monkeypatch.setattr("libflagship.ppppapi._configure_udp_socket", lambda *a, **kw: sock)
    # Avoid allocating an unused real socket when replacing its configuration.
    monkeypatch.setattr("libflagship.ppppapi.socket.socket", lambda *a: sock)
    api = AnkerPPPPBaseApi.open_lan(_duid(), peer)
    api.state = PPPPState.Connecting
    assert isinstance(api.recv(timeout=1.0), PktLanSearch)
    assert api.addr == (peer, 32100)
    assert sock.timeout == 7.0


@pytest.mark.parametrize("timeout", [0, 1.0])
def test_lan_recv_foreign_packets_do_not_reset_timeout_or_change_peer(monkeypatch, timeout):
    sock = _PacketSocket([(b"foreign", ("192.168.1.21", 32108))] * 10)
    api = AnkerPPPPBaseApi(sock, _duid(), ("192.168.1.20", 32108))
    api._lan_peer_host = "192.168.1.20"
    api.state = PPPPState.Connecting
    ticks = iter([0.0, 0.0, 0.6, 0.6, 1.1])
    monkeypatch.setattr("libflagship.ppppapi.time.monotonic", lambda: next(ticks))
    with pytest.raises(TimeoutError):
        api.recv(timeout=timeout)
    assert api.addr == ("192.168.1.20", 32108)
    assert sock.timeout == 7.0
    if timeout:
        assert sock.timeouts == [1.0, 0.4, 7.0]


def test_discovery_recv_accepts_multiple_printers():
    sock = _PacketSocket(
        [
            (PktPunchPkt(duid=_duid()).pack(), ("192.168.1.20", 32108)),
            (PktPunchPkt(duid=_duid()).pack(), ("192.168.1.21", 32108)),
        ]
    )
    api = AnkerPPPPBaseApi(sock, None, ("255.255.255.255", PPPP_LAN_PORT))
    api.state = PPPPState.Connected
    for peer in ["192.168.1.20", "192.168.1.21"]:
        assert isinstance(api.recv(timeout=1.0), PktPunchPkt)
        assert api.addr == (peer, 32108)


def test_pppp_remote_close_log_is_rate_limited(monkeypatch):
    api = AnkerPPPPBaseApi(sock=SimpleNamespace(), duid=_duid(), addr=("127.0.0.1", 32108))
    warnings = []

    monkeypatch.setattr(
        "libflagship.ppppapi.log.warning",
        lambda message, *args: warnings.append(message % args if args else message),
    )
    times = iter([0.0, 1.0, 11.0])
    monkeypatch.setattr("libflagship.ppppapi.time.monotonic", lambda: next(times))

    for _ in range(3):
        with pytest.raises(ConnectionResetError):
            api.process(SimpleNamespace(type=Type.CLOSE))

    assert len(warnings) == 2
    assert warnings[0].startswith("PPPP: received CLOSE from remote peer")
    assert warnings[1].endswith("(seen 3 times)")


# --- T-02.5-10: optional dedicated local port range for PPPP sockets --------


class _RangeSocket:
    """Fake UDP socket; ports in ``in_use`` (shared) behave as taken."""

    def __init__(self, in_use):
        self.in_use = in_use
        self.bound = None
        self.closed = False

    def setsockopt(self, level, optname, value):
        pass

    def bind(self, addr):
        import errno

        port = addr[1]
        if port != 0 and port in self.in_use:
            raise OSError(errno.EADDRINUSE, "Address already in use")
        self.in_use.add(port)
        self.bound = addr

    def close(self):
        self.closed = True


def _install_range_sockets(monkeypatch, in_use):
    created = []
    monkeypatch.setattr(
        "libflagship.ppppapi.socket.socket",
        lambda family, kind: created.append(_RangeSocket(in_use)) or created[-1],
    )
    return created


def test_pppp_default_binds_os_assigned_port(monkeypatch):
    monkeypatch.delenv("PPPP_LOCAL_PORT_RANGE", raising=False)
    created = _install_range_sockets(monkeypatch, set())

    AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1")

    assert created[0].bound == ("", 0)


def test_pppp_sessions_get_distinct_ports_inside_the_range(monkeypatch):
    monkeypatch.setenv("PPPP_LOCAL_PORT_RANGE", "32109-32112")
    in_use = {32110}  # taken by something else
    created = _install_range_sockets(monkeypatch, in_use)

    AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1")
    AnkerPPPPBaseApi.open_broadcast()
    AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1")

    ports = [sock.bound[1] for sock in created]
    assert ports == [32109, 32111, 32112]


def test_pppp_exhausted_range_raises_a_clear_error_and_closes_the_socket(monkeypatch):
    monkeypatch.setenv("PPPP_LOCAL_PORT_RANGE", "32109-32110")
    created = _install_range_sockets(monkeypatch, {32109, 32110})

    with pytest.raises(RuntimeError, match="PPPP_LOCAL_PORT_RANGE"):
        AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1")

    assert created[0].closed is True


@pytest.mark.parametrize(
    "value",
    [
        "32109",
        "32109-",
        "abc-def",
        "32140-32109",
        "0-100",
        "1000-2000",
        "65000-70000",
        "32100-32120",  # contains the printer's LAN port 32108
        " 32109 - 32140 x",
        "+32109-32140",
    ],
)
def test_pppp_local_port_range_is_validated_strictly(monkeypatch, value):
    monkeypatch.setenv("PPPP_LOCAL_PORT_RANGE", value)
    created = _install_range_sockets(monkeypatch, set())

    with pytest.raises(ValueError, match="PPPP_LOCAL_PORT_RANGE"):
        AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1")

    assert created[0].closed is True


def test_pppp_local_port_range_accepts_blank_and_surrounding_space(monkeypatch):
    from libflagship.ppppapi import parse_pppp_local_port_range

    assert parse_pppp_local_port_range(None) is None
    assert parse_pppp_local_port_range("  ") is None
    assert parse_pppp_local_port_range(" 32109-32140 ") == (32109, 32140)
    assert parse_pppp_local_port_range("40000-40000") == (40000, 40000)


def test_pppp_explicit_local_port_ignores_the_range(monkeypatch):
    from libflagship.ppppapi import _configure_udp_socket

    monkeypatch.setenv("PPPP_LOCAL_PORT_RANGE", "32109-32112")
    sock = _RangeSocket(set())

    _configure_udp_socket(sock, local_port=40001)

    assert sock.bound == ("", 40001)


def test_pppp_range_sessions_are_distinct_with_real_sockets(monkeypatch):
    """Two real loopback sockets in a range never share a port."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("", 0))
    base = probe.getsockname()[1]
    probe.close()
    if not 1024 <= base <= 65500 or base <= PPPP_LAN_PORT <= base + 20:
        pytest.skip("ephemeral port unsuitable for a range test")
    monkeypatch.setenv("PPPP_LOCAL_PORT_RANGE", f"{base}-{base + 20}")

    apis = []
    try:
        apis = [AnkerPPPPBaseApi.open_lan(duid=None, host="127.0.0.1") for _ in range(2)]
        ports = [api.sock.getsockname()[1] for api in apis]
    finally:
        for api in apis:
            api.sock.close()

    assert len(set(ports)) == 2
    assert all(base <= port <= base + 20 for port in ports)
