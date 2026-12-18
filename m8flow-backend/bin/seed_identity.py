"""Seed the active identity provider with m8flow's default tenant and users.
See ``m8flow_backend.identity.seed``."""
import sys

from m8flow_backend.identity.seed import main

if __name__ == "__main__":
    sys.exit(main())
