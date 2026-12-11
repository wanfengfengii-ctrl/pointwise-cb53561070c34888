"""供单元测试以子进程方式制造强停现场，避免测试端依赖线程时序。

参数通过环境变量传递：
  CARD_PATH        卡文件路径
  CRASH_MODE       "put" | "rewire" | "pack"
  CRASH_MARK       标记文件路径；子进程在操作的持久提交点之前创建它，
                   随后永久等待 SIGKILL，从而保证强停必然落在提交之前。
"""

import os
import sys
import time

sys.path.insert(0, os.getcwd())

import card  # noqa: E402


def _block_until_killed(mark: str) -> None:
    open(mark, "w").close()
    while True:
        time.sleep(60.0)


def main() -> int:
    path = os.environ["CARD_PATH"]
    mode = os.environ["CRASH_MODE"]
    mark = os.environ["CRASH_MARK"]

    # 先装满可辨认的初始数据
    with card.open(path) as c:
        for i in range(card.N_CHANNELS):
            c.put(i, bytes([i & 0xFF]) * card.SLOT_SIZE)

    if mode == "put":
        with card.open(path) as c:
            # 替换提交点：WAL 已落盘、映射头尚未提交时永久等待
            c._commit_locked = (  # type: ignore[method-assign]
                lambda: _block_until_killed(mark)
            )
            c.put(7, bytes([0xAB]) * card.SLOT_SIZE)

    elif mode == "rewire":
        with card.open(path) as c:
            perm = [(i + 1) % card.N_CHANNELS
                    for i in range(card.N_CHANNELS)]
            c._commit_locked = (  # type: ignore[method-assign]
                lambda: _block_until_killed(mark)
            )
            c.rewire(perm)

    elif mode == "pack":
        with card.open(path) as c:
            c.rewire([(i + 1) % card.N_CHANNELS
                      for i in range(card.N_CHANNELS)])
            c.pack(on_half=lambda: _block_until_killed(mark))

    else:
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
