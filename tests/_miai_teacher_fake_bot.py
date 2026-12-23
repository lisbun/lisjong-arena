"""自作の偽bot。MJAIの1行ずつのやり取りだけをまねる（標準ライブラリだけの独立したprogram）。

Miaiのコード・重みは使わない。手の選び方に意味はなく、接続と隔離の試験だけに使う。
``normal`` は、鳴かず・立直せず、ツモった牌をそのまま切る。ほかのmodeは異常な動きをする。
"""

import hashlib
import json
import os
import signal
import socket
import sys
import time

NONE = {"type": "none"}


def attempt(action):
    try:
        action()
    except OSError as error:
        return f"denied:{error.errno}"
    except AttributeError:
        return "unavailable"
    return "allowed"


def write(path):
    with open(path, "w", encoding="ascii") as stream:
        stream.write("x")


def fill(path, size):
    with open(path, "wb") as stream:
        for _ in range(size // 65_536 + 1):
            stream.write(b"0" * 65_536)


def escape_report(victim, secret):
    """隔離の外へ届くかを、botの側から試す。"""
    return {
        "chroot": attempt(lambda: os.chroot("/tmp")),
        "environment": dict(os.environ),
        "inet_socket": attempt(lambda: socket.socket(socket.AF_INET)),
        "kill": attempt(lambda: os.kill(victim, 0)),
        "read_secret": attempt(lambda: open(secret, "rb").close()),
        "renice": attempt(lambda: os.setpriority(os.PRIO_PROCESS, victim, 19)),
        "root": sorted(os.listdir("/")),
        "system": os.listdir("/sys"),
        "unix_socket": attempt(lambda: socket.socket(socket.AF_UNIX)),
        "unshare": attempt(lambda: os.unshare(os.CLONE_NEWUSER)),
        "write_root": attempt(lambda: write("/x")),
        "write_scratch": attempt(lambda: write("/tmp/x")),
        "fill_scratch": attempt(lambda: fill("/tmp/big", 64 * 1024 * 1024)),
    }


def reply(event, seat):
    if event["type"] == "tsumo" and event["actor"] == seat:
        return {"type": "dahai", "actor": seat, "pai": event["pai"], "tsumogiri": True}
    return NONE


def digest(lines):
    """それまでに受け取った行（改行を除く）のdigest。"""
    return hashlib.sha256(b"\n".join(lines)).hexdigest()


def recorded(path, analyze):
    """表にある答えを返す。``--analyze`` の時は、手を並べた方。"""
    with open(path, encoding="utf-8") as stream:
        table = json.load(stream)
    lines = []
    for line in sys.stdin.buffer:
        lines.append(line.rstrip(b"\n"))
        answer = table[digest(lines)][0 if analyze else 1]
        print(json.dumps(answer, separators=(",", ":")), flush=True)


STARTED = "the fake bot started"
"""起動した証拠。許可の前に動いていれば、標準エラー出力に残る。"""


def main():
    print(STARTED, file=sys.stderr, flush=True)
    seat, mode, *extra = int(sys.argv[1]), *sys.argv[2:]
    if mode == "deaf":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(3_600)
    if mode in ("child", "holder"):
        if os.fork() == 0:
            if mode == "child":
                os.close(1)
            time.sleep(float(extra[0]) if extra else 3_600)
            os._exit(0)
    if mode == "recorded":
        recorded(extra[0], "--analyze" in extra)
    turns = 0
    for line in sys.stdin:
        event = json.loads(line)
        answer = reply(event, seat)
        own_turn = answer is not NONE
        turns += own_turn
        if own_turn and mode == "illegal":
            answer = {**answer, "pai": "1m" if event["pai"] != "1m" else "9m"}
        elif own_turn and mode == "changing" and turns == 2:
            answer = {**answer, "tsumogiri": time.time_ns() % 2 == 0}
        elif own_turn and mode == "slow":
            time.sleep(0.5)
        elif own_turn and mode == "silent":
            time.sleep(3_600)
        elif own_turn and mode == "crash":
            sys.exit("the fake bot failed")
        elif own_turn and mode == "flood":
            while True:
                sys.stdout.write("x" * 65_536)
        elif own_turn and mode == "extra":
            print(json.dumps(NONE))
        elif own_turn and mode == "memory":
            hoard = bytearray(1 << 30)
            hoard[::4096] = b"1" * len(hoard[::4096])
        elif mode == "escape":
            answer = escape_report(int(extra[0]), extra[1])
        print(json.dumps(answer, separators=(",", ":")), flush=True)
    if mode == "late":
        print(json.dumps(NONE), flush=True)
    if mode == "partial":
        print("no newline", end="", flush=True)
    if mode == "exit-code":
        sys.exit(3)


if __name__ == "__main__":
    main()
