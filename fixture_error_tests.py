# Copyright (c) 2013-2026 Corey Goldberg
# SPDX-License-Identifier: GPL-2.0-or-later

"""Test cases with failing class fixtures, used by test_concurrencytest.py.

Kept out of concurrencytest_tests so the module-wide test counts stay unchanged.
"""

import unittest


class BrokenSetUpClass(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        msg = "boom in setUpClass"
        raise TypeError(msg)

    def test_a(self):
        pass


class BrokenTearDownClass(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        msg = "boom in tearDownClass"
        raise TypeError(msg)

    def test_a(self):
        pass
