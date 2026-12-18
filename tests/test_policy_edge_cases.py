import unittest
from datetime import date
from decimal import Decimal

from src.policy import Line, ReturnCase, decide


class PolicyEdgeCaseTests(unittest.TestCase):
    def test_mixed_final_sale_does_not_block_eligible_line(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line("FINAL", Decimal("50"), final_sale=True),
            Line("REGULAR", Decimal("100")),
        ])
        result = decide(case)
        self.assertEqual(result.action, "mixed")
        self.assertEqual(result.refund_amount, Decimal("92.00"))
        self.assertEqual([x.action for x in result.line_decisions], ["decline", "refund"])

    def test_mixed_defect_only_replaces_defective_line(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line("DEFECT", Decimal("80"), defective=True),
            Line("REGULAR", Decimal("100")),
        ])
        result = decide(case)
        self.assertEqual(result.action, "mixed")
        self.assertEqual([x.action for x in result.line_decisions], ["replacement", "refund"])
        self.assertEqual(result.refund_amount, Decimal("92.00"))

    def test_defect_refund_deducts_one_label_fee(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line("DEFECT", Decimal("100"), defective=True),
        ], replacement_in_stock=False)
        result = decide(case)
        self.assertEqual(result.refund_amount, Decimal("92.00"))
        self.assertIn("R5", result.clauses)

    def test_holiday_delivery_gets_45_days_without_flag(self):
        case = ReturnCase(date(2026, 11, 20), date(2027, 1, 4), [
            Line("COAT", Decimal("100")),
        ])
        result = decide(case)
        self.assertEqual(result.action, "refund")

    def test_non_holiday_delivery_does_not_get_45_days_from_flag(self):
        case = ReturnCase(date(2026, 10, 1), date(2026, 11, 10), [
            Line("COAT", Decimal("100")),
        ], holiday_window_applies=True)
        result = decide(case)
        self.assertEqual(result.action, "credit")
        self.assertEqual(result.credit_amount, Decimal("92.00"))

    def test_company_error_shipping_is_refunded_on_defect_refund(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line("DEFECT", Decimal("100"), defective=True),
        ], company_error=True, shipping_paid=Decimal("12"), replacement_in_stock=False)
        result = decide(case)
        self.assertEqual(result.refund_amount, Decimal("112.00"))

    def test_missing_parts_deduction_is_preserved_by_refund_cap(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line("PARTS", Decimal("100"), missing_parts=True),
        ])
        result = decide(case)
        self.assertEqual(result.refund_amount, Decimal("77.00"))

    def test_kit_component_value_is_preserved_by_refund_cap(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line(
                "KIT-PART",
                Decimal("100"),
                kit_price=Decimal("100"),
                part_list_price=Decimal("25"),
                kit_parts_list_total=Decimal("100"),
            ),
        ])
        result = decide(case)
        self.assertEqual(result.refund_amount, Decimal("17.00"))
    def test_credit_never_exceeds_remaining_paid_amount(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 2, 20), [
            Line("CREDIT", Decimal("100"), already_refunded=Decimal("90")),
        ])
        result = decide(case)
        self.assertEqual(result.action, "credit")
        self.assertEqual(result.credit_amount, Decimal("2.00"))
    def test_duplicate_skus_do_not_inflate_refund_cap(self):
        case = ReturnCase(date(2026, 1, 1), date(2026, 1, 10), [
            Line("SAME", Decimal("100"), already_refunded=Decimal("90")),
            Line("SAME", Decimal("100"), already_refunded=Decimal("0")),
        ])
        result = decide(case)
        self.assertEqual(result.refund_amount, Decimal("102.00"))
if __name__ == "__main__":
    unittest.main()
