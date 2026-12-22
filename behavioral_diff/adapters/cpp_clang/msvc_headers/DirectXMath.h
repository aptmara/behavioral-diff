// DirectXMath は Clang を見分けると、XMVECTOR の演算子（-v、a + b など）を定義しない。
// 実際のビルド（MSVC）と同じ定義にするため、読む間だけ __clang__ を外す。
// 標準ヘッダーには __clang__ が必要なので、DirectXMath が使うものを先に読んでおく。
#pragma once
#include <sal.h>
#include <assert.h>
#include <intrin.h>
#include <math.h>
#include <float.h>
#include <stdint.h>
#if defined(__cplusplus) && __cplusplus > 201703L
#include <compare>
#endif
#pragma push_macro("__clang__")
#undef __clang__
#include <../um/DirectXMath.h>
#pragma pop_macro("__clang__")
