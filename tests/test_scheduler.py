"""The hourly job must not freeze the API it runs in, and must give the models' memory back."""
import asyncio
import time

from backend_api.services import scheduler as module


def test_gap_filling_leaves_the_event_loop_free(monkeypatch):
    released, ticks = [], []

    async def ingest():
        return {"results": [{"records": 3}], "completed": 1, "stations": 1}

    async def slow():
        time.sleep(0.5)  # like loading and running the models: blocking
        return {"total_imputed": 2}

    monkeypatch.setattr(module.ingestion_service, "ingest_hourly_update", ingest)
    monkeypatch.setattr(module.pipeline_service, "run_imputation_only", slow)
    monkeypatch.setattr(module.lstm_model_service, "release_memory", lambda: released.append(1))

    async def main():
        service = module.SchedulerService()
        job = asyncio.create_task(service._hourly_ingest_job())
        while not job.done():
            ticks.append(1)
            await asyncio.sleep(0.02)
        return service.job_history[-1]

    result = asyncio.run(main())
    assert result.gaps_filled == 2 and result.status is module.JobStatus.COMPLETED
    assert len(ticks) > 10 and released == [1]
