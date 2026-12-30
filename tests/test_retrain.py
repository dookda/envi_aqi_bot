"""Weekly retraining: only measured data, a fair comparison, and only better models go in."""
import asyncio
from datetime import datetime
from contextlib import contextmanager

import numpy as np
import pandas as pd
import pytest

from backend_model.services import retrain

NOW = datetime(2026, 12, 30, 12)


class Fake:
    """A model that repeats the last hour, wrong by a fixed amount."""
    def __init__(self, wrong):
        self.wrong = wrong

    def predict(self, x, **k):
        return x[:, -1, :] + self.wrong

    def save(self, path):
        open(path, "w").write(str(self.wrong))


class Same:
    transform = inverse_transform = staticmethod(lambda a: a)


@pytest.fixture
def world(tmp_path, monkeypatch):
    service, saved, seen = retrain.lstm_model_service, [], {}
    times = pd.date_range(end=NOW, periods=1500, freq="h")
    state = {"rows": [(t.to_pydatetime(), 20.0) for t in times], "old": Fake(5.0), "new": Fake(1.0)}

    class Db:
        def execute(self, *a):
            return state["rows"]

        def add(self, row):
            saved.append(row)

    @contextmanager
    def db():
        yield Db()

    def fit(x, y):
        seen["train"] = len(x)
        return state["new"], Same(), int(len(x) * 0.8), 3
    monkeypatch.setattr(retrain, "get_db_context", db)
    monkeypatch.setattr(retrain, "fit", fit)
    monkeypatch.setattr(retrain.joblib, "dump", lambda s, p: open(p, "w").write("scaler"))
    monkeypatch.setattr(service, "models_dir", tmp_path)
    monkeypatch.setattr(service, "load_model", lambda i: (state["old"], Same()))
    monkeypatch.setattr(service, "model_exists", lambda i: state["old"] is not None)
    service.get_model_path("a").write_text("old")
    service.get_scaler_path("a").write_text("old")
    return state, saved, seen, tmp_path


def test_windows_never_reach_over_a_gap():
    times = pd.date_range("2026-01-01", periods=60, freq="h").delete(30)
    x, y, at = retrain.windows(times, np.arange(60.0)[np.arange(60) != 30], 24)
    assert len(x) == 6 + 5 and (np.diff(x, axis=1) == 1).all() and (y == x[:, -1] + 1).all() and len(at) == len(y)
    assert len(retrain.windows(times[:10], np.arange(10.0), 24)[0]) == 0


def test_a_better_model_goes_in_and_the_old_one_is_kept(world):
    state, saved, seen, folder = world
    r = retrain.retrain_station("a", now=NOW)
    assert (r["result"], r["old"], r["new"], r["test"]) == ("replaced", 5.0, 1.0, 7 * 24)
    assert seen["train"] == 1500 - 24 - 7 * 24  # the compared week was not learned
    assert (folder / "lstm_a.keras").read_text() == "1.0" and (folder / "previous" / "lstm_a.keras").read_text() == "old"
    assert len(saved) == 1 and not list(folder.glob("new_*"))


@pytest.mark.parametrize("wrong, dry", [(4.95, False), (9.0, False), (1.0, True)])
def test_nothing_changes_when_not_clearly_better_or_only_trying(world, wrong, dry):
    state, saved, seen, folder = world
    state["new"] = Fake(wrong)
    retrain.retrain_station("a", dry_run=dry, now=NOW)
    assert (folder / "lstm_a.keras").read_text() == "old" and saved == []


def test_a_first_model_must_beat_repeating_the_last_hour(world):
    state, saved, seen, folder = world
    state["old"] = None
    assert retrain.retrain_station("a", now=NOW)["result"] == "kept"  # repeating is perfect here


def test_little_or_old_data_is_not_trained_on(world):
    state, saved, seen, folder = world
    rows = state["rows"]
    state["rows"] = rows[-300:]
    assert retrain.retrain_station("a", now=NOW)["result"] == "too little data"
    state["rows"] = rows[:-24 * 20]
    assert retrain.retrain_station("a", now=NOW)["result"] == "no recent data"
    assert "train" not in seen


def test_who_waited_longest_goes_first_and_one_failure_stops_nobody(world, monkeypatch):
    state, saved, seen, folder = world
    (folder / "retrain.json").write_text('{"a": {"at": "2026-12-27"}, "b": {"at": "2026-12-20"}}')
    monkeypatch.setattr(retrain.settings, "models_dir", str(folder))
    order = []

    def one(i, dry):
        order.append(i)
        if i == "c":
            raise ValueError
        return {"result": "kept"}

    class Stations:
        def query(self, _):
            return self

        def all(self):
            return [type("S", (), {"station_id": i}) for i in "abc"]

    @contextmanager
    def db():
        yield Stations()
    monkeypatch.setattr(retrain, "get_db_context", db)
    monkeypatch.setattr(retrain, "retrain_station", one)
    assert retrain.run() == {"failed": 1, "kept": 2} and order == ["c", "b", "a"]
    assert retrain.run(hours=-1) == {"left for next week": 3}


def test_the_weekly_job_reads_the_result(monkeypatch):
    from backend_api.services import scheduler as module

    class Process:
        returncode = 0

        async def communicate(self):
            return b'noise\n{"replaced": 4, "kept": 2}\n', None

    async def start(*args, **k):
        assert args[-1] == "backend_model.services.retrain" and args[0] == "nice"
        return Process()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", start)
    service = module.SchedulerService()
    asyncio.run(service._weekly_model_retrain_job())
    job = service.job_history[-1]
    assert job.status is module.JobStatus.COMPLETED and job.records_processed == 4
