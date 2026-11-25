"""单据语义规则：补上小模型必然漏掉的"机械关联"。

这些规则不是针对某个题包的补丁，而是通用会计约定在 FinBalance 单据结构上的落地：

1. **工资拆分**：``Gross Pay`` 与 ``Employer Tax`` 分别贷记现金，不能合成一笔；
2. **凭证链**：成本类分录要关联当期生产批次；销售要关联完工转出单；付款要关联被结算的单据；
3. **销售成本结转**：客户发票除收入/税金外，还要按完工转出金额结转 COGS。

全部是纯函数，输入 DocumentRecord，输出补充后的分录列表；每条补充都能在单据字段里找到依据。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from finrecon.checks import money_after, to_float

COST_DOC_TYPES = frozenset(
    {"material_requisition_slip", "direct_labor_record", "overhead_accrual_memo"}
)
BATCH_LINK_TYPES = COST_DOC_TYPES | {"finished_goods_transfer_note"}
REFERENCE_PATTERN = re.compile(r"(?:Invoice|Bill)\s+Number:\s*(\S+)", re.IGNORECASE)
PAYMENT_REFERENCE = re.compile(r"Reference:\s*(\S+)", re.IGNORECASE)


@dataclass
class ChainContext:
    batch_doc: str | None = None
    purchase_doc: str | None = None
    fg_transfer_doc: str | None = None
    fg_transfer_amount: float | None = None
    invoice_by_number: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if self.invoice_by_number is None:
            self.invoice_by_number = {}


def _flat(document: Any) -> str:
    return " ".join((document.ocr_text or "").split())


def doc_types(record: Any) -> dict[str, str]:
    return {document.doc_id: document.doc_type for document in record.documents}


def chain_context(record: Any) -> ChainContext:
    context = ChainContext()
    for document in record.documents:
        text = _flat(document)
        if document.doc_type == "production_batch_sheet" and context.batch_doc is None:
            context.batch_doc = document.doc_id
        if document.doc_type in {"vendor_invoice", "supplier_invoice"} and context.purchase_doc is None:
            context.purchase_doc = document.doc_id
        if document.doc_type == "finished_goods_transfer_note" and context.fg_transfer_doc is None:
            context.fg_transfer_doc = document.doc_id
            context.fg_transfer_amount = money_after(text, "Transfer Value:")
        if document.doc_type in {"vendor_invoice", "supplier_invoice", "customer_invoice"}:
            match = REFERENCE_PATTERN.search(text)
            if match:
                context.invoice_by_number[match.group(1).upper()] = document.doc_id
    return context


def payroll_entries(record: Any) -> list[dict[str, Any]]:
    """工资汇总：Gross Pay 与 Employer Tax 各出一笔，均贷记现金。"""
    entries: list[dict[str, Any]] = []
    for document in record.documents:
        if document.doc_type != "payroll_summary":
            continue
        text = _flat(document)
        gross = money_after(text, "Gross Pay:")
        employer_tax = money_after(text, "Employer Tax:")
        if gross is None:
            continue
        entries.append(
            {
                "doc_refs": [document.doc_id],
                "debit_account": "Salaries Expense",
                "credit_account": "Cash",
                "amount": round(gross, 2),
            }
        )
        if employer_tax:
            entries.append(
                {
                    "doc_refs": [document.doc_id],
                    "debit_account": "Payroll Tax Expense",
                    "credit_account": "Cash",
                    "amount": round(employer_tax, 2),
                }
            )
    return entries


def transfer_entries(record: Any) -> list[dict[str, Any]]:
    """完工转出：Transfer Value 从在产品转产成品。"""
    entries: list[dict[str, Any]] = []
    for document in record.documents:
        if document.doc_type != "finished_goods_transfer_note":
            continue
        amount = money_after(_flat(document), "Transfer Value:")
        if amount is None:
            continue
        entries.append(
            {
                "doc_refs": [document.doc_id],
                "debit_account": "Finished Goods Inventory",
                "credit_account": "Work In Process",
                "amount": round(amount, 2),
            }
        )
    return entries


def invoice_tax_entries(record: Any) -> list[dict[str, Any]]:
    """采购发票的进项税单独入账（小模型经常漏掉，且金额在单据上写得很清楚）。"""
    entries: list[dict[str, Any]] = []
    for document in record.documents:
        if document.doc_type not in {"vendor_invoice", "supplier_invoice"}:
            continue
        text = _flat(document)
        tax = money_after(text, "Tax Amount:")
        if not tax:
            continue
        entries.append(
            {
                "doc_refs": [document.doc_id],
                "debit_account": "Input Tax Receivable",
                "credit_account": "Accounts Payable",
                "amount": round(tax, 2),
            }
        )
    return entries


def deterministic_entries(record: Any) -> list[dict[str, Any]]:
    """所有能直接从单据字段算出、不需要模型的分录。"""
    return payroll_entries(record) + transfer_entries(record) + invoice_tax_entries(record)


def _payment_reference(text: str) -> str | None:
    match = PAYMENT_REFERENCE.search(text)
    return match.group(1).upper() if match else None


def enrich(record: Any, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """补充凭证链、补上 COGS 结转、去重。"""
    context = chain_context(record)
    types = doc_types(record)
    documents = {document.doc_id: _flat(document) for document in record.documents}

    enriched: list[dict[str, Any]] = []
    for entry in entries:
        refs = list(dict.fromkeys(entry.get("doc_refs") or []))
        source_types = {types.get(ref, "") for ref in refs}

        if source_types & BATCH_LINK_TYPES and context.batch_doc:
            refs.append(context.batch_doc)
        if "material_requisition_slip" in source_types and context.purchase_doc:
            refs.append(context.purchase_doc)
        if "customer_invoice" in source_types and context.fg_transfer_doc:
            refs.append(context.fg_transfer_doc)
        if "payment_advice" in source_types:
            for ref in list(refs):
                reference = _payment_reference(documents.get(ref, ""))
                settled = (context.invoice_by_number or {}).get(reference or "")
                if settled:
                    refs.append(settled)

        enriched.append({**entry, "doc_refs": list(dict.fromkeys(refs))})

    # 销售成本结转：客户发票 + 完工转出单 → 借 COGS / 贷 产成品
    has_cogs = any(entry["debit_account"] == "Cost of Goods Sold" for entry in enriched)
    customer_invoices = [d for d in record.documents if d.doc_type == "customer_invoice"]
    if (
        not has_cogs
        and context.fg_transfer_doc
        and context.fg_transfer_amount
        and customer_invoices
    ):
        enriched.append(
            {
                "doc_refs": [customer_invoices[0].doc_id, context.fg_transfer_doc],
                "debit_account": "Cost of Goods Sold",
                "credit_account": "Finished Goods Inventory",
                "amount": round(context.fg_transfer_amount, 2),
            }
        )

    deduped: dict[tuple[str, str, float], dict[str, Any]] = {}
    for entry in enriched:
        key = (entry["debit_account"], entry["credit_account"], round(float(entry["amount"]), 2))
        if key in deduped:
            merged_refs = list(dict.fromkeys(deduped[key]["doc_refs"] + entry["doc_refs"]))
            deduped[key]["doc_refs"] = merged_refs
        else:
            deduped[key] = dict(entry)
    return list(deduped.values())


def apply_conventions(
    record: Any, entries: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """按单据语义纠正两类高频科目错误，返回 (分录, 说明)。

    1. 付款通知方向：``Payment For: Supplier settlement`` 必须"借应付/贷现金"，
       ``Customer settlement`` 必须"借现金/贷应收"；方向反了就是错账。
    2. 采购借记的存货科目：应与领料单贷记的存货科目一致
       （采购原材料却记"产成品"会把成本链记歪）。
    """
    notes: list[str] = []
    types = doc_types(record)
    documents = {document.doc_id: _flat(document) for document in record.documents}

    for entry in entries:
        refs = entry.get("doc_refs") or []
        if not refs or types.get(refs[0]) != "payment_advice":
            continue
        text = documents.get(refs[0], "")
        if "Supplier settlement" in text and entry["debit_account"] == "Cash":
            entry["debit_account"], entry["credit_account"] = (
                entry["credit_account"],
                entry["debit_account"],
            )
            notes.append(f"付款方向纠正：{refs[0]} 供应商付款改为 借应付账款/贷现金")
        elif "Customer settlement" in text and entry["credit_account"] == "Cash":
            entry["debit_account"], entry["credit_account"] = (
                entry["credit_account"],
                entry["debit_account"],
            )
            notes.append(f"付款方向纠正：{refs[0]} 客户回款改为 借现金/贷应收账款")

    material_credit: str | None = None
    for entry in entries:
        refs = entry.get("doc_refs") or []
        if refs and types.get(refs[0]) == "material_requisition_slip":
            material_credit = entry["credit_account"]
            break
    if material_credit:
        for entry in entries:
            refs = entry.get("doc_refs") or []
            if (
                refs
                and types.get(refs[0]) in {"supplier_invoice", "vendor_invoice"}
                and entry["debit_account"] == "Finished Goods Inventory"
            ):
                entry["debit_account"] = material_credit
                notes.append(
                    f"采购科目纠正：{refs[0]} 借记科目改为领料单贷记的 {material_credit}"
                )
    return entries, notes


def amount_of(entry: dict[str, Any]) -> float:
    return to_float(str(entry.get("amount"))) or 0.0
