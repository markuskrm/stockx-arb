"""Initialize application TLS before SDKs cache their SSLContext classes."""
import os


def configure_system_trust():
    # Local antivirus can inject an unusable key-log device into child processes.
    os.environ.pop("SSLKEYLOGFILE", None)
    try:
        import truststore
    except ImportError:
        return
    truststore.inject_into_ssl()
