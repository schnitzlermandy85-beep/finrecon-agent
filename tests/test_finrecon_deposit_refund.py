import json
from types import SimpleNamespace as Ns

import pytest

from finrecon.clients import ScriptedClient
from finrecon.deposit_refund import apply_refund, discover_refunds, release_deposit_refunds, review_refund
from finrecon.evidence import PacketEvidence


def fixture(refund_unit="A-101", extra=None):
    def doc(key, kind, text):
        return Ns(doc_id=key, title=kind, doc_type=kind, ocr_text=text)

    docs = [
        doc("D001", "security_deposit_notice", "Original security deposit notice\n"
            "Notice Number: DEP-001\nTenant: North Ltd\nUnit: A-101\nAmount: $100.00"),
        doc("D002", "security_deposit_notice", f"Refund security deposit notice\nNotice Number: DEPREF-001\n"
            f"Tenant: North Ltd\nUnit: {refund_unit}\nAmount: $60.00\n"
            "Refund of previously collected security deposit DEP-001."),
        doc("D003", "bank_statement", "Statement Currency: USD\n"
            "- Date 2026-01-01 | Description Security deposit DEP-001 | Amount $100.00\n"
            "- Date 2026-01-29 | Description Security deposit refund DEP-001 | Amount $-60.00"),
    ]
    if extra:
        docs.append(doc("D004", "memo", extra))
    packet = PacketEvidence(Ns(documents=docs))
    record = Ns(allowed_accounts={"Cash", "Security Deposits Payable"},
                metadata={"functional_currency_code": "USD"})
    case, = discover_refunds(record, packet)
    return case, packet


def reverse(refs):
    return {"doc_refs": refs, "debit_account": "Cash", "credit_account": "Security Deposits Payable", "amount": 60}


def test_matching_unit_releases_correct_refund_and_keeps_same_amount_unrelated_receipt():
    case, packet = fixture()
    other = reverse(["D008"])
    result, removed, added = apply_refund([reverse(["D002"]), other], case, review_refund(case, packet))
    assert removed == [reverse(["D002"])] and added == case.posting()
    assert result == [other, added]
    assert apply_refund(result, case, review_refund(case, packet)) == (result, [], None)


def test_unit_conflict_quarantines_reverse_without_new_posting():
    case, packet = fixture("B-202")
    reviewed = review_refund(case, packet)
    assert reviewed.issue == "unit_conflict"
    assert case.original_reference.start_line == 6 and case.bank_out.start_line == 3
    original = reverse(["D001"])
    assert apply_refund([original, reverse(["D002"])], case, reviewed) == ([original], [reverse(["D002"])], None)


@pytest.mark.parametrize("status,accepted", [("Authorized unit transfer", True), ("Authorized unit transfer not approved", False)])
def test_agent_cross_unit_quote_must_be_verbatim_and_authoritative(status, accepted):
    text = f"{status}: North Ltd deposit DEP-001 for A-101 applies to refund DEPREF-001 for B-202."
    case, packet = fixture("B-202", text)
    scripted = ScriptedClient([json.dumps({"decision": "approve", "doc_ref": "D004", "quote": text})])
    assert review_refund(case, packet, scripted).accepted == accepted
    invented = ScriptedClient([json.dumps({"decision": "approve", "doc_ref": "D004", "quote": text + " verified"})])
    assert not review_refund(case, packet, invented).accepted


def test_end_of_journal_guard_records_quarantine_and_serializes_amount():
    case, packet = fixture("B-202")
    record = Ns(allowed_accounts={"Cash", "Security Deposits Payable"}, metadata={"functional_currency_code": "USD"})
    revised, traces = release_deposit_refunds(record, packet, [reverse(["D002"])])
    assert revised == []
    assert traces[0]["reason"] == "unit_conflict"
    assert traces[0]["quarantined"] == [reverse(["D002"])]
    json.dumps(traces)
