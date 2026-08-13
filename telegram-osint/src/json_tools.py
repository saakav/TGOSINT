import json


class JsonExtractionError(ValueError):
    pass


def _first_object(text: str) -> str | None:
    """Return the first balanced JSON-like object without touching string content."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _remove_trailing_commas(candidate: str) -> str:
    """Remove commas before } or ] outside strings; never alter string data."""
    result: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(candidate):
        char = candidate[index]
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < len(candidate) and candidate[lookahead].isspace():
                lookahead += 1
            if lookahead < len(candidate) and candidate[lookahead] in "}]":
                index += 1
                continue
        result.append(char)
        index += 1
    return "".join(result)


def extract_json(raw_response: str) -> dict:
    """Extract and parse one object. Comments remain invalid by design."""
    if not raw_response or not raw_response.strip():
        raise JsonExtractionError("Модель вернула пустой ответ")
    candidate = _first_object(raw_response.strip())
    if candidate is None:
        raise JsonExtractionError("В ответе модели не найден JSON-объект")
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as original_error:
        repaired = _remove_trailing_commas(candidate)
        if repaired == candidate:
            raise JsonExtractionError(f"Некорректный JSON: {original_error.msg}") from original_error
        try:
            parsed = json.loads(repaired)
        except json.JSONDecodeError as repaired_error:
            raise JsonExtractionError(f"Некорректный JSON после безопасного исправления: {repaired_error.msg}") from repaired_error
    if not isinstance(parsed, dict):
        raise JsonExtractionError("JSON верхнего уровня должен быть объектом")
    return parsed
