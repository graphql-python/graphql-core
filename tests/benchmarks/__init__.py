"""Benchmarks for graphql

Benchmarks are disabled (only executed as tests) by default in pyproject.toml.
You can enable them with --benchmark-enable if your want to execute them.

E.g. in order to execute all the benchmarks with tox using Python 3.14::

    tox -e py314 -- -k benchmarks --benchmark-enable --benchmark-disable-gc

Existing benchmarks measure warm execution after calibration or warm-up.
``test_execute_basic_sync_cold`` and ``test_execute_basic_async_cold`` add
cold schema-validation variants using pedantic setup with ``warmup_rounds=1``
and fresh unvalidated schemas per round while shared types stay primed.
"""
