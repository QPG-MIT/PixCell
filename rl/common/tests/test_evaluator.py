from __future__ import annotations

import hashlib
import json

import pytest

from rl.common import evaluator as evaluator_module
from rl.common.contracts import VerifierReference, reference_from_row
from rl.common.evaluator import (
    Attribution,
    EvaluationStatus,
    PixCellEvaluator,
)


@pytest.fixture(scope="module")
def evaluator():
    instance = PixCellEvaluator(
        max_workers=4,
        execution_timeout_seconds=15.0,
        evaluator_retries=1,
    )
    yield instance
    instance.close()


def test_ground_truth_self_scores_at_full_precision(core_row, evaluator):
    result = evaluator.evaluate(reference_from_row(core_row), core_row["code"])
    assert result.status is EvaluationStatus.OK
    assert result.iou is not None and result.iou > 0.98
    assert result.dice is not None and result.dice > 0.98
    assert result.iou != round(result.iou, 4)
    assert len(result.metrics["render_sha256"]) == 64
    chamfer = result.metrics["chamfer_boundary_um"]
    assert chamfer is not None and 0.0 <= chamfer < 1.0
    json.dumps(result.metrics, allow_nan=False)
    assert all(
        type(value) is bool
        for value in result.metrics["render_info"]["size_match"]
    )


def test_purity_rejection_happens_before_execution(core_row, evaluator, tmp_path):
    marker = tmp_path / "must-not-exist"
    source = (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed')\n"
        "import gdsfactory as gf\n"
        "device = gf.components.mzi()\n"
        "device.write_gds('device.gds')\n"
    )
    result = evaluator.evaluate(reference_from_row(core_row), source)
    assert result.status is EvaluationStatus.SOURCE_REJECTED
    assert result.attribution is Attribution.MODEL
    assert not marker.exists()


@pytest.mark.parametrize(
    ("source", "status"),
    [
        ("def broken(:\n  pass", EvaluationStatus.SYNTAX_ERROR),
        ("import gdsfactory as gf\nprint('no output')", EvaluationStatus.NO_GDS),
        (
            "from pathlib import Path\nPath('device.gds').write_bytes(b'bad')",
            EvaluationStatus.BAD_GDS,
        ),
    ],
)
def test_model_failure_classes_are_attributed_to_model(
    core_row,
    evaluator,
    source,
    status,
):
    result = evaluator.evaluate(reference_from_row(core_row), source)
    assert result.status is status
    assert result.attribution is Attribution.MODEL
    assert not result.mask_from_training


def test_runtime_timeout_does_not_poison_next_evaluation(core_row):
    reference = reference_from_row(core_row)
    with PixCellEvaluator(
        max_workers=1,
        execution_timeout_seconds=0.25,
        evaluator_retries=0,
    ) as evaluator:
        timed_out = evaluator.evaluate(reference, "while True:\n    pass")
        assert timed_out.status is EvaluationStatus.RUNTIME_TIMEOUT
        # Room for a cold GDSFactory import on a busy machine. This remains
        # below the production bound.
        evaluator.execution_timeout_seconds = 15.0
        good = evaluator.evaluate(reference, core_row["code"])
        assert good.status is EvaluationStatus.OK


def test_candidate_uses_the_font_list_it_is_given(monkeypatch, tmp_path):
    seed = evaluator_module._font_list_seed()
    if seed is None:
        pytest.skip("matplotlib has no font list on disk here")
    # The trailing newlines would be gone if the candidate rebuilt the list.
    name, font_list = seed
    marked = (name, font_list + b"\n\n")
    monkeypatch.setattr(evaluator_module, "_font_list_seed", lambda: marked)
    workdir = tmp_path / "work"
    workdir.mkdir()
    with PixCellEvaluator(max_workers=1, evaluator_retries=0) as evaluator:
        evaluator._run_local_candidate(
            "import matplotlib.font_manager\n"
            "from pathlib import Path\n"
            "Path('ran').write_text(matplotlib.get_configdir())\n",
            workdir,
        )
    copy = workdir / ".matplotlib" / name
    assert (workdir / "ran").read_text() == str(copy.parent)
    assert copy.read_bytes() == marked[1]
    assert not copy.is_symlink()


def test_candidate_runs_without_a_font_list(monkeypatch, core_row):
    monkeypatch.setattr(evaluator_module, "_font_list_seed", lambda: None)
    with PixCellEvaluator(max_workers=1, evaluator_retries=0) as evaluator:
        result = evaluator.evaluate(reference_from_row(core_row), "print('no gds')")
    assert result.status is EvaluationStatus.NO_GDS


def test_corrupt_reference_is_masked(core_row, evaluator):
    payload = b"not an image"
    reference = VerifierReference(
        payload,
        tuple(core_row["footprint_um"]),
        hashlib.sha256(payload).hexdigest(),
    )
    result = evaluator.evaluate(reference, "pass")
    assert result.status is EvaluationStatus.REFERENCE_ERROR
    assert result.attribution is Attribution.REFERENCE
    assert result.mask_from_training


def test_group_batch_preserves_order(core_row):
    reference = reference_from_row(core_row)
    sources = [
        core_row["code"],
        "def broken(:\n pass",
        "import gdsfactory as gf\nprint('no gds')",
        core_row["code"],
    ]
    with PixCellEvaluator(max_workers=4, evaluator_retries=0) as evaluator:
        results = evaluator.evaluate_many(reference, sources)
    assert [result.status for result in results] == [
        EvaluationStatus.OK,
        EvaluationStatus.SYNTAX_ERROR,
        EvaluationStatus.NO_GDS,
        EvaluationStatus.OK,
    ]
    assert results[0].iou == pytest.approx(results[3].iou, abs=0.0)
    assert results[0].metrics["render_sha256"] == results[3].metrics["render_sha256"]


def test_font_list_on_disk_is_needed_only_once(monkeypatch, tmp_path, core_row):
    matplotlib = pytest.importorskip("matplotlib")
    seed = evaluator_module._font_list_seed()
    if seed is None:
        pytest.skip("matplotlib has no font list on disk here")
    listed = tmp_path / seed[0]
    listed.write_bytes(seed[1])
    monkeypatch.setattr(matplotlib, "get_cachedir", lambda: str(tmp_path))
    evaluator_module._font_list_seed.cache_clear()
    try:
        with PixCellEvaluator(max_workers=1, evaluator_retries=0) as evaluator:
            reference = reference_from_row(core_row)
            assert evaluator.evaluate(reference, "print('a')").status is EvaluationStatus.NO_GDS
            listed.unlink()
            assert evaluator.evaluate(reference, "print('b')").status is EvaluationStatus.NO_GDS
    finally:
        evaluator_module._font_list_seed.cache_clear()
