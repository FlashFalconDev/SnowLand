"""Short-lived timings for the paginated SnowLand insurance list."""

import json
import logging
import re
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4


ROUTE = '/api/admin/snowland/insurance-records/'
RESPONSE_HEADER = 'X-Insurance-Timing-Id'
RELEASE_FILE = Path(__file__).resolve().parents[1] / 'BACKEND_RELEASE_SHA'
logger = logging.getLogger(__name__)


@cache
def backend_release():
    """Accept only a commit SHA stamped into the trusted backend artifact."""
    try:
        with RELEASE_FILE.open('rb') as file:
            value = file.read(43)
    except OSError:
        return None
    if re.fullmatch(rb'[0-9a-f]{40}(?:\r?\n)?', value):
        return value.strip().decode('ascii')
    return None


class InsuranceListTiming:
    def __init__(self):
        self.started_ns = perf_counter_ns()
        self.elapsed_ns = {'list_query_ms': 0, 'order_summary_ms': 0, 'page_serializer_ms': 0}

    @contextmanager
    def measure(self, phase):
        started = perf_counter_ns()
        try:
            yield
        finally:
            self.elapsed_ns[phase] += perf_counter_ns() - started

    def emit(self, status_code):
        ended_ns = perf_counter_ns()
        try:
            if not logger.isEnabledFor(logging.INFO):
                return None
            timing_id = uuid4().hex
            other_ns = ended_ns - self.started_ns - sum(self.elapsed_ns.values())
            event = {
                'route': ROUTE,
                'backend_release': backend_release(),
                'status': status_code,
                'timing_id': timing_id,
                **{phase: round(elapsed / 1_000_000, 3) for phase, elapsed in self.elapsed_ns.items()},
                'other_ms': round(other_ns / 1_000_000, 3),
            }
            logger.info('%s', json.dumps(event, separators=(',', ':')))
            return timing_id
        except Exception:
            # A diagnostic failure must neither change the response nor emit details.
            return None
