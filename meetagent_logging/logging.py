"""Configurable Loguru integration without application-specific dependencies."""

from __future__ import annotations

import inspect
import json
import logging
import os
import sys
import traceback
from typing import Any, Protocol

from asgi_correlation_id import correlation_id
from loguru import logger


class LoggingConfig(Protocol):
    cid_default_value: str
    cid_uuid_length: int
    std_level: str
    access_file_level: str
    error_file_level: str
    std_format: str
    dev_format: str
    access_filename: str
    error_filename: str
    dir: str


def is_development_environment(environment: str) -> bool:
    return environment == "dev"


class ExceptionAwareLogger:
    _EXCEPTION_LEVELS = {"error", "critical"}
    _CHAINED_METHODS = {"bind", "opt", "patch"}

    def __init__(self, wrapped_logger: Any):
        self._wrapped_logger = wrapped_logger

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._wrapped_logger, name)
        if name in self._CHAINED_METHODS:
            def chained(*args: Any, **kwargs: Any) -> "ExceptionAwareLogger":
                return ExceptionAwareLogger(target(*args, **kwargs))
            return chained
        if name in self._EXCEPTION_LEVELS:
            def log_with_exception(*args: Any, **kwargs: Any) -> Any:
                if sys.exc_info()[0] is not None:
                    return getattr(self._wrapped_logger.opt(exception=True, depth=1), name)(
                        *args, **kwargs
                    )
                return target(*args, **kwargs)
            return log_with_exception
        return target


class InterceptHandler(logging.Handler):
    """Redirect standard-library logging records to Loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = inspect.currentframe(), 0
        while frame and (depth == 0 or frame.f_code.co_filename == logging.__file__):
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


def _add_correlation_id(record: dict[str, Any], config: LoggingConfig) -> bool:
    cid = correlation_id.get()
    if cid is None:
        cid = config.cid_default_value
    record["correlation_id"] = cid[: config.cid_uuid_length]
    return True


def setup_logging(config: LoggingConfig, *, environment: str) -> None:
    """Configure console logging from an application's logging configuration."""
    logging.root.handlers = [InterceptHandler()]
    logging.root.setLevel(config.std_level)
    for name in logging.root.manager.loggerDict.keys():
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = not (
            "uvicorn.access" in name or "watchfiles.main" in name
        )
    logger.remove()
    logger.configure(
        handlers=[
            {
                "sink": sys.stdout,
                "level": config.std_level,
                "filter": lambda record: _add_correlation_id(record, config),
                "format": config.dev_format if is_development_environment(environment) else config.std_format,
            }
        ]
    )


class JSONRotatingFileHandler:
    """A JSON log sink with size-based file rotation."""

    def __init__(
        self,
        filepath: str,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 7,
        *,
        cid_default_value: str = "-",
        include_source_and_traceback: bool = False,
    ) -> None:
        self.filepath = filepath
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.cid_default_value = cid_default_value
        self.include_source_and_traceback = include_source_and_traceback
        self.current_size = os.path.getsize(filepath) if os.path.exists(filepath) else 0

    def should_rollover(self, message_size: int) -> bool:
        return self.max_bytes > 0 and self.current_size + message_size >= self.max_bytes

    def do_rollover(self) -> None:
        if not os.path.exists(self.filepath):
            return
        for index in range(self.backup_count - 1, 0, -1):
            source, target = f"{self.filepath}.{index}", f"{self.filepath}.{index + 1}"
            if os.path.exists(source):
                if os.path.exists(target):
                    os.remove(target)
                os.rename(source, target)
        target = f"{self.filepath}.1"
        if os.path.exists(target):
            os.remove(target)
        os.rename(self.filepath, target)
        self.current_size = 0

    def write(self, message: Any) -> None:
        record = message.record
        payload: dict[str, Any] = {
            "time": record["time"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "level": record["level"].name,
            "correlation_id": record.get("correlation_id", self.cid_default_value),
            "message": record["message"],
            "module": record["name"],
            "thread_id": record["thread"].id,
        }
        if self.include_source_and_traceback:
            payload.update({"file": record["file"].path, "function": record["function"], "line": record["line"]})
        extra = {key: value for key, value in record["extra"].items() if key != "correlation_id" and value is not None}
        if extra:
            payload.update(extra)
        if self.include_source_and_traceback and record["exception"] is not None:
            exc = record["exception"]
            frames = traceback.extract_tb(exc.traceback) if exc.traceback else []
            payload["exception"] = {
                "type": exc.type.__name__ if exc.type else None,
                "value": str(exc.value) if exc.value else None,
                "file": frames[-1].filename if frames else None,
                "line": frames[-1].lineno if frames else None,
                "traceback": "".join(traceback.format_exception(exc.type, exc.value, exc.traceback)).strip(),
            }
        serialized = json.dumps(payload, ensure_ascii=False) + "\n"
        size = len(serialized.encode("utf-8"))
        if self.should_rollover(size):
            self.do_rollover()
        with open(self.filepath, "a", encoding="utf-8") as file:
            file.write(serialized)
        self.current_size += size


def set_custom_logfile(config: LoggingConfig, *, environment: str) -> None:
    """Add access and error JSON file sinks using ``config``."""
    os.makedirs(config.dir, exist_ok=True)
    include_details = is_development_environment(environment)
    common = {"cid_default_value": config.cid_default_value, "include_source_and_traceback": include_details}
    access = JSONRotatingFileHandler(os.path.join(config.dir, config.access_filename), **common)
    error = JSONRotatingFileHandler(os.path.join(config.dir, config.error_filename), **common)
    logger.add(access.write, level=config.access_file_level, format="{message}", filter=lambda record: _add_correlation_id(record, config) and record["level"].no <= 25, backtrace=False, diagnose=False)
    logger.add(error.write, level=config.error_file_level, format="{message}", filter=lambda record: _add_correlation_id(record, config) and record["level"].no >= 30, backtrace=True, diagnose=True)


log = ExceptionAwareLogger(logger)
