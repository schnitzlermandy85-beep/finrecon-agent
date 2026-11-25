"""单据语义规则的针对性测试：工资拆分、凭证链、COGS 结转。

规则都在真实单据字段（Gross Pay / Employer Tax / Batch ID / Transfer Value）上做，
测试同时覆盖自包含 fixture 与真实题包回归。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from finrecon.rules import apply_conventions, chain_context, enrich, payroll_entries

REPO_ROOT = Path(__file__).resolve().parents[1]
RECORDS = REPO_ROOT.parent / "finbalance" / "data" / "coverage" / "records.jsonl"


def doc(doc_id: str, doc_type: str, text: str) -> SimpleNamespace:
    return SimpleNamespace(doc_id=doc_id, doc_type=doc_type, title=doc_type, ocr_text=text)


def record(*documents: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(documents=list(documents))


PAYROLL = (
    "PAYROLL SUMMARY Payroll Summary Run Number: PAYRUN-0001 "
    "Gross Pay: GBP 13,942.24 Employer Tax: 1,283.23 Cash Outflow: GBP 15,225.47"
)


def test_payroll_is_split_into_salary_and_payroll_tax():
    entries = payroll_entries(record(doc("D011", "payroll_summary", PAYROLL)))
    assert len(entries) == 2
    amounts = {entry["debit_account"]: entry["amount"] for entry in entries}
    assert amounts["Salaries Expense"] == pytest.approx(13942.24)
    assert amounts["Payroll Tax Expense"] == pytest.approx(1283.23)
    assert all(entry["credit_account"] == "Cash" for entry in entries)


def test_cost_entries_link_to_batch_and_purchase():
    packet = record(
        doc("D002", "supplier_invoice", "Invoice Number: BILL-0001 Total: GBP 10,981.21"),
        doc("D003", "material_requisition_slip", "Batch ID: BATCH-0001 Issue Value: GBP 7,020.40"),
        doc("D004", "production_batch_sheet", "Batch ID: BATCH-0001"),
    )
    entries = enrich(
        packet,
        [
            {
                "doc_refs": ["D003"],
                "debit_account": "Work In Process",
                "credit_account": "Raw Materials Inventory",
                "amount": 7020.40,
            }
        ],
    )
    refs = set(entries[0]["doc_refs"])
    assert refs == {"D003", "D004", "D002"}


def test_customer_invoice_links_transfer_and_adds_cogs():
    packet = record(
        doc("D007", "finished_goods_transfer_note", "Transfer Value: GBP 27,164.44"),
        doc("D008", "customer_invoice", "Invoice Number: INV-0001 Total: GBP 33,936.55"),
    )
    entries = enrich(
        packet,
        [
            {
                "doc_refs": ["D008"],
                "debit_account": "Accounts Receivable",
                "credit_account": "Sales Revenue",
                "amount": 33936.55,
            }
        ],
    )
    sale = next(entry for entry in entries if entry["debit_account"] == "Accounts Receivable")
    assert set(sale["doc_refs"]) == {"D008", "D007"}
    cogs = [entry for entry in entries if entry["debit_account"] == "Cost of Goods Sold"]
    assert len(cogs) == 1
    assert cogs[0]["amount"] == pytest.approx(27164.44)
    assert set(cogs[0]["doc_refs"]) == {"D008", "D007"}


def test_payment_advice_links_settled_invoice():
    packet = record(
        doc("D002", "supplier_invoice", "Invoice Number: BILL-0001 Total: GBP 10,981.21"),
        doc(
            "D010",
            "payment_advice",
            "Payment Details Amount: GBP 10,981.21 Reference: BILL-0001 Payment For: Supplier settlement",
        ),
    )
    entries = enrich(
        packet,
        [
            {
                "doc_refs": ["D010"],
                "debit_account": "Accounts Payable",
                "credit_account": "Cash",
                "amount": 10981.21,
            }
        ],
    )
    assert set(entries[0]["doc_refs"]) == {"D010", "D002"}


def test_chain_context_collects_batch_and_invoice_index():
    packet = record(
        doc("D002", "supplier_invoice", "Invoice Number: BILL-0001"),
        doc("D004", "production_batch_sheet", "Batch ID: BATCH-0001"),
        doc("D007", "finished_goods_transfer_note", "Transfer Value: GBP 1,000.00"),
    )
    context = chain_context(packet)
    assert context.batch_doc == "D004"
    assert context.purchase_doc == "D002"
    assert context.fg_transfer_doc == "D007"
    assert context.fg_transfer_amount == pytest.approx(1000.0)
    assert context.invoice_by_number == {"BILL-0001": "D002"}


def test_conventions_fix_payment_direction():
    packet = record(
        doc(
            "D010",
            "payment_advice",
            "Payment Details Reference: BILL-0001 Payment For: Supplier settlement",
        )
    )
    entries, notes = apply_conventions(
        packet,
        [
            {
                "doc_refs": ["D010"],
                "debit_account": "Cash",
                "credit_account": "Accounts Payable",
                "amount": 10981.21,
            }
        ],
    )
    assert entries[0]["debit_account"] == "Accounts Payable"
    assert entries[0]["credit_account"] == "Cash"
    assert notes


def test_conventions_align_purchase_inventory_account():
    packet = record(
        doc("D002", "supplier_invoice", "Invoice Number: BILL-0001"),
        doc("D003", "material_requisition_slip", "Batch ID: BATCH-0001"),
    )
    entries, notes = apply_conventions(
        packet,
        [
            {
                "doc_refs": ["D003"],
                "debit_account": "Work In Process",
                "credit_account": "Raw Materials Inventory",
                "amount": 7020.40,
            },
            {
                "doc_refs": ["D002"],
                "debit_account": "Finished Goods Inventory",
                "credit_account": "Accounts Payable",
                "amount": 9151.01,
            },
        ],
    )
    purchase = entries[1]
    assert purchase["debit_account"] == "Raw Materials Inventory"
    assert notes


@pytest.mark.skipif(not RECORDS.exists(), reason="需要 ../finbalance 题包数据")
def test_real_packet_a_rules_produce_expected_shape():
    pytest.importorskip("finbalance")
    from finbalance.benchmark.dataset import load_records

    records = {record.record_id: record for record in load_records(RECORDS)}
    packet = records["COV_MAN_M3_0092"]

    payroll = payroll_entries(packet)
    assert sorted(entry["amount"] for entry in payroll) == pytest.approx([1283.23, 13942.24])

    entries = enrich(
        packet,
        payroll
        + [
            {
                "doc_refs": ["D003"],
                "debit_account": "Work In Process",
                "credit_account": "Raw Materials Inventory",
                "amount": 7020.40,
            }
        ],
    )
    material = next(entry for entry in entries if entry["doc_refs"][0] == "D003")
    assert set(material["doc_refs"]) == {"D003", "D004", "D002"}

    cogs = [entry for entry in entries if entry["debit_account"] == "Cost of Goods Sold"]
    assert len(cogs) == 1 and cogs[0]["amount"] == pytest.approx(27164.44)
