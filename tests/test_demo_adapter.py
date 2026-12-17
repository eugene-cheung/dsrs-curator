"""Check local demo protocol translation without contacting a model."""

from demo.ollama_adapter import translate_request, translate_response


def test_schema_and_prompt_are_preserved():
    schema = {"type": "object", "properties": {"intent": {"type": "string"}}}
    messages = [{"role": "user", "content": "Count Apple shares"}]
    raw = {"model": "qwen3.5:2b", "messages": messages,
           "guided_json": schema, "max_tokens": 512, "temperature": 0}
    result = translate_request(raw)
    assert result["format"] == schema
    assert result["messages"] == messages
    assert result["options"]["num_predict"] == 512
    assert result["stream"] is False
    assert result["think"] is False
    assert "guided_json" in raw


def test_response_preserves_generated_content_and_usage():
    result = translate_response({"model": "qwen3.5:2b",
        "message": {"content": '{"intent":"rank"}'},
        "prompt_eval_count": 100, "eval_count": 20, "done_reason": "stop"})
    assert result["choices"][0]["message"]["content"] == '{"intent":"rank"}'
    assert result["usage"]["total_tokens"] == 120
