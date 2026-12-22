#include "player.h"

int fail(const char *, const char *, int);
#define MY_ASSERT(x) ((x) ? 0 : fail(#x, __FILE__, __LINE__))
void Fill(int *out);
void Bump(int &out);

namespace {
int Twice(int v) { return v * 2; }
} // namespace

static int Plain(int v) {
  constexpr int kLimit = 5;
  if (v > kLimit) {
    return __LINE__;
  }
  return Twice(v) + 100;
}

namespace game {

Player::Player(int entry, int extra) : m_entry(entry), m_stamina{extra + 1} {
  m_external = nullptr;
}

bool Player::CanJump(int stamina, bool grounded) const {
  MY_ASSERT(stamina >= 0);
  if (!grounded) {
    return false;
  }
  return stamina >= 10 && 100 > stamina;
}

int Player::Update(const Refs &refs, unsigned flags) {
  int total = 0, step = 1;
  if (refs.startAtMenu) {
    total = 1;
  } else if (flags < 3 || this->m_stamina == -1) {
    total += step;
  } else {
    ++total;
  }
  auto add = [&](int q) {
    if (q != 7) {
      m_stamina += q;
    }
  };
  for (int i = 0; i < 4; ++i) {
    m_values[i] = i;
  }
  while (total > 1000) {
    break;
  }
  do {
    continue;
  } while (step < 0);
  add(total);
  m_counter.Add(step);
  m_external->Add(step);
  Fill(&m_stamina);
  Fill(m_values);
  Bump(m_entry);
  Bump(m_entry);
  total += m_counter.Get() + m_counter.count + Plain(total);
  return total;
}

int Player::Kind(int code) {
  switch (code) {
  case 1:
  case 2:
    m_entry = code;
    break;
  case 3: {
    return 3;
  }
  default:
    return 0;
  }
  try {
    MY_ASSERT(code != 9);
  } catch (int e) {
    return e;
  }
  return Inline();
}

void Player::Touch(Counter &other) {
  if (int left = other.count; left > 2) {
    m_counter = other;
  }
}

} // namespace game

namespace game {

bool Check(bool grounded, bool ready, int stamina, int hp, Counter &out) {
  bool ok = hp > 0;
  bool braced{!(hp < 100) && ready};
  bool copy = ready;
  ok = grounded && stamina >= 20;
  out.count |= stamina == 3;
  if (ok) {
    return ready;
  }
  return grounded && stamina >= 20;
}

} // namespace game
