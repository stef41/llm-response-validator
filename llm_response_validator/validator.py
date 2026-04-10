"""Core validation engine for LLM responses."""

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class ValidationError(Exception):
    """Raised when validation fails in ensure()."""
    def __init__(self, errors):
        self.errors = errors
        super().__init__("Validation failed: " + "; ".join(errors))


@dataclass
class ValidationResult:
    """Result of validating data against a schema."""
    valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    cleaned_data: Any = None


def repair_json(text):
    """Attempt to fix common JSON errors from LLMs.

    Fixes: trailing commas, single quotes, unquoted keys, missing brackets.
    """
    if not text or not isinstance(text, str):
        return text

    s = text.strip()

    # Fix single quotes -> double quotes (careful with apostrophes)
    # Only replace quotes that look like JSON delimiters
    if "'" in s and '"' not in s:
        s = s.replace("'", '"')

    # Fix trailing commas before } or ]
    s = re.sub(r',\s*([}\]])', r'\1', s)

    # Fix unquoted keys: {key: "value"} -> {"key": "value"}
    s = re.sub(r'{\s*([a-zA-Z_]\w*)\s*:', r'{"\1":', s)
    s = re.sub(r',\s*([a-zA-Z_]\w*)\s*:', r', "\1":', s)

    # Fix missing closing brackets
    open_braces = s.count('{') - s.count('}')
    open_brackets = s.count('[') - s.count(']')
    if open_braces > 0:
        s += '}' * open_braces
    if open_brackets > 0:
        s += ']' * open_brackets

    # Fix True/False/None -> true/false/null
    s = re.sub(r'\bTrue\b', 'true', s)
    s = re.sub(r'\bFalse\b', 'false', s)
    s = re.sub(r'\bNone\b', 'null', s)

    return s


