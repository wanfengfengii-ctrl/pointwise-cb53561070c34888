"""card —— 振动试验站持久波形卡。

卡面布局（固定 1114112 字节）::

    [0, 1 MiB)                256 个 4096 字节物理数据槽（通道 0..255）
    [1 MiB, 1 MiB+64 KiB)     持久工作区（卡内唯一允许的元数据/WAL 落盘处）

工作区布局::

    头扇区 A / 头扇区 B   各 1024 字节，交替写入、CRC 保护，崩溃取较新者
    WAL 竞技场            15 条 4112 字节记录（16 字节头 + 4096 原样 + CRC）

所有映射变更都遵循「先写数据并 fsync，再提交头扇区并 fsync」的顺序，
因此单次 put / rewire / pack 步骤在强停下只可能完整生效或完整未生效。
"""

from __future__ import annotations

import os
import struct
import threading
import zlib

# ---------------------------------------------------------------- 布局常量
N_CHANNELS = 256
SLOT_SIZE = 4096
HALF_SIZE = SLOT_SIZE // 2
N_SAMPLES = SLOT_SIZE // 2  # 每槽 2048 个 16 位采样
DATA_SIZE = N_CHANNELS * SLOT_SIZE      # 1 MiB
WORK_SIZE = 65536                       # 64 KiB
CARD_SIZE = DATA_SIZE + WORK_SIZE       # 1114112
WORK_OFF = DATA_SIZE

H_SECTOR = 1024
HDR_MAGIC = b"PWCRDHDR"
HDR_VERSION = 1
_HDR_BODY = struct.Struct("<8sIIII")          # magic/version/seq/sealed/resv
_HDR_BODY_SIZE = _HDR_BODY.size + N_CHANNELS * 2  # + 256 个 uint16 映射项

WAL_MAGIC = 0x57414C31
WAL_HEAD = struct.Struct("<IHHI")             # magic/channel/flags/seq
WAL_PAYLOAD = SLOT_SIZE
WAL_REC_SIZE = WAL_HEAD.size + WAL_PAYLOAD + 4
WAL_ARENA_OFF = WORK_OFF + 2 * H_SECTOR
WAL_COUNT = (WORK_SIZE - 2 * H_SECTOR) // WAL_REC_SIZE  # 15

# 映射项编码：0..255 表示物理槽，256..(256+WAL_COUNT-1) 表示 WAL 槽
_WAL_BASE = N_CHANNELS


def _wal_offset(idx: int) -> int:
    return WAL_ARENA_OFF + idx * WAL_REC_SIZE


def _build_header(seq: int, sealed: bool, mapping: list) -> bytes:
    body = _HDR_BODY.pack(
        HDR_MAGIC, HDR_VERSION, seq, 1 if sealed else 0, 0
    )
    encoded = [
        v if t == "P" else _WAL_BASE + v for (t, v) in mapping
    ]
    body += struct.pack("<%dH" % N_CHANNELS, *encoded)
    sector = body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
    sector += b"\x00" * (H_SECTOR - len(sector))
    return sector


def _parse_header(buf: bytes):
    if len(buf) < H_SECTOR:
        return None
    magic, version, seq, sealed, _resv = _HDR_BODY.unpack_from(buf, 0)
    if magic != HDR_MAGIC or version != HDR_VERSION:
        return None
    body = buf[:_HDR_BODY_SIZE]
    (crc,) = struct.unpack_from("<I", buf, _HDR_BODY_SIZE)
    if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
        return None
    encoded = struct.unpack_from("<%dH" % N_CHANNELS, buf, _HDR_BODY.size)
    mapping = []
    for value in encoded:
        if value < _WAL_BASE:
            mapping.append(("P", value))
        elif value < _WAL_BASE + WAL_COUNT:
            mapping.append(("W", value - _WAL_BASE))
        else:
            return None
    return seq, bool(sealed), mapping


def _build_wal(channel: int, seq: int, payload: bytes) -> bytes:
    body = WAL_HEAD.pack(WAL_MAGIC, channel, 0, seq) + payload
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def _parse_wal(buf: bytes):
    if len(buf) != WAL_REC_SIZE:
        return None
    magic, channel, _flags, seq = WAL_HEAD.unpack_from(buf, 0)
    if magic != WAL_MAGIC or not (0 <= channel < N_CHANNELS):
        return None
    body = buf[: WAL_HEAD.size + WAL_PAYLOAD]
    (crc,) = struct.unpack_from("<I", buf, WAL_HEAD.size + WAL_PAYLOAD)
    if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
        return None
    payload = buf[WAL_HEAD.size : WAL_HEAD.size + WAL_PAYLOAD]
    return channel, seq, payload


