"""Benchmarks for graphql

Benchmarks are disabled (only executed as tests) by default in pyproject.toml.
You can enable them with --benchmark-enable if your want to execute them.

E.g. in order to execute all the benchmarks with tox using Python 3.14::

    tox -e py314 -- -k benchmarks --benchmark-enable

Execution benchmarks that reuse schema caches, and benchmarks that reuse visitors,
have separate cold and warm cases. Cold means empty schema-validation, schema-local
enum-value or visitor dispatch caches, not a fresh interpreter or cold CPU caches.
Shared introspection types stay warm in both cases. Each round gets fresh
state through pedantic setup; warm cases prime that state before timing. Schema
construction, visitor creation and cache priming are outside the timed operation.
High-level GraphQL calls still include query parsing in both cases.

These cases time one call per round for 100 rounds with pytest-benchmark. CodSpeed
simulation ignores the round count, but still runs setup outside instrumentation.
"""
