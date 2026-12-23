"""外部教師bot（Miai B）との接続の停止理由。"""


class TeacherStop(Exception):
    """対局を止める。成功分だけの結果や代わりの手は作らない。

    ``reason`` は機械で読む短い名前、``detail`` は人が読む補足である。``context`` には
    止まった半荘・席と、席から見える範囲の直前のやり取りだけを入れる。
    """

    def __init__(self, reason: str, detail: str = "", **context) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
        self.context = context


__all__ = ["TeacherStop"]
