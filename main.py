"""Namibia Books — FastAPI application."""
from __future__ import annotations

import json
import uuid
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import accounting
from .database import DATA_DIR, get_connection, init_db
from .documents.extractor import extract_document, have_api_key
from .tax import engine as tax

app = FastAPI(title="Namibia Books", description="Namibian bookkeeping & tax")

UPLOAD_DIR = DATA_DIR / "uploads"
STATIC_DIR = Path(__file__).parent / "static"


@app.on_event("startup")
def startup() -> None:
    init_db()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Accounts & journal
# ---------------------------------------------------------------------------

class JournalLineIn(BaseModel):
    account_id: int
    debit: float = 0
    credit: float = 0


class JournalEntryIn(BaseModel):
    date: str
    description: str
    reference: Optional[str] = None
    lines: list[JournalLineIn]


class AccountIn(BaseModel):
    code: str
    name: str
    type: str
    vat_treatment: str = "none"


@app.get("/api/accounts")
def list_accounts():
    conn = get_connection()
    try:
        return accounting.account_balances(conn)
    finally:
        conn.close()


@app.post("/api/accounts")
def create_account(acc: AccountIn):
    if acc.type not in ("asset", "liability", "equity", "income", "expense"):
        raise HTTPException(400, "Invalid account type")
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO accounts (code, name, type, vat_treatment) VALUES (?,?,?,?)",
            (acc.code, acc.name, acc.type, acc.vat_treatment))
        conn.commit()
        return {"id": cur.lastrowid}
    except Exception as e:
        raise HTTPException(400, f"Could not create account: {e}")
    finally:
        conn.close()


@app.post("/api/journal")
def create_journal_entry(entry: JournalEntryIn):
    conn = get_connection()
    try:
        entry_id = accounting.post_journal_entry(
            conn, entry.date, entry.description,
            [l.model_dump() for l in entry.lines], entry.reference)
        return {"id": entry_id}
    except accounting.UnbalancedEntryError as e:
        raise HTTPException(400, str(e))
    finally:
        conn.close()


@app.get("/api/journal")
def list_journal(account_id: Optional[int] = None, limit: int = 200):
    conn = get_connection()
    try:
        return accounting.general_ledger(conn, account_id, limit)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@app.get("/api/reports/trial-balance")
def report_trial_balance(as_of: Optional[str] = None):
    conn = get_connection()
    try:
        return accounting.trial_balance(conn, as_of)
    finally:
        conn.close()


@app.get("/api/reports/income-statement")
def report_income_statement(date_from: str, date_to: str):
    conn = get_connection()
    try:
        return accounting.income_statement(conn, date_from, date_to)
    finally:
        conn.close()


@app.get("/api/reports/balance-sheet")
def report_balance_sheet(as_of: Optional[str] = None):
    conn = get_connection()
    try:
        return accounting.balance_sheet(conn, as_of)
    finally:
        conn.close()


@app.get("/api/reports/vat-return")
def report_vat_return(date_from: str, date_to: str):
    conn = get_connection()
    try:
        return accounting.vat_return(conn, date_from, date_to)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Documents (drag & drop)
# ---------------------------------------------------------------------------

@app.post("/api/documents")
async def upload_document(file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are supported.")
    stored_name = f"{uuid.uuid4().hex}.pdf"
    stored_path = UPLOAD_DIR / stored_name
    content = await file.read()
    if len(content) > 32 * 1024 * 1024:
        raise HTTPException(400, "PDF is larger than 32 MB.")
    stored_path.write_bytes(content)

    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO documents (filename, stored_path, status) VALUES (?,?, 'pending')",
            (file.filename, str(stored_path)))
        doc_id = cur.lastrowid
        conn.commit()

        try:
            extracted, method = extract_document(str(stored_path), file.filename)
            conn.execute(
                "UPDATE documents SET status='needs_review', doc_type=?, "
                "extraction_method=?, extracted_json=? WHERE id=?",
                (extracted.doc_type, method, extracted.model_dump_json(), doc_id))
            conn.commit()
            return {"id": doc_id, "status": "needs_review", "method": method,
                    "extracted": json.loads(extracted.model_dump_json())}
        except Exception as e:
            conn.execute("UPDATE documents SET status='failed', error=? WHERE id=?",
                         (str(e), doc_id))
            conn.commit()
            return {"id": doc_id, "status": "failed", "error": str(e)}
    finally:
        conn.close()


