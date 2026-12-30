"""Login check. Users come from the APP_USERS environment variable, never from the code.

Format: APP_USERS=name1:password1,name2:password2
If it is empty, nobody can log in.
"""
import base64
import binascii
import hmac
import os


def _users() -> dict:
    pairs = (item.split(":", 1) for item in os.getenv("APP_USERS", "").split(",") if ":" in item)
    return {name.strip(): password.strip() for name, password in pairs if name.strip() and password.strip()}


def check_login(username: str, password: str) -> bool:
    expected = _users().get(username)
    matches = hmac.compare_digest((expected or "-").encode(), password.encode())
    return expected is not None and matches


def check_basic_header(header: str) -> bool:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        username, _, password = base64.b64decode(value, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return check_login(username, password)


CHALLENGE = {"WWW-Authenticate": 'Basic realm="Restricted"'}


def require_login() -> str:
    """Stops the Streamlit page until a valid user has signed in. Returns the user name."""
    import streamlit as st

    if st.session_state.get("login_user"):
        return st.session_state["login_user"]
    with st.form("sign_in"):
        st.subheader("Sign in")
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in"):
            if check_login(username, password):
                st.session_state["login_user"] = username
                st.rerun()
            st.error("Wrong username or password.")
    st.stop()
