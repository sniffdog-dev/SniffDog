"""Finding notes by what they mean, on this machine: a small sentence model turns each note into 384 numbers, and notes that
mean the same end up close together.

The model (all-MiniLM-L6-v2, 23 MB) ships with the CLI and runs on the CPU with the engine the forecaster already uses: a
question takes a few milliseconds, no server is involved and no text leaves the machine. It is loaded the first time it is
needed. Without it (`SNIFFDOG_MEMORY_VECTORS=off`, or a build without the file) notes are still found by their words.
"""

from __future__ import annotations

import logging
import threading
import unicodedata
from pathlib import Path

import numpy as np

MODEL_FILE = "minilm-l6.onnx"
SIZE = 384
MAX_TOKENS = 128  # a note is at most 500 characters

_lock = threading.Lock()
_loaded: list = []  # [(session, vocabulary)] once loaded, [None] when it cannot be


def model_path() -> Path | None:
    import sniffdog

    here = Path(sniffdog.__file__).resolve().parent
    return next((p for p in (here / "models" / MODEL_FILE, here.parent / "sniffdog_models" / MODEL_FILE,
                             here / "sniffdog_models" / MODEL_FILE) if p.is_file()), None)


def _load():
    with _lock:
        if not _loaded:
            _loaded.append(None)
            path = model_path()
            if path is not None:
                try:
                    from backend.harness.forecast import _quiet_stderr

                    with _quiet_stderr():
                        import onnxruntime as ort

                    options = ort.SessionOptions()
                    options.intra_op_num_threads, options.inter_op_num_threads, options.log_severity_level = 2, 1, 3
                    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
                    listed = session.get_modelmeta().custom_metadata_map["vocab"].split("\n")
                    _loaded[0] = (session, {w: i for i, w in enumerate(listed)})
                except Exception:  # noqa: BLE001 - a broken file or engine: words still find notes
                    logging.getLogger(__name__).warning("the search model could not be loaded", exc_info=True)
    return _loaded[0]


def ready() -> bool:
    from . import settings

    return settings.on("meaning") and _load() is not None


# ── the tokenizer the model was trained with (BERT, uncased) ─────────────────

def _split(text: str) -> list[str]:
    text = "".join(c for c in text if c in "\t\n\r" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs"))
    text = "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")
    out, word = [], ""
    for c in text:
        mark = c.isascii() and c.isprintable() and not c.isalnum() and c != " " or unicodedata.category(c)[0] == "P"
        if c.isspace() or mark or "\u4e00" <= c <= "\u9fff":
            if word:
                out.append(word)
                word = ""
            if not c.isspace():
                out.append(c)
        else:
            word += c
    return [*out, word] if word else out


def _pieces(word: str, vocab: dict[str, int]) -> list[int]:
    out, at = [], 0
    while at < len(word):
        for end in range(len(word), at, -1):
            piece = vocab.get(word[at:end] if not at else "##" + word[at:end])
            if piece is not None:
                break
        else:
            return [vocab["[UNK]"]]
        out.append(piece)
        at = end
    return out


def tokens(text: str) -> list[int]:
    _, vocab = _load()
    ids = [i for w in _split(text) for i in (_pieces(w, vocab) if len(w) <= 100 else [vocab["[UNK]"]])]
    return [vocab["[CLS]"], *ids[:MAX_TOKENS - 2], vocab["[SEP]"]]


def vectors(texts: list[str]) -> np.ndarray:
    """One row of ``SIZE`` numbers per text, each of length 1: the product of two rows says how close they are."""
    session, _ = _load()
    out = np.zeros((len(texts), SIZE), np.float32)
    for at in range(0, len(texts), 32):
        rows = [tokens(t) for t in texts[at:at + 32]]
        ids = np.zeros((len(rows), max(map(len, rows))), np.int64)
        mask = np.zeros_like(ids)
        for i, row in enumerate(rows):
            ids[i, :len(row)], mask[i, :len(row)] = row, 1
        hidden = session.run(None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})[0]
        mean = (hidden * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
        out[at:at + len(rows)] = mean / np.linalg.norm(mean, axis=1, keepdims=True)
    return out
