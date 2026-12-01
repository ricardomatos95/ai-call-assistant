"""AI Call Assistant: an AI that phones businesses for you."""

import os
from pathlib import Path

# Must happen before anything loads OpenSSL (httpx, google client, openai...): see openssl_compat.cnf.
# Opt out with CALLAGENT_OPENSSL_DEFAULT=1, or set your own OPENSSL_CONF.
if not os.getenv("OPENSSL_CONF") and os.getenv("CALLAGENT_OPENSSL_DEFAULT", "").strip() not in ("1", "true", "yes"):
    os.environ["OPENSSL_CONF"] = str(Path(__file__).with_name("openssl_compat.cnf"))