@app.get("/api/documents")
def list_documents():
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, filename, status, doc_type, extraction_method, extracted_json, "
            "error, uploaded_at FROM documents ORDER BY id DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["extracted"] = json.loads(d.pop("extracted_json")) if d["extracted_json"] else None
            d.pop("extracted_json", None)
            out.append(d)
        return out
    finally:
        conn.close()


class PostTransactionIn(BaseModel):
    date: str
    description: str
    amount: float                       # gross amount as on the document
    direction: str                      # money_in | money_out
    counter_account_id: int             # income or expense account
    bank_account_id: int                # bank/cash (or AR/AP) account
    vat_included: bool = False


class PostDocumentIn(BaseModel):
    transactions: list[PostTransactionIn]


@app.post("/api/documents/{doc_id}/post")
def post_document(doc_id: int, body: PostDocumentIn):
    """Post reviewed transactions from a document into the ledger with VAT split."""
    conn = get_connection()
    try:
        doc = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        if not doc:
            raise HTTPException(404, "Document not found")

        vat_in = conn.execute(
            "SELECT id FROM accounts WHERE vat_treatment='input' LIMIT 1").fetchone()
        vat_out = conn.execute(
            "SELECT id FROM accounts WHERE vat_treatment='output' LIMIT 1").fetchone()

        entry_ids = []
        for t in body.transactions:
            if t.amount <= 0:
                raise HTTPException(400, "Amounts must be positive")
            net, vat_amt = t.amount, 0.0
            if t.vat_included:
                split = tax.vat_from_inclusive(t.amount)
                net, vat_amt = split["net"], split["vat"]

            lines = []
            if t.direction == "money_out":
                lines.append({"account_id": t.counter_account_id, "debit": net, "credit": 0})
                if vat_amt > 0 and vat_in:
                    lines.append({"account_id": vat_in["id"], "debit": vat_amt, "credit": 0})
                lines.append({"account_id": t.bank_account_id, "debit": 0, "credit": t.amount})
            elif t.direction == "money_in":
                lines.append({"account_id": t.bank_account_id, "debit": t.amount, "credit": 0})
                if vat_amt > 0 and vat_out:
                    lines.append({"account_id": vat_out["id"], "debit": 0, "credit": vat_amt})
                lines.append({"account_id": t.counter_account_id, "debit": 0, "credit": net})
            else:
                raise HTTPException(400, f"Invalid direction: {t.direction}")

            entry_ids.append(accounting.post_journal_entry(
                conn, t.date, t.description, lines,
                reference=f"DOC-{doc_id}", source_document_id=doc_id))

        conn.execute("UPDATE documents SET status='posted' WHERE id=?", (doc_id,))
        conn.commit()
        return {"posted_entries": entry_ids}
    except accounting.UnbalancedEntryError as e:
        raise HTTPException(400, str(e))
    finally:
        conn.close()


@app.get("/api/documents/{doc_id}/file")
def get_document_file(doc_id: int):
    conn = get_connection()
    try:
        doc = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    finally:
        conn.close()
    if not doc:
        raise HTTPException(404, "Document not found")
    return FileResponse(doc["stored_path"], media_type="application/pdf",
                        filename=doc["filename"])


# ---------------------------------------------------------------------------
# Tax calculators
# ---------------------------------------------------------------------------

class PayeRequest(BaseModel):
    annual_gross_salary: float
    pension_contributions: float = 0
    retirement_annuity: float = 0
    education_policy_premiums: float = 0
    housing_allowance_annual: float = 0
    employer_has_approved_housing_scheme: bool = False
    company_car_cost: float = 0
    employee_pays_fuel: bool = False
    car_months: int = 12


@app.post("/api/tax/paye")
def calc_paye(req: PayeRequest):
    result = tax.calculate_paye(tax.PayeInput(**req.model_dump()))
    return result.__dict__


class SscRequest(BaseModel):
    basic_monthly_wage: float


@app.post("/api/tax/ssc")
def calc_ssc(req: SscRequest):
    return tax.calculate_ssc_monthly(req.basic_monthly_wage)


