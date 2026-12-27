from app.services.breaks import split_break


def test_break_70_minutes():
    b = split_break(70)
    assert (b.paid, b.unpaid, b.over, b.remaining) == (30, 40, 0, 20)


def test_break_100_minutes_over_break_inside_unpaid():
    b = split_break(100)
    assert b.paid == 30
    assert b.unpaid == 70   # includes the 10 over-break minutes
    assert b.over == 10
    assert b.remaining == 0
    # No double counting: paid + unpaid == total, over is not added on top
    assert b.paid + b.unpaid == b.total == 100


def test_break_exact_limits():
    assert split_break(0).paid == 0
    assert split_break(30).unpaid == 0
    assert split_break(90).over == 0 and split_break(90).remaining == 0
    assert split_break(91).over == 1


def test_custom_allowance():
    b = split_break(50, allowance=60, paid_allowance=15)
    assert (b.paid, b.unpaid, b.over, b.remaining) == (15, 35, 0, 10)
