"""Opt-in Streamlit entry point for the Jev lab checkout."""
import streamlit as st

from jev_lab.ui import render


st.navigation([
    st.Page("app.py", title="引用查核", default=True),
    st.Page("pages/1_Document_conversion.py", title="整篇論文查核", url_path="Document_conversion"),
    st.Page(render, title="Jev 實驗", url_path="Jev_experiment"),
]).run()
