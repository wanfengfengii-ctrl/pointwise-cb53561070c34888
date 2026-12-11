"""命令行入口：python3 -m card_demo

父进程编排完整故障场景：
  1. 子进程用 Random(319) 装满 256 槽并按 p[i]=(i+1)%256 换线；
  2. 子进程整理卡在首个物理槽半写点停住，采录线程并发补录通道 0
     并完成快照（峰峰值 65535）；
  3. 补录确认后父进程 SIGKILL 强停子进程；
  4. 父进程重开同一路径，读回换线结果与补录；
  5. 再次整理封口，直接按固定偏移读前 1 MiB 逐槽核对（含槽 255）。
"""

from __future__ import annotations

import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading

import card

ALT_WAVE = struct.pack("<%dh" % card.N_SAMPLES,
                       *[(-32768 if k % 2 == 0 else 32767)
                         for k in range(card.N_SAMPLES)])


def _worker(card_path: str, wfd: int) -> None:
    import random

    notify = os.fdopen(wfd, "w")
    half_event = threading.Event()
    release_event = threading.Event()

    def on_half():
        print("[worker] 半写点：前 2048 字节已落盘，回调停住整理", flush=True)
        notify.write("HALF\n")
        notify.flush()
        half_event.set()
        release_event.wait()  # 正常路径不放行，等待父进程强停

    rng = random.Random(319)
    with card.open(card_path) as c:
        for i in range(card.N_CHANNELS):
            c.put(i, rng.randbytes(card.SLOT_SIZE))
        perm = [(i + 1) % card.N_CHANNELS for i in range(card.N_CHANNELS)]
        c.rewire(perm)

        # 单进程内采录线程与整理线程共用同一卡实例
        packer = threading.Thread(
            target=c.pack,
            kwargs={"on_half": on_half},
            name="packer",
            daemon=True,
        )
        packer.start()

        half_event.wait()
        # 整理停在半写点期间，采录线程照常补录并实读
        c.put(0, ALT_WAVE)
        raw, p2p = c.snapshot([0])[0]
        assert raw == ALT_WAVE and p2p == 65535, (raw == ALT_WAVE, p2p)
        print("[worker] 半写期间补录通道 0 并快照：峰峰值=%d（应为 65535）"
              % p2p, flush=True)
        notify.write("PUT_CONFIRMED p2p=%d\n" % p2p)
        notify.flush()

        # 补录已确认，停在这里等父进程 SIGKILL
        release_event.wait()


def _expected_raws():
    import random

    rng = random.Random(319)
    return [rng.randbytes(card.SLOT_SIZE) for _ in range(card.N_CHANNELS)]


def _main_parent() -> int:
    workdir = tempfile.mkdtemp(prefix="card_demo_")
    card_path = os.path.join(workdir, "station.card")
    print("卡文件：%s" % card_path)

    rfd, wfd = os.pipe()
    os.set_inheritable(wfd, True)
    worker = subprocess.Popen(
        [sys.executable, "-m", "card_demo", "worker", card_path,
         str(wfd)],
        close_fds=False,
    )
    os.close(wfd)

    pipe = os.fdopen(rfd, "r")
    confirmed = False
    while not confirmed:
        line = pipe.readline()
        if not line:
            break
        if line.startswith("PUT_CONFIRMED"):
            confirmed = True
    assert confirmed, "子进程未完成半写补录确认"
    os.kill(worker.pid, signal.SIGKILL)
    worker.wait()
    print("[parent] 已在补录确认后 SIGKILL 强停子进程（退出码 %d）"
          % worker.returncode)

    raws = _expected_raws()

    # ---- 重开：换线与补录必须完整读回 ----
    with card.open(card_path) as c:
        raw0, p2p0 = c.snapshot([0])[0]
        assert raw0 == ALT_WAVE and p2p0 == 65535
        print("[parent] 重开快照通道 0：补录波形完整，峰峰值=%d" % p2p0)

        for i in range(1, card.N_CHANNELS):
            raw, _ = c.snapshot([i])[0]
            assert raw == raws[(i + 1) % card.N_CHANNELS], i
        print("[parent] 重开核对通道 1..255：换线映射全部正确"
              "（通道 i 读到旧通道 i+1 的原样）")

        # ---- 再次整理并封口拔卡 ----
        c.pack()
        assert c.sealed

    # ---- 复核仪视角：固定偏移直读前 1 MiB，逐槽核对 ----
    with open(card_path, "rb") as f:
        for slot in range(card.N_CHANNELS):
            f.seek(slot * card.SLOT_SIZE)
            block = f.read(card.SLOT_SIZE)
            expected = ALT_WAVE if slot == 0 else raws[(slot + 1) % 256]
            assert block == expected, slot
    print("[parent] 拔卡后逐槽直读：256 槽全部逐字节正确")

    with open(card_path, "rb") as f:
        f.seek(255 * card.SLOT_SIZE)
        slot255 = f.read(card.SLOT_SIZE)
    assert slot255 == raws[0]
    print("[parent] 槽 255 = 换线前通道 0 的波形：核对通过")

    # ---- 封口后拒绝继续采录 ----
    sealed = card.open(card_path)
    try:
        sealed.put(0, b"\x00" * card.SLOT_SIZE)
    except RuntimeError:
        print("[parent] 拔卡后再打开拒绝写卡：符合预期")
    else:
        raise AssertionError("sealed card accepted put")
    finally:
        sealed.close()

    os.remove(card_path)
    os.rmdir(workdir)
    print("演示完成：半写并发实读、强停原子性、重开读回、拔卡槽读全部通过")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "worker":
        _worker(argv[1], int(argv[2]))
        return 0
    return _main_parent()


if __name__ == "__main__":
    raise SystemExit(main())
