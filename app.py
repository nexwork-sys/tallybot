import os
import json
import base64
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import requests
import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

load_dotenv()

BASE_DIR = Path(__file__).parent
HISTORY_FILE = BASE_DIR / "pushed_invoices.json"
SAMPLE_BILL = BASE_DIR / "assets" / "sample_invoice.png"

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
TALLY_URL = os.getenv("TALLY_URL", "http://localhost:9000")
MONGODB_URI = os.getenv("MONGODB_URI", "")
MONGODB_DB = os.getenv("MONGODB_DB", "tallybot")


# ---------------------------------------------------------------------------
# 1. Structured output schema for Gemini Vision
# ---------------------------------------------------------------------------
class BillData(BaseModel):
    seller_name: str = Field(
        description="Name of the Seller / Supplier company issuing the invoice (usually at the top header), NOT the Buyer / M/S / Billed To party."
    )
    seller_gstin: str = Field(
        default="",
        description="GSTIN of the seller if visible, else empty string.",
    )
    invoice_number: str = Field(description="Unique Invoice or Bill Number.")
    invoice_date: str = Field(description="Invoice date as printed on the bill.")
    taxable_amount: float = Field(description="Total taxable value before GST.")
    cgst_amount: float = Field(description="Total CGST amount.")
    sgst_amount: float = Field(description="Total SGST amount.")
    total_amount: float = Field(description="Final Grand Total payable amount.")


# ---------------------------------------------------------------------------
# 2. Storage: MongoDB Atlas (if MONGODB_URI is set) with JSON-file fallback
# ---------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def get_collection():
    if not MONGODB_URI:
        return None
    try:
        from pymongo import MongoClient, ASCENDING

        client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=4000)
        client.admin.command("ping")
        col = client[MONGODB_DB]["pushed_invoices"]
        col.create_index(
            [("seller_key", ASCENDING), ("invoice_key", ASCENDING)], unique=True
        )
        return col
    except Exception:
        return None


def storage_label() -> str:
    if not MONGODB_URI:
        return "Local file"
    return "MongoDB Atlas" if get_collection() is not None else "Local file (Atlas unreachable)"


def _read_json() -> list:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def load_history() -> list:
    col = get_collection()
    if col is not None:
        try:
            return list(
                col.find({}, {"_id": 0, "seller_key": 0, "invoice_key": 0}).sort("pushed_at", -1)
            )
        except Exception:
            return []
    return list(reversed(_read_json()))


