"""`python -m fraud_screener` serves the agent on A2A_PORT (default 9200)."""

from __future__ import annotations

import logging
import sys

from .app import create_app
from .config import Settings
from .logs import install_handle_redactor


def main() -> int:
    settings = Settings.from_env()
    logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # No run handle reaches the log, whichever library writes the line.
    install_handle_redactor()
    log = logging.getLogger("fraud_screener")
    for problem in settings.credential_problems():
        log.warning("%s: the model step will be skipped and verdicts will say llm_unavailable", problem)
    log.info("credential: %s (model calls to %s)", settings.credential, settings.llm_base_url)
    import uvicorn

    from .identity import current_release

    release = current_release(settings.agent_build)
    log.info("release %s (sent as X-Brutor-Agent-* headers)", release.label())
    log.info("fraud screener on %s:%d (public %s), gateway %s, model %s", settings.bind_host, settings.port, settings.public_url, settings.llm_base_url, settings.classifier_model)
    uvicorn.run(create_app(settings, release=release), host=settings.bind_host, port=settings.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
