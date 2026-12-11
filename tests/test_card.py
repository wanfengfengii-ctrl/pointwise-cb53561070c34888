"""card 库回归测试。"""

from __future__ import annotations

import os
import random
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import card


def make_raw(fill: int) -> bytes:
    return bytes([fill & 0xFF]) * card.SLOT_SIZE


def wave(seq) -> bytes:
    return struct.pack("<%dh" % card.N_SAMPLES, *seq)


class LayoutAndOpenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "c.card")

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def test_new_card_size_and_zeros(self):
        with card.open(self.path) as c:
            pass
        self.assertEqual(os.path.getsize(self.path), card.CARD_SIZE)
        with open(self.path, "rb") as f:
            data = f.read()
        self.assertEqual(len(data), card.CARD_SIZE)
        # 前 1 MiB 全零
        self.assertEqual(data[: card.DATA_SIZE], b"\x00" * card.DATA_SIZE)
        # 全零槽峰峰值为 0
        with card.open(self.path) as c:
            snaps = c.snapshot(list(range(card.N_CHANNELS)))
        self.assertTrue(all(p2p == 0 and raw == b"\x00" * card.SLOT_SIZE
                            for raw, p2p in snaps))

    def test_reopen_preserves_data(self):
        with card.open(self.path) as c:
            c.put(3, make_raw(0x13))
        with card.open(self.path) as c:
            raw, p2p = c.snapshot([3])[0]
        self.assertEqual(raw, make_raw(0x13))
        self.assertEqual(p2p, 0)

    def test_bad_size_rejected(self):
        with open(self.path, "wb") as f:
            f.write(b"\x00" * 1024)
        with self.assertRaises(RuntimeError):
            card.open(self.path)


class PutAndSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "c.card")
        self.c = card.open(self.path)

    def tearDown(self):
        self.c.close()
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def test_put_validation(self):
        with self.assertRaises(ValueError):
            self.c.put(-1, b"\x00" * card.SLOT_SIZE)
        with self.assertRaises(ValueError):
            self.c.put(256, b"\x00" * card.SLOT_SIZE)
        with self.assertRaises(ValueError):
            self.c.put(0, b"\x00" * (card.SLOT_SIZE - 1))

    def test_peak_to_peak(self):
        self.c.put(0, wave([-32768, 32767] * (card.N_SAMPLES // 2)))
        _, p2p = self.c.snapshot([0])[0]
        self.assertEqual(p2p, 65535)

        self.c.put(1, wave([10] * card.N_SAMPLES))
        _, p2p = self.c.snapshot([1])[0]
        self.assertEqual(p2p, 0)

        self.c.put(2, wave([100, -50, 200, -300] + [0] * (card.N_SAMPLES - 4)))
        _, p2p = self.c.snapshot([2])[0]
        self.assertEqual(p2p, 500)  # 200 - (-300)

    def test_snapshot_order_and_empty(self):
        self.c.put(0, wave([10] * card.N_SAMPLES))
        self.c.put(1, wave([20] * card.N_SAMPLES))
        self.c.put(2, wave([30] * card.N_SAMPLES))
        self.assertEqual(self.c.snapshot([]), [])
        snaps = self.c.snapshot([2, 0, 1])
        self.assertEqual([s[1] for s in snaps], [0, 0, 0])
        self.assertEqual(snaps[0][0], wave([30] * card.N_SAMPLES))
        self.assertEqual(snaps[1][0], wave([10] * card.N_SAMPLES))
        self.assertEqual(snaps[2][0], wave([20] * card.N_SAMPLES))

    def test_snapshot_bad_id(self):
        with self.assertRaises(ValueError):
            self.c.snapshot([256])

    def test_overwrite_many_times_wal_reuse(self):
        # 远超 WAL 槽数的连续补录，验证回收路径
        total = card.WAL_COUNT * 3 + 5
        for k in range(total):
            self.c.put(5, wave([k - 100] * card.N_SAMPLES))
            raw, _ = self.c.snapshot([5])[0]
            self.assertEqual(raw, wave([k - 100] * card.N_SAMPLES))
        with card.open(self.path) as c2:
            raw, _ = c2.snapshot([5])[0]
        self.assertEqual(raw, wave([total - 1 - 100] * card.N_SAMPLES))


class RewireTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "c.card")
        self.c = card.open(self.path)
        for i, value in enumerate((10, 20, 30)):
            self.c.put(i, wave([value] * card.N_SAMPLES))

    def tearDown(self):
        self.c.close()
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def test_rewire_example(self):
        perm = [1, 2, 0] + list(range(3, card.N_CHANNELS))
        self.c.rewire(perm)
        snaps = self.c.snapshot([0, 1, 2])
        values = [struct.unpack("<h", raw[:2])[0] for raw, _ in snaps]
        self.assertEqual(values, [20, 30, 10])
        self.assertTrue(all(p2p == 0 for _, p2p in snaps))

    def test_invalid_permutations_leave_state(self):
        good = [struct.unpack("<h", raw[:2])[0]
                for raw, _ in self.c.snapshot([0, 1, 2])]
        for bad in (
            [0] * card.N_CHANNELS,                       # 重复
            list(range(card.N_CHANNELS - 1)),            # 过短
            [256] + list(range(card.N_CHANNELS - 1)),    # 越界
        ):
            with self.assertRaises(ValueError):
                self.c.rewire(bad)
        now = [struct.unpack("<h", raw[:2])[0]
               for raw, _ in self.c.snapshot([0, 1, 2])]
        self.assertEqual(now, good)

    def test_rewire_persists(self):
        perm = [(i + 1) % card.N_CHANNELS
                for i in range(card.N_CHANNELS)]
        self.c.rewire(perm)
        self.c.close()
        with card.open(self.path) as c2:
            raw, _ = c2.snapshot([1])[0]
        self.assertEqual(raw, wave([30] * card.N_SAMPLES))


class PackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "c.card")

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def _fill_and_rewire(self, c):
        raws = []
        for i in range(card.N_CHANNELS):
            raw = bytes([(i * 7) & 0xFF, (i * 13) & 0xFF]) * (
                card.SLOT_SIZE // 2
            )
            raws.append(raw)
            c.put(i, raw)
        c.rewire([(i + 1) % card.N_CHANNELS
                  for i in range(card.N_CHANNELS)])
        return raws

    def test_pack_writes_identity_slots(self):
        with card.open(self.path) as c:
            raws = self._fill_and_rewire(c)
            c.pack()
            self.assertTrue(c.sealed)
        with open(self.path, "rb") as f:
            image = f.read(card.DATA_SIZE)
        for slot in range(card.N_CHANNELS):
            block = image[slot * card.SLOT_SIZE:(slot + 1) * card.SLOT_SIZE]
            expected = raws[(slot + 1) % card.N_CHANNELS]
            self.assertEqual(block, expected, slot)
        self.assertEqual(image[255 * card.SLOT_SIZE:
                               256 * card.SLOT_SIZE], raws[0])

    def test_half_callback_timing_and_concurrent_put(self):
        with card.open(self.path) as c:
            raws = self._fill_and_rewire(c)
            entered = threading.Event()
            release = threading.Event()
            observed = {}

            def on_half():
                entered.set()
                release.wait()

            packer = threading.Thread(target=c.pack,
                                      kwargs={"on_half": on_half})
            packer.start()
            self.assertTrue(entered.wait(5))

            # 回调停住期间，前 2048 字节已落盘；快照仍读到完整旧原样
            # 换线 p[i]=(i+1)%256 后，通道 0 的确认原样是原通道 1 的数据
            raw, _ = c.snapshot([0])[0]
            self.assertEqual(raw, raws[1])

            # 采录线程并发补录 + 实读
            alt = wave([-32768, 32767] * (card.N_SAMPLES // 2))
            c.put(0, alt)
            got, p2p = c.snapshot([0])[0]
            self.assertEqual(got, alt)
            self.assertEqual(p2p, 65535)
            observed["alt"] = alt
            release.set()
            packer.join(5)
            self.assertFalse(packer.is_alive())
            self.assertTrue(c.sealed)

        with open(self.path, "rb") as f:
            f.seek(0)
            self.assertEqual(f.read(card.SLOT_SIZE), observed["alt"])
            f.seek(255 * card.SLOT_SIZE)
            self.assertEqual(f.read(card.SLOT_SIZE), raws[0])

    def test_pack_with_no_changes(self):
        with card.open(self.path) as c:
            calls = []
            c.pack(on_half=lambda: calls.append(1))
            # 全部物理槽本身已归位：无物理写，回调不应触发
            self.assertEqual(calls, [])
            self.assertTrue(c.sealed)
            # 封口后再次 pack 为幂等 no-op
            c.pack()

    def test_sealed_rejects_mutation(self):
        with card.open(self.path) as c:
            c.pack()
            with self.assertRaises(RuntimeError):
                c.put(0, make_raw(1))
            with self.assertRaises(RuntimeError):
                c.rewire(list(range(card.N_CHANNELS)))
            # 快照仍可用
            self.assertEqual(c.snapshot([]), [])

    def test_pack_full_random_scenario_with_concurrent_puts(self):
        rng = random.Random(319)
        with card.open(self.path) as c:
            raws = [rng.randbytes(card.SLOT_SIZE)
                    for _ in range(card.N_CHANNELS)]
            for i, raw in enumerate(raws):
                c.put(i, raw)
            c.rewire([(i + 1) % card.N_CHANNELS
                      for i in range(card.N_CHANNELS)])

            entered = threading.Event()
            release = threading.Event()
            packer = threading.Thread(
                target=c.pack,
                kwargs={"on_half": lambda: (entered.set(), release.wait())},
            )
            packer.start()
            entered.wait(5)

            # 半写点对多个通道连续补录，制造 WAL 与环交错
            alt = wave([-32768, 32767] * (card.N_SAMPLES // 2))
            for ch in (0, 7, 255, 100):
                c.put(ch, alt)
                raw, p2p = c.snapshot([ch])[0]
                self.assertEqual(p2p, 65535)
                self.assertEqual(raw, alt)
            release.set()
            packer.join(10)
            self.assertFalse(packer.is_alive())

        alt = wave([-32768, 32767] * (card.N_SAMPLES // 2))
        overridden = {0, 7, 255, 100}
        with open(self.path, "rb") as f:
            image = f.read(card.DATA_SIZE)
        for slot in range(card.N_CHANNELS):
            expected = (alt if slot in overridden
                        else raws[(slot + 1) % card.N_CHANNELS])
            self.assertEqual(
                image[slot * card.SLOT_SIZE:(slot + 1) * card.SLOT_SIZE],
                expected,
                slot,
            )

    def test_many_puts_during_half_window_force_eviction(self):
        # 半写回调窗口内补录次数超过 WAL 容量（15），迫使 put 路径在
        # 整理线程停住期间完成整槽驱逐，且不能死锁、不能写坏半写槽。
        rng = random.Random(77)
        with card.open(self.path) as c:
            raws = [rng.randbytes(card.SLOT_SIZE)
                    for _ in range(card.N_CHANNELS)]
            for i, raw in enumerate(raws):
                c.put(i, raw)
            c.rewire([(i + 1) % card.N_CHANNELS
                      for i in range(card.N_CHANNELS)])

            entered = threading.Event()
            release = threading.Event()
            packer = threading.Thread(
                target=c.pack,
                kwargs={"on_half": lambda: (entered.set(), release.wait())},
            )
            packer.start()
            self.assertTrue(entered.wait(5))

            alt = wave([-32768, 32767] * (card.N_SAMPLES // 2))
            targets = list(range(card.WAL_COUNT - 1))  # 14 个不同通道
            for ch in targets:
                c.put(ch, alt)
                raw, p2p = c.snapshot([ch])[0]
                self.assertEqual(p2p, 65535, ch)
                self.assertEqual(raw, alt, ch)
            release.set()
            packer.join(15)
            self.assertFalse(packer.is_alive())
            self.assertTrue(c.sealed)

        overridden = set(targets)
        with open(self.path, "rb") as f:
            image = f.read(card.DATA_SIZE)
        for slot in range(card.N_CHANNELS):
            expected = (alt if slot in overridden
                        else raws[(slot + 1) % card.N_CHANNELS])
            self.assertEqual(
                image[slot * card.SLOT_SIZE:(slot + 1) * card.SLOT_SIZE],
                expected,
                slot,
            )


    def test_no_files_outside_card(self):
        # 整个生命周期（建卡/补录/换线/半写/整理/重开）只允许动卡文件本身
        entries = lambda: sorted(os.listdir(self.tmp))
        with card.open(self.path) as c:
            self.assertEqual(entries(), ["c.card"])
            self._fill_and_rewire(c)
            self.assertEqual(entries(), ["c.card"])
            entered = threading.Event()
            release = threading.Event()
            packer = threading.Thread(
                target=c.pack,
                kwargs={"on_half": lambda: (entered.set(), release.wait())},
            )
            packer.start()
            entered.wait(5)
            self.assertEqual(entries(), ["c.card"])
            self.assertEqual(os.path.getsize(self.path), card.CARD_SIZE)
            c.put(3, wave([1, 2] * (card.N_SAMPLES // 2)))
            release.set()
            packer.join(10)
            self.assertFalse(packer.is_alive())
        self.assertEqual(entries(), ["c.card"])
        self.assertEqual(os.path.getsize(self.path), card.CARD_SIZE)
        with card.open(self.path):
            self.assertEqual(entries(), ["c.card"])


class CrashAtomicityTests(unittest.TestCase):
    def _run_crashed_worker(self, mode):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "station.card")
        mark = os.path.join(tmp, "mark")
        env = dict(os.environ, CARD_PATH=path, CRASH_MODE=mode, CRASH_MARK=mark)
        proc = subprocess.Popen(
            [sys.executable, os.path.join("tests", "_crash_worker.py")],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.time() + 15
        while not os.path.exists(mark) and time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        time.sleep(0.05)  # 增加落在提交窗口内的概率
        proc.send_signal(signal.SIGKILL)
        out, err = proc.communicate()
        self.assertEqual(proc.returncode, -signal.SIGKILL, err.decode())
        return path, tmp, mark

    def test_put_atomicity_after_kill(self):
        path, tmp, mark = self._run_crashed_worker("put")
        try:
            with card.open(path) as c:
                # put 的头提交发生在强停之后：补录完整未生效
                raw, _ = c.snapshot([7])[0]
                self.assertEqual(raw, make_raw(7))
                # 其余通道不受影响
                for i in (0, 100, 255):
                    raw, _ = c.snapshot([i])[0]
                    self.assertEqual(raw, make_raw(i))
                # 卡仍可继续正常工作
                c.put(7, make_raw(0xAB))
                raw, _ = c.snapshot([7])[0]
                self.assertEqual(raw, make_raw(0xAB))
                c.pack()
        finally:
            if os.path.exists(mark):
                os.remove(mark)
            os.remove(path)
            os.rmdir(tmp)

    def test_rewire_atomicity_after_kill(self):
        path, tmp, mark = self._run_crashed_worker("rewire")
        try:
            with card.open(path) as c:
                # 换线头提交未完成：所有通道保留原读数
                for i in (0, 1, 200, 255):
                    raw, _ = c.snapshot([i])[0]
                    self.assertEqual(raw, make_raw(i))
                # 恢复后仍可换线并整理
                c.rewire([(i + 1) % card.N_CHANNELS
                          for i in range(card.N_CHANNELS)])
                raw, _ = c.snapshot([0])[0]
                self.assertEqual(raw, make_raw(1))
                c.pack()
        finally:
            if os.path.exists(mark):
                os.remove(mark)
            os.remove(path)
            os.rmdir(tmp)


    def test_pack_crash_then_reopen_and_repack(self):
        path, tmp, mark = self._run_crashed_worker("pack")
        try:
            # 强停点在首个物理槽半写处：映射仍指向完整的换线结果，
            # 半写物理槽不被任何映射引用，重开必须自洽
            with card.open(path) as c:
                for i in range(card.N_CHANNELS):
                    raw, _ = c.snapshot([i])[0]
                    expected_ch = (i + 1) % card.N_CHANNELS
                    self.assertEqual(raw, make_raw(expected_ch), i)
                c.pack()
                self.assertTrue(c.sealed)
            with open(path, "rb") as f:
                image = f.read(card.DATA_SIZE)
            for slot in range(card.N_CHANNELS):
                expected = make_raw((slot + 1) % card.N_CHANNELS)
                self.assertEqual(
                    image[slot * card.SLOT_SIZE:(slot + 1) * card.SLOT_SIZE],
                    expected,
                    slot,
                )
        finally:
            if os.path.exists(mark):
                os.remove(mark)
            os.remove(path)
            os.rmdir(tmp)

    def test_repeated_pack_crashes_always_recoverable(self):
        # 每轮用新卡在整理中途随机点强停、重开：恢复必须始终自洽，
        # 随后整理封口必须逐槽正确
        rng = random.Random(1234)
        for trial in range(6):
            tmp = tempfile.mkdtemp()
            path = os.path.join(tmp, "station.card")
            mark = os.path.join(tmp, "mark")
            try:
                env = dict(os.environ, CARD_PATH=path, CRASH_MODE="pack",
                           CRASH_MARK=mark)
                proc = subprocess.Popen(
                    [sys.executable,
                     os.path.join("tests", "_crash_worker.py")],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                deadline = time.time() + 15
                while not os.path.exists(mark) and time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.01 * rng.randrange(1, 20))
                # 随机多等 0~30ms，使强停点分散在半写、环搬移、头提交各处
                time.sleep(rng.random() * 0.03)
                proc.send_signal(signal.SIGKILL)
                _, err = proc.communicate()
                self.assertEqual(proc.returncode, -signal.SIGKILL,
                                 err.decode())

                with card.open(path) as c:
                    # 恢复后映射必须始终是合法状态：每个通道都能读出完整原样
                    snaps = c.snapshot(list(range(card.N_CHANNELS)))
                    self.assertEqual(len(snaps), card.N_CHANNELS)
                    for raw, p2p in snaps:
                        self.assertEqual(len(raw), card.SLOT_SIZE)
                        self.assertGreaterEqual(p2p, 0)
                    c.pack()
                    self.assertTrue(c.sealed)

                with open(path, "rb") as f:
                    image = f.read(card.DATA_SIZE)
                for slot in range(card.N_CHANNELS):
                    self.assertEqual(
                        image[slot * card.SLOT_SIZE:
                              (slot + 1) * card.SLOT_SIZE],
                        make_raw((slot + 1) % card.N_CHANNELS),
                        slot,
                    )
            finally:
                for name in os.listdir(tmp):
                    os.remove(os.path.join(tmp, name))
                os.rmdir(tmp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
