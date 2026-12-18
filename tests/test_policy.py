import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from datetime import date
from decimal import Decimal
from src.policy import Line, ReturnCase, decide

class PolicyTests(unittest.TestCase):
    def base(self, days=13, **kw):
        return ReturnCase(date(2026, 1, 1), date(2026, 1, 1), [Line("x", Decimal("180"))],
                          **kw)

    def test_routine_refund_less_label(self):
        c = self.base()
        c.returned_on = date(2026, 1, 14)
        d = decide(c)
        self.assertEqual((d.action, d.amount), ("refund", Decimal("172.00")))

    def test_exact_250_no_approval(self):
        c = self.base()
        c.lines = [Line("x", Decimal("258"))]
        c.returned_on = date(2026, 1, 2)
        d = decide(c)
        self.assertEqual(d.amount, Decimal("250.00"))
        self.assertFalse(d.approval_required)

    def test_over_250_requires_approval(self):
        c = self.base()
        c.lines = [Line("x", Decimal("420"))]
        d = decide(c)
        self.assertTrue(d.approval_required)
        self.assertEqual(d.amount, Decimal("412.00"))

    def test_late_return_is_credit_not_refund(self):
        c = self.base()
        c.returned_on = date(2026, 2, 25)  # day 55
        d = decide(c)
        self.assertEqual(d.action, "credit")

    def test_missing_identity_stops(self):
        c = self.base(order_number_present=False, customer_email_matches=False)
        self.assertEqual(decide(c).action, "ask_customer")

    def test_safety_escalates(self):
        c = self.base(injury_or_safety=True)
        self.assertEqual(decide(c).action, "with_person")

    def test_gift_is_credit(self):
        c = self.base(gift=True)
        self.assertEqual(decide(c).action, "credit")

    def test_final_sale_declines(self):
        c = self.base()
        c.lines = [Line("x", Decimal("20"), final_sale=True)]
        self.assertEqual(decide(c).action, "decline")

    def test_change_order_window(self):
        c = self.base(holiday_window_applies=True)
        c.delivered_on = date(2025, 12, 20)
        c.returned_on = date(2026, 1, 29)  # day 40
        self.assertEqual(decide(c).action, "refund")

    def test_change_order_threshold(self):
        c = self.base()
        c.lines = [Line("x", Decimal("180"))]
        d = decide(c, approval_limit=Decimal("150"))
        self.assertTrue(d.approval_required)

if __name__ == "__main__":
    unittest.main()
