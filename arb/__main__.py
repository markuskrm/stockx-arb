import sys

from .tls import configure_system_trust

configure_system_trust()

from .cli import main

sys.exit(main())
