"""独立压力脚本：整个 pack 期间多个采录线程持续补录，验证封口正确性。"""

import os
import random
import struct
import sys
import tempfile
import threading

sys.path.insert(0, os.getcwd())

import card  # noqa: E402


def main() -> int:
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "stress.card")
    rng = random.Random(2026)
    raws = [rng.randbytes(card.SLOT_SIZE) for _ in range(card.N_CHANNELS)]

    with card.open(path) as c:
        for i, raw in enumerate(raws):
            c.put(i, raw)
        c.rewire([(i + 1) % card.N_CHANNELS
                  for i in range(card.N_CHANNELS)])

        stop = threading.Event()
        alt = struct.pack("<%dh" % card.N_SAMPLES,
                          *[-32768, 32767] * (card.N_SAMPLES // 2))
        last = {}
        lock = threading.Lock()

        def producer(seed):
            local = random.Random(seed)
            count = 0
            while not stop.is_set():
                ch = local.randrange(card.N_CHANNELS)
                wave = alt if local.random() < 0.5 else bytes(
                    [local.randrange(256)]) * card.SLOT_SIZE
                try:
                    c.put(ch, wave)
                except RuntimeError:
                    break  # 封口拔卡，生产者退出
                with lock:
                    last[ch] = wave
                count += 1
            return count

        threads = [threading.Thread(target=producer, args=(100 + k,))
                   for k in range(4)]
        entered = threading.Event()

        def on_half():
            entered.set()
            # 半写点停一小段，让生产者在回调窗口里多跑一会
            stop.wait(0.15)

        for t in threads:
            t.start()
        entered.wait(5)
        c.pack(on_half=on_half)
        stop.set()
        for t in threads:
            t.join(10)
            assert not t.is_alive()
        assert c.sealed

    with open(path, "rb") as f:
        image = f.read(card.DATA_SIZE)
    for slot in range(card.N_CHANNELS):
        expected = last.get(slot, raws[(slot + 1) % card.N_CHANNELS])
        block = image[slot * card.SLOT_SIZE:(slot + 1) * card.SLOT_SIZE]
        assert block == expected, slot
    print("stress OK: %d 个通道被补录，封口逐槽正确" % len(last))
    os.remove(path)
    os.rmdir(tmp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
