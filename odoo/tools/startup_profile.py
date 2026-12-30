# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

from collections import defaultdict
from functools import wraps
import logging
import os
import threading
import time


_logger = logging.getLogger(__name__)
_state = threading.local()


class _NullContext(object):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False


_null_context = _NullContext()


def enabled():
    from odoo.tools import config
    return bool(config.get('startup_profiling', False))


def model_details_enabled():
    return enabled() and bool(_config_value('startup_profiling_models', False))


def _config_value(name, default):
    from odoo.tools import config
    return config.get(name, default)


def _database_name(database):
    if database is None:
        return '-'
    if isinstance(database, str):
        return database
    return getattr(database, 'dbname', getattr(database, 'db_name', '-')) or '-'


def _stack():
    stack = getattr(_state, 'stack', None)
    if stack is None:
        stack = _state.stack = []
    return stack


class _ProfilePhase(object):
    def __init__(self, database, phase):
        self.database = _database_name(database)
        self.phase = str(phase)
        self.started_at = None
        self.started_cpu = None
        self.children_elapsed = 0.0
        self.children_cpu = 0.0
        self.depth = None
        self.parent = None

    def __enter__(self):
        stack = _stack()
        self.depth = len(stack)
        self.parent = stack[-1].phase if stack else '-'
        stack.append(self)
        self.started_at = time.perf_counter()
        self.started_cpu = time.process_time()
        _logger.info(
            'STARTUP_PROFILE pid=%s db=%s phase=%s event=start depth=%s parent=%s',
            os.getpid(), self.database, self.phase, self.depth, self.parent,
        )
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        elapsed = time.perf_counter() - self.started_at
        cpu = time.process_time() - self.started_cpu
        stack = _stack()
        if stack and stack[-1] is self:
            stack.pop()
        exclusive_elapsed = max(0.0, elapsed - self.children_elapsed)
        exclusive_cpu = max(0.0, cpu - self.children_cpu)
        if stack:
            stack[-1].children_elapsed += elapsed
            stack[-1].children_cpu += cpu
        _logger.info(
            'STARTUP_PROFILE pid=%s db=%s phase=%s event=end elapsed=%.6f '
            'cpu=%.6f exclusive_elapsed=%.6f exclusive_cpu=%.6f depth=%s '
            'parent=%s status=%s',
            os.getpid(), self.database, self.phase, elapsed, cpu,
            exclusive_elapsed, exclusive_cpu, self.depth, self.parent,
            'failed' if exc_type else 'ok',
        )
        return False


def profile_phase(database, phase):
    if not enabled():
        return _null_context
    return _ProfilePhase(database, phase)


def profile_model_phase(database, model, phase):
    if not model_details_enabled():
        return _null_context
    return _ProfilePhase(database, '%s[%s]' % (phase, model))


def profiled(phase, db_arg=0):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            database = args[db_arg] if len(args) > db_arg else None
            with profile_phase(database, phase):
                return func(*args, **kwargs)
        return wrapper
    return decorator


class _AggregateMeasure(object):
    def __init__(self, aggregate, category):
        self.aggregate = aggregate
        self.category = category
        self.started_at = None
        self.started_cpu = None

    def __enter__(self):
        self.started_at = time.perf_counter()
        self.started_cpu = time.process_time()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        elapsed = time.perf_counter() - self.started_at
        cpu = time.process_time() - self.started_cpu
        values = self.aggregate[self.category]
        values[0] += elapsed
        values[1] += cpu
        values[2] += 1
        stack = _stack()
        if stack:
            stack[-1].children_elapsed += elapsed
            stack[-1].children_cpu += cpu
        return False


class _ProfileAggregate(object):
    def __init__(self, database, phase):
        self.database = _database_name(database)
        self.phase = phase
        self.values = defaultdict(lambda: [0.0, 0.0, 0])

    def measure(self, category):
        return _AggregateMeasure(self.values, category)

    def __enter__(self):
        aggregates = getattr(_state, 'aggregates', None)
        if aggregates is None:
            aggregates = _state.aggregates = []
        aggregates.append(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        aggregates = getattr(_state, 'aggregates', ())
        if aggregates and aggregates[-1] is self:
            aggregates.pop()
        for category in sorted(self.values):
            elapsed, cpu, calls = self.values[category]
            _logger.info(
                'STARTUP_PROFILE pid=%s db=%s phase=%s.%s event=aggregate '
                'elapsed=%.6f cpu=%.6f calls=%s',
                os.getpid(), self.database, self.phase, category,
                elapsed, cpu, calls,
            )
        return False


def profile_aggregate(database, phase):
    if not enabled():
        return _null_context
    return _ProfileAggregate(database, phase)


def profile_aggregate_measure(category):
    aggregates = getattr(_state, 'aggregates', ())
    if not aggregates:
        return _null_context
    return aggregates[-1].measure(category)
