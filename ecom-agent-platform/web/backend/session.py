"""服务端会话存储（按 cookie 里的 sid 隔离）。

前后端分离后，浏览器只持有会话 ID（HttpOnly 会话不需要本地存业务数据）；
所有业务状态（模块一结果、模块二 store / 审批 / 账本、模块三/四数据集）留在后端内存，
与原来 Streamlit 的 st.session_state 语义一致：刷新页面数据仍在、服务重启即清空。
"""
from __future__ import annotations

import secrets
import threading
from typing import Optional

COOKIE_NAME = "mitia_sid"


class Session:
    def __init__(self, sid: str) -> None:
        self.sid = sid
        self.state: dict = {}
        self.lock = threading.RLock()


_SESSIONS: dict[str, Session] = {}
_LOCK = threading.Lock()


def get_session(sid: Optional[str]) -> Session:
    with _LOCK:
        s = _SESSIONS.get(sid) if sid else None
        if s is None:
            new_sid = sid if sid else secrets.token_hex(16)
            s = Session(new_sid)
            _SESSIONS[new_sid] = s
        return s
