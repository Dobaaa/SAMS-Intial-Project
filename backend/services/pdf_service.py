from __future__ import annotations

from datetime import UTC, datetime
from html import escape as html_escape
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from weasyprint import CSS, HTML

from models.agreement import Agreement, AgreementStatusEnum, AgreementFieldValue, AppendixConfig
from models.ai_review import PDFOutput, PDFTypeEnum
from models.master import MasterField
from models.user import User

BASE_DIR = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = BASE_DIR / "backend" / "templates"
UPLOADS_DIR = BASE_DIR / "uploads" / "agreements"

jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)


def _format_money(value: object) -> str:
    """Render a numeric value with thousand separators (and 2-dp decimals).

    Free-form text (e.g. ``60 days PDC``) is returned verbatim so this filter
    is safe to chain everywhere in the templates. The filter NEVER raises;
    unparseable input round-trips as-is.
    """
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    cleaned = text.replace(",", "").replace(" ", "")
    try:
        n = float(cleaned)
    except ValueError:
        return text
    if n.is_integer():
        return f"{int(n):,}"
    return f"{n:,.2f}"


def _ordinal_suffix(day: int) -> str:
    # 1st 2nd 3rd 4th ... 11th 12th 13th 14th ... 21st 22nd 23rd 24th ...
    if 10 <= (day % 100) <= 20:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")


def _format_longdate(value: object) -> str:
    """Render a date as ``05th May 2026`` (Rev 01 item 1).

    Zero-padded day + ordinal suffix + full month name + 4-digit year.
    Accepts ``datetime``, ``date``, or an ISO-8601 string; returns "" for
    None/empty. Unparseable input round-trips verbatim so the filter is
    safe to chain in any template.
    """
    if value is None:
        return ""
    d = None
    if isinstance(value, datetime):
        d = value
    elif hasattr(value, "strftime") and not isinstance(value, str):
        d = value
    else:
        text = str(value).strip()
        if not text:
            return ""
        try:
            d = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
    return f"{d.day:02d}{_ordinal_suffix(d.day)} {d.strftime('%B')} {d.year}"


jinja_env.filters["money"] = _format_money
jinja_env.filters["longdate"] = _format_longdate


# Legacy phrasings from the first batch of client master templates, before the
# {{FIELD_ID}} convention. Keep mapping up-to-date as long as any master
# template in the DB still uses these strings; delete once migrated.
LEGACY_TOKEN_MAP: dict[str, str] = {
    "[Insert Name]": "F02",
    "[Insert PO]": "F03",
    "[TL Nr.]": "F04",
    "[Insert Employer Name]": "F05",
    "[Insert Project Name / Details]": "F06",
    "[Insert Project Location]": "F07",
    "[Insert Amount]": "F08",
    "(……Insert…..) Scope to be detailed here": "C01",
    "(……Insert…..) To Insert the Quantities Type": "C02",
    "(……Insert…..) UAE Dirhams": "C03",
}


def _render_master_with_values(
    content_html: str,
    values: dict[str, str],
    master_fields: dict[str, MasterField],
) -> str:
    """Replace placeholders in master-template HTML with entered values.

    Two substitution passes, in order:

    1. **Generic token pass** — for every field in the master_fields
       catalog, replace ``{{FIELD_ID}}`` (e.g. ``{{F02}}``, ``{{C03}}``,
       or any future ``{{X42}}`` Admin adds) with the agreement's entered
       value, HTML-escaped. This is the authoritative, schema-driven
       mechanism: new admin-added fields render automatically with no
       code change.

    2. **Legacy phrase bridge** — replaces known hardcoded phrases from
       the initial client documents (``[Insert Name]`` etc.) with the
       same HTML-escaped values, driven by ``LEGACY_TOKEN_MAP``. This is
       a migration aid; once all master templates have been re-authored
       to use ``{{FIELD_ID}}`` tokens, this block can be removed.

    No sequential "pop the next value" fallback: that corrupted output
    silently when the legal text reordered. Missing tokens are left
    visible in the rendered PDF so Admin knows to fix the template.
    """
    rendered = content_html

    def _display_value(fid: str) -> str:
        raw = values.get(fid, "") or ""
        mf = master_fields.get(fid)
        if mf is not None and mf.input_type.value == "number":
            return _format_money(raw)
        return raw

    for field_id in master_fields:
        token = f"{{{{{field_id}}}}}"  # literal: {{F02}}
        if token in rendered:
            rendered = rendered.replace(token, html_escape(_display_value(field_id)))

    for phrase, field_id in LEGACY_TOKEN_MAP.items():
        if phrase in rendered:
            rendered = rendered.replace(phrase, html_escape(_display_value(field_id)))

    return rendered


