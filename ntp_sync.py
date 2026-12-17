"""
Lightweight pure-Python SNTP (NTP v3) clock synchronizer.
Uses only Python standard library (socket, struct, time, threading).
Anchors Internet UTC time to time.perf_counter() so Windows clock adjustments
cannot cause drift during countdowns or playback.
"""

from __future__ import annotations

import socket
import struct
import threading
import time
from dataclasses import dataclass

NTP_EPOCH_DELTA = 2208988800  # Seconds between 1900-01-01 and 1970-01-01
DEFAULT_NTP_SERVERS = (
    "time.google.com",
    "time.cloudflare.com",
    "pool.ntp.org",
    "time.windows.com",
    "time.nist.gov",
)


@dataclass(frozen=True)
class NtpSample:
    server: str
    offset_sec: float   # (network_time - local_time.time())
    rtt_sec: float      # round-trip delay in seconds
    anchor_net: float   # Internet Unix timestamp at anchor_perf
    anchor_perf: float  # time.perf_counter() at anchor_net


def query_ntp_once(server: str, timeout: float = 1.5) -> NtpSample:
    """Send a single SNTP v3 request to `server` on UDP port 123 and compute offset + RTT."""
    # LI=0, VN=3, Mode=3 (Client) -> 0x1B followed by 47 zero bytes
    packet = b"\x1b" + b"\x00" * 47

    addr_info = socket.getaddrinfo(server, 123, socket.AF_INET, socket.SOCK_DGRAM)
    sockaddr = addr_info[0][4]

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t1_wall = time.time()
        p1 = time.perf_counter()
        sock.sendto(packet, sockaddr)
        data, _ = sock.recvfrom(1024)
        p4 = time.perf_counter()

    if len(data) < 48:
        raise ValueError(f"Invalid NTP response length ({len(data)} bytes) from {server}")

    # Server Receive Timestamp (bytes 32..40) and Transmit Timestamp (bytes 40..48)
    rx_sec, rx_frac, tx_sec, tx_frac = struct.unpack("!4I", data[32:48])
    if tx_sec == 0:
        raise ValueError(f"Unsynchronized NTP response from {server}")

    t2 = (rx_sec - NTP_EPOCH_DELTA) + (rx_frac / 2**32)
    t3 = (tx_sec - NTP_EPOCH_DELTA) + (tx_frac / 2**32)
    t4_wall = t1_wall + (p4 - p1)

    rtt = max(0.0, (t4_wall - t1_wall) - (t3 - t2))
    offset = ((t2 - t1_wall) + (t3 - t4_wall)) / 2.0
    anchor_net = t4_wall + offset

    return NtpSample(
        server=server,
        offset_sec=offset,
        rtt_sec=rtt,
        anchor_net=anchor_net,
        anchor_perf=p4,
    )


class NtpClock:
    """Thread-safe Internet clock anchored to time.perf_counter()."""

    def __init__(self, servers: tuple[str, ...] = DEFAULT_NTP_SERVERS):
        self.servers = servers
        self._lock = threading.Lock()
        self._sample: NtpSample | None = None
        self._last_error: str = ""
        self._syncing = False

    @property
    def is_synced(self) -> bool:
        with self._lock:
            return self._sample is not None

    @property
    def is_syncing(self) -> bool:
        with self._lock:
            return self._syncing

    @property
    def sample(self) -> NtpSample | None:
        with self._lock:
            return self._sample

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def sync(self, samples_per_server: int = 3, timeout: float = 1.2) -> NtpSample | None:
        """
        Query NTP servers and select the lowest-RTT sample for maximum precision.
        Returns the best NtpSample on success, or None if all servers fail.
        """
        with self._lock:
            self._syncing = True
            self._last_error = ""

        best: NtpSample | None = None
        errors: list[str] = []

        try:
            for server in self.servers:
                server_samples: list[NtpSample] = []
                for idx in range(samples_per_server):
                    try:
                        s = query_ntp_once(server, timeout=timeout)
                        server_samples.append(s)
                    except Exception as e:
                        errors.append(f"{server}: {e}")
                        break
                    if idx + 1 < samples_per_server:
                        time.sleep(0.05)

                if server_samples:
                    best = min(server_samples, key=lambda s: s.rtt_sec)
                    break
        finally:
            with self._lock:
                self._syncing = False
                if best is not None:
                    self._sample = best
                    self._last_error = ""
                else:
                    self._last_error = errors[0] if errors else "NTP unreachable"

        return best

    def now(self) -> float:
        """Return current Unix timestamp in seconds (Internet-synced if available)."""
        with self._lock:
            s = self._sample
        if s is None:
            return time.time()
        return s.anchor_net + (time.perf_counter() - s.anchor_perf)

    def perf_for_net_time(self, target_net_ts: float) -> float:
        """Convert a target Internet Unix timestamp to the corresponding time.perf_counter()."""
        with self._lock:
            s = self._sample
        if s is None:
            return time.perf_counter() + (target_net_ts - time.time())
        return s.anchor_perf + (target_net_ts - s.anchor_net)

    def next_slot(self, interval_sec: int, min_lead_sec: float = 4.0) -> float:
        """
        Compute the next aligned wall-clock slot timestamp (multiple of `interval_sec`)
        that is at least `min_lead_sec` seconds in the future.
        """
        interval = max(5, int(interval_sec))
        earliest = self.now() + max(0.5, float(min_lead_sec))
        # Align cleanly to Unix epoch multiples (matches local :00, :15, :30, :45 for all whole-minute timezones)
        slot_index = int(earliest // interval) + 1
        return float(slot_index * interval)


def parse_target_clock_text(text: str, now_ts: float) -> float:
    """
    Parse user-entered target clock string ('MM:SS' or 'HH:MM:SS') in local time
    into the next upcoming Unix timestamp >= now_ts + 0.5s.
    """
    cleaned = text.strip()
    parts = cleaned.split(":")
    if len(parts) not in (2, 3):
        raise ValueError("Use MM:SS or HH:MM:SS")

    nums = [int(p) for p in parts]
    now_lt = time.localtime(now_ts)

    if len(nums) == 2:
        mm, ss = nums
        if not (0 <= mm <= 59 and 0 <= ss <= 59):
            raise ValueError("Invalid minute/second")
        hh = now_lt.tm_hour
        cand = time.mktime((
            now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday,
            hh, mm, ss,
            now_lt.tm_wday, now_lt.tm_yday, now_lt.tm_isdst,
        ))
        if cand <= now_ts + 0.5:
            cand += 3600.0
        return cand

    hh, mm, ss = nums
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ValueError("Invalid hour/minute/second")
    cand = time.mktime((
        now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday,
        hh, mm, ss,
        now_lt.tm_wday, now_lt.tm_yday, now_lt.tm_isdst,
    ))
    if cand <= now_ts + 0.5:
        cand += 86400.0
    return cand


def format_clock_hms(ts: float) -> str:
    """Format a Unix timestamp as local HH:MM:SS."""
    return time.strftime("%H:%M:%S", time.localtime(ts))
