# Copyright (c) 2013-2026 Corey Goldberg
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Original code adapted from:
#  - Bazaar (`bzrlib.tests.__init__.py`, v2.6, copied Jun 01 2013)
#  - Copyright (c) 2005-2011 Canonical Ltd
#  - License: GPLv2+


"""Run unittest test suites concurrently.

This module provides extensions that are compatible with Python's built-in
`unittest` that allows you to parallelize a test run across a configurable number
of worker processes. This can speed up CPU-bound test runs, and is useful for IO-bound
tests that spend most of their time waiting for data to arrive from someplace else and
can benefit from cocncurrency.

Unix-like systems only.
"""

__all__ = [
    "ConcurrentTestSuite",
    "fork_for_tests",
    "partition_tests",
    "partition_tests_by_class",
]

import atexit
import os
import sys
import traceback
import unittest
from collections.abc import Callable, Iterable
from itertools import cycle
from multiprocessing import cpu_count
from typing import BinaryIO, cast

import testtools
from subunit import ProtocolTestCase, TestProtocolClient
from subunit.test_results import AutoTimingTestResultDecorator

if not callable(getattr(os, "fork", None)):
    message = (
        "concurrencytest requires os.fork(), "
        "which is only available on Unix-like systems."
    )
    raise OSError(message)


CPU_COUNT = cpu_count()


class ConcurrentTestSuite(testtools.ConcurrentTestSuite):
    def __init__(self, suite, make_tests=None):
        super().__init__(suite, make_tests or fork_for_tests())


class _FixtureErrorResult:
    """Forward fixture errors that unittest reports outside of a running test.

    unittest reports errors from `setUpClass`, `tearDownClass`, `setUpModule`
    and `tearDownModule` through `addError` or `addSkip` without calling
    `startTest` first. The subunit client writes those outcomes without a
    preceding `test:` line, and the parent process then treats the lines as
    plain output instead of test results. Wrapping each such outcome in
    `startTest`/`stopTest` keeps it in the result stream.
    """

    def __init__(self, result):
        self._result = result
        self._running: set[int] = set()

    def __getattr__(self, name):
        return getattr(self._result, name)

    def startTest(self, test):
        self._running.add(id(test))
        self._result.startTest(test)

    def stopTest(self, test):
        self._running.discard(id(test))
        self._result.stopTest(test)

    def _outside_test(self, test) -> bool:
        return id(test) not in self._running

    def addError(self, test, err=None, details=None):
        outside = self._outside_test(test)
        if outside:
            self._result.startTest(test)
        if details is not None:
            self._result.addError(test, details=details)
        else:
            self._result.addError(test, err)
        if outside:
            self._result.stopTest(test)

    def addSkip(self, test, reason=None, details=None):
        outside = self._outside_test(test)
        if outside:
            self._result.startTest(test)
        if details is not None:
            self._result.addSkip(test, details=details)
        elif reason is not None:
            self._result.addSkip(test, reason)
        else:
            self._result.addSkip(test)
        if outside:
            self._result.stopTest(test)


