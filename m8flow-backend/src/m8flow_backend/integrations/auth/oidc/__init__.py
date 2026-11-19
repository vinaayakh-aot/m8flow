"""Generic, configuration-only OpenID Connect provider (``M8FLOW_AUTH_PROVIDER=oidc``).

Import ``OidcProvider`` from ``oidc.provider``; this package root stays empty
so importing settings or claims never pulls in the HTTP client.
"""
