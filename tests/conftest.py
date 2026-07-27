"""Shared pytest configuration.

Deliberately free of database fixtures: TECHNICAL_SPEC §6 requires the domain
and service unit tests to run without any infrastructure. Everything that needs
a live PostgreSQL lives in tests/integration/conftest.py, so it is only set up
for the tests that actually use it.
"""
