import html
import io
import json
import os
import time
from collections.abc import Callable

import pandas as pd
import requests
import streamlit as st

# -----------------------------------------------------------------------------
# PAGE CONFIGURATION
# -----------------------------------------------------------------------------
st.set_page_config(
    page_title="QueryGenie AI",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

REPO_URL = "https://github.com/kananiisha/querygenie-ai"


def _backend_url() -> str:
    """BACKEND_URL from the environment, then Streamlit secrets, then localhost (local development)."""
    url = os.getenv("BACKEND_URL", "")
    if not url:
        try:
            url = st.secrets.get("BACKEND_URL", "")
        except Exception:
            url = ""
    return (url or "http://localhost:8000").rstrip("/")


BACKEND_URL = _backend_url()
# The backend enforces whether uploads are allowed, independently of this UI setting.
ENABLE_UPLOAD = os.getenv("ENABLE_UPLOAD", "true").strip().lower() == "true"

# -----------------------------------------------------------------------------
# DEMO DATABASE DESCRIPTION (matches the real demo schema)
# -----------------------------------------------------------------------------
DEMO_SCHEMA = {
    "customers": ["customer_id", "name", "email", "city", "signup_date"],
    "products": ["product_id", "name", "category", "price"],
    "orders": ["order_id", "customer_id", "order_date", "status"],
    "order_items": ["order_item_id", "order_id", "product_id", "quantity", "unit_price"],
    "payments": ["payment_id", "order_id", "amount", "payment_method", "payment_date", "status"],
}

DEMO_RELATIONSHIPS = [
    "orders.customer_id → customers.customer_id",
    "order_items.order_id → orders.order_id",
    "order_items.product_id → products.product_id",
    "payments.order_id → orders.order_id",
]

# Questions from the benchmark that the pipeline answers correctly
DEMO_SUGGESTIONS = [
    "How many customers are there?",
    "Which customers have an order paid by UPI?",
    "What is the total revenue from successful payments?",
    "How many orders are there for each status?",
    "What are the names and prices of the top 3 most expensive products?",
    "What is the total sales value (quantity times unit price) for each product category?",
    "Which customers from Delhi signed up in 2025?",
    "What is the average amount of successful payments?",
]

# -----------------------------------------------------------------------------
# SESSION STATE INITIALIZATION
# -----------------------------------------------------------------------------
st.session_state.setdefault("chat_history", [])
st.session_state.setdefault("last_response", None)
st.session_state.setdefault("uploaded_tables", {})  # file name -> {"df": DataFrame, "table": backend table name}
st.session_state.setdefault("dataset_uploader_version", 0)
st.session_state.setdefault("query_input", "")
st.session_state.setdefault("auth_token", "")
st.session_state.setdefault("auth_email", "")


def clear_query_state():
    st.session_state.last_response = None
    st.session_state.chat_history = []
    st.session_state["query_input"] = ""


def use_demo_dataset():
    st.session_state.uploaded_tables = {}
    st.session_state.dataset_uploader_version += 1
    clear_query_state()


def set_question(question: str):
    st.session_state["query_input"] = question


def auth_headers():
    token = st.session_state.get("auth_token")
    return {"Authorization": f"Bearer {token}"} if token else {}


# Helper to generate contextual suggestions from uploaded tables
def get_byod_suggestions(uploaded_dfs):
    if not uploaded_dfs:
        return []

    suggestions = []
    seen = set()

    def add_question(question):
        q = question.strip()
        if q and q not in seen:
            suggestions.append(q)
            seen.add(q)

    for table_name, df in uploaded_dfs.items():
        cols = [str(c).strip() for c in df.columns]
        if not cols:
            continue
        num_cols = df.select_dtypes(include=['number']).columns.tolist()
        cat_cols = df.select_dtypes(include=['object', 'category']).columns.tolist()

        # Name-based heuristics for common business columns
        price_like = next((c for c in num_cols if 'price' in str(c).lower() or 'amount' in str(c).lower() or 'sales' in str(c).lower() or 'total' in str(c).lower() or 'revenue' in str(c).lower()), None)
        date_like = next((c for c in cols if 'date' in str(c).lower() or 'time' in str(c).lower() or 'month' in str(c).lower()), None)
        category_like = next((c for c in cat_cols if 'cat' in str(c).lower() or 'type' in str(c).lower() or 'segment' in str(c).lower() or 'region' in str(c).lower() or 'city' in str(c).lower() or 'country' in str(c).lower()), None)
        customer_like = next((c for c in cols if 'customer' in str(c).lower() or 'name' in str(c).lower()), None)
        product_like = next((c for c in cols if 'product' in str(c).lower() or 'item' in str(c).lower() or 'sku' in str(c).lower()), None)

        if category_like and price_like:
            add_question(f"What is the total {price_like} by {category_like} in {table_name}?")
            add_question(f"Which {category_like} has the highest {price_like} in {table_name}?")
        if customer_like and price_like:
            add_question(f"Show total {price_like} grouped by {customer_like} from {table_name}")
        if product_like and price_like:
            add_question(f"Which {product_like} generates the most {price_like} in {table_name}?")
        if category_like:
            add_question(f"How many records are there for each {category_like} in {table_name}?")
        if date_like and price_like:
            add_question(f"What is the monthly total {price_like} in {table_name}?")
        elif date_like:
            add_question(f"How many records are there for each {date_like} in {table_name}?")
        if customer_like:
            add_question(f"List the top customers by {price_like or 'value'} in {table_name}")
        if len(cols) >= 2:
            add_question(f"Show the top 10 rows from {table_name} ordered by {cols[0]}")
        add_question(f"What is the total row count of {table_name}?")
        if num_cols:
            add_question(f"What is the average {num_cols[0]} in {table_name}?")
        if cat_cols:
            add_question(f"What are the distinct values of {cat_cols[0]} in {table_name}?")

    return suggestions[:10]


# -----------------------------------------------------------------------------
# STYLES
# -----------------------------------------------------------------------------
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap');

    :root {
        --app-bg: #0B1220;
        --surface: #111B2E;
        --surface-alt: #17243A;
        --text: #E6EDF7;
        --muted: #9AAAC0;
        --primary: #38BDF8;
        --primary-hover: #0EA5E9;
        --border: #26364F;
        --code-bg: #080D18;
    }

    html, body, [class*="css"], .stApp {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
        background-color: var(--app-bg) !important;
        color: var(--text) !important;
    }

    header[data-testid="stHeader"] {
        background: transparent !important;
    }

    p, span, label, div, h1, h2, h3, h4, h5, h6, .stMarkdown {
        color: var(--text) !important;
    }

    .stCaption, caption, [data-testid="stCaptionContainer"] {
        color: var(--muted) !important;
    }

    div[data-testid="stCodeBlock"],
    div[data-testid="stCodeBlock"] pre,
    div[data-testid="stCodeBlock"] code,
    .stCodeBlock, code, pre {
        background-color: var(--code-bg) !important;
        background: var(--code-bg) !important;
        border: 1px solid #26364F !important;
        border-radius: 8px !important;
        color: #DCE8FA !important;
    }

    div[data-testid="stCodeBlock"] span {
        color: #7DD3FC !important;
        font-family: 'JetBrains Mono', monospace !important;
    }

    div[data-testid="stDataFrame"],
    div[data-testid="stDataFrame"] > div,
    .stDataFrame, [data-testid="stTable"] {
        background-color: var(--surface) !important;
        background: var(--surface) !important;
        border-radius: 8px !important;
        border: 1px solid var(--border) !important;
    }

    div[data-testid="stExpander"] {
        background-color: var(--surface) !important;
        border: 1px solid var(--border) !important;
        border-radius: 8px !important;
    }

    div[data-testid="stExpander"] summary {
        background-color: var(--surface) !important;
        color: var(--text) !important;
    }

    div[data-baseweb="input"] > div,
    div[data-baseweb="select"] > div,
    .stTextInput input,
    .stTextArea textarea,
    .stSelectbox select {
        background-color: var(--surface) !important;
        color: var(--text) !important;
        border: 1px solid #344761 !important;
        border-radius: 8px !important;
    }

    [data-testid="stTextInputRootElement"] {
        background-color: var(--surface) !important;
        border-color: #344761 !important;
    }

    [data-testid="stTextInput"] button {
        background-color: var(--surface) !important;
        color: var(--muted) !important;
        border-color: #344761 !important;
    }

    ::placeholder, .stTextInput input::placeholder, .stTextArea textarea::placeholder {
        color: #8FA0B8 !important;
        opacity: 1 !important;
    }

    div[data-testid="stFileUploader"],
    section[data-testid="stFileUploader"],
    div[data-testid="stFileUploadDropzone"],
    div[data-baseweb="file-uploader"] {
        background-color: #111B2E !important;
        background: #111B2E !important;
        border: 1px dashed #40526D !important;
        border-radius: 12px !important;
    }

    div[data-testid="stFileUploader"] *,
    div[data-testid="stFileUploadDropzone"] * {
        background-color: #111B2E !important;
        color: var(--muted) !important;
    }

    section[data-testid="stFileUploader"] button,
    div[data-testid="stFileUploadDropzone"] button {
        background: var(--primary) !important;
        color: #FFFFFF !important;
        font-weight: 700 !important;
        border: none !important;
        border-radius: 8px !important;
    }
    section[data-testid="stFileUploader"] button *,
    div[data-testid="stFileUploadDropzone"] button * {
        color: #FFFFFF !important;
    }

    div[data-testid="stFormSubmitButton"] > button,
    .stButton button,
    div.stButton > button {
        background: var(--primary) !important;
        color: #FFFFFF !important;
        font-weight: 700 !important;
        border: none !important;
        border-radius: 8px !important;
        padding: 10px 18px !important;
        box-shadow: 0 2px 6px rgba(14, 165, 233, 0.16) !important;
        transition: all 0.2s ease-in-out !important;
    }
    div[data-testid="stFormSubmitButton"] button *,
    .stButton button * {
        color: #FFFFFF !important;
    }

    div.stButton > button:hover,
    div[data-testid="stFormSubmitButton"] > button:hover {
        background: var(--primary-hover) !important;
        transform: translateY(-1px) !important;
        box-shadow: 0 4px 10px rgba(14, 165, 233, 0.22) !important;
    }

    .glass-card {
        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 12px;
        padding: 18px;
        margin-bottom: 16px;
    }

    .stTabs [data-baseweb="tab-list"] {
        gap: 8px;
        background-color: var(--surface);
        padding: 6px;
        border-radius: 10px;
        border: 1px solid var(--border);
    }
    .stTabs [aria-selected="true"] {
        background-color: #102B40 !important;
        color: var(--primary) !important;
        border: 1px solid #1675A5 !important;
    }

    section[data-testid="stSidebar"] {
        background-color: #0A1322 !important;
        border-right: 1px solid var(--border) !important;
    }

    a, a:visited {
        color: #7DD3FC !important;
    }

    input:focus, textarea:focus, [data-baseweb="select"]:focus-within {
        border-color: var(--primary) !important;
        box-shadow: 0 0 0 1px var(--primary) !important;
    }

    [data-testid="stProgressBar"] > div > div {
        background-color: var(--primary) !important;
    }

    [data-testid="stAlert"] {
        border-radius: 10px !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# -----------------------------------------------------------------------------
# BACKEND HELPERS
# -----------------------------------------------------------------------------
@st.cache_data(ttl=15, show_spinner=False)
def backend_is_up(url: str) -> bool:
    try:
        return requests.get(f"{url}/health", timeout=3).status_code == 200
    except Exception:
        return False


def wake_backend(attempts: int = 30) -> bool:
    """The free hosting tier sleeps when idle. Poll /health (about 90 seconds) until the server answers."""
    if backend_is_up(BACKEND_URL):
        return True
    with st.status("Waking up the demo server. The free tier can take up to a minute...", expanded=True) as status:
        for _ in range(attempts):
            try:
                if requests.get(f"{BACKEND_URL}/health", timeout=5).status_code == 200:
                    backend_is_up.clear()
                    status.update(label="Server is awake", state="complete", expanded=False)
                    return True
            except Exception:
                pass
            time.sleep(3)
        status.update(label="The demo server did not respond", state="error")
    return False


def run_query(
    question: str,
    table_hint: str | None = None,
    on_agent: Callable[[str], None] | None = None,
):
    """Calls the backend. Returns (result, None) on success or (None, user-facing message) on failure."""
    payload = {"question": question}
    if table_hint:
        payload["table_hint"] = table_hint
    try:
        with requests.post(
            f"{BACKEND_URL}/query/stream",
            json=payload,
            headers=auth_headers(),
            timeout=(10, 180),
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                try:
                    detail = resp.json().get("detail", "")
                except (ValueError, AttributeError):
                    detail = ""
                if resp.status_code == 429:
                    return None, detail or "Demo limit reached. Please try again later."
                if resp.status_code == 422:
                    return None, "Please enter a valid question."
                return None, detail or "The question could not be processed. Try rephrasing it, or pick a suggested question."

            for line in resp.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    return None, "The server returned an invalid progress update. Please try again."
                if event.get("type") == "agent":
                    agent = event.get("agent")
                    if not isinstance(agent, str) or not agent:
                        return None, "The server returned an incomplete progress update. Please try again."
                    if on_agent:
                        on_agent(agent)
                elif event.get("type") == "result":
                    result = event.get("result")
                    if isinstance(result, dict):
                        return result, None
                    return None, "The server returned an incomplete query result. Please try again."
                elif event.get("type") == "error":
                    return None, event.get("detail", "The question could not be processed. Please try again.")
            return None, "The server ended the query before returning a result. Please try again."
    except requests.exceptions.Timeout:
        return None, "The server took too long to answer. Please try again."
    except Exception:
        return None, "Could not reach the demo server. Please try again in a minute."


def upload_to_backend(file):
    """Sends a CSV or Excel file to the backend."""
    try:
        content_type = {
            ".csv": "text/csv",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".xls": "application/vnd.ms-excel",
        }.get(os.path.splitext(file.name)[1].lower(), "application/octet-stream")
        resp = requests.post(
            f"{BACKEND_URL}/upload",
            files={"file": (file.name, file.getvalue(), content_type)},
            headers=auth_headers(),
            timeout=300,
        )
    except requests.exceptions.RequestException:
        return None, "Could not reach the server to upload the file."
    if resp.status_code == 200:
        return resp.json(), None
    try:
        return None, resp.json().get("detail", "Upload failed.")
    except Exception:
        return None, "Upload failed."


def response_detail(response):
    try:
        return response.json().get("detail", "Request failed.")
    except (ValueError, AttributeError):
        return "Request failed. Please try again."


if not st.session_state.auth_token:
    st.markdown(
        """
        <style>
        .stApp {
            background:
                radial-gradient(ellipse at 18% 18%, rgba(56, 189, 248, 0.3), transparent 42%),
                linear-gradient(135deg, #12334A 0%, #102A40 55%, #0B1935 100%) !important;
        }
        [data-testid="stMainBlockContainer"] {
            max-width: 100% !important;
            padding-top: 5rem !important;
        }
        .auth-spacer { height: min(10vh, 88px); }
        .st-key-auth-card {
            background: #111B2E !important;
            border: 1px solid #26364F !important;
            border-radius: 16px !important;
            padding: 1.65rem 1.5rem 1.25rem !important;
            box-shadow: 0 18px 55px rgba(0, 0, 0, 0.28) !important;
        }
        .st-key-auth-card p,
        .st-key-auth-card label,
        .st-key-auth-card [data-testid="stMarkdownContainer"] {
            color: #E6EDF7 !important;
        }
        .st-key-auth-card input {
            background: #0B1220 !important;
            color: #E6EDF7 !important;
            border: 1px solid #344761 !important;
            border-radius: 10px !important;
        }
        .st-key-auth-card [data-testid="stTextInputRootElement"] {
            background: #0B1220 !important;
            border-color: #344761 !important;
        }
        .st-key-auth-card [data-testid="stTextInput"] button {
            background: #0B1220 !important;
            color: #9AAAC0 !important;
            border-color: #344761 !important;
        }
        .st-key-auth-card input::placeholder { color: #8FA0B8 !important; }
        .st-key-auth-card [data-testid="stForm"] {
            background: transparent !important;
            border: 0 !important;
            padding: 0 !important;
        }
        .st-key-auth-card [data-baseweb="tab-list"] {
            background: #17243A !important;
            border: 0 !important;
            border-radius: 12px !important;
            justify-content: center;
        }
        .st-key-auth-card [data-baseweb="tab"] {
            color: #CBD5E1 !important;
            border-radius: 10px !important;
        }
        .st-key-auth-card [aria-selected="true"] {
            background: #0EA5E9 !important;
            color: #ffffff !important;
            border: 0 !important;
        }
        .st-key-auth-card [aria-selected="true"] p { color: #ffffff !important; }
        .st-key-auth-card [data-testid="stFormSubmitButton"] button,
        .st-key-auth-card [data-testid="stFormSubmitButton"] button * {
            background: #0EA5E9 !important;
            color: #ffffff !important;
            border-radius: 10px !important;
            box-shadow: none !important;
        }
        .auth-title {
            color: #F8FAFC !important;
            font-size: 1.75rem;
            font-weight: 700;
            margin: 0 0 1.1rem;
            text-align: center;
        }
        </style>
        <div class="auth-spacer"></div>
        """,
        unsafe_allow_html=True,
    )
    left, auth_column, right = st.columns([1, 1.2, 1])
    with auth_column:
        with st.container(border=True, key="auth-card", width=420):
            st.markdown('<div class="auth-title">Login Form</div>', unsafe_allow_html=True)
            login_tab, signup_tab = st.tabs(["Login", "Signup"])

            with login_tab:
                with st.form("login_form"):
                    login_email = st.text_input("Email Address", key="login_email")
                    login_password = st.text_input("Password", type="password", key="login_password")
                    login_submitted = st.form_submit_button("Login", use_container_width=True)
                if login_submitted:
                    if not login_email.strip() or not login_password:
                        st.error("Enter your email and password.")
                    elif wake_backend():
                        try:
                            response = requests.post(
                                f"{BACKEND_URL}/auth/login",
                                json={"email": login_email.strip(), "password": login_password},
                                timeout=15,
                            )
                            if response.ok:
                                st.session_state.auth_token = response.json()["access_token"]
                                st.session_state.auth_email = login_email.strip()
                                st.rerun()
                            else:
                                st.error(response_detail(response))
                        except requests.exceptions.RequestException:
                            st.error("Could not reach the server. Please try again.")

            with signup_tab:
                with st.form("signup_form"):
                    signup_email = st.text_input("Email Address", key="signup_email")
                    signup_password = st.text_input("Password", type="password", key="signup_password")
                    signup_confirm = st.text_input("Confirm Password", type="password", key="signup_confirm")
                    signup_submitted = st.form_submit_button("Create account", use_container_width=True)
                if signup_submitted:
                    if not signup_email.strip() or not signup_password:
                        st.error("Enter your email and password.")
                    elif len(signup_password) < 8:
                        st.error("Use a password with at least 8 characters.")
                    elif signup_password != signup_confirm:
                        st.error("The passwords do not match.")
                    elif wake_backend():
                        try:
                            response = requests.post(
                                f"{BACKEND_URL}/auth/register",
                                json={"email": signup_email.strip(), "password": signup_password},
                                timeout=15,
                            )
                            if not response.ok:
                                st.error(response_detail(response))
                            else:
                                login_response = requests.post(
                                    f"{BACKEND_URL}/auth/login",
                                    json={"email": signup_email.strip(), "password": signup_password},
                                    timeout=15,
                                )
                                if login_response.ok:
                                    st.session_state.auth_token = login_response.json()["access_token"]
                                    st.session_state.auth_email = signup_email.strip()
                                    st.rerun()
                                else:
                                    st.success("Account created. Log in to continue.")
                        except requests.exceptions.RequestException:
                            st.error("Could not reach the server. Please try again.")
    st.stop()


# -----------------------------------------------------------------------------
# SIDEBAR
# -----------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### ⚡ QueryGenie AI")
    st.caption("Multi-agent natural language to SQL")
    st.caption(f"Signed in as {st.session_state.auth_email}")
    if st.button("Log out", use_container_width=True):
        st.session_state.auth_token = ""
        st.session_state.auth_email = ""
        st.session_state.uploaded_tables = {}
        clear_query_state()
        st.rerun()

    if backend_is_up(BACKEND_URL):
        st.success("Backend: connected")
    else:
        st.warning("Backend: asleep or unreachable. It wakes up when you run a query.")

    st.caption(
        "Public demo on a free server: the first query after a quiet period can take about a minute. "
        "The data is a small synthetic store database."
    )
    st.markdown(f"[Source code and benchmark]({REPO_URL})")

# -----------------------------------------------------------------------------
# HEADER
# -----------------------------------------------------------------------------
st.markdown(
    """
    <div style="margin-bottom: 12px;">
        <h1 style="font-size: 2.2rem; font-weight: 800; margin-bottom: 0px;">Ask your database in plain English</h1>
        <p style="color: #9AAAC0;">A pipeline of agents retrieves the relevant tables, writes a SQL query, validates it, runs it read-only, and explains the result.</p>
    </div>
    """,
    unsafe_allow_html=True,
)

# -----------------------------------------------------------------------------
# DATASET SELECTION
# -----------------------------------------------------------------------------
if ENABLE_UPLOAD:
    st.markdown("#### ⚙️ Choose your data")
    st.caption("Upload CSV or Excel files to use your own data. If you skip this, we’ll use the demo database.")
    uploaded_files = st.file_uploader(
        "Optional: upload one or more datasets (.csv, .xlsx, .xls)",
        type=["csv", "xlsx", "xls"],
        accept_multiple_files=True,
        key=f"main_dataset_uploader_{st.session_state.dataset_uploader_version}",
    )
    for file in uploaded_files or []:
        known = st.session_state.uploaded_tables.get(file.name)
        if known and known["size"] == file.size:
            continue  # already uploaded in this session
        try:
            file_bytes = io.BytesIO(file.getvalue())
            if file.name.lower().endswith(".csv"):
                preview = pd.read_csv(file_bytes, nrows=5000)
            else:
                preview = pd.read_excel(file_bytes, nrows=5000)
        except (ValueError, OSError, pd.errors.ParserError) as exc:
            st.error(f"{file.name} could not be previewed: {exc}")
            continue
        with st.spinner(f"Uploading {file.name}..."):
            metadata, err = upload_to_backend(file)
        if err:
            st.error(f"{file.name}: {err}")
        else:
            st.session_state.uploaded_tables[file.name] = {
                "df": preview,
                "table": metadata["table_name"],
                "size": file.size,
                "rows": metadata.get("rows", len(preview)),
            }

uploaded_dfs = {v["table"]: v["df"] for v in st.session_state.uploaded_tables.values() if v.get("table")}
BYOD_ACTIVE = ENABLE_UPLOAD and bool(uploaded_dfs)
if BYOD_ACTIVE:
    st.caption(f"Current dataset: **Your uploaded files** — {', '.join(st.session_state.uploaded_tables)}")
    st.button("Use demo dataset instead", key="use_demo_dataset", on_click=use_demo_dataset)
    st.success("Uploaded data is ready to query.")
else:
    st.caption("Current dataset: **Demo database**")

st.markdown("<br>", unsafe_allow_html=True)

# -----------------------------------------------------------------------------
# MAIN TABS
# -----------------------------------------------------------------------------
tab_query, tab_schema, tab_logs = st.tabs([
    "💬 Ask a question",
    "🗺️ Database tables",
    "📊 Session history",
])

with tab_query:
    has_dataset = (not BYOD_ACTIVE) or bool(uploaded_dfs)
    table_hint = None

    if BYOD_ACTIVE and uploaded_dfs:
        table_options = ["All uploaded datasets", *uploaded_dfs.keys()]
        selected_table = st.selectbox("Dataset to query", table_options)
        if selected_table != "All uploaded datasets":
            table_hint = selected_table

    st.text_area(
        "Ask your question in plain English:",
        height=90,
        placeholder="e.g., Which customers have an order paid by UPI?",
        key="query_input",
    )

    if has_dataset:
        st.markdown("##### 💡 Suggested questions")
        suggestions_for_tables = uploaded_dfs
        if BYOD_ACTIVE and table_hint:
            suggestions_for_tables = {table_hint: uploaded_dfs[table_hint]}
        sug_list = get_byod_suggestions(suggestions_for_tables) if BYOD_ACTIVE else DEMO_SUGGESTIONS
        if not sug_list:
            st.info("Upload a dataset with columns to see question suggestions.")

        row_size = 2
        for start in range(0, len(sug_list), row_size):
            row_items = sug_list[start:start + row_size]

            cols = st.columns(len(row_items))
            for idx, (col, sug) in enumerate(zip(cols, row_items)):
                with col:
                    st.button(sug, key=f"sug_{start + idx}", use_container_width=True, on_click=set_question, args=(sug,))
    else:
        st.info("Upload one or more CSV or Excel files above to start asking questions about them.")

    if st.button("📌 Generate & Execute SQL", use_container_width=False, disabled=not has_dataset):
        question = st.session_state.get("query_input", "").strip()
        if not question:
            st.warning("Please type a question or pick one of the suggestions.")
        elif wake_backend():
            t0 = time.time()
            with st.status("Starting the agent pipeline", expanded=True) as status:
                res, err = run_query(
                    question,
                    table_hint,
                    on_agent=lambda agent: status.update(
                        label=f"Running agent: {agent}",
                        state="running",
                        expanded=True,
                    ),
                )
                if err:
                    status.update(label="The pipeline could not answer", state="error")
                else:
                    status.update(label="Done", state="complete")
            elapsed = round(time.time() - t0, 2)

            if err:
                st.error(err)
            else:
                st.session_state.last_response = res
                st.session_state.chat_history.append({"query": question, "response": res, "time": elapsed})
        else:
            st.error("The demo server is not responding right now. Please try again in a minute.")

    if st.session_state.last_response:
        res = st.session_state.last_response
        st.divider()

        answer_text = html.escape(res.get("answer") or res.get("conclusion") or "Analysis generated successfully.")
        st.markdown(
            f"""
            <div class="glass-card" style="border-left: 4px solid #38BDF8; padding: 22px;">
                <h3 style="color: #7DD3FC; margin-top: 0;">💡 Plain-English answer</h3>
                <p style="font-size: 1.1rem; line-height: 1.6; color: #E6EDF7;">{answer_text}</p>
            </div>
            """,
            unsafe_allow_html=True,
        )

        conf = res.get("confidence") or {}
        if conf:
            st.caption(
                f"Confidence: {conf.get('label', 'n/a')} ({conf.get('score', 'n/a')}). "
                "This is a heuristic (schema match, validation retries, non-empty result), not a measured accuracy."
            )

        st.markdown("#### 💻 Generated SQL query")
        st.code(res.get("sql", "-- No SQL produced"), language="sql")

        st.markdown("#### 📊 Result table")
        data = res.get("data") or res.get("results") or []
        if data:
            st.dataframe(pd.DataFrame(data), use_container_width=True, height=280)
        else:
            st.warning("The query returned zero rows.")

with tab_schema:
    st.markdown("##### 🗺️ Schema")
    if BYOD_ACTIVE:
        if uploaded_dfs:
            for filename, uploaded in st.session_state.uploaded_tables.items():
                df = uploaded["df"]
                st.caption(
                    f"📋 **{filename}** → `{uploaded['table']}` "
                    f"({uploaded.get('rows', len(df)):,} rows; previewing up to 5,000)"
                )
                st.dataframe(df.head(25), use_container_width=True)
        else:
            st.info("No file uploaded yet.")
    else:
        st.caption("The demo database is a small synthetic online store.")
        st.dataframe(
            pd.DataFrame(
                [{"table": t, "columns": ", ".join(cols)} for t, cols in DEMO_SCHEMA.items()]
            ),
            use_container_width=True,
            hide_index=True,
        )
        st.caption("Relationships: " + "  ·  ".join(DEMO_RELATIONSHIPS))

with tab_logs:
    st.markdown("##### 📊 Questions asked in this session")
    if st.session_state.chat_history:
        for idx, log in enumerate(reversed(st.session_state.chat_history)):
            st.markdown(f"**Question #{len(st.session_state.chat_history) - idx}:** `{log['query']}`")
            answer_text = log["response"].get("answer") or log["response"].get("conclusion") or ""
            st.text(f"Answer: {answer_text}")
            with st.expander("Generated SQL query"):
                st.code(log["response"].get("sql", ""), language="sql")
            with st.expander("Result table"):
                data = log["response"].get("data") or log["response"].get("results") or []
                if data:
                    st.dataframe(pd.DataFrame(data), use_container_width=True, height=280)
                else:
                    st.warning("The query returned zero rows.")
            st.caption(f"Time: {log['time']}s")
            st.divider()
    else:
        st.info("No questions asked yet in this session.")

st.caption("Answers are generated by an LLM from a small synthetic dataset. Always check the SQL shown.")
