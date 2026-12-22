#include "score.h"

int Score(int strokes, int par) {
  if (strokes < par) {
    return 100;
  }
  return 10;
}
