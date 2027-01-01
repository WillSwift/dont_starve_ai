"""从只读采集记录准备去重、待人工标注的评估集。"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from shutil import copyfile, rmtree

from .capture_series import valid_session
from .vision import VisionProfile, load_json, local_png
from .vision_eval import MIN_EXAMPLES, evaluation_classes, evaluation_image


def capture_records(directory: Path):
    journal = directory / "observe.jsonl"
    run = None
    session = None
    saved = 0
    limit = 0
    with journal.open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            try:
                png = None
                row = json.loads(line)
                if not isinstance(row, dict) or row.get("mode") != "observe":
                    raise ValueError("需要观察模式的采集日志")
                if row.get("event") == "run" and row.get("result") == "started":
                    if run is not None or not isinstance(row.get("run_id"), str) or not row["run_id"]:
                        raise ValueError("采集日志的运行标识无效")
                    run = row
                if run is None or run["run_id"] != row.get("run_id"):
                    raise ValueError("采集日志混有不同运行标识")
                is_dataset = row.get("event") == "dataset"
                if is_dataset and row.get("result") == "configured":
                    limit = row.get("limit")
                    if (
                        session is not None or not valid_session(row.get("session"))
                        or type(limit) is not int or not 1 <= limit <= 300
                    ):
                        raise ValueError("采集日志的会话或截图上限无效")
                    session = row["session"]
                elif is_dataset and row.get("result") == "saved":
                    if (
                        session is None or row.get("session") != session
                        or row.get("sequence") != saved + 1 or saved >= limit
                    ):
                        raise ValueError("采集日志的会话或截图序号不一致")
                    png = local_png(directory, row.get("png"))
                    if png.parent != (directory / "samples").absolute():
                        raise ValueError("截图须位于运行目录的 samples 目录内")
                    if not isinstance(row.get("pixel_sha256"), str) or len(row["pixel_sha256"]) != 64:
                        raise ValueError("采集日志缺少截图像素摘要")
                    saved += 1
                yield png, row, run
            except ValueError as error:
                raise ValueError(f"{journal} 第 {line_number} 行 · {error}") from error
    if not saved:
        raise ValueError(f"采集日志没有成功保存的批量截图 · {journal}")


def _write_json(path: Path, data: dict) -> None:
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    sink = path.open("x", encoding="utf-8")
    try:
        with sink:
            sink.write(text)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def _fields(classes: list[tuple[str, str]]) -> list[str]:
    return list(dict.fromkeys(field for field, _ in classes))


def _header(fields: list[str]) -> list[str]:
    return ["png", "session", *fields]


def _annotation_table(directory: Path, samples: list[dict], fields: list[str]) -> None:
    with (directory / "labels.tsv").open("x", encoding="utf-8-sig", newline="") as sink:
        writer = csv.writer(sink, delimiter="\t")
        writer.writerow(_header(fields))
        for sample in samples:
            writer.writerow([sample["png"], sample["session"], *([""] * len(fields))])


def prepare(profile_path: Path, captures: list[Path], output: Path, categories: list[str], sample_kind: str) -> dict:
    profile = VisionProfile(profile_path)
    targets = []
    for category in categories:
        field, separator, value = category.partition("=")
        if not separator:
            raise ValueError("评估类别使用 FIELD=VALUE 格式")
        targets.append({"field": field, "value": value})
    classes, allowed = evaluation_classes(profile, {"classes": targets})
    fields = _fields(classes)
    kept = []
    seen = set()
    duplicates = 0
    output.mkdir(parents=True, exist_ok=False)
    try:
        image_dir = output / "images"
        image_dir.mkdir()
        for directory in captures:
            for source, row, run in capture_records(directory.resolve()):
                if source is None:
                    continue
                session = row["session"]
                if session in profile.sessions:
                    raise ValueError(f"评估与模板共享采集会话 · {session}")
                name = f"images/{len(kept) + 1:04}.png"
                copyfile(source, output / name)
                _, digest = evaluation_image(profile, output / name, expected_digest=row["pixel_sha256"])
                if digest in profile.template_digests:
                    raise ValueError(f"评估画面与模板像素相同 · {source}")
                if digest in seen:
                    duplicates += 1
                    (output / name).unlink()
                    continue
                seen.add(digest)
                kept.append({
                    "png": name, "session": session, "pixel_sha256": digest, "labels": {},
                    "capture": {
                        "run_id": row["run_id"], "frame_id": row.get("frame_id"), "saved_utc": row.get("utc"),
                        "game_version": run.get("game_version"), "frame_started": row.get("frame_started"),
                        "frame_published": row.get("frame_published"), "geometry": row.get("geometry"),
                    },
                })
        _annotation_table(output, kept, fields)
        _write_json(output / "draft.json", {
            "version": 1, "draft": True, "sample_kind": sample_kind,
            "profile_sha256": profile.fingerprint, "classes": targets, "samples": kept,
        })
    except BaseException:
        # 只清理本次独占创建的输出目录。
        rmtree(output)
        raise
    return {
        "directory": str(output.resolve()), "samples": len(kept), "duplicate_frames": duplicates,
        "sessions": sorted({row["session"] for row in kept}),
        "allowed_labels": {field: sorted(allowed[field]) for field in fields},
    }


def _read_annotations(path: Path, samples: list[dict], fields: list[str], allowed: dict) -> dict[str, dict]:
    by_name = {row["png"]: row for row in samples}
    annotations = {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, delimiter="\t", strict=True)
        if next(reader, None) != _header(fields):
            raise ValueError("标注表必须保留原有的 PNG、会话及标签列")
        for line_number, cells in enumerate(reader, 2):
            if not cells:
                continue
            if len(cells) != len(fields) + 2:
                raise ValueError(f"标注表第 {line_number} 行列数错误")
            name, session, *values = cells
            if name not in by_name or name in annotations or session != by_name[name]["session"]:
                raise ValueError(f"标注表第 {line_number} 行的图片或会话有误或重复")
            labels = {}
            for field, value in zip(fields, values, strict=True):
                value = value.strip()
                if value == "-":
                    labels[field] = None
                elif value in allowed[field]:
                    labels[field] = value
                elif value:
                    raise ValueError(f"标注表第 {line_number} 行的标签未在配置中定义 · {field}={value}")
            annotations[name] = labels
    if annotations.keys() != by_name.keys():
        raise ValueError("标注表样本行不完整。跳过时保留该行，标签留空。")
    return annotations


def finalize(profile_path: Path, dataset: Path, filename: str) -> dict:
    if Path(filename).name != filename or Path(filename).suffix != ".json" or filename == "draft.json":
        raise ValueError("输出名称须为数据目录内的 JSON 文件名，且不能使用 draft.json")
    profile = VisionProfile(profile_path)
    draft = load_json(dataset / "draft.json")
    if draft.get("draft") is not True or draft.get("profile_sha256") != profile.fingerprint:
        raise ValueError("标注草稿与固定的视觉配置不一致")
    classes, allowed = evaluation_classes(profile, draft)
    samples = draft.get("samples")
    if not isinstance(samples, list) or not samples or not all(
        isinstance(row, dict) and isinstance(row.get("png"), str) and valid_session(row.get("session"))
        and isinstance(row.get("pixel_sha256"), str) and len(row["pixel_sha256"]) == 64
        for row in samples
    ) or len({row["png"] for row in samples}) != len(samples):
        raise ValueError("标注草稿的样本数据无效")
    try:
        annotations = _read_annotations(dataset / "labels.tsv", samples, _fields(classes), allowed)
    except csv.Error as error:
        raise ValueError(f"标注表格式错误 · {error}") from error
    labeled = [{**row, "labels": annotations[row["png"]]} for row in samples if annotations[row["png"]]]
    if not labeled:
        raise ValueError("标注表中尚无人工标签")
    for row in labeled:
        if row["session"] in profile.sessions:
            raise ValueError(f"评估与模板共享采集会话 · {row['session']}")
        evaluation_image(profile, local_png(dataset, row["png"]), expected_digest=row["pixel_sha256"])
    manifest = {key: value for key, value in draft.items() if key != "draft"}
    manifest["samples"] = labeled
    path = dataset / filename
    _write_json(path, manifest)
    coverage = []
    for field, value in classes:
        labels = [row["labels"][field] for row in labeled if field in row["labels"]]
        positive = labels.count(value)
        negative = len(labels) - positive
        coverage.append({
            "field": field, "value": value, "positive": positive, "negative": negative,
            "sample_count_passed": min(positive, negative) >= MIN_EXAMPLES,
        })
    return {"manifest": str(path.resolve()), "labeled_frames": len(labeled), "classes": coverage}
