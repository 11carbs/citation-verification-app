"""讓「系統建議值」跟著條件走，但不要蓋掉使用者自己填的數字。

為什麼需要：Streamlit 的 widget 一旦帶了 ``key``，``value=`` 就只在第一次有效，
之後一律以 ``st.session_state[key]`` 為準。「本次模型 HTTP 請求上限」正是這種
widget——它有 key，所以把「本次查核幾筆」從 5 調到 69 之後，上限還停在依 5 筆
算出來的 45，跑到第十幾筆就被自己的費用煞車擋下來，而畫面只會說「請求上限
已達」，看不出是筆數沒有帶上去。

但 key 不能拿掉：沒有 key 的話，建議值一變就是新的 widget，使用者手填的上限
會被系統建議值靜默蓋掉，而那是真實模式唯一的費用煞車。

所以要能分辨「這個值是系統填的」還是「使用者自己填的」：把上一次塞進去的
建議值記在另一個 session key，下次比對得起來才敢改。
"""

from __future__ import annotations


def follow_suggestion(state, key: str, suggested: int) -> bool:
    """建議值變了就更新，但只在使用者沒動過的時候。回傳有沒有真的改。

    ``state`` 是 ``st.session_state``（或任何可以用 ``[]`` 存取、有 ``get``
    的對照表）。``key`` 是 widget 的 key，``suggested`` 是這一次算出來的建議值。
    """
    memory = f"{key}_auto"
    previous = state.get(memory)
    current = state.get(key)
    changed = False
    # current is None：widget 還沒出現過，交給 widget 自己的 value= 處理即可，
    # 但建議值仍要記下來，否則下一輪會把它誤認成使用者填的。
    if current is not None and current == previous and current != suggested:
        state[key] = suggested
        changed = True
    state[memory] = suggested
    return changed
