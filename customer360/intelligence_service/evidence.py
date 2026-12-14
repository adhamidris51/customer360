"""Retrieval coordination and audit metadata, without full response archives."""
from pathlib import Path

NOT_RETAINED = {"_customer360_evidence": 0, "retained": False,
                "reason": "Full tool-response audit retention is disabled."}


class EvidenceWriter:
    """Count streamed bytes without materializing another copy on disk."""
    def __init__(self, root: Path, format: str):
        self.format = format
        self.size = 0

    def write(self, value: bytes) -> None:
        self.size += len(value)

    def finish(self) -> dict:
        return {**NOT_RETAINED, "bytes": self.size, "format": self.format}

    def abort(self) -> None:
        pass


class EvidenceStore:
    def __init__(self, root: str | Path):
        # root/active still holds query locks, cancellation and temporary identity
        # spools. These are not historical audit response bodies.
        self.root = Path(root)

    def writer(self, format: str = "json") -> EvidenceWriter:
        return EvidenceWriter(self.root, format)

    def preserve(self, value: object) -> object:
        if isinstance(value, dict) and value.get("_customer360_evidence") == 0:
            return value
        return dict(NOT_RETAINED)

    def resolve(self, reference: dict) -> Path:
        raise FileNotFoundError(NOT_RETAINED["reason"])
