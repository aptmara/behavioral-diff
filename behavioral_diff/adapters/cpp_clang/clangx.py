"""The few libclang C functions that the Python bindings of LLVM 18 do not wrap."""

import ctypes
import re

import clang.cindex as ci

K = ci.CursorKind
T = ci.TypeKind

_lib = ci.conf.lib


def _declare(name, argtypes, restype):
    function = getattr(_lib, name)
    function.argtypes = argtypes
    function.restype = restype
    return function


_binary_kind = _declare("clang_getCursorBinaryOperatorKind", [ci.Cursor], ctypes.c_int)
_binary_spelling = _declare("clang_getBinaryOperatorKindSpelling", [ctypes.c_int], ci._CXString)
_unary_kind = _declare("clang_getCursorUnaryOperatorKind", [ci.Cursor], ctypes.c_int)
_unary_spelling = _declare("clang_getUnaryOperatorKindSpelling", [ctypes.c_int], ci._CXString)
_spelling_location = _declare(
    "clang_getSpellingLocation",
    [ci.SourceLocation, ctypes.POINTER(ci.c_object_p), ctypes.POINTER(ctypes.c_uint),
     ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)], None)
_evaluate = _declare("clang_Cursor_Evaluate", [ci.Cursor], ctypes.c_void_p)
_eval_kind = _declare("clang_EvalResult_getKind", [ctypes.c_void_p], ctypes.c_int)
_eval_unsigned_p = _declare("clang_EvalResult_isUnsignedInt", [ctypes.c_void_p], ctypes.c_uint)
_eval_signed = _declare("clang_EvalResult_getAsLongLong", [ctypes.c_void_p], ctypes.c_longlong)
_eval_unsigned = _declare("clang_EvalResult_getAsUnsigned", [ctypes.c_void_p], ctypes.c_ulonglong)
_eval_double = _declare("clang_EvalResult_getAsDouble", [ctypes.c_void_p], ctypes.c_double)
_eval_dispose = _declare("clang_EvalResult_dispose", [ctypes.c_void_p], None)


class _RangeList(ctypes.Structure):
    _fields_ = [("count", ctypes.c_uint), ("ranges", ctypes.POINTER(ci.SourceRange))]


_all_skipped = _declare("clang_getAllSkippedRanges", [ci.TranslationUnit], ctypes.POINTER(_RangeList))
_dispose_ranges = _declare("clang_disposeSourceRangeList", [ctypes.POINTER(_RangeList)], None)

# Unary operators are spelled the same for prefix and postfix; the enum value tells them apart.
POSTFIX = {1, 2}


_cursor_location = _lib.clang_getCursorLocation
_instantiation_location = _lib.clang_getInstantiationLocation
MACRO_DEFINITION = K.MACRO_DEFINITION.value
INCLUSION_DIRECTIVE = K.INCLUSION_DIRECTIVE.value


def skipped_ranges(tu):
    """(file name, start offset, end offset) of the regions removed by #if."""
    result = _all_skipped(tu)
    if not result:
        return []
    try:
        found = []
        for i in range(result.contents.count):
            extent = result.contents.ranges[i]
            start, end = extent.start, extent.end
            if start.file is not None:
                found.append((start.file.name, start.offset, end.offset))
        return found
    finally:
        _dispose_ranges(result)


def top_level(tu, resolve, definitions):
    """(cursor, resolve(file name)) for the children of the translation unit whose file
    resolves to something. There are over 100,000 preprocessor records, so this asks
    libclang for as little as possible: one location per cursor, one name per file.
    Macro definitions (of any file) are only appended to `definitions`."""
    found, known = [], {}
    handle = ci.c_object_p()
    handle_ref = ctypes.byref(handle)

    def visit(cursor, parent, data):
        if cursor._kind_id == INCLUSION_DIRECTIVE:
            return 1  # continue with the next sibling
        if cursor._kind_id == MACRO_DEFINITION:
            definitions.append(cursor)
            return 1
        _instantiation_location(_cursor_location(cursor), handle_ref, None, None, None)
        if handle:
            key = ctypes.addressof(handle.contents)
            if key not in known:
                cursor._tu = tu
                known[key] = resolve(cursor.location.file.name)
            if known[key] is not None:
                cursor._tu = tu
                found.append((cursor, known[key]))
        return 1

    _lib.clang_visitChildren(tu.cursor, ci.callbacks["cursor_visit"](visit), None)
    return found


