"""Logs acotados en disco, compartiendo destino con el bot C#."""
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


def configure_logging(name="service"):
    directory = Path(os.getenv("BOT_LOG_DIR", str(Path(__file__).resolve().parent.parent / "logs")))
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(directory / f"{name}.log", maxBytes=10 * 1024 * 1024,
                                  backupCount=5, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s %(levelname)s PID=%(process)d %(name)s %(message)s",
                                  datefmt="%Y-%m-%dT%H:%M:%S%z")
    handler.setFormatter(formatter)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[handler, console], force=True)
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(logger_name)
        logger.handlers.clear()
        logger.propagate = True
    # Las consultas y errores se registran en app.py. No llenar el disco con /health.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return directory.resolve()
