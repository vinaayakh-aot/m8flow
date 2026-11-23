"""Set up an Auth0 tenant for m8flow. See
``m8flow_backend.integrations.auth.auth0.bootstrap`` for what it does and the
Management API scopes it needs."""
import sys

from m8flow_backend.integrations.auth.auth0.bootstrap import main

if __name__ == "__main__":
    sys.exit(main())