def _peak_to_peak(payload: bytes) -> int:
    it = struct.iter_unpack("<h", payload)
    first = next(it)[0]
    lo = hi = first
    for (value,) in it:
        if value < lo:
            lo = value
        if value > hi:
            hi = value
    return hi - lo


def open(path: str) -> "Card":  # noqa: A001 - 题面指定的库接口名
    """打开一张卡；路径不存在时建立全零新卡，已存在则按原数据打开。"""
    return Card(path)


class Card:
    """单张波形卡的句柄，支持多线程共享（一个采录线程 + 一个整理线程）。"""

    def __init__(self, path: str):
        self._path = path
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self._cond = threading.Condition(threading.Lock())
        self._closed = False
        self._packing = False
        # 正在两段式写入中的物理槽：任何重定向都不得指向它
        self._progress_slot = None
        self._half_done = False
        self._on_half = None

        try:
            size = os.fstat(self._fd).st_size
            if size == 0:
                self._create_new()
            elif size != CARD_SIZE:
                raise RuntimeError(
                    "not a card file (size=%d, expected=%d): %s"
                    % (size, CARD_SIZE, path)
                )
            else:
                self._recover()
        except BaseException:
            os.close(self._fd)
            raise

    # ------------------------------------------------------------ 底层 I/O
    def _pread(self, off: int, size: int) -> bytes:
        chunks = []
        got = 0
        while got < size:
            chunk = os.pread(self._fd, size - got, off + got)
            if not chunk:
                raise OSError("short read on card file")
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def _pwrite(self, off: int, data) -> None:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.pwrite(self._fd, view[written:], off + written)
            if n <= 0:
                raise OSError("short write on card file")
            written += n

    def _fsync(self) -> None:
        os.fsync(self._fd)

    # ------------------------------------------------------------ 建卡/恢复
    def _create_new(self) -> None:
        # 整块卡（含数据槽与工作区）先清零落盘
        zeros = b"\x00" * 65536
        remaining = CARD_SIZE
        while remaining:
            chunk = zeros if remaining >= len(zeros) else zeros[:remaining]
            self._pwrite(CARD_SIZE - remaining, chunk)
            remaining -= len(chunk)
        self._map = [("P", i) for i in range(N_CHANNELS)]
        self._wal = {}          # idx -> (channel, seq, payload)
        self._wal_seq = [0] * WAL_COUNT
        self._sealed = False
        self._hdr_seq = 0
        self._commit_locked()
        self._fsync()
        # 尽量保证新建目录项也持久化
        try:
            dirfd = os.open(os.path.dirname(os.path.abspath(self._path)) or ".",
                            os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError:
            pass

    def _recover(self) -> None:
        sector_a = self._pread(WORK_OFF, H_SECTOR)
        sector_b = self._pread(WORK_OFF + H_SECTOR, H_SECTOR)
        candidates = []
        for sector in (sector_a, sector_b):
            parsed = _parse_header(sector)
            if parsed is not None:
                candidates.append(parsed)
        if not candidates:
            raise RuntimeError("card header unreadable: %s" % self._path)
        candidates.sort(key=lambda item: item[0])
        self._hdr_seq, self._sealed, self._map = candidates[-1]

        self._wal = {}
        self._wal_seq = [0] * WAL_COUNT
        for idx in range(WAL_COUNT):
            parsed = _parse_wal(self._pread(_wal_offset(idx), WAL_REC_SIZE))
            if parsed is None:
                continue
            channel, seq, payload = parsed
            self._wal_seq[idx] = seq
            # 仅登记仍被最新映射引用的记录；未被引用的是覆盖后残留的旧
            # 记录（可能 channel 标签不同），一律视为空槽，后续直接覆写。
            if any(e == ("W", idx) for e in self._map):
                self._wal[idx] = (channel, seq, payload)

        # 一致性校验：映射引用的位置必须真实有效
        for channel, entry in enumerate(self._map):
            t, v = entry
            if t == "P":
                if not (0 <= v < N_CHANNELS):
                    raise RuntimeError("corrupt mapping in card header")
            else:
                # 记录头里的 channel 标签是写入时的旧属主；rewire 后映射
                # 可以把同一 WAL 槽改派给别的通道，因此这里只校验记录存在。
                if v not in self._wal:
                    raise RuntimeError(
                        "channel %d references missing WAL slot %d" % (channel, v)
                    )
        if self._sealed and any(t != "P" or v != i
                                for i, (t, v) in enumerate(self._map)):
            raise RuntimeError("sealed card has non-identity mapping")

    # ------------------------------------------------------------ 头提交
    def _commit_locked(self) -> None:
        """原子提交当前映射/封口状态（双扇区交替，崩溃总有一份完整旧头）。"""
        self._hdr_seq += 1
        sector = _build_header(self._hdr_seq, self._sealed, self._map)
        off = WORK_OFF + (0 if self._hdr_seq % 2 == 1 else H_SECTOR)
        self._pwrite(off, sector)
        self._fsync()
        # 建卡路径在持锁之前调用本方法；运行期调用均持锁，唤醒等待的 put
        if self._cond._is_owned():
            self._cond.notify_all()

    # ------------------------------------------------------------ 分配辅助
    def _free_wal_locked(self) -> int:
        used = {v for t, v in self._map if t == "W"}
        for idx in range(WAL_COUNT):
            if idx not in used:
                return idx
        return -1

    def _free_phys_locked(self) -> int:
        """引用计数为 0 的物理槽；只要存在 WAL 项就至少有一个空物理槽。

        正在半写的槽（_progress_slot）虽然尚未被映射引用，也不能分配：
        它的后半段仍由整理线程持有，写入别处的数据会被随后的续写破坏。
        """
        used = [False] * N_CHANNELS
        for t, v in self._map:
            if t == "P":
                used[v] = True
        for slot in range(N_CHANNELS):
            if not used[slot] and slot != self._progress_slot:
                return slot
        raise RuntimeError("no free physical slot")

    def _evict_one_wal_locked(self) -> None:
        """把一条 WAL 记录整槽搬入空物理槽，腾出一个 WAL 槽。

        整槽写入（两段都在本方法内完成），不经过半写回调，因此在
        on_half 回调停住整理时也可由 put 路径安全调用，避免互相等待。
        """
        for channel, entry in enumerate(self._map):
            if entry[0] != "W":
                continue
            idx = entry[1]
            payload = self._wal[idx][2]
            slot = self._free_phys_locked()
            self._pwrite(slot * SLOT_SIZE, bytes(payload))
            self._fsync()
            if self._map[channel] == ("W", idx):
                self._map[channel] = ("P", slot)
                self._commit_locked()
            return
        raise RuntimeError("nothing to evict")

    def _write_phys_locked(self, slot: int, payload) -> None:
        """写一个物理数据槽；本次 pack 的首次物理写在半写点触发回调。"""
        off = slot * SLOT_SIZE
        self._progress_slot = slot
        try:
            self._pwrite(off, bytes(payload[:HALF_SIZE]))
            self._fsync()
            if not self._half_done:
                self._half_done = True
                callback = self._on_half
                self._cond.release()
                try:
                    if callback is not None:
                        callback()
                finally:
                    self._cond.acquire()
            self._pwrite(off + HALF_SIZE, bytes(payload[HALF_SIZE:]))
            self._fsync()
        finally:
            self._progress_slot = None

    # ------------------------------------------------------------ 公共接口
    def put(self, i: int, raw) -> None:
        """确认通道 i 的一条 4096 字节原样（崩溃原子）。"""
        if not isinstance(i, int) or not (0 <= i < N_CHANNELS):
            raise ValueError("channel out of range: %r" % (i,))
        raw = bytes(raw)
        if len(raw) != SLOT_SIZE:
            raise ValueError("raw must be exactly %d bytes" % SLOT_SIZE)

        with self._cond:
            if self._sealed:
                raise RuntimeError("card already sealed and pulled")

            idx = self._free_wal_locked()
            while idx < 0:
                try:
                    # 优先整槽驱逐：整槽写不经过半写回调，整理停在回调里
                    # 时也能完成，因此不会与整理线程互相死锁。
                    self._evict_one_wal_locked()
                except RuntimeError:
                    # 回调窗口内可安全驱逐的空物理槽已用尽，等待整理续做；
                    # 整理的每次提交都会 notify_all，封口后这里立即报错。
                    if self._sealed:
                        raise RuntimeError("card already sealed and pulled")
                    self._cond.wait()
                idx = self._free_wal_locked()

            seq = self._wal_seq[idx] + 1
            self._pwrite(_wal_offset(idx), _build_wal(i, seq, raw))
            self._fsync()
            self._wal[idx] = (i, seq, raw)
            self._wal_seq[idx] = seq
            self._map[i] = ("W", idx)
            self._commit_locked()
            self._cond.notify_all()

    def rewire(self, p) -> None:
        """按 0..255 的排列整体换线：新通道 i 取得换线前通道 p[i] 的原样。"""
        try:
            perm = list(p)
        except TypeError as exc:
            raise ValueError("rewire expects a permutation of 256 channels") from exc
        if len(perm) != N_CHANNELS:
            raise ValueError("permutation must have length %d" % N_CHANNELS)
        if any(not isinstance(x, int) or not (0 <= x < N_CHANNELS)
               for x in perm):
            raise ValueError("permutation entries must be channels 0..255")
        if len(set(perm)) != N_CHANNELS:
            raise ValueError("permutation must contain each channel exactly once")

        with self._cond:
            if self._sealed:
                raise RuntimeError("card already sealed and pulled")
            old = list(self._map)
            self._map = [old[perm[i]] for i in range(N_CHANNELS)]
            self._commit_locked()

    def snapshot(self, ids):
        """按给定通道号顺序返回同一时点的 (原样, 峰峰值) 列表。"""
        ids = list(ids)
        if any(not isinstance(i, int) or not (0 <= i < N_CHANNELS)
               for i in ids):
            raise ValueError("snapshot ids must be channels 0..255")

        result = []
        with self._cond:
            for channel in ids:
                t, v = self._map[channel]
                if t == "W":
                    payload = self._wal[v][2]
                else:
                    payload = self._pread(v * SLOT_SIZE, SLOT_SIZE)
                result.append((bytes(payload), _peak_to_peak(payload)))
        return result

    def pack(self, on_half=None) -> None:
        """整理原卡：逐槽写成通道 i 的最后确认原样，成功后封口拔卡。

        on_half 在本次整理首次写物理数据槽、前 2048 字节已落盘而
        后 2048 字节尚未写入时于锁外调用一次；期间采录线程可继续工作。
        """
        with self._cond:
            if self._sealed:
                return
            if self._packing:
                raise RuntimeError("pack already in progress")
            self._packing = True
            self._on_half = on_half
            self._half_done = False
            try:
                while True:
                    # 1) 先把所有 WAL resident 的确认原样落进物理槽
                    wal_channel = next(
                        (ch for ch, e in enumerate(self._map) if e[0] == "W"),
                        None,
                    )
                    if wal_channel is not None:
                        idx = self._map[wal_channel][1]
                        payload = self._wal[idx][2]
                        slot = self._free_phys_locked()
                        self._write_phys_locked(slot, payload)
                        if self._map[wal_channel] == ("W", idx):
                            self._map[wal_channel] = ("P", slot)
                            self._commit_locked()
                        continue

                    # 2) 全部在物理槽上，当前映射是一个置换
                    perm = [v for _t, v in self._map]
                    if all(perm[ch] == ch for ch in range(N_CHANNELS)):
                        break

                    # 取一个含最小未归位槽的置换环：perm[c_j] == c_{j+1}
                    start = next(ch for ch in range(N_CHANNELS)
                                 if perm[ch] != ch)
                    cycle = []
                    cur = start
                    while True:
                        cycle.append(cur)
                        cur = perm[cur]
                        if cur == start:
                            break
                    tail = cycle[-1]

                    # 3) 环备份必须落在 WAL（置换已占满全部物理槽）。
                    #    先保证至少一个空 WAL 槽：WAL 满时必有空物理槽，
                    #    整槽驱逐不经过半写回调，故回调停住时也安全。
                    wal_idx = self._free_wal_locked()
                    if wal_idx < 0:
                        self._evict_one_wal_locked()
                        continue  # 驱逐后映射已变，外循环重新收敛状态
                    temp = self._pread(start * SLOT_SIZE, SLOT_SIZE)
                    seq = self._wal_seq[wal_idx] + 1
                    self._pwrite(_wal_offset(wal_idx),
                                 _build_wal(tail, seq, temp))
                    self._fsync()
                    if self._map[tail] != ("P", start):
                        # 写 WAL 期间状态被采录线程改动，记录成为孤儿，
                        # 外循环重来；孤儿槽后续会被当作空槽直接覆写。
                        continue
                    self._wal[wal_idx] = (tail, seq, temp)
                    self._wal_seq[wal_idx] = seq
                    self._map[tail] = ("W", wal_idx)
                    self._commit_locked()

                    # 4) 沿环逐槽归位；回调释放锁后状态可能被采录线程改动，
                    #    每次只处理仍与快照一致的通道，其余交回外循环自愈。
                    for j, channel in enumerate(cycle):
                        entry = self._map[channel]
                        if entry[0] == "W" or entry[1] == channel:
                            # 已被改成 WAL（外循环负责排空）或已归位
                            continue
                        if j < len(cycle) - 1:
                            payload = self._pread(entry[1] * SLOT_SIZE,
                                                  SLOT_SIZE)
                        else:
                            payload = temp
                        self._write_phys_locked(channel, payload)
                        if self._map[channel] == entry:
                            self._map[channel] = ("P", channel)
                            self._commit_locked()

                # 5) 全部归位：封口（头提交是拔卡的原子点）
                self._sealed = True
                self._commit_locked()
                self._fsync()
            finally:
                self._packing = False
                self._on_half = None
                self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            if not self._closed:
                self._fsync()
                os.close(self._fd)
                self._closed = True

    def __enter__(self) -> "Card":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def sealed(self) -> bool:
        with self._cond:
            return self._sealed
