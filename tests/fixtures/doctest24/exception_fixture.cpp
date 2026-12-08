#define DOCTEST_CONFIG_IMPLEMENT_WITH_MAIN
#include "doctest/doctest.h"
#include <stdexcept>

TEST_CASE("healthy") { CHECK(2 + 2 == 4); }

TEST_CASE("top_level_exception") {
  CHECK(2 + 2 == 4);
  throw std::runtime_error("top-level test exception");
}

TEST_CASE("subcase_exception") {
  SUBCASE("nested") {
    throw std::runtime_error("nested test exception");
  }
}

TEST_CASE("assertion_failure") { CHECK(2 + 2 == 5); }
