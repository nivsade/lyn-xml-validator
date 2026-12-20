"""Connection point for the LYN portal.

The same code runs in two places:
- The public app (lyn-xml-validator.streamlit.app): fixes and downloads only.
  No callback is set, so nothing is saved anywhere.
- Inside the LYN portal (after login): the portal puts a save callback in
  st.session_state, so downloading the fixed file also saves it for the employer.
"""
import streamlit as st

SESSION_KEY = "_lyn_portal_save"


def embedded() -> bool:
    return callable(st.session_state.get(SESSION_KEY))


def on_fixed_download(info: dict) -> None:
    callback = st.session_state.get(SESSION_KEY)
    if callable(callback):
        callback(info)
