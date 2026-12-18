"""Organizational group-path normalization, shared by the host and adapters.

A group identifier is an optional ``<tenant>:`` prefix plus a ``/``-separated
path. Pure string functions, no I/O.
"""
from __future__ import annotations


def normalize_organizational_group_identifier(group_identifier: str) -> str:
    """Return a canonical full-path organizational group identifier."""
    identifier = group_identifier.strip()
    if not identifier:
        return identifier

    tenant_prefix = ""
    if ":" in identifier:
        prefix, _, remainder = identifier.partition(":")
        if prefix and remainder:
            tenant_prefix = f"{prefix}:"
            identifier = remainder.strip()

    path_segments = [segment.strip() for segment in identifier.split("/") if segment.strip()]
    if not path_segments:
        return tenant_prefix

    normalized_path = "/" + "/".join(path_segments)
    return f"{tenant_prefix}{normalized_path}"


def normalize_organizational_group_identifiers(group_identifiers: list[str]) -> list[str]:
    """Return deduplicated canonical organizational group paths."""
    normalized: list[str] = []
    seen: set[str] = set()
    for group_identifier in group_identifiers:
        canonical_identifier = normalize_organizational_group_identifier(group_identifier)
        if canonical_identifier and canonical_identifier not in seen:
            seen.add(canonical_identifier)
            normalized.append(canonical_identifier)
    return normalized
