"""Prompt construction: grounded answers must not fall back to general knowledge."""
from app.rag.generator import SUPPORT_PHONE, SYSTEM_PROMPT, generator


def test_system_prompt_forbids_inventing_facts():
    assert "Never invent or guess" in SYSTEM_PROMPT
    assert SUPPORT_PHONE in SYSTEM_PROMPT


def test_with_context_message_includes_context_and_question():
    messages = generator._build_messages("What is a premium?", "[Relevant Info #1]\nA premium is the price.")
    last = messages[-1]

    assert messages[0]["role"] == "system"
    assert last["role"] == "user"
    assert "A premium is the price." in last["content"]
    assert "What is a premium?" in last["content"]
    assert "only the context above" in last["content"]


def test_no_context_message_forbids_general_knowledge_answers():
    last = generator._build_messages("How much is my premium?", "")[-1]["content"]

    assert "No verified knowledge-base information matched" in last
    assert "do NOT answer from general knowledge" in last
    assert SUPPORT_PHONE in last
    assert "general insurance knowledge" not in last
    assert "Knowledge-base context:" not in last


def test_history_is_included_oldest_first_before_the_new_question():
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "second"},
        {"role": "system", "content": "ignored"},
    ]
    messages = generator._build_messages("third", "ctx", history)

    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[1]["content"] == "first"
    assert messages[2]["content"] == "second"
    assert "third" in messages[3]["content"]


def test_braces_in_user_text_do_not_break_formatting():
    messages = generator._build_messages("what is {x}?", "context with {braces}")
    assert "what is {x}?" in messages[-1]["content"]
    assert "context with {braces}" in messages[-1]["content"]

    messages = generator._build_messages("what is {y}?", "")
    assert "what is {y}?" in messages[-1]["content"]
