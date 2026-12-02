"""Worker durable de GrapeSense para entrenamientos en segundo plano."""
from threading import Event
import logging
import os
import signal
import time

from .core.base_datos import connect, initialize
from .core.multiempresa import initialize_multitenancy
from .ml.entrenamiento_bodega import (
    claim_next_training_job,
    process_claimed_training_job,
    recover_stale_training_jobs,
)


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
LOGGER = logging.getLogger("grapesense.worker")
STOP = Event()


def _request_stop(signum, _frame):
    LOGGER.info("Señal %s recibida; el worker se detendrá", signum)
    STOP.set()


def prepare_database():
    with connect() as connection:
        run_schema = os.getenv("RUN_SCHEMA_ON_STARTUP", "true").lower() in {
            "1", "true", "yes",
        }
        if run_schema:
            initialize(connection)
            initialize_multitenancy(connection)
        recovered = recover_stale_training_jobs(
            connection,
            int(os.getenv("TRAINING_STALE_MINUTES", "60")),
        )
    if recovered:
        LOGGER.warning("Se recuperaron %s entrenamientos interrumpidos", recovered)


def run():
    poll_seconds = max(1.0, float(os.getenv("TRAINING_WORKER_POLL_SECONDS", "5")))
    stale_minutes = int(os.getenv("TRAINING_STALE_MINUTES", "60"))
    next_recovery = time.monotonic() + 60
    prepare_database()
    LOGGER.info("Worker de entrenamiento iniciado")
    while not STOP.is_set():
        try:
            if time.monotonic() >= next_recovery:
                with connect() as connection:
                    recovered = recover_stale_training_jobs(connection, stale_minutes)
                if recovered:
                    LOGGER.warning("Se recuperaron %s entrenamientos interrumpidos", recovered)
                next_recovery = time.monotonic() + 60
            with connect() as connection:
                job = claim_next_training_job(connection)
            if job is None:
                STOP.wait(poll_seconds)
                continue
            LOGGER.info(
                "Entrenando trabajo %s para bodega %s (intento %s)",
                job["entrenamiento_id"], job["bodega_id"], job["intentos"],
            )
            completed = process_claimed_training_job(job)
            if completed:
                LOGGER.info("Entrenamiento %s completado", job["entrenamiento_id"])
            else:
                LOGGER.error("Entrenamiento %s finalizó con error", job["entrenamiento_id"])
        except Exception:
            LOGGER.exception("El worker no pudo consultar o procesar la cola")
            STOP.wait(poll_seconds)
    LOGGER.info("Worker de entrenamiento detenido")


def main():
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    run()


if __name__ == "__main__":
    main()
