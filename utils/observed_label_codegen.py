"""Bind simple field-label regexes to boundaries in observed text."""
import re


def anchor_observed_labels(source: str, observed_rows: list[dict]) -> str:
    labels = set()
    for row in observed_rows:
        text = row.get("name", "")
        if not isinstance(text, str):
            continue
        match = re.match(r"^\s*([\w \-]+:)", text)
        if match:
            labels.add(match.group(1).strip().casefold())

    pattern = re.compile(r"(\bthis(?:\.root)?\.getByText\()/([\w \-]+:)/(i?)(\))")
    def bind(match):
        label = match.group(2)
        if label.casefold() not in labels:
            return match.group(0)
        return match.group(1) + "/^" + label + "/" + match.group(3) + match.group(4)
    return pattern.sub(bind, source)
