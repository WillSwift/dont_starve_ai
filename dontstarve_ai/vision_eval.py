"""逐图独立评估模板识别，保留逐类混淆计数和样本证据。"""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

from .vision import VisionProfile, load_json, local_png, pixel_digest, read_png


MIN_EXAMPLES = 50
MIN_METRIC = 0.9


def _classes(manifest: dict, allowed: dict[str, frozenset[str]]) -> list[tuple[str, str]]:
    rows = manifest.get("classes")
    if not isinstance(rows, list) or not rows:
        raise ValueError("评估清单需要明确列出 classes")
    classes = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("每个评估类别需要一个 JSON 对象")
        field, value = row.get("field"), row.get("value")
        if (
            not isinstance(field, str) or field not in allowed
            or not isinstance(value, str) or value not in allowed[field]
        ):
            raise ValueError(f"评估类别未在视觉配置中定义 · {field}={value}")
        classes.append((field, value))
    if len(classes) != len(set(classes)):
        raise ValueError("评估类别重复")
    if not all(any(field.startswith(prefix) for field, _ in classes) for prefix in ("hud.", "resource.")):
        raise ValueError("评估须至少包括一个 HUD 类别和一个资源类别")
    return classes


def evaluation_classes(profile: VisionProfile, manifest: dict) -> tuple[list[tuple[str, str]], dict]:
    allowed = {region.field: region.values for region in profile.regions}
    return _classes(manifest, allowed), allowed


def evaluation_image(profile: VisionProfile, image: Path, *, expected_digest=None):
    rgb = read_png(image)
    if rgb.shape[:2] != (profile.height, profile.width):
        raise ValueError(f"样本尺寸与视觉配置不同 · {image.name}")
    digest = pixel_digest(rgb)
    if expected_digest is not None and digest != expected_digest:
        raise ValueError(f"截图像素摘要与采集记录不符 · {image.name}")
    return rgb, digest


def _metrics(counts: dict) -> dict:
    tp, fp, tn, fn = (counts[name] for name in ("tp", "fp", "tn", "fn"))
    positive, negative = tp + fn, tn + fp
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / positive if positive else None
    enough = positive >= MIN_EXAMPLES and negative >= MIN_EXAMPLES
    passed = bool(
        enough and precision is not None and precision >= MIN_METRIC
        and recall is not None and recall >= MIN_METRIC
    )
    return {
        **counts, "positive": positive, "negative": negative, "precision": precision,
        "recall": recall, "sample_count_passed": enough, "passed": passed,
    }


def evaluate(profile_path: Path, manifest_path: Path) -> dict:
    profile = VisionProfile(profile_path)
    manifest = load_json(manifest_path)
    sample_kind = manifest.get("sample_kind")
    if sample_kind not in ("gameplay", "synthetic"):
        raise ValueError("标注集须声明 sample_kind 为 gameplay 或 synthetic")
    if manifest.get("draft") is True:
        raise ValueError("清单尚未标注，请先填写 labels.tsv 并运行 vision-label")
    if "profile_sha256" in manifest and manifest["profile_sha256"] != profile.fingerprint:
        raise ValueError("留出集与固定的视觉配置不一致")
    classes, allowed = evaluation_classes(profile, manifest)
    counts = {key: dict.fromkeys(("tp", "fp", "tn", "fn"), 0) for key in classes}
    rows = manifest.get("samples")
    if not isinstance(rows, list) or not rows:
        raise ValueError("评估清单没有样本")
    seen, sessions, evidence = set(), set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("每个评估样本需要一个 JSON 对象")
        session = row.get("session")
        if not isinstance(session, str) or not session.strip() or len(session) > 120:
            raise ValueError("每个样本需要有效的独立采集会话标识")
        session = session.strip()
        if session in profile.sessions:
            raise ValueError(f"评估与模板共享采集会话 · {session}")
        sessions.add(session)
        image = local_png(manifest_path.parent, row.get("png"))
        labels = row.get("labels")
        if not isinstance(labels, dict) or not labels:
            raise ValueError(f"样本须明确标注至少一个字段 · {image.name}")
        for field, label in labels.items():
            if field not in allowed or (
                label is not None and (not isinstance(label, str) or label not in allowed[field])
            ):
                raise ValueError(f"样本标签未在视觉配置中定义 · {field}={label}")
        rgb, frame_id = evaluation_image(profile, image, expected_digest=row.get("pixel_sha256"))
        if frame_id in seen or frame_id in profile.template_digests:
            raise ValueError(f"评估像素重复或与模板相同 · {image.name}")
        seen.add(frame_id)
        result = profile.inspect(rgb, frame_id=frame_id, observed_at=0, source="evaluation")
        predictions = {obs.field: obs for obs in result.observations}
        for field, value in classes:
            if field not in labels:
                continue
            positive = labels[field] == value
            predicted = predictions[field].value == value
            outcome = ("tp" if predicted else "fn") if positive else ("fp" if predicted else "tn")
            counts[field, value][outcome] += 1
        evidence.append({
            "png": image.relative_to(manifest_path.parent.resolve()).as_posix(),
            "session": session, "pixel_sha256": frame_id, "labels": labels,
            "predictions": {
                field: {"value": predictions[field].value, "reason": predictions[field].reason,
                        "confidence": predictions[field].confidence}
                for field in labels
            },
        })

    metrics = [{"field": field, "value": value, **_metrics(counts[field, value])} for field, value in classes]
    passed = all(item["passed"] for item in metrics)
    manifest_bytes = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()
    return {
        "profile_sha256": profile.fingerprint, "manifest_sha256": sha256(manifest_bytes).hexdigest(),
        "sample_kind": sample_kind, "training_sessions": sorted(profile.sessions),
        "evaluation_sessions": sorted(sessions), "sample_count": len(seen),
        "targets": {"min_positive": MIN_EXAMPLES, "min_negative": MIN_EXAMPLES,
                    "precision": MIN_METRIC, "recall": MIN_METRIC},
        "classes": metrics, "passed": passed, "gameplay_acceptance_eligible": sample_kind == "gameplay" and passed,
        "samples": evidence,
    }


def evaluate_cli(profile_path: Path, manifest_path: Path) -> int:
    report = evaluate(profile_path, manifest_path)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report["passed"] else 2
