"""外部processと、期限つきで1行ずつやり取りする。

- 期限は絶対時刻で、送信・待ち・受信の全体に適用する。期限より後に届いた行は、待ち合わせの都合で
  見えていても受け取らない。
- 1行の依頼に1行の返答だけを認める。余分な行、改行のない端数、読み切れない出力は異常とする。
- 標準出力・標準エラー出力のどちらも、正常な終端（EOF）まで読めた時だけ、読み終えたとみなす。
  読取りの失敗は終端と区別し、待っている側へ伝える。
"""

import os
import select
import subprocess
import threading
import time
from collections import deque

from .errors import TeacherStop

_CHUNK = 65_536
_STDERR_TAIL = 4_096


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


class LineChannel:
    """``process`` の標準入出力。processの起動と終了はcallerが持つ。"""

    def __init__(
        self, process: subprocess.Popen, *, line_bytes: int, output_bytes: int
    ) -> None:
        self._process = process
        self._line_bytes = line_bytes
        self._output_bytes = output_bytes
        self._arrived = threading.Condition()
        self._lines: deque[tuple[float, bytes]] = deque()
        """読み取った時刻と行。"""
        self._ended: set[str] = set()
        """正常な終端まで読めたstream。"""
        self._fault: tuple[str, str] | None = None
        self._rest = b""
        self._stderr = b""
        os.set_blocking(process.stdin.fileno(), False)
        self._threads = [
            threading.Thread(target=self._read, args=item, daemon=True)
            for item in (
                ("stdout", process.stdout, self._take_stdout),
                ("stderr", process.stderr, self._take_stderr),
            )
        ]
        for thread in self._threads:
            thread.start()

    # -- 読取り ------------------------------------------------------------

    def _set_fault(self, reason: str, detail: str) -> None:
        with self._arrived:
            self._fault = self._fault or (reason, detail)
            self._arrived.notify_all()

    def _read(self, name: str, stream, take) -> None:
        """終端まで読む。上限を超えた後は、終端を確かめるためだけに読み捨てる。"""
        total = 0
        try:
            while (chunk := stream.read(_CHUNK)) != b"":
                total += len(chunk)
                if total > self._output_bytes:
                    self._set_fault("output_limit", name)
                if self._fault is None:
                    take(chunk)
            if name == "stdout" and self._rest:
                self._set_fault("unexpected_output", "the output ends inside a line")
        except Exception as error:
            return self._set_fault("output_unreadable", f"{name}: {error!r}")
        with self._arrived:
            self._ended.add(name)
            self._arrived.notify_all()

    def _take_stdout(self, chunk: bytes) -> None:
        now = time.monotonic()
        *complete, self._rest = (self._rest + chunk).split(b"\n")
        if any(len(line) > self._line_bytes for line in (*complete, self._rest)):
            return self._set_fault("line_limit", "stdout")
        with self._arrived:
            self._lines.extend((now, line) for line in complete)
            self._arrived.notify_all()

    def _take_stderr(self, chunk: bytes) -> None:
        self._stderr = (self._stderr + chunk)[-_STDERR_TAIL:]

    def stderr_tail(self) -> str:
        return self._stderr.decode("utf-8", errors="replace")[-1_000:]

    # -- やり取り ----------------------------------------------------------

    def require_silence(self) -> None:
        """依頼していないのに届いた出力や、異常がないこと。"""
        with self._arrived:
            if self._fault is not None:
                raise TeacherStop(*self._fault)
            if self._lines:
                raise TeacherStop("unexpected_output", "a line without a request")
            if "stdout" in self._ended:
                raise TeacherStop("bot_exited", self.stderr_tail())

    def send(self, line: bytes, deadline: float) -> None:
        data = line + b"\n"
        descriptor = self._process.stdin.fileno()
        while data:
            remaining = _remaining(deadline)
            if not remaining:
                raise TeacherStop("reply_timeout", "a line was not taken in time")
            if not select.select([], [descriptor], [], remaining)[1]:
                continue
            try:
                data = data[os.write(descriptor, data) :]
            except BlockingIOError:
                continue
            except OSError:
                raise TeacherStop("bot_exited", self.stderr_tail()) from None

    def exchange(self, line: bytes, deadline: float) -> bytes:
        """1行を渡し、``deadline`` までに届いた1行を受け取る。"""
        self.require_silence()
        self.send(line, deadline)
        return self.receive(deadline)

    def receive(self, deadline: float) -> bytes:
        """``deadline`` までに届いた、ちょうど1行。"""
        with self._arrived:
            self._arrived.wait_for(
                lambda: self._lines or self._fault or "stdout" in self._ended,
                _remaining(deadline),
            )
            if self._fault is not None:
                raise TeacherStop(*self._fault)
            if len(self._lines) > 1:
                raise TeacherStop("unexpected_output", "more than one reply line")
            if self._lines:
                arrived, reply = self._lines.popleft()
                if arrived <= deadline:
                    return reply
            elif "stdout" in self._ended:
                raise TeacherStop("bot_exited", self.stderr_tail())
        raise TeacherStop("reply_timeout", "no reply before the deadline")

    # -- 終了 --------------------------------------------------------------

    def finish(self, deadline: float) -> None:
        """入力を閉じ、余分な出力なしに、期限までに終了コード0で終わること。"""
        self._process.stdin.close()
        try:
            code = self._process.wait(_remaining(deadline))
        except subprocess.TimeoutExpired:
            raise TeacherStop("exit_timeout", "still running after the end") from None
        drained = self._drained(deadline)
        if self._fault is not None:
            raise TeacherStop(*self._fault)
        if not drained:
            raise TeacherStop("output_incomplete", "the output is still open")
        if self._lines:
            raise TeacherStop("unexpected_output", "output after the last request")
        if code != 0:
            raise TeacherStop("bot_exited", f"exit code {code}: {self.stderr_tail()}")

    def _drained(self, deadline: float) -> bool:
        """どちらのstreamも、期限までに正常な終端まで読めたこと。"""
        for thread in self._threads:
            thread.join(_remaining(deadline))
        with self._arrived:
            return self._ended == {"stdout", "stderr"}

    def close(self, deadline: float) -> bool:
        """processを止めた後の片付け。出力の終わりを確かめられなければ ``False``。"""
        drained = self._drained(deadline)
        if any(thread.is_alive() for thread in self._threads):
            return False
        for stream in (
            self._process.stdin,
            self._process.stdout,
            self._process.stderr,
        ):
            stream.close()
        return drained


__all__ = ["LineChannel"]
