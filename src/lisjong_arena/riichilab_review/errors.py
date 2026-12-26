"""レビュー記録のerror型。"""

from lisjong_arena._artifact_io import ArtifactValidationError


class ReviewError(ArtifactValidationError):
    """レビュー記録を作れない、または読めない。記録は公開しない。"""


__all__ = ["ReviewError"]