def _status_watermark(status: AgreementStatusEnum) -> str:
    """Return the watermark text to overlay on every PDF page.

    Empty string means "no watermark" — once an agreement is fully executed
    (status = completed) the PDF is the final document and no overlay should
    bleed through. The Jinja shells skip rendering the .watermark div when
    this is empty, so the regenerated post-signature PDF is fully clean.
    """
    if status == AgreementStatusEnum.completed:
        return ""
    if status in (AgreementStatusEnum.under_subcontractor_signature, AgreementStatusEnum.under_gm_signature):
        return "FINAL"
    return "DRAFT"


async def _load_agreement_bundle(db: AsyncSession, agreement_id: str) -> Agreement | None:
    query = (
        select(Agreement)
        .where(Agreement.id == agreement_id)
        .options(
            selectinload(Agreement.project),
            selectinload(Agreement.subcontractor),
            selectinload(Agreement.field_values),
            selectinload(Agreement.appendix_rows),
        )
    )
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def _load_master_fields(db: AsyncSession) -> dict[str, MasterField]:
    result = await db.execute(select(MasterField))
    rows = result.scalars().all()
    return {row.field_id: row for row in rows}


def _collect_field_values(field_values: list[AgreementFieldValue]) -> dict[str, str]:
    return {item.field_id: item.entered_value or "" for item in field_values}


def _build_value_map(agreement: Agreement) -> dict[str, str]:
    """Field values for a render, plus the synthetic/derived tokens every
    render needs: {{REFERENCE}} and percentage amounts. Shared by
    generate_agreement_pdf and the with_changes preview endpoint so both
    stay consistent.
    """
    value_map = _collect_field_values(agreement.field_values)
    # Synthetic token: every page's running header carries {{REFERENCE}}
    # so the rendered PDF stamps the live agreement reference (e.g.
    # SAG-2026-319-001) in place of the original "BGCC P-XXX / SCA#-ZZZ"
    # placeholder.
    if agreement.reference_number:
        value_map["REFERENCE"] = agreement.reference_number
    # Synthetic token: the Comms Address appendix block's Subcontractor
    # section (req 4, 2026-08-26 client feedback) — sourced from the
    # Subcontractor record captured at Step 1, not a manually-entered field,
    # so it can't go stale relative to whatever the admin typed into A06.
    # Admin(3) item 4: blank -> dotted fill-in line, matching the master's
    # Position Title / Facsimile Number rows.
    # Cover page "Scope Title" ({{F09}}) has no input on live templates;
    # fall back to the first line of the scope the admin entered (C01).
    if not value_map.get("F09", "").strip():
        value_map["F09"] = next((ln.strip() for ln in value_map.get("C01", "").splitlines() if ln.strip()), "")
    sub = agreement.subcontractor
    value_map["SUBCONTRACTOR_CONTACT_PERSON"] = (sub and sub.contact_person) or "……………………………"
    value_map["SUBCONTRACTOR_EMAIL"] = (sub and sub.email) or "……………………………"
    _inject_percentage_amounts(value_map)
    return value_map


def _percentage_of(percentage: str | None, base: str | None) -> str:
    """Compute ``base * (percentage / 100)`` as a raw numeric string.

    Returns ``""`` if either input is missing or not numeric. Caller
    (the docx pipeline) takes care of money formatting via MONEY_FIELDS,
    so we just emit a plain number like ``"850000.00"``.
    """
    if not percentage or not base:
        return ""
    try:
        p = float(str(percentage).replace("%", "").replace(",", "").strip())
        b = float(str(base).replace(",", "").strip())
    except (TypeError, ValueError):
        return ""
    return f"{b * p / 100.0:.2f}"


def _inject_percentage_amounts(value_map: dict[str, str]) -> None:
    """Insert synthetic tokens derived from percentage × F08 into value_map.

    Tokens injected:
    * ``A10_AMOUNT`` — Performance Security AED amount (A10% × F08)
    * ``A21_AMOUNT`` — Maximum LDs AED amount (A21% × F08)
    * ``C03_DISPLAY`` — Advance Payment display: "AED X as Y% of the
      Subcontract Price", assembled from C03 (amount) + C03_PCT (percentage).

    Empty/non-numeric inputs collapse to ``""`` — same as a missing token.
    """
    from services.docx_pdf_service import _format_money as _fmt

    f08 = value_map.get("F08", "")
    value_map["A10_AMOUNT"] = _percentage_of(value_map.get("A10"), f08)
    value_map["A21_AMOUNT"] = _percentage_of(value_map.get("A21"), f08)

    # A21_DISPLAY: "AED X per day and limited to 10% of Subcontract Value"
    # C11 holds the daily rate (AED/day); the 10% cap is fixed per the
    # body clause text (para 500).
    c11 = value_map.get("C11", "").strip()
    rate_str = _fmt(c11) if c11 else ""
    if rate_str:
        value_map["A21_DISPLAY"] = f"AED {rate_str} per day and limited to 10% of Subcontract Value"
    else:
        value_map["A21_DISPLAY"] = ""

    c03 = value_map.get("C03", "").strip()
    c03_pct = value_map.get("C03_PCT", "").strip()
    amt_str = _fmt(c03) if c03 else ""
    if amt_str and c03_pct:
        value_map["C03_DISPLAY"] = f"AED {amt_str} as {c03_pct}% of the Subcontract Price"
    elif amt_str:
        value_map["C03_DISPLAY"] = f"AED {amt_str}"
    elif c03_pct:
        value_map["C03_DISPLAY"] = f"{c03_pct}% of the Subcontract Price"
    else:
        value_map["C03_DISPLAY"] = ""


