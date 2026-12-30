"""
Weekly retraining of the PM2.5 models. A new model replaces the old one only if it is more accurate.

- Learns from measured values only: values filled in by a model are left out, also the older ones
  that lost their mark (they equal the value in imputation_log).
- The last 7 days are kept away from training. Both models forecast each of those hours from the
  24 hours before it, and the errors are compared in µg/m³.
- Runs as a process of its own at low priority, so the API stays quick and its memory stays small.
- Stations that waited longest go first; what does not fit in the time limit is done next week.

Run: python -m backend_model.services.retrain [--dry-run] [--hours 5] [station ...]
"""

import argparse
import json
import os
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.preprocessing import MinMaxScaler
from sqlalchemy import text

from backend_model.config import settings
from backend_model.database import get_db_context
from backend_model.logger import logger
from backend_model.models import ModelTrainingLog, Station
from backend_model.services.lstm_model import MEASURED_PM25, lstm_model_service

TEST_DAYS = 7
STALE_DAYS = 14   # a station silent for longer is left alone
MIN_TRAIN, MIN_TEST = 500, 48  # hours to learn from and to compare on
BETTER = 0.98     # the new error must be at least 2% smaller, or the difference may be chance
HOURS = 5.0


def windows(times: pd.DatetimeIndex, values: np.ndarray, length: int) -> Tuple[np.ndarray, np.ndarray, pd.DatetimeIndex]:
    """Every hour that has `length` measured hours right before it: inputs, targets, times of the targets."""
    values = np.asarray(values, dtype=float)
    if len(values) <= length:
        return np.empty((0, length)), np.empty(0), times[:0]
    whole = (times[length:] - times[:-length]) == pd.Timedelta(hours=length)  # times are unique, so nothing is missing
    x = np.lib.stride_tricks.sliding_window_view(values, length)[:-1]
    return x[whole], values[length:][whole], times[length:][whole]


def forecast(model, scaler, x: np.ndarray) -> np.ndarray:
    scaled = scaler.transform(x.reshape(-1, 1)).reshape(len(x), -1, 1)
    return np.maximum(scaler.inverse_transform(model.predict(scaled, batch_size=256, verbose=0))[:, 0], 0)


def rmse(y: np.ndarray, guess: np.ndarray) -> float:
    return float(np.sqrt(np.mean((y - guess) ** 2)))


def r2(y: np.ndarray, guess: np.ndarray) -> float:
    spread = float(np.sum((y - y.mean()) ** 2))
    return 1 - float(np.sum((y - guess) ** 2)) / spread if spread else 0.0


def fit(x: np.ndarray, y: np.ndarray):
    """Train on the earlier 80%; the later 20% only decides when to stop."""
    from keras.callbacks import EarlyStopping

    cut = int(len(x) * (1 - settings.validation_split))
    scaler = MinMaxScaler().fit(np.append(x[:cut].ravel(), y[:cut]).reshape(-1, 1))
    scale = lambda a, shape: scaler.transform(a.reshape(-1, 1)).reshape(shape)
    sx, sy = scale(x, (len(x), -1, 1)), scale(y, (-1, 1))
    model = lstm_model_service.build_model()
    history = model.fit(sx[:cut], sy[:cut], validation_data=(sx[cut:], sy[cut:]), epochs=settings.epochs, batch_size=settings.batch_size, verbose=0,
                        callbacks=[EarlyStopping(monitor="val_loss", patience=settings.early_stopping_patience, restore_best_weights=True)])
    return model, scaler, cut, len(history.history["loss"])


def install(station_id: str, model, scaler) -> None:
    """Put the new pair in place and keep the one before it in previous/."""
    paths = [lstm_model_service.get_model_path(station_id), lstm_model_service.get_scaler_path(station_id)]
    previous = paths[0].parent / "previous"
    previous.mkdir(exist_ok=True)
    fresh = [p.with_name(f"new_{p.name}") for p in paths]
    model.save(str(fresh[0]))
    joblib.dump(scaler, fresh[1])
    for path in paths:
        if path.exists():
            shutil.copy2(path, previous / path.name)
    for new, path in zip(fresh, paths):  # the model first: load_model() looks at its time again after loading both
        os.replace(new, path)