def binary_operator(cursor):
    return ci._CXString.from_result(_binary_spelling(_binary_kind(cursor)))


def unary_operator(cursor):
    kind = _unary_kind(cursor)
    spelling = ci._CXString.from_result(_unary_spelling(kind))
    return ("post" if kind in POSTFIX else "") + spelling


def spelling_offset(location):
    file = ci.c_object_p()
    line, column, offset = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
    _spelling_location(location, ctypes.byref(file), ctypes.byref(line), ctypes.byref(column),
                       ctypes.byref(offset))
    return offset.value


def evaluate(cursor):
    """int, float or None. Never call it on a value-dependent expression."""
    result = _evaluate(cursor)
    if not result:
        return None
    try:
        kind = _eval_kind(result)
        if kind == 1:
            return _eval_unsigned(result) if _eval_unsigned_p(result) else _eval_signed(result)
        if kind == 2:
            return _eval_double(result)
        return None
    finally:
        _eval_dispose(result)


ANONYMOUS_AT = re.compile(r"\((lambda|unnamed[^()]*?|anonymous[^()]*?) at .*?:\d+:\d+\)")
# Local entities carry "file@offset", also inside template arguments ("$file.cpp@123@...").
# Non-type template parameters end with it, unnamed records have it after "@S@".
USR_OFFSET = re.compile(r"((?:^c:|\$)[^@$#<>]*(?=@\d+@)"
                        r"|(?:^c:|[@$])[^@$#<>:/\\]*\.(?i:cpp|cc|cxx|c|h|hh|hpp|hxx|inl|ipp|tpp|tcc|ixx|cppm)"
                        r"(?=@\d+(?![^@$#<>])))@\d+")
# Entities with internal linkage start with the name of their file.
USR_FILE = re.compile(r"^c:[^@$#<>]+(?=@)")
TEMPLATE_PARAMETERS = {K.TEMPLATE_TYPE_PARAMETER, K.TEMPLATE_NON_TYPE_PARAMETER, K.TEMPLATE_TEMPLATE_PARAMETER}


def full_type_name(t):
    return ANONYMOUS_AT.sub(r"(\1)", t.get_canonical().spelling)


def type_name(t):
    name = full_type_name(t)
    return name[6:] if name.startswith("const ") else name


def usr(cursor):
    return USR_OFFSET.sub(r"\1", ANONYMOUS_AT.sub(r"(\1)", cursor.get_usr()))


def shape_usr(cursor):
    """usr() for shapes: renaming the file of the referenced entity is not a change."""
    if cursor.kind in TEMPLATE_PARAMETERS:
        # Without its offset the USR of a class template parameter is only the file name.
        return "tparam:" + cursor.spelling
    return USR_FILE.sub("c:<file>", usr(cursor))


FUNCTION_KINDS = {K.FUNCTION_DECL, K.CXX_METHOD, K.CONSTRUCTOR, K.DESTRUCTOR,
                  K.CONVERSION_FUNCTION, K.FUNCTION_TEMPLATE}
SCOPE_KINDS = {K.NAMESPACE, K.CLASS_DECL, K.STRUCT_DECL, K.UNION_DECL, K.CLASS_TEMPLATE,
               K.CLASS_TEMPLATE_PARTIAL_SPECIALIZATION}
UNSIGNED = {T.CHAR_U, T.UCHAR, T.CHAR16, T.CHAR32, T.USHORT, T.UINT, T.ULONG, T.ULONGLONG, T.UINT128}
SIGNED = {T.CHAR_S, T.SCHAR, T.SHORT, T.INT, T.LONG, T.LONGLONG, T.INT128}
# wchar_t is an unsigned 16 bit type on the MSVC target.
INTEGERS = UNSIGNED | SIGNED | {T.WCHAR}


def is_local(decl):
    """Declared inside a function body or parameter list (its USR depends on offsets)."""
    parent = decl.semantic_parent
    while parent is not None and parent.kind != K.TRANSLATION_UNIT:
        if parent.kind in FUNCTION_KINDS or parent.kind == K.LAMBDA_EXPR:
            return True
        parent = parent.semantic_parent
    return False
