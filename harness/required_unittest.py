"""Run the named mandatory regression tests, rejecting skips and empty runs."""
import os
import sys
import unittest


def main(names):
    if not names:
        raise SystemExit('Provide one or more mandatory unittest names.')
    sys.path.insert(0, os.getcwd())
    tests = unittest.defaultTestLoader.loadTestsFromNames(names)
    planned = tests.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    if (not planned or result.testsRun != planned or not result.wasSuccessful()
            or result.skipped or result.expectedFailures):
        raise SystemExit('Mandatory tests were not all executed successfully.')


if __name__ == '__main__':
    main(sys.argv[1:])
