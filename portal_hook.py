"""Connection point for the LYN portal.

The same code runs in two places:
- The public app (lyn-xml-validator.streamlit.app): fixes and downloads only.
  No callback is set, so nothing is saved anywhere.
- Inside the LYN portal (after login): the portal puts a save callback in
  st.session_state, so downloading the fixed file also saves it for the employer.
"""
import streamlit as st

SESSION_KEY = "_lyn_portal_save"
AKA_RATES_KEY = "_lyn_portal_aka_rates"


def embedded() -> bool:
    return callable(st.session_state.get(SESSION_KEY))


def on_fixed_download(info: dict) -> None:
    callback = st.session_state.get(SESSION_KEY)
    if callable(callback):
        callback(info)


def aka_rates(employer_ids: list[str]) -> list[dict]:
    """שיעורי אובדן כושר מדוחות המענים בפורטל (בקישור הציבורי – אין)."""
    provider = st.session_state.get(AKA_RATES_KEY)
    if not callable(provider):
        return []
    try:
        return provider(list(employer_ids)) or []
    except Exception as exc:
        st.warning(f"לא ניתן לטעון שיעורי אובדן כושר מהפורטל: {exc}")
        return []