class VatCalcRequest(BaseModel):
    amount: float
    inclusive: bool = True


@app.post("/api/tax/vat")
def calc_vat(req: VatCalcRequest):
    return (tax.vat_from_inclusive(req.amount) if req.inclusive
            else tax.vat_from_exclusive(req.amount))


class CorporateTaxRequest(BaseModel):
    taxable_profit: Optional[float] = None
    year: int = date.today().year
    date_from: Optional[str] = None
    date_to: Optional[str] = None


@app.post("/api/tax/corporate")
def calc_corporate(req: CorporateTaxRequest):
    profit = req.taxable_profit
    if profit is None:
        if not (req.date_from and req.date_to):
            raise HTTPException(400, "Provide taxable_profit or a date range")
        conn = get_connection()
        try:
            stmt = accounting.income_statement(conn, req.date_from, req.date_to)
            profit = stmt["net_profit"]
        finally:
            conn.close()
    return tax.calculate_corporate_tax(profit, req.year)


@app.get("/api/tax/config")
def tax_config():
    return tax.CONFIG


# ---------------------------------------------------------------------------
# Employees & payroll
# ---------------------------------------------------------------------------

class EmployeeIn(BaseModel):
    name: str
    monthly_salary: float
    housing_allowance_monthly: float = 0
    approved_housing_scheme: bool = False
    pension_monthly: float = 0
    retirement_annuity_monthly: float = 0
    education_policy_monthly: float = 0
    company_car_cost: float = 0
    employee_pays_fuel: bool = False


@app.post("/api/employees")
def create_employee(emp: EmployeeIn):
    conn = get_connection()
    try:
        cur = conn.execute(
            """INSERT INTO employees (name, monthly_salary, housing_allowance_monthly,
               approved_housing_scheme, pension_monthly, retirement_annuity_monthly,
               education_policy_monthly, company_car_cost, employee_pays_fuel)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (emp.name, emp.monthly_salary, emp.housing_allowance_monthly,
             int(emp.approved_housing_scheme), emp.pension_monthly,
             emp.retirement_annuity_monthly, emp.education_policy_monthly,
             emp.company_car_cost, int(emp.employee_pays_fuel)))
        conn.commit()
        return {"id": cur.lastrowid}
    finally:
        conn.close()


@app.get("/api/employees")
def list_employees():
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM employees WHERE active=1 ORDER BY name").fetchall()
        out = []
        for r in rows:
            emp = dict(r)
            paye = tax.calculate_paye(tax.PayeInput(
                annual_gross_salary=emp["monthly_salary"] * 12,
                pension_contributions=emp["pension_monthly"] * 12,
                retirement_annuity=emp["retirement_annuity_monthly"] * 12,
                education_policy_premiums=emp["education_policy_monthly"] * 12,
                housing_allowance_annual=emp["housing_allowance_monthly"] * 12,
                employer_has_approved_housing_scheme=bool(emp["approved_housing_scheme"]),
                company_car_cost=emp["company_car_cost"],
                employee_pays_fuel=bool(emp["employee_pays_fuel"]),
            ))
            ssc = tax.calculate_ssc_monthly(emp["monthly_salary"])
            emp["monthly_paye"] = paye.monthly_paye
            emp["annual_tax"] = paye.annual_tax
            emp["ssc_employee_monthly"] = ssc["employee"]
            emp["net_monthly_pay"] = round(
                emp["monthly_salary"] + emp["housing_allowance_monthly"]
                - paye.monthly_paye - ssc["employee"]
                - emp["pension_monthly"] - emp["retirement_annuity_monthly"]
                - emp["education_policy_monthly"], 2)
            out.append(emp)
        return out
    finally:
        conn.close()


@app.delete("/api/employees/{emp_id}")
def deactivate_employee(emp_id: int):
    conn = get_connection()
    try:
        conn.execute("UPDATE employees SET active=0 WHERE id=?", (emp_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Status + static frontend
# ---------------------------------------------------------------------------

@app.get("/api/status")
def status():
    return {
        "app": "Namibia Books",
        "ai_extraction_enabled": have_api_key(),
        "note": (None if have_api_key() else
                 "Set ANTHROPIC_API_KEY to enable OCR of scanned/handwritten PDFs."),
    }


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
