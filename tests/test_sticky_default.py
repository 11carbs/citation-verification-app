"""系統建議值要跟著條件走，但不可以蓋掉使用者自己填的數字。"""

from src.sticky_default import follow_suggestion


def test_the_first_render_only_remembers_the_suggestion():
    """widget 還沒出現過時交給它自己的 value= 處理，但建議值要記下來，
    否則下一輪會把它誤認成使用者填的。"""
    state = {}
    assert follow_suggestion(state, "cap", 45) is False
    assert "cap" not in state
    assert state["cap_auto"] == 45


def test_an_untouched_value_follows_the_new_suggestion():
    """把查核筆數從 5 調到 69，上限不跟著走的話會跑到一半被自己的煞車擋下來。"""
    state = {}
    follow_suggestion(state, "cap", 45)
    state["cap"] = 45          # widget 以 value=45 建立
    assert follow_suggestion(state, "cap", 621) is True
    assert state["cap"] == 621


def test_a_value_the_user_typed_is_never_overwritten():
    state = {}
    follow_suggestion(state, "cap", 45)
    state["cap"] = 45
    state["cap"] = 100         # 使用者自己改成 100
    assert follow_suggestion(state, "cap", 45) is False
    assert state["cap"] == 100
    # 之後就算建議值變了也不碰使用者的數字
    assert follow_suggestion(state, "cap", 621) is False
    assert state["cap"] == 100


def test_zero_counts_as_a_value_the_user_typed():
    """0 代表「不限」，是使用者的明確選擇，不可以被建議值換掉。"""
    state = {}
    follow_suggestion(state, "cap", 45)
    state["cap"] = 0
    assert follow_suggestion(state, "cap", 621) is False
    assert state["cap"] == 0


def test_the_same_suggestion_twice_changes_nothing():
    state = {}
    follow_suggestion(state, "cap", 45)
    state["cap"] = 45
    assert follow_suggestion(state, "cap", 45) is False
    assert state["cap"] == 45