def save_to_history(seller: str, inv_no: str, amount: float, tally_date: str):
    entry = {
        "seller": seller.strip(),
        "invoice_number": inv_no.strip(),
        "amount": amount,
        "tally_date": tally_date,
        "pushed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    col = get_collection()
    if col is not None:
        try:
            col.insert_one(
                {
                    **entry,
                    "seller_key": seller.strip().lower(),
                    "invoice_key": inv_no.strip().lower(),
                }
            )
            return
        except Exception:
            pass
    history = _read_json()
    history.append(entry)
    HISTORY_FILE.write_text(json.dumps(history, indent=2), encoding="utf-8")


def is_duplicate_invoice(seller: str, inv_no: str) -> bool:
    col = get_collection()
    if col is not None:
        try:
            return (
                col.count_documents(
                    {
                        "seller_key": seller.strip().lower(),
                        "invoice_key": inv_no.strip().lower(),
                    },
                    limit=1,
                )
                > 0
            )
        except Exception:
            pass
    for entry in _read_json():
        if (
            entry["seller"].lower() == seller.strip().lower()
            and entry["invoice_number"].lower() == inv_no.strip().lower()
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# 3. TallyPrime XML + HTTP push
# ---------------------------------------------------------------------------
def check_tally_connection(url: str = TALLY_URL) -> bool:
    try:
        res = requests.get(url, timeout=2)
        return res.status_code == 200
    except Exception:
        return False


def build_ledger_xml(party: str) -> str:
    safe_party = escape(party.strip())
    return f"""<ENVELOPE>
  <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC><REPORTNAME>All Masters</REPORTNAME></REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <LEDGER NAME="{safe_party}" ACTION="Create">
            <NAME>{safe_party}</NAME>
            <PARENT>Sundry Creditors</PARENT>
            <ISBILLWISEON>Yes</ISBILLWISEON>
          </LEDGER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""


def build_voucher_xml(party, inv_no, tally_date, taxable, cgst, sgst, round_off, total) -> str:
    safe_party = escape(party.strip())
    safe_inv = escape(inv_no.strip())

    round_off_xml = ""
    if round(round_off, 2) != 0:
        is_debit = "Yes" if round_off > 0 else "No"
        amt = -abs(round_off) if round_off > 0 else abs(round_off)
        round_off_xml = f"""
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Round Off</LEDGERNAME>
              <ISDEEMEDPOSITIVE>{is_debit}</ISDEEMEDPOSITIVE>
              <AMOUNT>{amt:.2f}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>"""

    cgst_xml = (
        f"""
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Input CGST</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>{-abs(cgst):.2f}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>"""
        if cgst > 0
        else ""
    )

    sgst_xml = (
        f"""
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Input SGST</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>{-abs(sgst):.2f}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>"""
        if sgst > 0
        else ""
    )

    return f"""<ENVELOPE>
  <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC><REPORTNAME>Vouchers</REPORTNAME></REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER VCHTYPE="Purchase" ACTION="Create" OBJVIEW="Accounting Voucher View">
            <DATE>{tally_date}</DATE>
            <VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME>
            <REFERENCE>{safe_inv}</REFERENCE>
            <PARTYLEDGERNAME>{safe_party}</PARTYLEDGERNAME>
            <PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{safe_party}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
              <AMOUNT>{abs(total):.2f}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Purchase A/c</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>{-abs(taxable):.2f}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>{cgst_xml}{sgst_xml}{round_off_xml}
          </VOUCHER>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>"""


def push_to_tally(party, inv_no, tally_date, taxable, cgst, sgst, round_off, total) -> str:
    # Step A: auto-create Sundry Creditor ledger (Tally ignores it if it already exists)
    requests.post(TALLY_URL, data=build_ledger_xml(party).encode("utf-8"), timeout=5)
    # Step B: push balanced Purchase Voucher
    voucher_xml = build_voucher_xml(party, inv_no, tally_date, taxable, cgst, sgst, round_off, total)
    res = requests.post(TALLY_URL, data=voucher_xml.encode("utf-8"), timeout=5)
    return res.text


# ---------------------------------------------------------------------------
# 4. Look & feel
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Nexwork Tech | Invoice to TallyPrime",
    page_icon="🧾",
    layout="wide",
)

CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap');

:root{
  --ink:#1B2433; --mute:#6B7587; --line:#DDE2EA; --paper:#FFFFFF;
  --bg:#F4F6F8; --teal:#0E7C86; --teal-dark:#0A5F67; --teal-soft:#E4F2F3;
  --amber:#B7791F; --amber-soft:#FBF1DC; --red:#B42318; --red-soft:#FDE8E6;
}
html, body, [class*="css"], .stApp, button, input, textarea{
  font-family:'Plus Jakarta Sans', system-ui, sans-serif !important;
}
.stApp{ background:var(--bg); }
#MainMenu, footer, header[data-testid="stHeader"]{ visibility:hidden; height:0; }
.block-container{ padding-top:1.2rem; padding-bottom:3rem; max-width:1240px; }

/* top bar */
.nx-bar{ display:flex; align-items:center; justify-content:space-between;
  background:var(--ink); color:#fff; border-radius:14px; padding:.8rem 1.2rem; margin-bottom:1.6rem; }
.nx-brand{ display:flex; align-items:center; gap:.7rem; }
.nx-mark{ width:34px; height:34px; border-radius:9px; background:var(--teal);
  display:grid; place-items:center; font-weight:800; font-size:1.05rem; color:#fff; }
.nx-name{ font-weight:700; font-size:1.05rem; letter-spacing:.2px; }
.nx-name span{ font-weight:500; opacity:.65; margin-left:.5rem; font-size:.9rem; }
.nx-pills{ display:flex; gap:.5rem; flex-wrap:wrap; }
.pill{ display:inline-flex; align-items:center; gap:.4rem; font-size:.78rem; font-weight:600;
  padding:.3rem .7rem; border-radius:999px; background:rgba(255,255,255,.1); color:#fff; }
.pill i{ width:8px; height:8px; border-radius:50%; background:#3DD68C; display:inline-block; }
.pill.off i{ background:#F5A524; }
.pill.bad i{ background:#F04438; }

/* hero */
.nx-hero{ display:grid; grid-template-columns:1.05fr .95fr; gap:2.4rem; align-items:center; margin:.4rem 0 1.4rem; }
.nx-hero h1{ font-size:2.7rem; line-height:1.12; font-weight:800; color:var(--ink); margin:0 0 1rem; letter-spacing:-.8px; }
.nx-hero p.lead{ font-size:1.08rem; color:var(--mute); line-height:1.65; max-width:34rem; margin:0 0 1.5rem; }
.nx-steps{ display:flex; flex-direction:column; gap:.7rem; max-width:34rem; }
.nx-step{ display:flex; gap:.9rem; align-items:flex-start; background:var(--paper);
  border:1px solid var(--line); border-radius:12px; padding:.8rem 1rem; }
.nx-step b{ display:grid; place-items:center; min-width:28px; height:28px; border-radius:8px;
  background:var(--teal-soft); color:var(--teal-dark); font-size:.85rem; }
.nx-step div{ font-size:.93rem; color:var(--ink); line-height:1.45; }
.nx-step div small{ display:block; color:var(--mute); font-size:.82rem; margin-top:.1rem; }

.nx-bill{ position:relative; }
.nx-bill img{ width:100%; border-radius:14px; border:1px solid var(--line);
  box-shadow:0 18px 40px -18px rgba(27,36,51,.35); display:block; }
.nx-tag{ position:absolute; background:var(--ink); color:#fff; font-size:.76rem; font-weight:600;
  padding:.35rem .65rem; border-radius:8px; box-shadow:0 8px 18px -8px rgba(0,0,0,.5); }
.nx-tag.a{ top:5%; left:-5%; }
.nx-tag.b{ top:24%; right:-4%; }
.nx-tag.c{ bottom:37%; right:-4%; background:var(--teal); }

/* panels */
.panel-title{ font-weight:700; font-size:1.05rem; color:var(--ink); margin:0 0 .2rem; }
.panel-sub{ color:var(--mute); font-size:.86rem; margin:0 0 .9rem; }
.note{ border-radius:10px; padding:.7rem .95rem; font-size:.88rem; line-height:1.5; margin:.6rem 0; }
.note.ok{ background:var(--teal-soft); color:var(--teal-dark); }
.note.warn{ background:var(--amber-soft); color:#7A4F10; }
.note.bad{ background:var(--red-soft); color:var(--red); }

/* widgets */
div[data-testid="stFileUploader"] section{ background:var(--paper); border:1.5px dashed #9FB4BA; border-radius:14px; padding:1.3rem; }
div[data-testid="stFileUploader"] section:hover{ border-color:var(--teal); }
.stButton > button, .stDownloadButton > button{ border-radius:10px; font-weight:700; padding:.65rem 1rem; border:1px solid var(--line); }
.stButton > button[kind="primary"]{ background:var(--teal); border-color:var(--teal); color:#fff; }
.stButton > button[kind="primary"]:hover{ background:var(--teal-dark); border-color:var(--teal-dark); }
.stButton > button:focus-visible, input:focus-visible{ outline:3px solid #7CC4CB !important; outline-offset:2px; }
div[data-testid="stTextInput"] input, div[data-testid="stNumberInput"] input{ border-radius:9px; }
button[data-baseweb="tab"]{ font-weight:700; }
div[data-testid="stMetric"]{ background:var(--paper); border:1px solid var(--line); border-radius:12px; padding:.8rem 1rem; }
section[data-testid="stSidebar"]{ background:var(--paper); border-right:1px solid var(--line); }

@media (max-width: 900px){
  .nx-hero{ grid-template-columns:1fr; }
  .nx-hero h1{ font-size:2rem; }
  .nx-tag{ display:none; }
}
@media (prefers-reduced-motion: reduce){ *{ transition:none !important; animation:none !important; } }
</style>
"""
st.markdown(CSS, unsafe_allow_html=True)


def img_b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("utf-8")


def note(kind: str, text: str):
    st.markdown(f'<div class="note {kind}">{text}</div>', unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# 5. Header + status
# ---------------------------------------------------------------------------
api_key = os.getenv("GEMINI_API_KEY")
tally_online = check_tally_connection()
store = storage_label()

pill_ai = '<span class="pill"><i></i>Gemini connected</span>' if api_key else '<span class="pill bad"><i></i>Gemini key missing</span>'
pill_tally = (
    '<span class="pill"><i></i>TallyPrime online</span>'
    if tally_online
    else '<span class="pill off"><i></i>TallyPrime not reachable</span>'
)
pill_db = f'<span class="pill"><i></i>{store}</span>'

st.markdown(
    f"""
<div class="nx-bar">
  <div class="nx-brand">
    <div class="nx-mark">N</div>
    <div class="nx-name">Nexwork Tech<span>Invoice to TallyPrime</span></div>
  </div>
  <div class="nx-pills">{pill_ai}{pill_tally}{pill_db}</div>
</div>
""",
    unsafe_allow_html=True,
)

with st.sidebar:
    st.markdown("### Voucher settings")
    edu_mode = st.checkbox("Use fixed voucher date (1 Apr 2026)", value=True)
    allow_duplicate = st.checkbox("Allow duplicate invoice numbers", value=False)
    st.divider()
    history_data = load_history()
    st.metric("Vouchers posted", len(history_data))
    st.caption(f"Tally server: {TALLY_URL}")

tab_work, tab_hist = st.tabs(["Process invoice", "Posted vouchers"])

# ---------------------------------------------------------------------------
# 6. Process invoice tab
# ---------------------------------------------------------------------------
with tab_work:
    uploaded_file = None

    if "bill" not in st.session_state and SAMPLE_BILL.exists():
        st.markdown(
            f"""
<div class="nx-hero">
  <div>
    <h1>Turn purchase bills into Tally vouchers in seconds</h1>
    <p class="lead">Upload a supplier invoice. AI reads the seller, GST and totals, you check the numbers, and the voucher is posted to TallyPrime.</p>
    <div class="nx-steps">
      <div class="nx-step"><b>1</b><div>Upload a bill<small>JPG, PNG or PDF</small></div></div>
      <div class="nx-step"><b>2</b><div>Review the extracted data<small>Edit any field before posting</small></div></div>
      <div class="nx-step"><b>3</b><div>Post to TallyPrime<small>Ledger, GST and round-off are balanced for you</small></div></div>
    </div>
  </div>
  <div class="nx-bill">
    <img src="data:image/png;base64,{img_b64(SAMPLE_BILL)}" alt="Sample purchase invoice" />
    <span class="nx-tag a">Seller detected</span>
    <span class="nx-tag b">Invoice no. and date</span>
    <span class="nx-tag c">CGST + SGST + round-off</span>
  </div>
</div>
""",
            unsafe_allow_html=True,
        )

    uploaded_file = st.file_uploader(
        "Upload purchase invoice (JPG, JPEG, PNG or PDF)",
        type=["jpg", "jpeg", "png", "pdf"],
    )

    if uploaded_file:
        col1, col2 = st.columns([1, 1.1], gap="large")
        is_pdf = uploaded_file.type == "application/pdf"

        with col1:
            st.markdown('<p class="panel-title">Source invoice</p><p class="panel-sub">Compare the numbers on the bill with the form on the right.</p>', unsafe_allow_html=True)
            if is_pdf:
                base64_pdf = base64.b64encode(uploaded_file.getvalue()).decode("utf-8")
                st.markdown(
                    f'<iframe src="data:application/pdf;base64,{base64_pdf}" width="100%" height="640" type="application/pdf" style="border:1px solid #DDE2EA;border-radius:12px;"></iframe>',
                    unsafe_allow_html=True,
                )
            else:
                st.image(Image.open(uploaded_file), use_container_width=True)

        with col2:
            st.markdown('<p class="panel-title">Extracted accounting data</p><p class="panel-sub">AI fills the form. You approve it.</p>', unsafe_allow_html=True)

            if st.button("Extract data with AI", type="primary", use_container_width=True):
                if not api_key:
                    note("bad", "GEMINI_API_KEY is missing. Add it to your .env file or your hosting environment variables.")
                else:
                    with st.spinner("Reading line items and tax details..."):
                        try:
                            client = genai.Client(api_key=api_key)
                            prompt = (
                                "You are an expert Indian accounting assistant. Extract purchase invoice details from this document. "
                                "CRITICAL RULE: Extract the SELLER / SUPPLIER company name (the vendor issuing the bill, usually at the very top), "
                                "and DO NOT extract the Buyer / Customer / 'M/S' / 'Billed To' name. "
                                "If IGST is charged instead of CGST & SGST, split the IGST amount equally (50-50) into cgst_amount and sgst_amount. "
                                "If no GST is present, set cgst_amount and sgst_amount to 0."
                            )
                            if is_pdf:
                                file_content = types.Part.from_bytes(
                                    data=uploaded_file.getvalue(),
                                    mime_type="application/pdf",
                                )
                            else:
                                file_content = Image.open(uploaded_file)

                            response = client.models.generate_content(
                                model=GEMINI_MODEL,
                                contents=[file_content, prompt],
                                config=types.GenerateContentConfig(
                                    response_mime_type="application/json",
                                    response_schema=BillData,
                                ),
                            )
                            st.session_state["bill"] = BillData.model_validate_json(response.text)
                        except Exception as e:
                            note("bad", f"Extraction failed: {e}")

            if "bill" in st.session_state:
                b = st.session_state["bill"]

                party = st.text_input("Supplier ledger name", value=b.seller_name)
                c_inv, c_date = st.columns(2)
                with c_inv:
                    inv_no = st.text_input("Invoice number", value=b.invoice_number)
                with c_date:
                    st.text_input("Invoice date (as printed)", value=b.invoice_date, disabled=True)

                c1, c2 = st.columns(2)
                with c1:
                    taxable = st.number_input("Taxable value (₹)", value=float(b.taxable_amount), step=1.0)
                    cgst = st.number_input("Input CGST (₹)", value=float(b.cgst_amount), step=1.0)
                with c2:
                    sgst = st.number_input("Input SGST (₹)", value=float(b.sgst_amount), step=1.0)
                    total = st.number_input("Grand total (₹)", value=float(b.total_amount), step=1.0)

                round_off = round(total - (taxable + cgst + sgst), 2)
                tally_date = "20260401" if edu_mode else "20260402"

                note("ok", f"<b>Round-off:</b> ₹{round_off:+.2f} &nbsp;|&nbsp; <b>Voucher date:</b> {tally_date} &nbsp;|&nbsp; <b>Status:</b> Balanced")

                duplicate_found = is_duplicate_invoice(party, inv_no)
                if duplicate_found and not allow_duplicate:
                    note(
                        "warn",
                        f"Invoice <b>{inv_no}</b> from <b>{party}</b> was already posted. "
                        "Turn on “Allow duplicate invoice numbers” in the sidebar to post it again.",
                    )

                if not tally_online:
                    note(
                        "warn",
                        "TallyPrime is not reachable from this server. Tally runs on your own computer, so a cloud-hosted app cannot post to it directly. "
                        "Download the XML files below and import them in Tally, or run this app on the same PC as Tally.",
                    )

                if st.button(
                    "Post voucher to TallyPrime",
                    use_container_width=True,
                    disabled=(duplicate_found and not allow_duplicate) or not tally_online,
                ):
                    try:
                        reply = push_to_tally(party, inv_no, tally_date, taxable, cgst, sgst, round_off, total)
                        if "<CREATED>1</CREATED>" in reply:
                            save_to_history(party, inv_no, total, tally_date)
                            note("ok", f"Posted. Purchase voucher for <b>{party}</b> (₹{total:,.2f}) is now in TallyPrime.")
                        else:
                            note("bad", "TallyPrime rejected the voucher. Server response:")
                            st.code(reply)
                    except Exception as e:
                        note("bad", f"Could not reach TallyPrime at {TALLY_URL}. Open Tally and enable the server on port 9000. ({e})")

                with st.expander("Download Tally XML instead"):
                    st.caption("Import the ledger file first, then the voucher file (Tally: Import Data).")
                    d1, d2 = st.columns(2)
                    with d1:
                        st.download_button(
                            "1. Ledger XML",
                            data=build_ledger_xml(party),
                            file_name="ledger.xml",
                            mime="application/xml",
                            use_container_width=True,
                        )
                    with d2:
                        st.download_button(
                            "2. Voucher XML",
                            data=build_voucher_xml(party, inv_no, tally_date, taxable, cgst, sgst, round_off, total),
                            file_name="voucher.xml",
                            mime="application/xml",
                            use_container_width=True,
                        )

# ---------------------------------------------------------------------------
# 7. History tab
# ---------------------------------------------------------------------------
with tab_hist:
    st.markdown('<p class="panel-title">Posted vouchers</p><p class="panel-sub">Used to block duplicate invoices.</p>', unsafe_allow_html=True)
    rows = load_history()
    if rows:
        st.dataframe(
            [
                {
                    "Supplier": r.get("seller"),
                    "Invoice no.": r.get("invoice_number"),
                    "Amount (₹)": r.get("amount"),
                    "Voucher date": r.get("tally_date"),
                    "Posted at": r.get("pushed_at"),
                }
                for r in rows
            ],
            use_container_width=True,
            hide_index=True,
        )
    else:
        note("ok", "No vouchers posted yet. Upload an invoice in the “Process invoice” tab to get started.")
