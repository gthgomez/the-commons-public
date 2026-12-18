"""Deterministic checks of evidence references and inert search leads."""
import unittest

from commons_lab.collective_evidence import quotation_checks, validate_packet
from commons_lab.schema import validate_artifact


class CollectiveEvidenceTests(unittest.TestCase):
    def test_packet_boundaries_preserve_original_bytes(self):
        row = {"title": "quoted", "text": "  “Remember to verify.”\n"}
        self.assertEqual(validate_packet([row]), [row])
        for invalid in ([row] * 9, [{**row, "action": "run"}], [dict(row, text="x"*12001)],
                        [dict(row, text="\ud800")], "filename", [dict(row, title="")]):
            with self.subTest(invalid=str(invalid)[:50]), self.assertRaises(ValueError):
                validate_packet(invalid)

    def test_untrusted_findings_cannot_award_receipts(self):
        packet = [{"title": "A", "text": "Å 2 or 2? No."}]
        row = dict(claim="No.", source="S1", quote="No.", status="verified", span=True)
        finding = {key: "No." for key in ("summary", "method", "result", "limitations", "next_question")}
        payload = validate_artifact("finding", {
            **finding, "stance": "abstain", "verification": "verified", "checks": [{"verified": True}],
            "citations": [row, dict(row, quote="2"), dict(row, quote="3"),
                          dict(row, source="S2"), dict(row, claim="Yes.")],
        })
        self.assertNotIn("checks", payload)
        self.assertNotIn("status", payload["citations"][0])
        self.assertEqual(payload["verification"], "unverified_agent_report")
        checks = quotation_checks(packet, payload)
        self.assertEqual([c["status"] for c in checks],
                         ["quote_located", "ambiguous_quote", "quote_absent", "source_absent", "claim_absent"])
        repeated = quotation_checks(packet, {**payload, "result": "No. No."})
        self.assertEqual(repeated[0]["status"], "ambiguous_claim")
        self.assertIsNone(repeated[0]["span"])
        self.assertEqual(checks[0]["span"]["start_byte"], len("Å 2 or 2? ".encode()))
        self.assertTrue(all(c["span"] is None for c in checks[1:]))
        for extra in ({"stance": "verified"}, {"citations": [row]*13},
                      {"citations": [dict(row, claim=False)]}, {"citations": ["bad"]}):
            with self.assertRaises(ValueError):
                validate_artifact("finding", {**finding, **extra})
