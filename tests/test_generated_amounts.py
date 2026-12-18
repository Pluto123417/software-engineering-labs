"""生成式测试金额输出。失败意味着断言不成立，不是进程崩溃。"""
from decimal import Decimal

from hypothesis import given, settings, strategies as st

from products import parse_price
from terminal import yuan


@settings(max_examples=300, derandomize=True, database=None)
@given(st.integers(min_value=-999999, max_value=999999))
def test_signed_display_keeps_amount(cents):
    actual = Decimal(yuan(cents).split()[0])
    assert actual == Decimal(cents) / 100


@settings(max_examples=300, derandomize=True, database=None)
@given(st.integers(min_value=1, max_value=999999))
def test_positive_amount_round_trip(cents):
    assert parse_price(yuan(cents).split()[0]) == cents
