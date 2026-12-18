"""Container entry point; local development can continue to use uvicorn --reload."""

import logging.config

import uvicorn

from llm_gateway.core.settings import load_settings
from llm_gateway.observability.logging import LOG_CONFIG


def main():
    logging.config.dictConfig(LOG_CONFIG)
    try:
        settings = load_settings()
    except (ValueError, OSError):
        logging.getLogger(__name__).error("configuration_invalid")
        raise SystemExit(1) from None
    from llm_gateway.main import create_app

    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=8000,
        proxy_headers=False,
        server_header=False,
        access_log=False,
        timeout_graceful_shutdown=30,
        log_config=LOG_CONFIG,
    )


if __name__ == "__main__":
    main()
