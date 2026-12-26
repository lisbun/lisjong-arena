"""RiichiLab対局の1席分を、振り返り用の版付きレビュー記録にする（Issue #663）。

``record``はRiichiEnvをimportしない。RiichiEnvのnative moduleを読み込めない環境の
consumer（lisjong-play #60）は、``lisjong_arena.riichilab_review.record``だけを使う。
そのため、このpackageの``__init__``では何もimportしない。
"""
