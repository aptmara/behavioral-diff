#include "score.h"
#include <cstdio>

int main() {
  for (int hole = 0; hole < 9; ++hole) {
    std::printf("%d\n", Score(hole, 4));
  }
}
