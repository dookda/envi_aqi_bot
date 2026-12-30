"""Stations without a model: only short gaps, and only from measured values."""
from datetime import datetime, timedelta

import pytest

from backend_model.services import imputation

T = datetime(2026, 12, 30)
at = lambda h: T + timedelta(hours=h)
service = imputation.imputation_service


def test_a_line_between_two_measured_hours_or_the_last_hour_repeated():
    got = service.simple_values([(at(0), 10.0), (at(4), 30.0)], [at(1), at(2), at(3), at(5), at(7), at(8)])
    assert [(x["datetime"], x["pm25"], x["method"]) for x in got] == [
        (at(1), 15.0, "linear"), (at(2), 20.0, "linear"), (at(3), 25.0, "linear"), (at(5), 30.0, "forward_fill"), (at(7), 30.0, "forward_fill")]


def test_long_gaps_and_silent_stations_stay_empty():
    assert [x["datetime"] for x in service.simple_values([(at(0), 10.0), (at(9), 30.0)], [at(h) for h in range(1, 9)])] == [at(1), at(2), at(3)]
    assert service.simple_values([], [at(1)]) == [] and service.simple_values([(at(5), 1.0)], [at(1)]) == []


@pytest.mark.parametrize("model", [True, False])
def test_without_a_model_nothing_is_trained_on_the_spot(monkeypatch, model):
    used = []
    monkeypatch.setattr(imputation.lstm_model_service, "model_exists", lambda i: model)
    monkeypatch.setattr(imputation.lstm_model_service, "load_model", lambda i: (used.append("model"), (None, None))[1])
    monkeypatch.setattr(imputation.lstm_model_service, "train_model", lambda *a, **k: used.append("train"))
    monkeypatch.setattr(service, "fill_without_model", lambda *a: (used.append("simple"), {"imputed_count": 2})[1])
    service.impute_station_gaps_batch("a")
    assert used == (["model"] if model else ["simple"])