def _appendix_rows(
    appendix_config: list[AppendixConfig],
    field_values: dict[str, str],
    master_fields: dict[str, MasterField],
) -> list[dict[str, str]]:
    visible = [row for row in appendix_config if row.show_in_appendix]
    visible.sort(key=lambda x: x.sort_order)
    rows: list[dict[str, str]] = []
    for row in visible:
        mf = master_fields.get(row.field_id)
        if not mf:
            continue
        info = field_values.get(row.field_id, "")
        if row.admin_extra_note:
            info = f"{info}\n{row.admin_extra_note}" if info else row.admin_extra_note
        rows.append(
            {
                "item_description": mf.appendix_row_label or mf.field_label,
                "clause_no": mf.appendix_clause_ref or mf.clause_number,
                "information": info,
            }
        )
    return rows


def _appendix_overrides(
    appendix_config: list[AppendixConfig],
) -> tuple[dict[str, bool], dict[str, str]]:
    visible: dict[str, bool] = {}
    notes: dict[str, str] = {}
    for row in appendix_config:
        visible[row.field_id] = row.show_in_appendix
        if row.admin_extra_note:
            notes[row.field_id] = row.admin_extra_note
    return visible, notes


async def generate_agreement_pdf(
    db: AsyncSession,
    agreement_id: str,
    generated_by: User | None,
    *,
    allow_regenerate_completed: bool = False,
) -> PDFOutput:
    """Render the SCA PDF via the docx-based pipeline.

    Up to 2026-05-17 this function rendered a WeasyPrint+HTML/CSS PDF. We
    switched to a docx-based pipeline (services.docx_pdf_service) because
    the HTML/CSS approach could only get ~95% visual match to the BGCC
    source — Word/LibreOffice produce different pagination, list markers,
    indentation, and table spacing than WeasyPrint does. Using the source
    docx directly + LibreOffice render gives a near-replica.

    The MasterTemplate rows are still used as the version pointer so each
    agreement is permanently tied to the docx file that was active when it
    was created (the actual docx bytes live in backend/masters/).

    render_agreement_docx_to_pdf always reads the single live
    backend/masters/sca_master_v1.docx — there's no per-agreement snapshot.
    So regenerating a *completed* agreement's PDF after a later master-docx
    edit would silently rewrite the legal text it was actually signed under.
    `allow_regenerate_completed` exists for exactly one legitimate case:
    resolution_service.record_subcontractor_response regenerates once,
    immediately after flipping is_executed=True, to strip the watermark on
    the newly-final PDF. Every other caller must NOT pass it.
    """
    from models.agreement import AgreementClauseRevision, ClauseRevisionStatus
    from services.docx_pdf_service import render_agreement_docx_to_pdf

    agreement = await _load_agreement_bundle(db, agreement_id)
    if not agreement:
        raise ValueError("Agreement not found")

    if agreement.is_executed and not allow_regenerate_completed:
        raise ValueError(
            "Cannot regenerate the PDF for a completed agreement — its executed PDF is final."
        )

    value_map = _build_value_map(agreement)

    # Phase 4 v2.0 — fold accepted clause revisions into the render. Pending
    # revisions are NOT applied here; they render as Word track-changes in
    # v2.2 (and only when the caller asks for the with_changes variant).
    rev_res = await db.execute(
        select(AgreementClauseRevision).where(
            AgreementClauseRevision.agreement_id == agreement.id,
            AgreementClauseRevision.status == ClauseRevisionStatus.accepted.value,
        )
    )
    accepted = [(r.clause_hash, r.modified_text) for r in rev_res.scalars().all()]

    agreement_dir = UPLOADS_DIR / agreement.reference_number
    agreement_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    pdf_path = agreement_dir / f"draft_{timestamp}.pdf"

    # Render into the same dir as the final PDF so cleanup is one rmdir.
    work_dir = agreement_dir / f"_render_{timestamp}"
    try:
        pdf_bytes = render_agreement_docx_to_pdf(
            value_map, work_dir, accepted_revisions=accepted
        )
    finally:
        # Best-effort cleanup of the intermediate docx + LibreOffice work files.
        if work_dir.exists():
            import shutil
            shutil.rmtree(work_dir, ignore_errors=True)

    pdf_path.write_bytes(pdf_bytes)

    output = PDFOutput(
        agreement_id=agreement.id,
        pdf_type=PDFTypeEnum.draft,
        file_path=str(pdf_path),
        generated_by=generated_by.id if generated_by else None,
        watermark_type=_status_watermark(agreement.current_status),
    )
    db.add(output)
    await db.commit()
    await db.refresh(output)
    return output
