"""Multiple choice over images (MMMU-Pro style): one request with text and image parts.

The tasks file pins each image by sha256 and the upstream parquet it comes
from; the bytes stay out of the repository. ``bench prepare`` downloads the
pinned parquet (or reuses a verified copy in the state cache) and writes the
slice's images to ``<state>/images/<sha256>.<ext>``; a run refuses an image
whose bytes no longer match its pin.
"""
from __future__ import annotations

import base64
import json
import re
import urllib.request
from pathlib import Path
from urllib.parse import quote

from ...core.io import file_digest
from ..base import sha, register
from .rule import MultipleChoice

MEDIA = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
MAX_DOWNLOAD = 1024 * 1024 * 1024


def image_path(state_dir: Path, image: dict) -> Path:
    return state_dir / "images" / f"{image['sha256']}.{image['format']}"


def _download(url: str, target: Path, expected: str) -> None:
    import os
    import tempfile
    import time
    from ...compose.assets import _opener
    from ...core.env import hf_auth
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dl-", suffix=".download", dir=target.parent)
    os.close(fd)
    temp = Path(tmp_name)
    try:
        for attempt in range(4):
            total = 0
            try:
                with _opener().open(hf_auth(urllib.request.Request(url)), timeout=120) as response, temp.open("wb") as output:
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > MAX_DOWNLOAD:
                            raise ValueError(f"{url} exceeds {MAX_DOWNLOAD} bytes")
                        output.write(chunk)
                break
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        if file_digest(temp) != expected:
            raise ValueError(f"{url} does not match its pinned sha256")
        os.replace(temp, target)
    except Exception:
        temp.unlink(missing_ok=True)
        raise


@register
class MultipleChoiceImage(MultipleChoice):
    name = "mcq-image"
    grader_id = "rule/final-letter/v2"
    needs_model = ("text", "image")
    prompt_template = ("Answer the multiple-choice question about the attached images. "
                       "End with exactly one line: FINAL: <letter>.\n{question}")

    def question(self, payload: dict) -> str:
        # Upstream writes <image 1> inline; the parts that follow are labelled the same way.
        label = lambda text: re.sub(r"<image (\d+)>", r"[image \1]", text)  # noqa: E731
        return label(payload["question"]) + "\n" + "\n".join(f"{chr(65 + i)}. {label(v)}"
                                                          for i, v in enumerate(payload["options"]))

    def requirements(self, root, entry) -> dict:
        return {"environment": self.environment, "images": "bench prepare writes <state>/images"}

    def prepare(self, ctx, entry, records) -> dict:
        source = json.loads((ctx.root / entry["source"]).read_text(encoding="utf-8"))
        missing = [i for r in records for i in r.task.payload["images"] if not self._present(ctx, i)]
        if missing:
            parquet = ctx.state_dir / "cache" / "hf" / f"{source['sha256']}.parquet"
            if not parquet.exists():
                _download(f"{source['dataset']}/resolve/{source['revision']}/{quote(source['file'])}", parquet,
                          source["sha256"])
            elif file_digest(parquet) != source["sha256"]:
                raise ValueError(f"{parquet} does not match the pinned sha256")
            spec = source.get("intake_images")
            if spec:
                self._extract_generic(parquet, source["file"], spec, missing, ctx)
            else:
                self._extract(ctx, parquet, {r.task.payload["upstream_id"] for r in records}, missing)
        absent = [i["sha256"] for r in records for i in r.task.payload["images"] if not self._present(ctx, i)]
        if absent:
            raise ValueError(f"{entry['benchmark_id']}: pinned images not found upstream: {absent[:3]}")
        return {"benchmark_id": entry["benchmark_id"], "prepared": True,
                "images": sum(len(r.task.payload["images"]) for r in records)}

    @staticmethod
    def _present(ctx, image: dict) -> bool:
        path = image_path(ctx.state_dir, image)
        return path.exists() and file_digest(path) == image["sha256"]

    @staticmethod
    def _extract(ctx, parquet: Path, ids: set[str], wanted: list[dict]) -> None:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        wanted_hashes = {i["sha256"]: i for i in wanted}
        table = pq.read_table(parquet, columns=["id"] + [f"image_{n}" for n in range(1, 8)])
        for row in table.filter(pc.is_in(table["id"], value_set=pa.array(sorted(ids)))).to_pylist():
            for n in range(1, 8):
                value = row[f"image_{n}"]
                if value and sha(value["bytes"]) in wanted_hashes:
                    path = image_path(ctx.state_dir, wanted_hashes[sha(value["bytes"])])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(value["bytes"])

    @staticmethod
    def _extract_generic(path: Path, name: str, spec: dict, wanted: list[dict], ctx) -> None:
        """Benchmarks built by intake: images live in the named fields of the pinned file; match by sha256."""
        from ...intake.inspect import read_rows
        wanted_hashes = {i["sha256"]: i for i in wanted}
        for row in read_rows(path, name):
            for field in spec["image_fields"]:
                value = row.get(field)
                data = value.get("bytes") if isinstance(value, dict) else value
                if isinstance(data, (bytes, bytearray)) and sha(bytes(data)) in wanted_hashes:
                    target = image_path(ctx.state_dir, wanted_hashes[sha(bytes(data))])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(bytes(data))

    def image_bytes(self, ctx, record) -> list[tuple[dict, bytes]]:
        out = []
        for image in record.task.payload["images"]:
            path = image_path(ctx.state_dir, image)
            if not path.exists():
                raise ValueError(f"{record.task.task_id}: image missing; run `dynbench bench prepare` first")
            data = path.read_bytes()
            if sha(data) != image["sha256"]:
                raise ValueError(f"{record.task.task_id}: image {image['sha256'][:12]} changed on disk")
            out.append((image, data))
        return out

    def base_row(self, ctx, entry, record, model, spec, prompt) -> dict:
        row = super().base_row(ctx, entry, record, model, spec, prompt)
        hashes = [i["sha256"] for i in record.task.payload["images"]]
        # The model input is the text plus these images in this order.
        return {**row, "prompt_sha256": sha(prompt + "\n" + "\n".join(hashes)), "input_image_sha256": hashes}

    def send(self, ctx, record, task, spec, model):
        parts = [{"type": "text", "text": spec.render(task)}]
        for image, data in self.image_bytes(ctx, record):
            parts.append({"type": "text", "text": f"[image {image['label']}]"})
            parts.append({"type": "image_url", "image_url": {
                "url": f"data:{MEDIA[image['format']]};base64," + base64.b64encode(data).decode()}})
        return model.adapter.chat([{"role": "user", "content": parts}], spec)

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = super().controls(ctx, entry, records)
        for record in records:
            try:
                observed = len(self.image_bytes(ctx, record)) == len(record.task.payload["images"])
            except ValueError:
                observed = False
            rows.append({"control": "pinned_images_on_disk", "task_id": record.task.task_id, "expected_pass": True,
                         "observed_pass": observed, "ok": observed})
        return rows
