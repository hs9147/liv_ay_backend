from app.domains.content.routes.content_stream import _clamp_int

def test_clamp_int_normal_cases():
    assert _clamp_int(5, 1, 10, 0) == 5
    assert _clamp_int(1, 1, 10, 0) == 1
    assert _clamp_int(10, 1, 10, 0) == 10

def test_clamp_int_out_of_bounds():
    assert _clamp_int(0, 1, 10, 0) == 1
    assert _clamp_int(-5, 1, 10, 0) == 1
    assert _clamp_int(11, 1, 10, 0) == 10
    assert _clamp_int(100, 1, 10, 0) == 10

def test_clamp_int_type_conversion():
    assert _clamp_int("5", 1, 10, 0) == 5
    assert _clamp_int("0", 1, 10, 0) == 1
    assert _clamp_int("15", 1, 10, 0) == 10
    assert _clamp_int(5.5, 1, 10, 0) == 5
    assert _clamp_int(5.9, 1, 10, 0) == 5

def test_clamp_int_invalid_types_returns_default():
    assert _clamp_int("abc", 1, 10, -1) == -1
    assert _clamp_int(None, 1, 10, 99) == 99
    assert _clamp_int([], 1, 10, 42) == 42
    assert _clamp_int({}, 1, 10, 7) == 7