def extract_json(text, default=None):
    """Extract JSON from LLM output that may contain markdown, text, etc.

    Handles:
    - ```json ... ``` code blocks
    - ``` ... ``` code blocks
    - Bare JSON objects/arrays
    - JSON embedded in paragraphs

    Returns parsed dict/list, or default if extraction fails.
    """
    if not text or not isinstance(text, str):
        return default

    # Try direct parse first
    try:
        return json.loads(text.strip())
    except (json.JSONDecodeError, ValueError):
        pass

    # Try code block: ```json ... ``` or ``` ... ```
    code_block = re.search(r'```(?:json)?\s*\n?(.*?)\n?\s*```', text, re.DOTALL)
    if code_block:
        try:
            return json.loads(code_block.group(1).strip())
        except (json.JSONDecodeError, ValueError):
            repaired = repair_json(code_block.group(1).strip())
            try:
                return json.loads(repaired)
            except (json.JSONDecodeError, ValueError):
                pass

    # Try to find JSON object: first { to last }
    brace_match = re.search(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', text, re.DOTALL)
    if brace_match:
        try:
            return json.loads(brace_match.group(0))
        except (json.JSONDecodeError, ValueError):
            repaired = repair_json(brace_match.group(0))
            try:
                return json.loads(repaired)
            except (json.JSONDecodeError, ValueError):
                pass

    # Try to find JSON array: first [ to last ]
    bracket_match = re.search(r'\[.*\]', text, re.DOTALL)
    if bracket_match:
        try:
            return json.loads(bracket_match.group(0))
        except (json.JSONDecodeError, ValueError):
            repaired = repair_json(bracket_match.group(0))
            try:
                return json.loads(repaired)
            except (json.JSONDecodeError, ValueError):
                pass

    # Last resort: repair entire text and try
    repaired = repair_json(text.strip())
    try:
        return json.loads(repaired)
    except (json.JSONDecodeError, ValueError):
        return default


def _validate_field(value, schema, path=""):
    """Validate a single field against its schema definition."""
    errors = []
    warnings = []
    cleaned = value

    expected_type = schema.get("type", "any")

    # Type checking and coercion
    type_map = {
        "string": str, "str": str,
        "int": int, "integer": int,
        "float": float, "number": float,
        "bool": bool, "boolean": bool,
        "list": list, "array": list,
        "dict": dict, "object": dict,
    }

    if expected_type != "any" and expected_type in type_map:
        target_type = type_map[expected_type]
        if not isinstance(value, target_type):
            # Try coercion
            try:
                if target_type == int and isinstance(value, (str, float)):
                    cleaned = int(float(value))
                elif target_type == float and isinstance(value, (str, int)):
                    cleaned = float(value)
                elif target_type == bool and isinstance(value, (str, int)):
                    if isinstance(value, str):
                        cleaned = value.lower() in ("true", "1", "yes")
                    else:
                        cleaned = bool(value)
                elif target_type == str and not isinstance(value, str):
                    cleaned = str(value)
                    warnings.append("{}: coerced {} to string".format(path, type(value).__name__))
                else:
                    errors.append("{}: expected {}, got {}".format(
                        path, expected_type, type(value).__name__))
                    return cleaned, errors, warnings
            except (ValueError, TypeError):
                errors.append("{}: cannot convert {} to {}".format(
                    path, repr(value)[:50], expected_type))
                return cleaned, errors, warnings

    # Enum check
    if "enum" in schema:
        if cleaned not in schema["enum"]:
            errors.append("{}: value {} not in allowed values {}".format(
                path, repr(cleaned)[:50], schema["enum"]))

    # Range checks for numbers
    if isinstance(cleaned, (int, float)):
        if "min" in schema and cleaned < schema["min"]:
            errors.append("{}: {} < min ({})".format(path, cleaned, schema["min"]))
        if "max" in schema and cleaned > schema["max"]:
            errors.append("{}: {} > max ({})".format(path, cleaned, schema["max"]))

    # Length checks for strings/lists
    if isinstance(cleaned, (str, list)):
        if "min_length" in schema and len(cleaned) < schema["min_length"]:
            errors.append("{}: length {} < min_length ({})".format(
                path, len(cleaned), schema["min_length"]))
        if "max_length" in schema and len(cleaned) > schema["max_length"]:
            errors.append("{}: length {} > max_length ({})".format(
                path, len(cleaned), schema["max_length"]))

    # Pattern check for strings
    if isinstance(cleaned, str) and "pattern" in schema:
        if not re.match(schema["pattern"], cleaned):
            errors.append("{}: does not match pattern {}".format(path, schema["pattern"]))

    # Nested list items
    if isinstance(cleaned, list) and "items" in schema:
        item_schema = schema["items"]
        new_items = []
        for i, item in enumerate(cleaned):
            item_path = "{}[{}]".format(path, i)
            c, e, w = _validate_field(item, item_schema, item_path)
            new_items.append(c)
            errors.extend(e)
            warnings.extend(w)
        cleaned = new_items

    # Nested dict properties
    if isinstance(cleaned, dict) and "properties" in schema:
        sub_result = _validate_dict(cleaned, schema["properties"], path)
        errors.extend(sub_result.errors)
        warnings.extend(sub_result.warnings)
        if sub_result.cleaned_data:
            cleaned = sub_result.cleaned_data

    return cleaned, errors, warnings


def _validate_dict(data, schema, prefix=""):
    """Validate a dict against a field schema dict."""
    errors = []
    warnings = []
    cleaned = dict(data) if data else {}

    for field_name, field_schema in schema.items():
        path = "{}.{}".format(prefix, field_name) if prefix else field_name
        required = field_schema.get("required", False)
        has_default = "default" in field_schema

        if field_name not in data:
            if required and not has_default:
                errors.append("Missing required field: {}".format(path))
            elif has_default:
                cleaned[field_name] = field_schema["default"]
            continue

        value = data[field_name]
        c, e, w = _validate_field(value, field_schema, path)
        cleaned[field_name] = c
        errors.extend(e)
        warnings.extend(w)

    return ValidationResult(
        valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        cleaned_data=cleaned,
    )


def validate(data, schema):
    """Validate a dict against a schema.

    Args:
        data: Dict to validate
        schema: Schema definition dict

    Returns:
        ValidationResult
    """
    if not isinstance(data, dict):
        return ValidationResult(
            valid=False,
            errors=["Expected dict, got {}".format(type(data).__name__)],
            cleaned_data=data,
        )

    return _validate_dict(data, schema)


def ensure(text_or_data, schema, default=None):
    """Extract JSON from text (if string), validate, and return cleaned data.

    Raises ValidationError if validation fails.

    Args:
        text_or_data: LLM output string or already-parsed dict
        schema: Schema to validate against

    Returns:
        Cleaned and validated data
    """
    if isinstance(text_or_data, str):
        data = extract_json(text_or_data, default=default)
        if data is None:
            raise ValidationError(["Could not extract JSON from text"])
    else:
        data = text_or_data

    result = validate(data, schema)
    if not result.valid:
        raise ValidationError(result.errors)

    return result.cleaned_data
