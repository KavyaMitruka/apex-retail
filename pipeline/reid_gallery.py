"""Cross-camera Re-ID gallery (OSNet via torchreid).

Solves two edge cases at once:

1. **Re-entry**: the same physical person leaves the store and returns
   later. The per-camera tracker assigns a new track_id; we look up the
   OSNet embedding in the gallery and find the original visitor_id, so we
   emit a REENTRY event instead of a fresh ENTRY.

2. **Camera overlap**: a person walks from the entry camera into a zone
   camera. Their per-camera track_ids differ but their OSNet embeddings
   match — we collapse them to one visitor_id.

The gallery is a `multiprocessing.Manager().dict()` so all camera workers
share one identity space. Lookups go through `match_or_register()` which
returns `(visitor_id, is_new)`.

Graceful degradation: if torchreid weights can't be loaded (no internet,
CPU-only with no cache, etc.) we fall back to per-camera track_ids — the
pipeline still emits events, just without cross-camera continuity.
"""
from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass

import numpy as np

# Embedding dimension for OSNet (osnet_x0_25 default).
EMBED_DIM = 512


@dataclass(slots=True)
class _GalleryEntry:
    visitor_id: str
    embedding: np.ndarray   # L2-normalised
    seen_count: int = 1


class ReIDGallery:
    """In-memory cosine-similarity gallery.

    For Phase 4 we keep this in the orchestrator process and have workers
    push embeddings via a multiprocessing Queue. That avoids the cost of
    sharing numpy arrays across processes (Manager().dict() pickles every
    access). Workers call `match_or_register()` over the queue.
    """

    def __init__(self, match_threshold: float = 0.72) -> None:
        self.match_threshold = match_threshold
        self._entries: list[_GalleryEntry] = []
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def size(self) -> int:
        """Same as len() but exposable via multiprocessing BaseManager proxies."""
        return len(self._entries)

    def match_or_register(self, embedding: np.ndarray) -> tuple[str, bool]:
        """Return (visitor_id, is_new). Thread-safe."""
        if embedding is None or embedding.size == 0:
            # No embedding available — mint a synthetic id (no Re-ID).
            return _mint_visitor_id(), True

        emb = _l2_normalise(embedding.astype(np.float32))
        with self._lock:
            best_id, best_sim = None, self.match_threshold
            for e in self._entries:
                sim = float(np.dot(emb, e.embedding))
                if sim > best_sim:
                    best_sim, best_id = sim, e.visitor_id
            if best_id is not None:
                # Update centroid (running mean) for robustness.
                for e in self._entries:
                    if e.visitor_id == best_id:
                        e.embedding = _l2_normalise(
                            (e.embedding * e.seen_count + emb) / (e.seen_count + 1)
                        )
                        e.seen_count += 1
                        break
                return best_id, False

            vid = _mint_visitor_id()
            self._entries.append(_GalleryEntry(visitor_id=vid, embedding=emb))
            return vid, True


class OSNetEmbedder:
    """Loads OSNet via torchreid. Embeds a person crop into a 512-d vector.

    Falls back to a no-op embedder (returns zeros) if torchreid is missing.
    """

    def __init__(self, backbone: str = "osnet_x0_25", device: str = "cpu") -> None:
        self.device = device
        self.available = False
        self._model = None
        self._preprocess = None
        try:
            import torch
            import torchreid
            from torchvision import transforms

            model = torchreid.models.build_model(
                name=backbone, num_classes=1000, pretrained=True,
            )
            model.eval().to(device)
            self._torch = torch
            self._model = model
            self._preprocess = transforms.Compose([
                transforms.ToPILImage(),
                transforms.Resize((256, 128)),
                transforms.ToTensor(),
                transforms.Normalize(
                    mean=[0.485, 0.456, 0.406],
                    std=[0.229, 0.224, 0.225],
                ),
            ])
            self.available = True
        except Exception as exc:  # noqa: BLE001
            # Don't crash the pipeline — degrade to per-camera identities.
            self._init_error = repr(exc)

    def embed(self, crop_bgr: np.ndarray) -> np.ndarray:
        """Embed a single BGR crop. Returns L2-normalised float32 vector."""
        if not self.available or self._model is None:
            return np.zeros((0,), dtype=np.float32)
        import cv2
        rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
        x = self._preprocess(rgb).unsqueeze(0).to(self.device)  # type: ignore[union-attr]
        with self._torch.no_grad():            # type: ignore[union-attr]
            feat = self._model(x).cpu().numpy()[0]  # type: ignore[union-attr]
        return _l2_normalise(feat.astype(np.float32))


# ---------------------------------------------------------------------------
def _mint_visitor_id() -> str:
    return f"VIS_{secrets.token_hex(3)}"


def _l2_normalise(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n > 0 else v
