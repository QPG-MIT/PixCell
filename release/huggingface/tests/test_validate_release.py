from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from release.huggingface.build_release import (
    ReleaseBuildError,
    _trimmed_calibration,
    build_release,
)
from release.huggingface.validate_release import (
    ReleaseValidationError,
    _calibration_from_target,
    _purity_checkers,
    _warm_raster_extents,
    validate_release,
)


REPO_ROOT = Path(__file__).resolve().parents[3]
DATASET_ROOT = REPO_ROOT / "dataset"


@pytest.fixture(scope="module")
def built_release(tmp_path_factory: pytest.TempPathFactory) -> Path:
    output = tmp_path_factory.mktemp("pixcell-hf-v2") / "release"
    build_release(dataset_root=DATASET_ROOT, output=output)
    return output


def test_complete_release_validates_against_frozen_sources(
    built_release: Path,
) -> None:
    report = validate_release(
        release_root=built_release,
        dataset_root=DATASET_ROOT,
    )
    assert report["status"] == "pass"
    assert report["configurations"]["depth"] == {
        "train": 3468,
        "validation": 1092,
    }
    assert report["core_rows"] == 738
    assert report["opaque_ids"] == 4560
    manifest = json.loads((built_release / "manifest.json").read_text(encoding="utf-8"))
    expected_source_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert manifest["source_git_sha"] == expected_source_sha


def _png(pixels: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    Image.fromarray(pixels.astype(np.uint8)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_validator_measures_the_target_itself() -> None:
    pixels = np.full((40, 60), 255)
    pixels[5:21, 10:42] = 0
    pixels[20, 41] = 244  # the lightest pixel that still counts as material
    pixels[30, 50] = 245  # and the darkest that does not
    calibration = _calibration_from_target({"bytes": _png(pixels)}, [8.0, 4.0])
    assert calibration["bbox"] == [10, 5, 42, 21]
    assert calibration["image_size_px"] == [60, 40]
    assert calibration["scale_px_per_um"] == [4.0, 4.0]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"junk", "target_image is not (a )?readable"),
        (_png(np.full((8, 8), 255)), "target_image contains no material"),
    ],
)
def test_bad_target_is_still_reported_after_the_parallel_pass(
    payload: bytes, message: str
) -> None:
    row = {"target_image": {"bytes": payload}}
    _warm_raster_extents([row, row])  # must neither raise nor remember the failure
    for _ in range(2):
        with pytest.raises(ReleaseValidationError, match=message):
            _calibration_from_target(row["target_image"], [1.0, 1.0])
    with pytest.raises(ReleaseBuildError, match=message):
        _trimmed_calibration("{}", target_image=row["target_image"], footprint_um=[1.0, 1.0])


def test_support_file_drift_is_rejected(
    built_release: Path,
    tmp_path: Path,
) -> None:
    damaged = tmp_path / "damaged"
    shutil.copytree(built_release, damaged)
    with (damaged / "README.md").open("a", encoding="utf-8") as handle:
        handle.write("\ncorrupt\n")
    with pytest.raises(
        ReleaseValidationError,
        match="support-file hash differs",
    ):
        validate_release(
            release_root=damaged,
            dataset_root=DATASET_ROOT,
        )


def test_release_applies_frozen_and_current_source_policies() -> None:
    policies = _purity_checkers(DATASET_ROOT)
    assert set(policies) == {"frozen-admission", "canonical-runtime"}
    source = "exec('print(1)')"
    assert policies["frozen-admission"](source) == []
    assert "dynamic execution: exec" in policies["canonical-runtime"](source)
