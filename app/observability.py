import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any

from app.config import Settings


_CREDENTIAL = re.compile(
    r"(?i)\b(authorization|api[_-]?key|token|secret|password)"
    r"(\s*[:=]\s*|\s+)[^\s,;]+"
)
_URL_PASSWORD = re.compile(r"(?i)(://[^:/\s]+:)[^@\s]+@")


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = _URL_PASSWORD.sub(
            r"\1[REDACTED]@", record.getMessage()
        )
        message = _CREDENTIAL.sub(r"\1\2[REDACTED]", message)
        event: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        if record.exc_info and record.exc_info[0]:
            event["exception_type"] = record.exc_info[0].__name__
        return json.dumps(event, ensure_ascii=True)


def configure_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        root.addHandler(logging.StreamHandler(sys.stdout))
    for handler in root.handlers:
        handler.setFormatter(JsonLogFormatter())


def configure_error_monitoring(config: Settings) -> None:
    dsn = config.sentry_dsn.get_secret_value()
    if not dsn:
        return
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration

    def scrub_event(
        event: dict[str, Any], hint: dict[str, Any]
    ) -> dict[str, Any]:
        exception_info = hint.get("exc_info")
        exception_type = (
            exception_info[0].__name__
            if isinstance(exception_info, tuple) and exception_info[0]
            else "UnhandledException"
        )
        event.pop("exception", None)
        event.pop("threads", None)
        event.pop("request", None)
        event.pop("user", None)
        event.pop("extra", None)
        event.pop("contexts", None)
        event.pop("breadcrumbs", None)
        event["message"] = f"Unhandled {exception_type}"
        event["logentry"] = {"message": f"Unhandled {exception_type}"}
        event["tags"] = {"exception_type": exception_type}
        return event

    sentry_sdk.init(
        dsn=dsn,
        integrations=[FastApiIntegration()],
        send_default_pii=False,
        include_local_variables=False,
        before_send=scrub_event,
    )
