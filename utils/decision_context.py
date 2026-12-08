"""Compact observed input provenance without changing controller IDs or values."""


def compact_input_context(inputs: list[dict], sources: dict, page_url: str) -> list[dict]:
    result = []
    for value in inputs:
        row = {"input_id": value["id"], "value": value["value"], "source": value["source"]}
        raw = sources.get(value["value"], []) if value["source"] == "observed" else []
        contexts = []
        for source in raw:
            context = {key: source[key] for key in ("role", "url", "parent_url") if source.get(key)}
            if source.get("page_url") and source["page_url"] != page_url:
                context["page_url"] = source["page_url"]
            parent = source.get("parent_name")
            if parent and parent != value["value"]:
                context["parent_name"] = parent[:160]
                if len(parent) > 160:
                    context["parent_name_truncated"] = True
            if context not in contexts:
                contexts.append(context)
        # Prefer direct semantic/link evidence over incidental ancestor text.
        contexts.sort(key=lambda c: (not bool(c.get("url")), c.get("role") not in ("link", "heading", "option")))
        row["observed_sources"] = contexts[:3]
        if len(contexts) > 3:
            row["omitted_source_contexts"] = len(contexts) - 3
        result.append(row)
    return result
