#pragma once

namespace game {

struct Refs {
  bool startAtMenu;
  int value;
};

struct Counter {
  int count;
  void Add(int v);
  int Get() const;
};

class Player {
public:
  Player(int entry, int extra);
  bool CanJump(int stamina, bool grounded) const;
  int Update(const Refs &refs, unsigned flags);
  int Kind(int code);
  void Touch(Counter &other);
  int Inline() const { return m_entry; }

private:
  int m_entry;
  int m_stamina;
  int m_values[4];
  Counter m_counter;
  Counter *m_external;
};

} // namespace game
