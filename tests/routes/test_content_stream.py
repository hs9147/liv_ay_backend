import pytest
from app.routes.content_stream import _clamp_int

def test_clamp_int_valid_value():
    assert _clamp_int(5, 0, 10, 0) == 5

def test_clamp_int_below_lo():
    assert _clamp_int(-5, 0, 10, 0) == 0

def test_clamp_int_above_hi():
    assert _clamp_int(15, 0, 10, 0) == 10

def test_clamp_int_equal_to_lo():
    assert _clamp_int(0, 0, 10, -1) == 0

def test_clamp_int_equal_to_hi():
    assert _clamp_int(10, 0, 10, -1) == 10

def test_clamp_int_float_value():
    assert _clamp_int(5.7, 0, 10, 0) == 5

def test_clamp_int_str_number_value():
    assert _clamp_int("5", 0, 10, 0) == 5

def test_clamp_int_invalid_type():
    assert _clamp_int(None, 0, 10, 99) == 99
    assert _clamp_int("invalid", 0, 10, 99) == 99
    assert _clamp_int([], 0, 10, 99) == 99
