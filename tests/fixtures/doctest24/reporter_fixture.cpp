#define DOCTEST_CONFIG_IMPLEMENT_WITH_MAIN
#include "doctest/doctest.h"

TEST_CASE("healthy") {
  CHECK(2 + 2 == 4);
  CHECK(3 * 3 == 9);
}

TEST_CASE("two_assertions_fail") {
  CHECK(2 + 2 == 5);
  CHECK(3 * 3 == 10);
}

TEST_CASE("explicitly_skipped" * doctest::skip()) { CHECK(false); }
