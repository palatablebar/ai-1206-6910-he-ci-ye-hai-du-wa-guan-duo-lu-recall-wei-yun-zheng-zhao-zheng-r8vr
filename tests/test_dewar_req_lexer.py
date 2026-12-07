import unittest

from helium_dewar_recall.dewar_req_lexer import DewarReqLexerService, ParsedDewarRequest, RejectedDewarRequest


class TestDewarReqLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = DewarReqLexerService(min_mri_purity_pct=99.995)

    def test_bom_and_fullwidth_unit_conversion(self) -> None:
        raw = {
            "request_id": "\ufeffREQ-001",
            "hospital_code": "00412",
            "hospital_name": "华东第一人民医院",
            "emergency_tier": 1,
            "region_code": "cn-east",
            "target_depot_id": "depot-east-01",
            "volume_raw": "０．５ m3",
            "connector_raw": "nw40",
            "purity_raw": "5.5N",
            "requested_vessels": 2,
        }
        parsed = self.lexer.parse_request(raw)
        self.assertIsInstance(parsed, ParsedDewarRequest)
        assert isinstance(parsed, ParsedDewarRequest)
        self.assertEqual(parsed.request_id, "REQ-001")
        self.assertEqual(parsed.hospital_code, "00412")
        self.assertAlmostEqual(parsed.volume_liters, 500.0, places=4)
        self.assertEqual(parsed.connector_std, "KF-40")
        self.assertAlmostEqual(parsed.purity_pct, 99.9995, places=5)

    def test_gallon_and_ppm_conversion(self) -> None:
        raw = {
            "request_id": "REQ-002",
            "hospital_code": "00193",
            "hospital_name": "滨海肿瘤医院",
            "emergency_tier": 1,
            "volume_raw": "66.04 gal",
            "connector_raw": "cga580",
            "purity_raw": "10 ppm",
        }
        parsed = self.lexer.parse_request(raw)
        assert isinstance(parsed, ParsedDewarRequest)
        self.assertAlmostEqual(parsed.volume_liters, 66.04 * 3.785411784, places=3)
        self.assertEqual(parsed.connector_std, "CGA-580")
        self.assertAlmostEqual(parsed.purity_pct, 99.999, places=5)

    def test_null_sentinels_rejected_never_zeroed(self) -> None:
        for sentinel in ("N/A", "-", "未知", "NULL", ""):
            raw = {
                "request_id": f"REQ-SENT-{sentinel}",
                "hospital_code": "00999",
                "hospital_name": "测试医院",
                "volume_raw": sentinel,
                "connector_raw": "CGA-580",
                "purity_raw": "5N",
            }
            res = self.lexer.parse_request(raw)
            self.assertIsInstance(res, RejectedDewarRequest)
            assert isinstance(res, RejectedDewarRequest)
            self.assertIn("ERR_NULL_SENTINEL", res.reason_codes)

    def test_negative_and_zero_volume_rejected(self) -> None:
        for bad_vol in ("-250 L", "0 L", "nan L"):
            res = self.lexer.parse_request(
                {
                    "request_id": "REQ-NEG",
                    "hospital_code": "00518",
                    "hospital_name": "钱塘中心医院",
                    "volume_raw": bad_vol,
                    "connector_raw": "KF-25",
                    "purity_raw": "99.999%",
                }
            )
            self.assertIsInstance(res, RejectedDewarRequest)
            assert isinstance(res, RejectedDewarRequest)
            self.assertIn("ERR_INVALID_VOLUME", res.reason_codes)

    def test_low_purity_below_mri_floor_rejected(self) -> None:
        res = self.lexer.parse_request(
            {
                "request_id": "REQ-PUR",
                "hospital_code": "00201",
                "hospital_name": "江北影像中心",
                "volume_raw": "250 L",
                "connector_raw": "CGA-580",
                "purity_raw": "99.95%",
            }
        )
        self.assertIsInstance(res, RejectedDewarRequest)
        assert isinstance(res, RejectedDewarRequest)
        self.assertIn("ERR_LOW_PURITY", res.reason_codes)

    def test_batch_parsing_separates_valid_and_rejected(self) -> None:
        batch = self.lexer.parse_batch(
            [
                {
                    "request_id": "REQ-OK",
                    "hospital_code": "00007",
                    "hospital_name": "协和影像科",
                    "volume_raw": "1,000 ml",
                    "connector_raw": "vcr8",
                    "purity_raw": "6N",
                },
                {
                    "request_id": "REQ-BAD",
                    "hospital_code": "00008",
                    "hospital_name": "待定",
                    "volume_raw": "250 psi",
                    "connector_raw": "BAD-PLUG",
                    "purity_raw": "5N",
                },
            ]
        )
        self.assertEqual(batch.total_count, 2)
        self.assertEqual(len(batch.valid_requests), 1)
        self.assertEqual(len(batch.rejected_requests), 1)
        self.assertEqual(batch.valid_requests[0].hospital_code, "00007")
        self.assertAlmostEqual(batch.valid_requests[0].volume_liters, 1.0, places=4)
        self.assertIn("ERR_UNKNOWN_UNIT", batch.rejected_requests[0].reason_codes)
        self.assertIn("ERR_UNKNOWN_CONNECTOR", batch.rejected_requests[0].reason_codes)


if __name__ == "__main__":
    unittest.main()
