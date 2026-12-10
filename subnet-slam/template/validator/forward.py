from __future__ import annotations

# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2023 <your name>

import json
import time

import bittensor as bt

from template.protocol import (
    ALLOWED_SOURCE_TYPES,
    DEFAULT_HOLDOUT_POLICY_ID,
    DEFAULT_INPUT_MANIFEST_URL,
    SlamJobSynapse,
)
from template.runtime_client import runtime_base_url, runtime_timeout, try_post_json
from template import showcase
import os
from pathlib import Path
from template.validator.reward import get_rewards
from template.utils.uids import get_random_uids


def _lookup(obj, key, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _coerce_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_slam_synapse(step: int, timeout_s: float) -> SlamJobSynapse:
    source_type = ALLOWED_SOURCE_TYPES[step % len(ALLOWED_SOURCE_TYPES)]
    return SlamJobSynapse(
        job_id=f"slam-job-{step}",
        source_type=source_type,
        input_manifest_url=DEFAULT_INPUT_MANIFEST_URL,
        camera_metadata={"scene_id": f"stray-scene-{step % 4}", "step_index": step},
        holdout_policy_id=DEFAULT_HOLDOUT_POLICY_ID,
        deadline_ms=int(timeout_s * 1000),
        validator_nonce=f"slam-round-{step}",
    )


def _preview_url(response) -> str | None:
    value = _lookup(response, "preview_url")
    if value:
        return str(value)
    artifact_manifest = _lookup(response, "artifact_manifest")
    if isinstance(artifact_manifest, dict) and artifact_manifest.get("public_url"):
        return str(artifact_manifest["public_url"])
    return None


def _fallback_score(response) -> tuple[float, dict[str, float], str]:
    preview_url = _preview_url(response)
    if not preview_url:
        return 0.0, {
            "overall": 0.0,
            "holdout_quality": 0.0,
            "depth_quality": 0.0,
            "artifact_integrity": 0.0,
        }, "missing artifact"
    overall = 0.72
    return overall, {
        "overall": overall,
        "holdout_quality": 0.74,
        "depth_quality": 0.71,
        "artifact_integrity": 0.88,
    }, "local semantic-slam fallback heuristic"


def _runtime_payload(synapse: SlamJobSynapse) -> dict:
    source_type = str(synapse.source_type or "stray").lower()
    dataset_id = synapse.dataset_id or f"{source_type}-staging-dataset"
    input_frameset = synapse.input_frameset or f"{dataset_id}-frameset"
    return {
        "protocol_version": synapse.protocol_version,
        "job_id": synapse.job_id,
        "dataset_id": dataset_id,
        "input_frameset": input_frameset,
        "task_type": synapse.task_type or "reconstruct_and_render",
        "source_type": synapse.source_type,
        "input_manifest_url": synapse.input_manifest_url,
        "camera_metadata": synapse.camera_metadata,
        "holdout_policy_id": synapse.holdout_policy_id,
        "deadline_ms": synapse.deadline_ms,
        "validator_nonce": synapse.validator_nonce,
    }


def _runtime_score(response, runtime_verdict: dict) -> tuple[float, dict[str, float], str]:
    base = _coerce_float(runtime_verdict.get("overall")) or 0.0
    if not _preview_url(response):
        base = 0.0
    overall = round(base, 4)
    return overall, {
        "overall": overall,
        "holdout_quality": round(_coerce_float(runtime_verdict.get("holdout_quality")) or 0.0, 4),
        "depth_quality": round(_coerce_float(runtime_verdict.get("depth_quality")) or 0.0, 4),
        "artifact_integrity": round(_coerce_float(runtime_verdict.get("artifact_integrity")) or 0.0, 4),
    }, str(runtime_verdict.get("explain") or runtime_verdict.get("verdict") or "runtime verifier")


def _publish_round(record: dict) -> None:
    """Write the round for the public SLAM 3D Map page (served by the semantic-slam-viewer nginx)."""
    out = os.environ.get("KONNEX_SLAM_PUBLIC_OUT", "").strip()
    if not out:
        return
    try:
        folder = Path(out)
        folder.mkdir(parents=True, exist_ok=True)
        history_path = folder / "rounds.json"
        try:
            history = json.loads(history_path.read_text())
            if not isinstance(history, list):
                history = []
        except (OSError, ValueError):
            history = []
        history = ([record] + history)[:48]
        for name, value in (("last_round.json", record), ("rounds.json", history)):
            tmp = folder / (name + ".tmp")
            tmp.write_text(json.dumps(value, indent=1))
            tmp.replace(folder / name)
    except Exception as e:  # publishing must never break a validation round
        bt.logging.warning(f"could not publish SLAM round: {e}")


async def _showcase_forward(self, cat: dict) -> bool:
    """Round on a real scene from the Konnex 3D showcase (see template/showcase.py)."""
    pool = showcase.scenes(cat)
    if not pool:
        return False
    scene = pool[int(self.step) % len(pool)]
    miner_uids = get_random_uids(self, k=self.config.neuron.sample_size)
    timeout_s = runtime_timeout(self.config)
    synapse = SlamJobSynapse(
        job_id=f"slam-3d-{int(self.step)}",
        source_type="video",
        dataset_id=scene["scene_id"],
        input_frameset=scene.get("source_sha256"),
        task_type="reconstruct_gaussian_splat",
        input_manifest_url=scene["source_video_url"],
        camera_metadata={"scene_id": scene["scene_id"], "rotation_deg": scene.get("rotation_deg", 0),
                         "source_sha256": scene.get("source_sha256")},
        holdout_policy_id="rgb-v3",
        deadline_ms=int(timeout_s * 1000),
        validator_nonce=f"slam-3d-round-{int(self.step)}-{int(time.time())}",
    )
    responses = await self.dendrite(
        axons=[self.metagraph.axons[uid] for uid in miner_uids],
        synapse=synapse,
        deserialize=False,
    )
    rows = []
    for uid, response in zip(miner_uids, responses):
        manifest = _lookup(response, "artifact_manifest")
        checked = showcase.score_response(cat, scene["scene_id"], manifest)
        response.score = checked["score"]
        response.score_components = {"overall": checked["score"], "integrity": checked["integrity"],
                                     "quality": checked["quality"]}
        response.score_reason = checked["reason"]
        response.verdict = "verified" if checked["score"] > 0 else "failed"
        rows.append({"uid": int(uid), "hotkey": self.metagraph.hotkeys[uid][:12] + "…",
                     "artifact_id": checked.get("artifact_id"), "score": checked["score"],
                     "integrity": checked["integrity"], "quality": checked["quality"],
                     "components": checked.get("components", {}), "reason": checked["reason"],
                     "flythrough_url": checked.get("flythrough_url"),
                     "artifact_url": (manifest or {}).get("public_url") if isinstance(manifest, dict) else None})
    rewards = get_rewards(self, responses=responses)
    record = {
        "mode": "showcase-replay",
        "netuid": int(self.config.netuid),
        "step": int(self.step),
        "block": int(self.block),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "job_id": synapse.job_id,
        "scene": {"scene_id": scene["scene_id"], "title": scene.get("title"), "page_url": scene.get("page_url"),
                  "source_video_url": scene.get("source_video_url")},
        "responses": rows,
        "rewards": [float(x) for x in rewards.tolist()],
        "note": "Miners serve Gaussian splats trained earlier on RunPod (replay); validator verifies sha256 and "
                "uses the reference rgb-v3 evaluation of that artifact.",
    }
    bt.logging.info("SLAM_SCOREBOARD " + json.dumps(record))
    self.update_scores(rewards, miner_uids)
    _publish_round(record)
    return True


async def forward(self):
    # 2026-12-10 konnex/033: real Gaussian-splat rounds when the Konnex 3D showcase is reachable;
    # the old semantic-slam shim round below stays as a fallback.
    if os.environ.get("KONNEX_SLAM_SHOWCASE", "1") != "0":
        cat = showcase.catalogue(timeout=20.0)
        if cat and await _showcase_forward(self, cat):
            time.sleep(float(self.config.neuron.forward_sleep))
            return
    miner_uids = get_random_uids(self, k=self.config.neuron.sample_size)
    synapse = _build_slam_synapse(int(self.step), runtime_timeout(self.config))

    responses = await self.dendrite(
        axons=[self.metagraph.axons[uid] for uid in miner_uids],
        synapse=synapse,
        deserialize=False,
    )

    runtime_verdict = try_post_json(
        runtime_base_url(self.config),
        "/internal/verify",
        _runtime_payload(synapse),
        runtime_timeout(self.config),
    )

    response_rows: list[dict] = []
    for response in responses:
        if isinstance(runtime_verdict, dict):
            score, components, reason = _runtime_score(response, runtime_verdict)
            response.verdict = runtime_verdict.get("verdict")
        else:
            score, components, reason = _fallback_score(response)
            response.verdict = "partial" if score > 0 else "failed"
        response.score = score
        response.score_components = components
        response.score_reason = reason
        response_rows.append(
            {
                "preview_url": _preview_url(response),
                "artifact_manifest": _lookup(response, "artifact_manifest"),
                "score": round(float(score), 4),
                "components": components,
                "verdict": _lookup(response, "verdict"),
                "reason": reason,
            }
        )

    rewards = get_rewards(self, responses=responses)
    scoreboard = {
        "mode": "semantic-slam",
        "job_id": synapse.job_id,
        "source_type": synapse.source_type,
        "holdout_policy_id": synapse.holdout_policy_id,
        "uids": [int(u) for u in miner_uids],
        "responses": response_rows,
        "rewards": [float(x) for x in rewards.tolist()],
        "runtime_verdict": runtime_verdict,
    }
    bt.logging.info("SLAM_SCOREBOARD " + json.dumps(scoreboard))

    self.update_scores(rewards, miner_uids)
    time.sleep(float(self.config.neuron.forward_sleep))