def fork_for_tests(
    num_processes: int | None = None,
    partition_func: (
        Callable[[unittest.TestSuite, int], list[list[unittest.TestCase]]] | None
    ) = None,
) -> Callable[[unittest.TestSuite], Iterable[ProtocolTestCase]]:
    """Create a test runner that executes tests in multiple forked processes.

    The returned callable partitions a test suite into groups and executes each group
    in a separate worker process using `os.fork()`.

    Args:
        num_processes:
            Number of worker processes to spawn. Defaults to the number of CPUs on the
            system.

        partition_func:
            Function used to partition tests across workers. It receives the test suite
            and the worker count and must return a list of test lists (one list per
            worker). Defaults to `partition_tests` (round-robin partition strategy).

    Returns:
        Callable function that takes a `TestSuite` and returns an iterable of
        test-like objects compatible with `ConcurrentTestSuite`.

    """
    if num_processes is None:
        num_processes = CPU_COUNT

    if partition_func is None:
        partition_func = partition_tests

    def do_fork(suite: unittest.TestSuite) -> list[ProtocolTestCase]:
        """Take a test suite and start up multiple runners by forking.

        Args:
            suite:
                `TestSuite` object.

        Returns:
            Iterable of TestCase-like objects which can each have `run(result)`
            called on them to feed tests to result.

        """
        result: list[ProtocolTestCase] = []
        test_blocks = partition_func(suite, num_processes)
        # Clear the tests from the original suite so it doesn't keep them alive
        suite._tests.clear()
        for worker_id, process_tests in enumerate(test_blocks):
            process_suite = unittest.TestSuite(process_tests)
            # Also clear each split list so new suite has only reference
            process_tests.clear()
            c2pread, c2pwrite = os.pipe()
            pid = os.fork()
            if pid == 0:  # Child process
                os.environ["TEST_WORKER_ID"] = str(worker_id)
                try:
                    stream = os.fdopen(c2pwrite, "wb")
                    os.close(c2pread)
                    # Leave stderr and stdout open so we can see test noise
                    # Close stdin so that the child goes away if it decides to
                    # read from stdin (otherwise its a roulette to see what
                    # child actually gets keystrokes for pdb etc).
                    sys.stdin.close()
                    subunit_result = AutoTimingTestResultDecorator(
                        TestProtocolClient(stream),
                    )
                    process_suite.run(
                        cast(
                            "unittest.TestResult",
                            _FixtureErrorResult(subunit_result),
                        )
                    )
                except Exception:
                    # Try and report traceback on stream, but exit with error
                    # even if stream couldn't be created or something else
                    # goes wrong.  The traceback is formatted to a string and
                    # written in one go to avoid interleaving lines from
                    # multiple failing children.
                    try:
                        stream.write(traceback.format_exc().encode())
                    finally:
                        os._exit(1)
                os._exit(0)
            else:  # Parent process
                os.close(c2pwrite)
                parent_stream: BinaryIO = os.fdopen(c2pread, "rb")
                atexit.register(parent_stream.close)
                test = ProtocolTestCase(parent_stream)
                result.append(test)
        return result

    return do_fork


def partition_tests(
    suite: unittest.TestSuite,
    count: int,
) -> list[list[unittest.TestCase]]:
    """Partition a unittest suite into multiple lists of tests, using round-robin.

    This function splits a test suite into its individual test cases and assigs them
    in a round-robin fashion to distribute load evenly across workers. This helps
    avoid situations where one worker gets all slow tests while others finish quickly.
    One potential drawback is that if you have a `setUpClass`/`tearDownClass` defined
    in a `TestCase`, it may be run multiple times if tests from the same class are run
    on different workers.

    Args:
        suite: `TestSuite` containing all test cases to partition.
        count: Number of partitions.

    Returns:
        List of `count` lists, where each inner list contains the tests assigned to
        that partition. The tests maintain their original order, distributed
        round-robin.

    """
    partitions: list[list[unittest.TestCase]] = [[] for _ in range(count)]
    tests = testtools.iterate_tests(suite)
    for partition, test in zip(cycle(partitions), tests):
        partition.append(test)
    return partitions


def partition_tests_by_class(
    suite: unittest.TestSuite,
    count: int,
) -> list[list[unittest.TestCase]]:
    """Partition a unittest suite into multiple lists of tests, keeping class locality.

    This function groups all tests belonging to the same test case class and assigns
    them as a block to the worker with the current smallest number of tests already
    assigned. This ensures that all tests from a single class run in the same worker,
    which preserves `setUpClass`/`tearDownClass` lifecycle semantics.

    Args:
        suite: `TestSuite` containing all test cases to partition.
        count: Number of partitions.

    Returns:
        List of `count` lists, where each inner list contains the tests assigned to
        that partition. Each class's tests are contained within a single partition,
        and partitions are balanced by total test count.

    """
    partitions: list[list[unittest.TestCase]] = [[] for _ in range(count)]
    loads: list[int] = [0] * count

    tests_by_class: dict[type, list[unittest.TestCase]] = {}

    for test in testtools.iterate_tests(suite):
        tests_by_class.setdefault(type(test), []).append(test)

    for tests in tests_by_class.values():
        idx = min(range(count), key=lambda i: loads[i])
        partitions[idx].extend(tests)
        loads[idx] += len(tests)

    return partitions
