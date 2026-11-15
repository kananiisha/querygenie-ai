import html
import os
import time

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
# Uploading needs a backend that allows it (local development). The public demo backend does not.
ENABLE_UPLOAD = os.getenv("ENABLE_UPLOAD", "false").strip().lower() == "true"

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
st.session_state.setdefault("dataset_mode", "DEMO")  # "DEMO" or "BYOD" (BYOD only when ENABLE_UPLOAD)
st.session_state.setdefault("chat_history", [])
st.session_state.setdefault("last_response", None)
st.session_state.setdefault("uploaded_tables", {})  # file name -> {"df": DataFrame, "table": backend table name}
st.session_state.setdefault("query_input", "")


def clear_query_state():
    st.session_state.last_response = None
    st.session_state.chat_history = []
    st.session_state["query_input"] = ""


def set_mode(mode: str):
    if st.session_state.dataset_mode != mode:
        st.session_state.dataset_mode = mode
        clear_query_state()


def set_question(question: str):
    st.session_state["query_input"] = question


# Helper to generate contextual suggestions from uploaded tables
def get_byod_suggestions(uploaded_dfs):
    default_questions = [
        "What are the top 5 revenue-generating customer regions?",
        "List all orders along with customer name and total amount",
        "Show average order completion time per country",
        "Which products sell the most by revenue?",
        "What is the total sales amount by month?"
    ]

    if not uploaded_dfs:
        return default_questions[:6]

    suggestions = []
    seen = set()

    def add_question(question):
        q = question.strip()
        if q and q not in seen:
            suggestions.append(q)
            seen.add(q)

    for table_name, df in uploaded_dfs.items():
        cols = [str(c).strip() for c in df.columns]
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
        if customer_like:
            add_question(f"List the top customers by {price_like or 'value'} in {table_name}")
        if len(cols) >= 2:
            add_question(f"Show the top 10 rows from {table_name} ordered by {cols[0]}")
        add_question(f"What is the total row count of {table_name}?")
        if not num_cols:
            add_question(f"What are the distinct values in {cat_cols[0] if cat_cols else cols[0]} for {table_name}?")

    if len(suggestions) < 4:
        for q in default_questions:
            add_question(q)

    return suggestions[:10]


