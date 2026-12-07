import os
import socket
import struct
import string
import hashlib
import logging as log
import time

from enum import Enum
from threading import Thread, Event, Lock, Condition
from socket import AF_INET
from dataclasses import dataclass

from libflagship.cyclic import CyclicU16
from libflagship.pppp import Type, \
    PktDrw, PktDrwAck, PktClose, PktSessionReady, PktAliveAck, PktDevLgnAckCrc, \
    PktHelloAck, PktP2pRdyAck, PktP2pRdy, PktLanSearch, \
    Host, Message, Xzyh, Aabb, FileTransferReply


PPPP_LAN_PORT = 32108
PPPP_WAN_PORT = 32100
PPPP_SOCKET_RCVBUF = 1024 * 1024
PPPP_SOCKET_SNDBUF = 256 * 1024
_REMOTE_CLOSE_LOG_COOLDOWN = 10.0


PPPP_LOCAL_PORT_RANGE_ENV = "PPPP_LOCAL_PORT_RANGE"


def parse_pppp_local_port_range(value):
    """Parse a ``"LOW-HIGH"`` local port range; blank or None means unset.

    Raises ValueError unless both bounds are plain decimal ports with
    1024 <= LOW <= HIGH <= 65535 and the range leaves out the printer's
    LAN port (PPPP_LAN_PORT), which is shared by every printer on the LAN.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = text.split("-")
    if len(parts) != 2 or not all(part.isascii() and part.isdigit() and len(part) <= 5 for part in parts):
        raise ValueError(
            f"{PPPP_LOCAL_PORT_RANGE_ENV} must be LOW-HIGH, e.g. 32109-32140 (got {value!r})"
        )
    low, high = int(parts[0]), int(parts[1])
    if not 1024 <= low <= high <= 65535:
        raise ValueError(
            f"{PPPP_LOCAL_PORT_RANGE_ENV} needs 1024 <= LOW <= HIGH <= 65535 (got {value!r})"
        )
    if low <= PPPP_LAN_PORT <= high:
        raise ValueError(
            f"{PPPP_LOCAL_PORT_RANGE_ENV} must not include the printer LAN port "
            f"{PPPP_LAN_PORT} (got {value!r})"
        )
    return low, high


def _bind_in_range(sock, port_range):
    import errno

    low, high = port_range
    for port in range(low, high + 1):
        try:
            sock.bind(('', port))
            return
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    raise RuntimeError(
        f"No free UDP port left in {PPPP_LOCAL_PORT_RANGE_ENV}={low}-{high}: "
        f"all {high - low + 1} ports are in use; widen the range"
    )


def _configure_udp_socket(sock, *, broadcast=False, local_port=None):
    for opt_name, value in (
        ("SO_RCVBUF", PPPP_SOCKET_RCVBUF),
        ("SO_SNDBUF", PPPP_SOCKET_SNDBUF),
    ):
        opt = getattr(socket, opt_name, None)
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, value)
        except OSError:
            pass

    if broadcast:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass

    if local_port == 0:
        # Every LAN session/probe asks for its own OS-assigned port. With
        # PPPP_LOCAL_PORT_RANGE set, take the first free port of that range
        # instead (so a firewall can allow just the range); bind() refuses a
        # port that is taken, so concurrent sessions still never share one.
        try:
            port_range = parse_pppp_local_port_range(os.environ.get(PPPP_LOCAL_PORT_RANGE_ENV))
            if port_range is not None:
                _bind_in_range(sock, port_range)
                return sock
        except BaseException:
            sock.close()
            raise

    if local_port is not None:
        try:
            sock.bind(('', local_port))
        except OSError as e:
            import errno
            if e.errno == errno.EADDRINUSE:
                raise RuntimeError(
                    f"PPPP local port {local_port} already in use — "
                    "is another ankerctl instance running?"
                ) from e
            raise

    return sock


class PPPPError(Exception):

    def __init__(self, err, message):
        self.err = err
        super().__init__(message)


@dataclass
class FileUploadInfo:
    name: str
    size: int
    md5: str
    user_name: str
    user_id: str
    machine_id: str
    type: int = 0

    @staticmethod
    def sanitize_filename(str):
        whitelist = string.ascii_letters + string.digits + "._-"

        def sanitize(c):
            if c in whitelist:
                return c
            else:
                return "_"

        cleaned = "".join(sanitize(c) for c in str)
        return cleaned.lstrip(".").replace("..", ".")

    @classmethod
    def from_file(cls, filename, user_name, user_id, machine_id, type=0):
        with open(filename, "rb") as f:
            data = f.read()
        return cls.from_data(data, filename, user_name, user_id, machine_id, type=type)

    @classmethod
    def from_data(cls, data, filename, user_name, user_id, machine_id, type=0):
        return cls(
            name=cls.sanitize_filename(os.path.basename(filename)),
            size=len(data),
            md5=hashlib.md5(data, usedforsecurity=False).hexdigest(),
            user_name=user_name,
            user_id=user_id,
            machine_id=machine_id,
            type=type
        )

    def __str__(self):
        return f"{self.type},{self.name},{self.size},{self.md5},{self.user_name},{self.user_id},{self.machine_id}"

    def __bytes__(self):
        return str(self).encode() + b"\x00"


class Wire:

    def __init__(self):
        self.buf = bytearray()
        self._cond = Condition()

    def peek(self, size, timeout=None):
        with self._cond:
            if not self._cond.wait_for(lambda: len(self.buf) >= size, timeout=timeout):
                return None
            return bytes(self.buf[:size])

    def read(self, size, timeout=None):
        with self._cond:
            if not self._cond.wait_for(lambda: len(self.buf) >= size, timeout=timeout):
                return None
            res = bytes(self.buf[:size])
            del self.buf[:size]
            return res

    def write(self, data):
        with self._cond:
            self.buf.extend(data)
            self._cond.notify_all()

    def clear(self):
        with self._cond:
            self.buf.clear()

    def resync(self, marker):
        """Drop bytes before the next `marker` after offset 0.

        Returns True when a marker was found. Otherwise keeps only the last
        len(marker) - 1 bytes, which may be the start of a split marker.
        """
        with self._cond:
            pos = self.buf.find(marker, 1)
            if pos >= 0:
                del self.buf[:pos]
                return True
            keep = len(marker) - 1
            if len(self.buf) > keep:
                del self.buf[:-keep]
            return False


class Channel:

    def __init__(self, index, max_in_flight=64, max_age_warn=128):
        self.index = index
        self.rxqueue = {}
        self.txqueue = []
        self.backlog = []
        self.rx_ctr = CyclicU16(0)
        self.tx_ctr = CyclicU16(0)
        self.tx_ack = CyclicU16(0)
        self.rx = Wire()
        self.tx = Wire()
        self.timeout = 0.5  # retransmit interval, monotonic seconds
        self.acks = set()
        self.event = Event()
        self.max_in_flight = max_in_flight
        self.max_age_warn = max_age_warn
        self.lock = Lock()
        self._tx_lock = Lock()
        self._rx_gap_report_at = 0.0
        self._rx_gap_report_skips = 0
        self._rx_gap_report_packets = 0

    def rx_ack(self, acks):
        # _tx_lock: reset_tx() clears this state from other threads
        with self._tx_lock:
            # remove all ACKed packets from transmission queue
            self.txqueue = [tx for tx in self.txqueue if tx[1] not in acks]

            # record any ACKs that are not yet confirmed
            for ack in acks:
                if ack >= self.tx_ack:
                    self.acks.add(ack)

            # update tx_ack step by step
            while self.tx_ack in self.acks:
                self.acks.remove(self.tx_ack)
                self.tx_ack += 1

    def rx_drw(self, index, data):
        # drop any packets we have already recieved
        if self.rx_ctr > index:
            if self.max_age_warn and (self.rx_ctr - index > self.max_age_warn):
                log.warn(f"Dropping old packet: index {index} while expecting {self.rx_ctr}.")
            return

        # record packet in queue
        self.rxqueue[index] = data

        # recombine data from queue
        while self.rx_ctr in self.rxqueue:
            data = self.rxqueue[self.rx_ctr]
            del self.rxqueue[self.rx_ctr]
            self.rx_ctr += 1
            self.rx.write(data)

    def skip_rx_gap(self, max_queued=16):
        """Drop a stale receive gap and resume at the oldest queued packet.

        Video is a realtime stream carried over UDP. If one DRW packet never
        arrives, waiting forever for perfect ordering freezes every later frame.
        This intentionally sacrifices the damaged bytes so higher layers can
        resync at the next XZYH frame boundary.
        """
        if self.rx_ctr in self.rxqueue or len(self.rxqueue) < max_queued:
            return False

        next_index = min(
            self.rxqueue,
            key=lambda idx: int(CyclicU16(idx) - self.rx_ctr),
        )
        gap = int(CyclicU16(next_index) - self.rx_ctr)
        self._rx_gap_report_skips += 1
        self._rx_gap_report_packets += gap
        now = time.monotonic()
        if now - self._rx_gap_report_at >= 10.0:
            log.debug(
                f"Channel {self.index}: realtime receive-gap recovery "
                f"({self._rx_gap_report_packets} packet(s) skipped across "
                f"{self._rx_gap_report_skips} gap(s))"
            )
            self._rx_gap_report_at = now
            self._rx_gap_report_skips = 0
            self._rx_gap_report_packets = 0
        else:
            log.debug(
                f"Channel {self.index}: skipping stale receive gap of {gap} packet(s) "
                f"after {len(self.rxqueue)} queued packet(s)"
            )
        self.rx_ctr = CyclicU16(next_index)
        self.rx.clear()

        while self.rx_ctr in self.rxqueue:
            data = self.rxqueue[self.rx_ctr]
            del self.rxqueue[self.rx_ctr]
            self.rx_ctr += 1
            self.rx.write(data)
        return True

    def poll(self):
        # signal event to make blocking reads check status again
        self.event.set()

        with self._tx_lock:
            txq = self.txqueue

            if self.backlog and len(txq) < self.max_in_flight:
                while self.backlog and len(txq) < self.max_in_flight:
                    txq.append(self.backlog.pop(0))

                # sort list to make sure oldest deadline is first
                txq.sort()

            res = []
            now = time.monotonic()

            retransmitted = False
            while txq and txq[0][0] < now:
                deadline, index, pkt = txq.pop(0)
                res.append(PktDrw(chan=self.index, index=index, data=pkt))
                txq.append((deadline + self.timeout, index, pkt))
                retransmitted = True

            if retransmitted:
                # restore deadline ordering after appending rescheduled packets
                txq.sort()

        # the returned chunks will be (re)transmitted
        return res

    def wait(self):
        self.event.wait()
        self.event.clear()

    def peek(self, nbytes, timeout=None):
        return self.rx.peek(nbytes, timeout)

    def read(self, nbytes, timeout=None):
        return self.rx.read(nbytes, timeout)

    def write(self, payload, block=True, timeout=None):
        # memoryview avoids re-copying the shrinking tail on each chunk
        # (bytes slicing is O(n^2) for large payloads); chunks are converted
        # back to bytes since packet packing requires a bytes/Bytes payload.
        pdata = memoryview(payload)

        tx_ctr_start = self.tx_ctr

        # schedule all packets, starting from current time
        deadline = time.monotonic()
        with self._tx_lock:
            while pdata:
                # schedule transmission in 1kb chunks
                data, pdata = bytes(pdata[:1024]), pdata[1024:]
                self.backlog.append((deadline, self.tx_ctr, data))
                self.tx_ctr += 1

            tx_ctr_done = self.tx_ctr

        deadline = None
        if block and timeout is not None:
            deadline = time.monotonic() + timeout

        while block:
            # if doing a blocking write, loop on self.event until we have
            # received acknowledgment of our data
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for PPPP DRW ACK")
                self.event.wait(timeout=min(remaining, 0.5))
                self.event.clear()
            else:
                self.wait()

            if self.tx_ack >= tx_ctr_done:
                break

        return (tx_ctr_start, tx_ctr_done)

    def reset_tx(self):
        with self.lock:
            with self._tx_lock:
                self.txqueue.clear()
                self.backlog.clear()
                self.acks.clear()
                self.tx_ack = self.tx_ctr
            self.event.set()


class PPPPState(Enum):
    Idle         = 1
    Connecting   = 2
    Connected    = 3
    Disconnected = 4


class AnkerPPPPBaseApi(Thread):

    def __init__(self, sock, duid, addr=None):
        super().__init__()
        self.sock = sock
        self.duid = duid
        self.addr = addr
        # Only directed LAN sessions pin the peer IP. Discovery must accept
        # multiple printers, and WAN sessions retain their relay behavior.
        self._lan_peer_host = None

        self.state = PPPPState.Idle
        self.chans = [Channel(n) for n in range(8)]

        self.running = True
        self.stopped = Event()
        self.dumper = None
        self._remote_close_log_at = 0.0
        self._remote_close_count = 0

    @classmethod
    def open(cls, duid, host, port):
        sock = _configure_udp_socket(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        return cls(sock, duid, addr=(host, port))

    @classmethod
    def open_lan(cls, duid, host):
        peer_host = socket.gethostbyname(host)
        sock = _configure_udp_socket(
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
            # Each session/probe needs its own reply port. Sharing 32108 lets
            # a camera socket consume another printer's upload responses.
            local_port=0,
        )
        api = cls(sock, duid, addr=(peer_host, PPPP_LAN_PORT))
        api._lan_peer_host = peer_host
        return api

    @classmethod
    def open_wan(cls, duid, host):
        return cls.open(duid, host, PPPP_WAN_PORT)

    @classmethod
    def open_broadcast(cls):
        sock = _configure_udp_socket(
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
            broadcast=True,
            local_port=0,
        )
        addr = ("255.255.255.255", PPPP_LAN_PORT)
        return cls(sock, duid=None, addr=addr)

    def connect_lan_search(self):
        self.state = PPPPState.Connecting
        self.send(PktLanSearch())

    def set_dumper(self, dumper):
        self.dumper = dumper

    def stop(self, timeout=None):
        """Ask the thread to exit; return True once it has (False on timeout)."""
        self.running = False
        return self.stopped.wait(timeout)

    def run(self):
        log.debug("Started pppp thread")
        try:
            while self.running:
                try:
                    msg = self.recv(timeout=0.05)
                    self.process(msg)
                except TimeoutError:
                    pass
                except ConnectionResetError:
                    break
                except OSError as exc:
                    log.warning("PPPP: socket error, stopping session: %s", exc)
                    break
                except (ValueError, AssertionError, IndexError, struct.error) as exc:
                    # One stray or corrupt datagram must not end the session.
                    log.warning("PPPP: ignoring malformed packet: %s", exc)

                for idx, ch in enumerate(self.chans):
                    for pkt in ch.poll():
                        self.send(pkt)

            try:
                self.send(PktClose())
            except OSError as exc:
                log.debug("PPPP: could not send CLOSE: %s", exc)
        finally:
            # Always signal: stop() waits on this, and callers hold session
            # locks while they do.
            self.stopped.set()

    @property
    def host(self):
        return Host(afam=AF_INET, addr=self.addr[0], port=self.addr[1])

    def process(self, msg):

        if msg.type == Type.CLOSE:
            now = time.monotonic()
            self._remote_close_count += 1
            if (
                self._remote_close_count == 1
                or (now - self._remote_close_log_at) >= _REMOTE_CLOSE_LOG_COOLDOWN
            ):
                self._remote_close_log_at = now
                suffix = ""
                if self._remote_close_count > 1:
                    suffix = f" (seen {self._remote_close_count} times)"
                log.warning(
                    "PPPP: received CLOSE from remote peer (addr=%s, duid=%s, state=%s)%s",
                    getattr(self, "addr", None),
                    getattr(self, "duid", None),
                    getattr(self, "state", None),
                    suffix,
                )
            raise ConnectionResetError

        elif msg.type == Type.REPORT_SESSION_READY:
            pkt = PktSessionReady(
                duid=self.duid,
                handle=-3,
                max_handles=5,
                active_handles=1,
                startup_ticks=0,
                b1=1, b2=0, b3=1, b4=0,
                addr_local=Host(afam=AF_INET, addr="0.0.0.0", port=0),
                addr_wan=Host(afam=AF_INET, addr="0.0.0.0", port=0),
                addr_relay=Host(afam=AF_INET, addr="0.0.0.0", port=0)
            )

            # self.send(pkt)

        elif msg.type == Type.ALIVE:
            self.send(PktAliveAck())

        elif msg.type in (Type.DRW, Type.DRW_ACK) and not 0 <= msg.chan < len(self.chans):
            log.warning("PPPP: ignoring packet for invalid channel %s", msg.chan)

        elif msg.type == Type.DRW:
            self.send(PktDrwAck(chan=msg.chan, count=1, acks=[msg.index]))
            self.chans[msg.chan].rx_drw(msg.index, msg.data)

        elif msg.type == Type.DRW_ACK:
            self.chans[msg.chan].rx_ack(msg.acks)

        elif msg.type == Type.DEV_LGN_CRC:
            self.send(PktDevLgnAckCrc())

        elif msg.type == Type.HELLO:
            self.send(PktHelloAck(host=self.host))

        elif msg.type == Type.ALIVE_ACK:
            pass

        elif msg.type == Type.P2P_RDY:
            self.send(PktP2pRdyAck(duid=self.duid, host=self.host))
            self.state = PPPPState.Connected

        elif msg.type == Type.PUNCH_PKT:
            if self.state == PPPPState.Connecting:
                self.send(PktClose())
                self.send(PktP2pRdy(self.duid))

    def recv(self, timeout=None):
        if self.state in {PPPPState.Idle, PPPPState.Disconnected}:
            raise ConnectionError(f"Tried to recv packet in state {self.state}")

        prev_timeout = self.sock.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                self.sock.settimeout(remaining)
                data, addr = self.sock.recvfrom(65535)
                if self._lan_peer_host is None or addr[0] == self._lan_peer_host:
                    # The selected printer may switch ports after handshake.
                    # Never let a different printer redirect this session.
                    self.addr = addr
                    break
                log.debug("Ignoring PPPP packet from unexpected LAN peer %s", addr)
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for selected LAN peer")
        except BlockingIOError as e:
            raise TimeoutError("recv would block") from e
        finally:
            self.sock.settimeout(prev_timeout)
        if self.dumper:
            self.dumper.rx(data, self.addr)
        msg = Message.parse(data)[0]
        log.debug(f"RX <--  {str(msg)[:128]}")
        return msg

    def send(self, pkt, addr=None):
        if self.state in {PPPPState.Idle, PPPPState.Disconnected}:
            raise ConnectionError(f"Tried to send packet in state {self.state}")

        resp = pkt.pack()
        if self.dumper:
            self.dumper.tx(resp, self.addr)
        msg = Message.parse(resp)[0]
        log.debug(f"TX  --> {str(msg)[:128]}")
        self.sock.sendto(resp, addr or self.addr)

    def send_xzyh(self, data, cmd, chan=0, unk0=0, unk1=0, sign_code=0, unk3=0, dev_type=0, block=True, timeout=None):
        xzyh = Xzyh(
            cmd=cmd,
            len=len(data),
            data=data,
            chan=chan,
            unk0=unk0,
            unk1=unk1,
            sign_code=sign_code,
            unk3=unk3,
            dev_type=dev_type
        )

        return self.chans[chan].write(xzyh.pack(), block=block, timeout=timeout)

    def send_aabb(self, data, sn=0, pos=0, frametype=0, chan=1, block=True, timeout=None):
        aabb = Aabb(
            frametype=frametype,
            sn=sn,
            pos=pos,
            len=len(data)
        )

        return self.chans[chan].write(aabb.pack_with_crc(data), block=block, timeout=timeout)

    def reset_chan_tx(self, chan=1):
        self.chans[chan].reset_tx()


class AnkerPPPPApi(AnkerPPPPBaseApi):

    def __init__(self, sock, duid, addr=None):
        super().__init__(sock, duid, addr)
        self.daemon = True

    def recv_xzyh(self, chan=1, timeout=None):
        fd = self.chans[chan]

        with fd.lock:
            hdr = fd.peek(16, timeout=timeout)
            if not hdr:
                return None

            xzyh = Xzyh.parse(hdr)[0]

            data = fd.read(xzyh.len + 16, timeout=timeout)
            if not data:
                return None

            xzyh.data = data[16:]
            return xzyh

    def recv_aabb(self, chan=1, timeout=None):
        fd = self.chans[chan]

        with fd.lock:
            data = fd.read(12, timeout=timeout)
            if not data:
                raise TimeoutError("Timed out waiting for AABB header")
            aabb = Aabb.parse(data)[0]
            tail = fd.read(aabb.len + 2, timeout=timeout)
            if not tail:
                raise TimeoutError("Timed out waiting for AABB payload")
            p = data + tail
            aabb, data = Aabb.parse_with_crc(p)[:2]
        return aabb, data

    def recv_aabb_reply(self, chan=1, check=True, timeout=None):
        aabb, data = self.recv_aabb(chan=chan, timeout=timeout)
        if len(data) != 1:
            raise ValueError(f"Unexpected reply from aabb request: {data}")

        res = FileTransferReply(data[0])
        if check and res != FileTransferReply.OK:
            raise PPPPError(res, f"Aabb request failed: {res.name}")

        return res

    def aabb_request(self, data, frametype, pos=0, chan=1, check=True, timeout=None):
        self.send_aabb(data=data, frametype=frametype, chan=chan, pos=pos, timeout=timeout)
        return self.recv_aabb_reply(chan, check, timeout=timeout)


class AnkerPPPPAsyncApi(AnkerPPPPBaseApi):

    def poll(self, timeout=None):
        msg = None
        try:
            msg = self.recv(timeout=timeout)
            self.process(msg)
        except TimeoutError:
            pass

        for idx, ch in enumerate(self.chans):
            for pkt in ch.poll():
                self.send(pkt)

        return msg
