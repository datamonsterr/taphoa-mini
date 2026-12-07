import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import colab_train, train_iteration


@pytest.fixture
def driver(tmp_path, monkeypatch):
    calls, responses, sleeps = [], {}, []
    archive = tmp_path / "benchmark.tar.gz"
    archive.write_bytes(b"benchmark")
    out = tmp_path / "out"
    log = tmp_path / "job.log"
    log.write_text("complete remote log\n")
    config = {"model": "yolo11n.pt"}

    def run(command, **kwargs):
        if command[0] == "git":
            data = f"detector:\n  model: {config['model']}\n".encode()
            with tarfile.open(fileobj=kwargs["stdout"], mode="w:gz") as tar:
                info = tarfile.TarInfo("ml/autoresearch/synth_config.yaml")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            assert command[1:5] == ["archive", "--format=tar.gz", "--", "abc"]
            return subprocess.CompletedProcess(command, 0)
        assert command[0] == colab_train.COLAB
        args = command[1:]
        calls.append((args, kwargs))
        step = args[0]
        if responses.get(step):
            response = responses[step].pop(0)
            if isinstance(response, BaseException):
                raise response
            code, payload = response
        else:
            code, payload = 0, {"ok": True}
            if step == "up":
                payload = {"name": "orca-colab-" + args[args.index("--name") + 1]}
            elif step == "sync":
                staged = Path(args[-1])
                assert (staged / "benchmark.tar.gz").read_bytes() == b"benchmark"
                assert tarfile.is_tarfile(staged / "code.tar.gz")
                assert (staged / "colab_train.py").is_file()
                if config["model"].startswith("hf:"):
                    assert (staged / "detector_checkpoint.pt").read_bytes() == b"private checkpoint"
            elif step == "job":
                payload["task"] = {"status": "succeeded", "exitCode": 0, "logPath": str(log)}
            elif step == "pull":
                with tarfile.open(out / "out.tar.gz", "w:gz") as tar:
                    data = b"onnx"
                    info = tarfile.TarInfo("detector.onnx")
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            elif step == "credits":
                payload["estimatedBalanceCu"] = 10
            elif step == "down":
                payload["released"] = True
        return subprocess.CompletedProcess(command, code, json.dumps(payload), "")

    monkeypatch.setattr(colab_train.subprocess, "run", run)
    monkeypatch.setattr(colab_train.time, "sleep", sleeps.append)
    args = ["--track", "detector", "--out", str(out), "--session", "path5-worker",
            "--gpu", "L4", "--revision", "abc", "--benchmark-archive", str(archive),
            "--timeout", "60"]
    return args, calls, responses, sleeps, out, config


def test_native_colab_lifecycle_and_logs(driver):
    args, calls, _, _, out, _ = driver
    assert colab_train.main(args) == 0
    assert [cmd[0] for cmd, _ in calls] == ["doctor", "credits", "up", "sync", "job", "pull", "down", "credits"]
    for cmd, kwargs in calls:
        assert "--json" in cmd and kwargs["capture_output"]
    up = calls[2][0]
    name = up[up.index("--name") + 1]
    assert name.startswith("path5-worker")
    assert up[:5] == ["up", "--gpu", "L4", "--new", "--name"]
    for cmd, _ in calls[3:7]:
        assert cmd[cmd.index("--session") + 1] == f"orca-colab-{name}"
    job, options = calls[4]
    assert job[:2] == ["job", "submit"] and "--wait" in job and options["timeout"] == 60
    assert "HF_TOKEN" not in " ".join(job)
    assert (out / "detector.onnx").read_bytes() == b"onnx"
    assert (out / "train.log").read_text() == "complete remote log\n"
    assert json.loads((out / "colab_usage.json").read_text())["units_spent"] == 0


def test_private_warm_start_is_materialized_locally_before_colab(driver, monkeypatch, tmp_path):
    args, calls, _, _, _, config = driver
    config["model"] = "hf:experiments/D1_v2_yolo11n_nc1/best.pt"
    checkpoint = tmp_path / "checkpoint.pt"
    checkpoint.write_bytes(b"private checkpoint")

    def resolve(spec):
        assert spec == config["model"]
        assert all(cmd[0] != "up" for cmd, _ in calls)
        return checkpoint

    monkeypatch.setattr(train_iteration, "resolve_weights", resolve)
    assert colab_train.main(args) == 0


def test_colab_retries_lock_and_capacity_with_separate_budgets(driver):
    args, calls, responses, sleeps, _, _ = driver
    responses["up"] = [
        (1, {"ok": False, "code": "PROVISIONING_IN_PROGRESS", "retryAfterSeconds": 17}),
        (1, {"ok": False, "step": "policy", "maxConcurrentSessions": 2}),
    ]
    assert colab_train.main([*args, "--new-retries", "1"]) == 0
    assert sleeps == [17, 120]
    assert len([cmd for cmd, _ in calls if cmd[0] == "up"]) == 3


def test_colab_budget_rejection_is_not_retried(driver):
    args, calls, responses, sleeps, _, _ = driver
    responses["up"] = [(1, {"ok": False, "code": "BUDGET_REACHED", "error": "monthly budget reached"})]
    with pytest.raises(RuntimeError, match="monthly budget reached"):
        colab_train.main([*args, "--new-retries", "5"])
    assert len([cmd for cmd, _ in calls if cmd[0] == "up"]) == 1
    assert not sleeps
    assert all(cmd[0] not in {"sync", "job", "pull"} for cmd, _ in calls)


def test_colab_leaves_an_adopted_runtime_unmodified(driver):
    args, calls, responses, _, _, _ = driver
    responses["up"] = [(0, {"name": "orca-colab-other-machine", "adopted": True})]
    with pytest.raises(RuntimeError, match="another machine"):
        colab_train.main(args)
    assert [cmd[0] for cmd, _ in calls] == ["doctor", "credits", "up"]


@pytest.mark.parametrize("step,response,error", [
    ("sync", (1, {"ok": False, "error": "sync failed"}), RuntimeError),
    ("job", (2, {"ok": False, "task": {"status": "failed", "exitCode": 2}, "output": "job failed"}), RuntimeError),
    ("job", subprocess.TimeoutExpired(["orca-colab"], 60), subprocess.TimeoutExpired),
    ("job", KeyboardInterrupt(), KeyboardInterrupt),
    ("pull", (1, {"ok": False, "error": "pull failed"}), RuntimeError),
])
def test_colab_always_releases_allocated_session(driver, step, response, error):
    args, calls, responses, _, _, _ = driver
    responses[step] = [response]
    with pytest.raises(error):
        colab_train.main(args)
    assert [cmd[0] for cmd, _ in calls[-2:]] == ["down", "credits"]
    assert sum(cmd[0] == "down" for cmd, _ in calls) == 1


def test_cleanup_error_is_visible_and_preserves_original_failure(driver):
    args, _, responses, _, _, _ = driver
    responses["sync"] = [(1, {"ok": False, "error": "sync failed"})]
    responses["down"] = [(1, {"ok": False, "reason": "in-use-elsewhere"})]
    with pytest.raises(RuntimeError, match="sync failed") as failure:
        colab_train.main(args)
    assert any("in-use-elsewhere" in note for note in failure.value.__notes__)
