"""Docker healthcheck: verify voice-pipeline is ready and accepting connections."""

import os
import socket
import sys

READY_FLAG = "/tmp/voice-pipeline-ready"

# Check readiness flag (created after full initialization)
if not os.path.exists(READY_FLAG):
    sys.exit(1)

# Check TCP connectivity
try:
    with socket.create_connection(("localhost", 9092), timeout=2):
        sys.exit(0)
except (ConnectionRefusedError, TimeoutError, OSError):
    sys.exit(1)
