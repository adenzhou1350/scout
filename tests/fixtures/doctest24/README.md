# Observed doctest native XML

`fastfloat.xml` was emitted by the unchanged `tests/basictest.cpp` at FastFloat
PR416 head `784cd670c3bb50162ed8ccdd17e7bc9a43af2b90`, GCC 11.5 / C++20 with
forced constexpr tests and UBSan. It reports 24 cases and 8045 assertions;
the same translation unit passed on merge base `cdc385d05899e508e20dd5666e9cc760915cb0fa`.
Supplemental data tests and the full CMake/CI suite were not run.

`mixed.xml` comes from an intentionally failing reporter-contract fixture:
one case with two successful assertions, another with two failed assertions,
and an explicit skipped case. It is a real framework output, not a FastFloat bug.
Its unchanged source is `reporter_fixture.cpp`; compile it with that header,
then run with `--reporters=xml --out=mixed.xml` (expected exit 1). Do not include
this deliberately failing fixture in an upstream project's normal test suite.

The fixtures use [doctest 2.4.12 at the exact FastFloat CMake dependency fork revision](https://github.com/lemire/doctest/blob/dfb11445b941a75813c26aa9184f08c6ce774615/doctest/doctest.h).
Only binary/source filename attributes were shortened to portable names; counters,
locations, outcomes and all other content are retained. The JUnit reporter uses
its `tests` field for assertion totals; these native XML files keep separate
case and assertion terminals. They are accounting fixtures, not source-build
attestation, complete coverage, performance or research comparison evidence.

`exception.xml` is from `exception_fixture.cpp`, built on SZF Linux using
GCC 11.4, C++17, `-O0 -Wall -Wextra -Werror`. The header matched Git blob
`52b4a4aa305548c1d302c57bdecd3d42b8cc0f89`. Run with
`--reporters=xml --out=exception.xml` (expected exit 1). The XML reports
three failed cases. One failed a CHECK, one threw from the test body and one
threw from a subcase. The subcase note and its case-level exception refer
to the same errored case. The exported Scout runner and the old parser
were checked on the same native capture.
