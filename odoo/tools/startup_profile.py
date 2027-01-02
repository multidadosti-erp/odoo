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
    def __init__(self, database, phase, metadata=None):
        self.database = _database_name(database)
        self.phase = str(phase)
        self.metadata = metadata
        self.started_at = None
        self.started_cpu = None
        self.started_sql = None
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
        self.started_sql = _sql_snapshot()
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
        sql_count, sql_time = _sql_delta(self.started_sql)
        metadata = self.metadata() if self.metadata else {}
        if stack:
            stack[-1].children_elapsed += elapsed
            stack[-1].children_cpu += cpu
        _logger.info(
            'STARTUP_PROFILE pid=%s db=%s phase=%s event=end elapsed=%.6f '
            'cpu=%.6f exclusive_elapsed=%.6f exclusive_cpu=%.6f depth=%s '
            'parent=%s status=%s sql_count=%s sql_time=%.6f%s',
            os.getpid(), self.database, self.phase, elapsed, cpu,
            exclusive_elapsed, exclusive_cpu, self.depth, self.parent,
            'failed' if exc_type else 'ok',
            sql_count, sql_time, _metadata_text(metadata),
        )
        return False


def profile_phase(database, phase, metadata=None):
    if not enabled():
        return _null_context
    return _ProfilePhase(database, phase, metadata=metadata)


def profile_model_phase(database, model, phase, metadata=None):
    if not model_details_enabled():
        return _null_context
    return _ProfilePhase(
        database, '%s[%s]' % (phase, model), metadata=metadata,
    )


def profiled(phase, db_arg=0):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            database = args[db_arg] if len(args) > db_arg else None
            with profile_phase(database, phase):
                return func(*args, **kwargs)
        return wrapper
    return decorator


def profiled_model(phase):
    def decorator(func):
        @wraps(func)
        def wrapper(self, *args, **kwargs):
            if not model_details_enabled():
                return func(self, *args, **kwargs)

            def metadata():
                model_class = type(self)
                return {
                    'field_count': len(getattr(model_class, '_fields', ())),
                    'inheritance_classes': len(model_class.mro()),
                }

            with profile_model_phase(
                    self._cr, self._name, phase, metadata=metadata):
                return func(self, *args, **kwargs)
        return wrapper
    return decorator


def _metadata_text(metadata):
    return ''.join(
        ' %s=%s' % (key, value)
        for key, value in sorted(metadata.items())
    )


class _AggregateMeasure(object):
    def __init__(self, aggregate, category):
        self.aggregate = aggregate
        self.category = category
        self.started_at = None
        self.started_cpu = None
        self.started_sql = None
        self.children_elapsed = 0.0
        self.children_cpu = 0.0
        self.children_sql_count = 0
        self.children_sql_time = 0.0

    def __enter__(self):
        self.started_at = time.perf_counter()
        self.started_cpu = time.process_time()
        self.started_sql = _sql_snapshot()
        self.aggregate.measurement_stack.append(self)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        elapsed = time.perf_counter() - self.started_at
        cpu = time.process_time() - self.started_cpu
        sql_count, sql_time = _sql_delta(self.started_sql)
        measurement_stack = self.aggregate.measurement_stack
        if measurement_stack and measurement_stack[-1] is self:
            measurement_stack.pop()
        values = self.aggregate.values[self.category]
        values['elapsed'] += elapsed
        values['cpu'] += cpu
        values['calls'] += 1
        values['exclusive_elapsed'] += max(
            0.0, elapsed - self.children_elapsed,
        )
        values['exclusive_cpu'] += max(
            0.0, cpu - self.children_cpu,
        )
        values['sql_count'] += sql_count
        values['sql_time'] += sql_time
        values['exclusive_sql_count'] += max(
            0, sql_count - self.children_sql_count,
        )
        values['exclusive_sql_time'] += max(
            0.0, sql_time - self.children_sql_time,
        )
        if measurement_stack:
            parent = measurement_stack[-1]
            parent.children_elapsed += elapsed
            parent.children_cpu += cpu
            parent.children_sql_count += sql_count
            parent.children_sql_time += sql_time
        else:
            stack = _stack()
            if stack:
                stack[-1].children_elapsed += elapsed
                stack[-1].children_cpu += cpu
        return False


class _ProfileAggregate(object):
    def __init__(self, database, phase):
        self.database = _database_name(database)
        self.phase = phase
        self.values = defaultdict(lambda: {
            'elapsed': 0.0,
            'cpu': 0.0,
            'calls': 0,
            'exclusive_elapsed': 0.0,
            'exclusive_cpu': 0.0,
            'sql_count': 0,
            'sql_time': 0.0,
            'exclusive_sql_count': 0,
            'exclusive_sql_time': 0.0,
            'count_only': 0,
        })
        self.measurement_stack = []

    def measure(self, category):
        return _AggregateMeasure(self, category)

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
            values = self.values[category]
            _logger.info(
                'STARTUP_PROFILE pid=%s db=%s phase=%s.%s event=aggregate '
                'elapsed=%.6f cpu=%.6f exclusive_elapsed=%.6f '
                'exclusive_cpu=%.6f calls=%s count_only=%s sql_count=%s '
                'sql_time=%.6f exclusive_sql_count=%s '
                'exclusive_sql_time=%.6f',
                os.getpid(), self.database, self.phase, category,
                values['elapsed'], values['cpu'],
                values['exclusive_elapsed'], values['exclusive_cpu'],
                values['calls'], values['count_only'], values['sql_count'],
                values['sql_time'], values['exclusive_sql_count'],
                values['exclusive_sql_time'],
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


def profile_aggregate_count(category, amount=1):
    aggregates = getattr(_state, 'aggregates', ())
    if aggregates:
        aggregates[-1].values[category]['count_only'] += amount


def _sql_snapshot():
    thread = threading.current_thread()
    if not hasattr(thread, 'query_count'):
        return None
    return thread.query_count, getattr(thread, 'query_time', 0.0)


def _sql_delta(started):
    current = _sql_snapshot()
    if started is None or current is None:
        return 0, 0.0
    return (
        max(0, current[0] - started[0]),
        max(0.0, current[1] - started[1]),
    )


class _SqlScope(object):
    def __init__(self):
        self.created_query_count = False
        self.created_query_time = False

    def __enter__(self):
        thread = threading.current_thread()
        if not hasattr(thread, 'query_count'):
            thread.query_count = 0
            self.created_query_count = True
        if not hasattr(thread, 'query_time'):
            thread.query_time = 0.0
            self.created_query_time = True
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        thread = threading.current_thread()
        if self.created_query_count:
            del thread.query_count
        if self.created_query_time:
            del thread.query_time
        return False


def profile_sql_scope():
    if not enabled():
        return _null_context
    return _SqlScope()
