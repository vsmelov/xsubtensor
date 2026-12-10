"""SLAM 3D Map (netuid 5) <-> Konnex 3D showcase bridge (2026-12-10, tracker konnex/033).

Rounds in "showcase" mode:

1. The validator takes a scene from the public catalogue https://3d.konnex-ai.xyz/api/public/showcase
   (phone video -> Gaussian splat reconstructions with an rgb-v3 evaluation) and sends it to miners as a
   SlamJobSynapse (source_type=video, dataset_id=<scene id>, input_manifest_url=<source video>).
2. A miner answers with an artifact manifest of its reconstruction for that scene: splat URL, sha256, bytes.
   Our miners serve reconstructions that were trained earlier on RunPod (replay); live training per round
   needs a GPU budget and is not enabled.
3. The validator downloads the artifact, checks its sha256 against the miner's claim and the catalogue, and scores
   it with the reference evaluation of that exact artifact (rgb-v3, 0..1). Wrong scene, missing or tampered
   artifact -> 0. Scores feed the usual moving average -> set_weights.

Everything here is stdlib only (urllib), so the existing image needs no rebuild.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request
from typing import Any

SHOWCASE_URL = os.environ.get("KONNEX_SHOWCASE_URL", "https://3d.konnex-ai.xyz/api/public/showcase")
USER_AGENT = "konnex-slam-subnet/1 (+netuid 5)"
_CACHE: dict[str, Any] = {"at": 0.0, "data": None}


def _get(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def catalogue(timeout: float = 20.0, ttl: float = 300.0) -> dict | None:
    """Public catalogue, cached for `ttl` seconds; None when unreachable."""
    now = time.monotonic()
    if _CACHE["data"] is not None and now - _CACHE["at"] < ttl:
        return _CACHE["data"]
    try:
        data = json.loads(_get(SHOWCASE_URL, timeout).decode("utf-8"))
    except Exception:
        return _CACHE["data"]
    if isinstance(data, dict) and data.get("scenes"):
        _CACHE.update(at=now, data=data)
        return data
    return _CACHE["data"]


def scenes(cat: dict | None) -> list[dict]:
    return [s for s in (cat or {}).get("scenes", []) if s.get("versions")]


def find_scene(cat: dict | None, scene_id: str | None) -> dict | None:
    for s in scenes(cat):
        if s.get("scene_id") == scene_id:
            return s
    return None


def find_version(cat: dict | None, version_id: str | None) -> tuple[dict | None, dict | None]:
    for s in scenes(cat):
        for v in s["versions"]:
            if v.get("version_id") == version_id:
                return s, v
    return None, None


def miner_artifact(cat: dict | None, scene_id: str | None, profile: str) -> dict | None:
    """Artifact manifest a miner returns for a scene: its own reconstruction profile, else the scene's best one."""
    scene = find_scene(cat, scene_id)
    if not scene:
        return None
    versions = scene["versions"]
    chosen = next((v for v in versions if v.get("name") == profile), None) or versions[0]
    art = chosen.get("artifact") or {}
    if not art.get("url") or not art.get("sha256"):
        return None
    return {
        "artifact_id": chosen["version_id"],
        "artifact_type": "gaussian_splat",
        "title": f"{scene.get('title')} - {chosen.get('miner')}",
        "public_url": art["url"],
        "sha256": art["sha256"],
        "bytes": art.get("bytes"),
        "flythrough_url": chosen.get("flyby_video_url") or chosen.get("orbit_video_url"),
        "page_url": chosen.get("page_url"),
        "metadata": {
            "scene_id": scene["scene_id"],
            "model": chosen.get("model"),
            "profile": chosen.get("name"),
            "training": "replay: trained earlier on RunPod GPU, served from the showcase store",
        },
    }


def download_sha256(url: str, timeout: float = 60.0, max_bytes: int = 64 * 1024 * 1024) -> tuple[str | None, int, str]:
    """Stream the artifact and hash it. Returns (sha256 or None, bytes read, reason)."""
    h = hashlib.sha256()
    n = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                n += len(chunk)
                if n > max_bytes:
                    return None, n, f"artifact larger than {max_bytes} bytes"
                h.update(chunk)
    except Exception as e:  # network errors are the miner's problem: score 0
        return None, n, f"download failed: {type(e).__name__}: {e}"
    return h.hexdigest(), n, "ok"


def score_response(cat: dict | None, scene_id: str, manifest: dict | None, timeout: float = 60.0) -> dict:
    """Validator check of one miner answer. Returns score 0..1 with components and reason."""
    zero = {"score": 0.0, "integrity": 0.0, "quality": 0.0, "artifact_id": None}
    if not isinstance(manifest, dict) or not manifest.get("public_url"):
        return {**zero, "reason": "no artifact"}
    scene, version = find_version(cat, manifest.get("artifact_id"))
    if not version:
        return {**zero, "reason": "artifact is not a known reconstruction"}
    if scene.get("scene_id") != scene_id:
        return {**zero, "artifact_id": version["version_id"], "reason": "artifact belongs to another scene"}
    expected = ((version.get("artifact") or {}).get("sha256") or "").lower()
    claimed = str(manifest.get("sha256") or "").lower()
    if not expected or claimed != expected:
        return {**zero, "artifact_id": version["version_id"], "reason": "sha256 claim does not match the catalogue"}
    digest, size, why = download_sha256(str(manifest["public_url"]), timeout=timeout)
    if digest != expected:
        return {**zero, "artifact_id": version["version_id"], "bytes": size,
                "reason": why if digest is None else "downloaded artifact sha256 mismatch"}
    quality = float(version.get("score") or 0.0)
    return {
        "score": round(max(0.0, min(1.0, quality)), 4),
        "integrity": 1.0,
        "quality": round(quality, 4),
        "artifact_id": version["version_id"],
        "bytes": size,
        "components": version.get("components") or {},
        "flythrough_url": version.get("flyby_video_url") or version.get("orbit_video_url"),
        "reason": f"sha256 verified ({size} bytes); quality = reference rgb-v3 evaluation",
    }
