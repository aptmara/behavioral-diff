#include "score.h"

int Score(int strokes, int par) {
  if (strokes <= par) {
    return 100;
  }
  if (strokes > par * 2) {
    return 0;
  }
  return 20;
}