def retrain_station(station_id: str, dry_run: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    started, now = time.time(), now or datetime.now()
    with get_db_context() as db:
        rows = list(db.execute(text(MEASURED_PM25), {"station_id": station_id}))
    if not rows:
        return {"result": "no measured data"}
    times = pd.DatetimeIndex([r[0] for r in rows])
    if now - times[-1] > timedelta(days=STALE_DAYS):
        return {"result": "no recent data"}
    x, y, at = windows(times, [r[1] for r in rows], settings.sequence_length)
    test = at > times[-1] - pd.Timedelta(days=TEST_DAYS)
    if (~test).sum() < MIN_TRAIN or test.sum() < MIN_TEST:
        return {"result": "too little data", "train": int((~test).sum()), "test": int(test.sum())}

    old_model, old_scaler = lstm_model_service.load_model(station_id) if lstm_model_service.model_exists(station_id) else (None, None)
    model, scaler, cut, epochs = fit(x[~test], y[~test])
    guess, repeat = forecast(model, scaler, x[test]), rmse(y[test], x[test][:, -1])
    new = rmse(y[test], guess)
    # Without a model to compare with, it has to beat simply repeating the last hour
    old = rmse(y[test], forecast(old_model, old_scaler, x[test])) if old_model is not None else None
    better = new < BETTER * (old if old is not None else repeat)
    if better and not dry_run:
        install(station_id, model, scaler)
        with get_db_context() as db:
            inside = forecast(model, scaler, x[~test][:cut])
            db.add(ModelTrainingLog(station_id=station_id, model_version=lstm_model_service.get_model_version(station_id), training_samples=cut, validation_samples=int(test.sum()),
                                    train_rmse=rmse(y[~test][:cut], inside), val_rmse=new, train_mae=float(np.mean(np.abs(y[~test][:cut] - inside))), val_mae=float(np.mean(np.abs(y[test] - guess))),
                                    train_r2=r2(y[~test][:cut], inside), val_r2=r2(y[test], guess), epochs_completed=epochs, training_duration_seconds=time.time() - started))
    return {"result": "replaced" if better else "kept", "old": None if old is None else round(old, 2), "new": round(new, 2), "repeat": round(repeat, 2),
            "train": cut, "test": int(test.sum()), "epochs": epochs, "seconds": round(time.time() - started)}


def run(stations: Optional[List[str]] = None, dry_run: bool = False, hours: float = HOURS) -> Dict[str, Any]:
    end, notes = time.time() + hours * 3600, Path(settings.models_dir) / "retrain.json"
    done = json.loads(notes.read_text()) if notes.exists() else {}
    if not stations:
        with get_db_context() as db:
            stations = sorted((s.station_id for s in db.query(Station).all()), key=lambda i: done.get(i, {}).get("at", ""))
    count: Dict[str, int] = {}
    for station_id in stations:
        if time.time() > end:
            count["left for next week"] = len(stations) - sum(count.values())
            break
        try:
            result = retrain_station(station_id, dry_run)
        except Exception as e:  # one station must not stop the others
            logger.error(f"Retraining {station_id} failed: {e}")
            result = {"result": "failed"}
        lstm_model_service.release_memory()
        logger.info(f"Retraining {station_id}: {result}")
        count[result["result"]] = count.get(result["result"], 0) + 1
        if not dry_run:
            done[station_id] = {"at": datetime.now().isoformat(timespec="seconds"), **result}
            fresh = notes.with_suffix(".tmp")
            fresh.write_text(json.dumps(done, ensure_ascii=False, indent=1))
            os.replace(fresh, notes)
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stations", nargs="*")
    parser.add_argument("--dry-run", action="store_true", help="compare only, replace nothing")
    parser.add_argument("--hours", type=float, default=HOURS)
    args = parser.parse_args()
    print(json.dumps(run(args.stations, args.dry_run, args.hours)))  # the last line: read by the scheduler
