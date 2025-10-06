from datetime import datetime
from typing import Any, Dict


def merge_profile(existing_profile: Dict[str, Any], new_fields: Dict[str, Any]) -> Dict[str, Any]:
    """
    Minimal merge: shallow update for primitives and dicts, extend lists uniquely.
    Sets last_updated to now (ISO format).
    """
    if not new_fields:
        result = dict(existing_profile)
        result["last_updated"] = datetime.utcnow().isoformat()
        return result

    merged = dict(existing_profile)
    for key, value in new_fields.items():
        if value is None:
            continue
        existing = merged.get(key)

        # If incoming is a list
        if isinstance(value, list):
            if isinstance(existing, list):
                merged[key] = existing + [v for v in value if v not in existing]
            elif isinstance(existing, dict):
                # Convert existing dict to list and append new list items
                new_list = [existing] + [v for v in value if v != existing]
                merged[key] = new_list
            else:
                merged[key] = value

        # If incoming is a dict
        elif isinstance(value, dict):
            if isinstance(existing, dict):
                updated = dict(existing)
                updated.update(value)
                merged[key] = updated
            elif isinstance(existing, list):
                # Append dict into existing list if not present
                new_list = list(existing)
                if value not in new_list:
                    new_list.append(value)
                merged[key] = new_list
            else:
                merged[key] = value

        # Otherwise (primitive), override
        else:
            merged[key] = value

    merged["last_updated"] = datetime.utcnow().isoformat()
    return merged


