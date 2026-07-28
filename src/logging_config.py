import json
import logging
import sys

# Everything the logging module puts on a LogRecord itself. Whatever is left
# came from the `extra={...}` of the call site, and that is the structured part
# we actually want in the output.
_RESERVED = {
    "args", "asctime", "created", "exc_info", "exc_text", "filename",
    "funcName", "levelname", "levelno", "lineno", "module", "msecs",
    "message", "msg", "name", "pathname", "process", "processName",
    "relativeCreated", "stack_info", "taskName", "thread", "threadName",
}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the call site's `extra` fields promoted.

    A plain formatter renders only the message and silently drops `extra`, so
    `logger.info("deposit.completed", extra={"transaction_id": ...})` would lose
    exactly the fields that make the line worth logging.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }

        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    """Installs the JSON formatter on the root logger.

    Called once from the app factory. Uvicorn keeps its own access logger
    (it does not propagate), so request lines stay in their familiar format
    while application events come out as JSON.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # passlib probes bcrypt for a `__about__` attribute that bcrypt 4.x no
    # longer has. It catches the failure and carries on — hashing works — but it
    # logs a full traceback on the first hash. Silencing it keeps a known,
    # harmless startup artifact from looking like a real error in the logs.
    logging.getLogger("passlib").setLevel(logging.ERROR)
