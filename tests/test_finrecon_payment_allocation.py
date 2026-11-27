from types import SimpleNamespace as Ns

from finrecon.agents import AgentConfig, run_indexed_decompose_payment_evidence
from finrecon.clients import ScriptedClient
from finrecon.evidence import DocumentEvidence
from finrecon.payment_allocation import CheckState, check_payment_allocation


def advice(title="Payment Amount", amount="EUR 100,00", rows=None):
    rows = rows or ("- Reference INV-001 | Allocated Amount EUR 60,00 | Status Closed\n"
                    "- Reference INV-002 | Allocated Amount EUR 42,00 | Status Partial")
    return Ns(doc_id="D001", doc_type="payment_advice", title="Advice",
              ocr_text=f"Payment Details\n---------------\n{title}: {amount}\n"
              f"Allocation Details\nAllocations:\n{rows}\n\nFooter\n------\nPage marker: D001")


def check(doc, **options):
    return check_payment_allocation(DocumentEvidence.read(doc), **options)


def test_alias_preserves_number_and_original_coordinates_and_recovers_conflict():
    doc = advice()
    decision = check(doc)
    assert decision.state == CheckState.CONFLICT and decision.difference == "2.00"
    assert [(e.source.start_line, e.source.text) for e in decision.operands][0] == (3, "Payment Amount: EUR 100,00")
    assert decision.operands[-1].reference == "INV-002"
    assert check(doc, aliases=False).state == CheckState.NEEDS_REVIEW


def test_malformed_or_conflicting_total_goes_to_review():
    malformed = check(advice(amount="EUR 1,00.0"))
    assert malformed.state == CheckState.NEEDS_REVIEW
    assert malformed.operands[0].amount is None
    doc = advice(amount="EUR 100,00\nAmount: EUR 102,00")
    decision = check(doc)
    assert decision.state == CheckState.NEEDS_REVIEW
    assert [e.amount for e in decision.operands[:2]] == ["100.00", "102.00"]


def test_partial_allocation_with_explicit_remainder_can_pass():
    rows = "- Reference INV-001 | Allocated Amount EUR\n  80,00 | Status Partial\nUnallocated Amount: EUR 20,00"
    result = check(advice(rows=rows))
    assert result.state == CheckState.PASS and result.unallocated == "20.00"
    assert result.operands[-1].source.end_line == result.operands[-1].source.start_line + 1


def test_unknown_row_is_not_dropped_before_comparing_sum():
    result = check(advice(rows="- Reference INV-001 | Allocated Amount EUR 100,00\n"
                               "- Reference INV-002 | Alocated Amount EUR 42,00"))
    assert result.state == CheckState.NEEDS_REVIEW
    assert "allocation_row_unreadable" in result.issues[0]


def test_grouped_integer_uses_thousands_and_not_three_fraction_digits():
    result = check(advice(title="Payment\tAmount", amount="EUR 2.000",
                          rows="- Reference INV-001 | Allocated Amount: EUR 2.000,00"))
    assert result.state == CheckState.PASS
    assert result.payment == "2000" and result.allocated == "2000.00"


def test_agent_trace_keeps_held_advice_out_of_model_posting():
    client = ScriptedClient([])
    record = Ns(documents=[advice(amount="EUR 1O0,00")], allowed_accounts=["Cash", "Accounts Receivable"],
                metadata={}, period_start="2026-01-01", period_end="2026-01-31")
    result = run_indexed_decompose_payment_evidence(client, record, "", AgentConfig())
    assert not client.calls
    assert not result.guarded.submission["entries"]
    assert result.audit["payment_allocation"][0]["state"] == CheckState.NEEDS_REVIEW