# -----------------------------------------------------------------------------
# STYLES
# -----------------------------------------------------------------------------
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap');

    html, body, [class*="css"], .stApp {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
        background-color: #070B14 !important;
        color: #F0F4FF !important;
    }

    header[data-testid="stHeader"] {
        background: transparent !important;
    }

    p, span, label, div, h1, h2, h3, h4, h5, h6, .stMarkdown {
        color: #F0F4FF !important;
    }

    .stCaption, caption, [data-testid="stCaptionContainer"] {
        color: #9CA3AF !important;
    }

    /* Force dark background for code blocks and high contrast text */
    div[data-testid="stCodeBlock"],
    div[data-testid="stCodeBlock"] pre,
    div[data-testid="stCodeBlock"] code,
    .stCodeBlock, code, pre {
        background-color: #0D1320 !important;
        background: #0D1320 !important;
        border: 1px solid rgba(0, 212, 255, 0.3) !important;
        border-radius: 8px !important;
        color: #00D4FF !important;
    }

    div[data-testid="stCodeBlock"] span {
        color: #00D4FF !important;
        font-family: 'JetBrains Mono', monospace !important;
    }

    /* Force dark theme on DataFrames */
    div[data-testid="stDataFrame"],
    div[data-testid="stDataFrame"] > div,
    .stDataFrame, [data-testid="stTable"] {
        background-color: #0D1320 !important;
        background: #0D1320 !important;
        border-radius: 8px !important;
        border: 1px solid rgba(255, 255, 255, 0.1) !important;
    }

    /* Expanders */
    div[data-testid="stExpander"] {
        background-color: #0D1320 !important;
        border: 1px solid rgba(0, 212, 255, 0.2) !important;
        border-radius: 8px !important;
    }

    div[data-testid="stExpander"] summary {
        background-color: #0D1320 !important;
        color: #F0F4FF !important;
    }

    /* Standard Inputs */
    div[data-baseweb="input"] > div,
    div[data-baseweb="select"] > div,
    .stTextInput input,
    .stTextArea textarea,
    .stSelectbox select {
        background-color: #0D1320 !important;
        color: #FFFFFF !important;
        border: 1px solid rgba(0, 212, 255, 0.3) !important;
        border-radius: 8px !important;
    }

    ::placeholder, .stTextInput input::placeholder, .stTextArea textarea::placeholder {
        color: #8E9BAE !important;
        opacity: 1 !important;
    }

    /* File Uploader Dark Theme */
    div[data-testid="stFileUploader"],
    section[data-testid="stFileUploader"],
    div[data-testid="stFileUploadDropzone"],
    div[data-baseweb="file-uploader"] {
        background-color: #0D1320 !important;
        background: #0D1320 !important;
        border: 1px dashed rgba(0, 212, 255, 0.4) !important;
        border-radius: 12px !important;
    }

    div[data-testid="stFileUploader"] *,
    div[data-testid="stFileUploadDropzone"] * {
        background-color: #0D1320 !important;
        color: #9CA3AF !important;
    }

    section[data-testid="stFileUploader"] button,
    div[data-testid="stFileUploadDropzone"] button {
        background: linear-gradient(135deg, #00D4FF 0%, #0099CC 100%) !important;
        color: #070B14 !important;
        font-weight: 700 !important;
        border: none !important;
        border-radius: 8px !important;
    }

    /* Buttons */
    div[data-testid="stFormSubmitButton"] > button,
    .stButton button,
    div.stButton > button {
        background: linear-gradient(135deg, #00D4FF 0%, #0099CC 100%) !important;
        color: #070B14 !important;
        font-weight: 700 !important;
        border: none !important;
        border-radius: 8px !important;
        padding: 10px 18px !important;
        box-shadow: 0 4px 14px rgba(0, 212, 255, 0.25) !important;
        transition: all 0.2s ease-in-out !important;
    }

    div.stButton > button:hover {
        background: linear-gradient(135deg, #33DDFF 0%, #00B8E6 100%) !important;
        transform: translateY(-1px) !important;
        box-shadow: 0 8px 20px rgba(0, 212, 255, 0.45) !important;
    }

    /* Glass Cards */
    .glass-card {
        background: rgba(13, 19, 32, 0.85);
        backdrop-filter: blur(12px);
        border: 1px solid rgba(0, 212, 255, 0.2);
        border-radius: 12px;
        padding: 18px;
        margin-bottom: 16px;
    }

    .stTabs [data-baseweb="tab-list"] {
        gap: 8px;
        background-color: #0D1320;
        padding: 6px;
        border-radius: 10px;
        border: 1px solid rgba(255, 255, 255, 0.08);
    }
    .stTabs [aria-selected="true"] {
        background-color: rgba(0, 212, 255, 0.2) !important;
        color: #00D4FF !important;
        border: 1px solid rgba(0, 212, 255, 0.4) !important;
    }

    section[data-testid="stSidebar"] {
        background-color: #0A0F1D !important;
        border-right: 1px solid rgba(255, 255, 255, 0.08) !important;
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


def run_query(question: str, table_hint: str | None = None):
    """Calls the backend. Returns (result, None) on success or (None, user-facing message) on failure."""
    payload = {"question": question}
    if table_hint:
        payload["table_hint"] = table_hint
    try:
        resp = requests.post(f"{BACKEND_URL}/query", json=payload, timeout=120)
    except requests.exceptions.Timeout:
        return None, "The server took too long to answer. Please try again."
    except Exception:
        return None, "Could not reach the demo server. Please try again in a minute."

    if resp.status_code == 200:
        return resp.json(), None

    try:
        detail = resp.json().get("detail", "")
    except Exception:
        detail = ""
    if resp.status_code == 429:
        return None, detail or "Demo limit reached. Please try again later."
    if resp.status_code == 422:
        return None, "Please enter a valid question."
    return None, detail or "The question could not be processed. Try rephrasing it, or pick a suggested question."


def upload_to_backend(file):
    """Sends a CSV to the backend. Returns (backend table name, None) or (None, message)."""
    try:
        resp = requests.post(
            f"{BACKEND_URL}/upload",
            files={"file": (file.name, file.getvalue(), "text/csv")},
            timeout=300,
        )
    except Exception:
        return None, "Could not reach the server to upload the file."
    if resp.status_code == 200:
        return resp.json().get("table_name"), None
    try:
        return None, resp.json().get("detail", "Upload failed.")
    except Exception:
        return None, "Upload failed."


# -----------------------------------------------------------------------------
# SIDEBAR
# -----------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### ⚡ QueryGenie AI")
    st.caption("Multi-agent natural language to SQL")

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
        <p style="color: #9CA3AF;">A pipeline of agents retrieves the relevant tables, writes a SQL query, validates it, runs it read-only, and explains the result.</p>
    </div>
    """,
    unsafe_allow_html=True,
)

# -----------------------------------------------------------------------------
# DATASET MODE (upload only when the backend allows it)
# -----------------------------------------------------------------------------
if ENABLE_UPLOAD:
    st.markdown("#### ⚙️ Choose dataset")
    col_demo, col_byod = st.columns(2)
    with col_demo:
        st.button("🗄️ Demo database", key="btn_demo", use_container_width=True, on_click=set_mode, args=("DEMO",))
    with col_byod:
        st.button("📤 Upload your own CSV", key="btn_byod", use_container_width=True, on_click=set_mode, args=("BYOD",))
    st.caption(f"Current dataset: **{'Demo database' if st.session_state.dataset_mode == 'DEMO' else 'Your own CSV files'}**")

    if st.session_state.dataset_mode == "BYOD":
        uploaded_files = st.file_uploader(
            "Upload dataset (.csv)",
            type=["csv"],
            accept_multiple_files=True,
            key="main_byod_uploader",
        )
        for file in uploaded_files or []:
            known = st.session_state.uploaded_tables.get(file.name)
            if known and known["size"] == file.size:
                continue  # already uploaded in this session
            with st.spinner(f"Uploading {file.name}..."):
                table, err = upload_to_backend(file)
            if err:
                st.error(f"{file.name}: {err}")
            else:
                st.session_state.uploaded_tables[file.name] = {
                    "df": pd.read_csv(file),
                    "table": table,
                    "size": file.size,
                }
        if st.session_state.uploaded_tables:
            st.success("Ready: " + ", ".join(f"`{n}`" for n in st.session_state.uploaded_tables))

BYOD_ACTIVE = ENABLE_UPLOAD and st.session_state.dataset_mode == "BYOD"
uploaded_dfs = {v["table"]: v["df"] for v in st.session_state.uploaded_tables.values() if v.get("table")}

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
        table_hint = st.selectbox("Table to query", list(uploaded_dfs.keys()))

    if has_dataset:
        st.markdown("##### 💡 Try one of these")
        sug_list = get_byod_suggestions(uploaded_dfs) if BYOD_ACTIVE else DEMO_SUGGESTIONS

        row_size = 2
        for start in range(0, len(sug_list), row_size):
            row_items = sug_list[start:start + row_size]
            cols = st.columns(len(row_items))
            for idx, (col, sug) in enumerate(zip(cols, row_items)):
                with col:
                    st.button(sug, key=f"sug_{start + idx}", use_container_width=True, on_click=set_question, args=(sug,))
        st.markdown("<br>", unsafe_allow_html=True)
    else:
        st.info("Upload a CSV above to start asking questions about it.")

    st.text_area(
        "Ask your question in plain English:",
        height=90,
        placeholder="e.g., Which customers have an order paid by UPI?",
        key="query_input",
    )

    if st.button("📌 Generate & Execute SQL", use_container_width=False, disabled=not has_dataset):
        question = st.session_state.get("query_input", "").strip()
        if not question:
            st.warning("Please type a question or pick one of the suggestions.")
        elif wake_backend():
            t0 = time.time()
            with st.status("Running the pipeline: schema retrieval → SQL generation → validation → execution → explanation", expanded=False) as status:
                res, err = run_query(question, table_hint)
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
            <div class="glass-card" style="border-left: 4px solid #00D4FF; padding: 22px;">
                <h3 style="color: #00D4FF; margin-top: 0;">💡 Answer</h3>
                <p style="font-size: 1.1rem; line-height: 1.6; color: #F0F4FF;">{answer_text}</p>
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

        with st.expander("🔍 Generated SQL and result table", expanded=False):
            st.markdown("##### 💻 Generated SQL")
            st.code(res.get("sql", "-- No SQL produced"), language="sql")

            st.markdown("##### 📊 Result")
            data = res.get("data") or res.get("results") or []
            if data:
                st.dataframe(pd.DataFrame(data), use_container_width=True, height=280)
            else:
                st.warning("The query returned zero rows.")

with tab_schema:
    st.markdown("##### 🗺️ Schema")
    if BYOD_ACTIVE:
        if uploaded_dfs:
            for table_name, df in uploaded_dfs.items():
                st.caption(f"📋 Table: **{table_name}** ({len(df)} rows)")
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
            with st.expander("View SQL"):
                st.code(log["response"].get("sql", ""), language="sql")
            st.caption(f"Time: {log['time']}s")
            st.divider()
    else:
        st.info("No questions asked yet in this session.")

st.caption("Answers are generated by an LLM from a small synthetic dataset. Always check the SQL shown.")