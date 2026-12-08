"""Deterministic, evidence-only input/field compatibility for workflow actions."""
import re
from pydantic import BaseModel, ConfigDict


class FieldEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    type: str = ''
    name: str = ''
    id: str = ''
    autocomplete: str = ''
    label: str = ''
    placeholder: str = ''
    value: str = ''


def credential_hints(text):
    result = {'username': [], 'password': []}
    active = None
    for raw in text.splitlines():
        line = raw.strip()
        match = re.fullmatch(r'(?:accepted\s+)?(usernames?|passwords?)(?:\s+(?:are|for\s+all\s+users))?\s*[:：]\s*(.*)', line, re.I)
        if match:
            active = 'password' if match[1].lower().startswith('password') else 'username'
            line = match[2].strip()
            if not line:
                continue
        elif not active or not line or re.search(r'\s', line):
            active = None
            continue
        if line and len(line) <= 128 and line.casefold() not in ('username', 'password'):
            result[active].append(line)
            if match or active == 'password':
                active = None
    return {key: list(dict.fromkeys(values)) for key, values in result.items()}


def field_kind(target):
    if target.get('credential_context') is False:
        return ''
    meta = target.get('field', {})
    label = ' '.join(str(v) for v in [target.get('name', ''), *(v for k,v in meta.items() if k != 'value')]).lower()
    if meta.get('type') == 'password' or re.search(r'\bpassword\b', label):
        return 'password'
    if meta.get('autocomplete') == 'username' or re.search(r'\buser\s*name\b|\busername\b', label):
        return 'username'
    return ''


def field_matches_label(field: str, label: str) -> bool:
    f = field.strip().casefold()
    l = label.strip().casefold()
    if f in l or l in f:
        return True
    if f in ('otp', 'pin') and any(k in l for k in ('one-time', 'otp', 'verification', 'code', 'pin')):
        return True
    if any(k in f for k in ('promo', 'coupon', 'discount')) and any(k in l for k in ('promo', 'coupon', 'discount', 'code')):
        return True
    return False


def eligible_input_ids(target, inputs, hints, intent):
    kind = field_kind(target)
    if kind:
        values = hints.get(kind, [])
        return [item['id'] for item in inputs if item['value'] in values]
    requested = re.findall(
        r'\b(?:set|enter|change|update|add|type)\s+(?:the\s+)?([\w\s]+?)\s+(?:to\s+)?[\'"]?([A-Za-z0-9_.\-]+)[\'"]?(?:\s+(?:and|then|with|to|\&)|$|,)',
        intent,
        re.I,
    )
    label = ' '.join(str(v) for v in [target.get('name', ''), *(v for k,v in target.get('field', {}).items() if k != 'value')]).casefold()
    
    # Pillar 2: Decoupled Lexical Action Dispatcher
    # When explicit workflow literals are specified in prompt quotes or arguments,
    # constrain typing to those explicit literals to prevent picking up random page anchor tokens.
    explicit_ids = [item['id'] for item in inputs if item.get('source') == 'explicit']
    pool = [item for item in inputs if item['id'] in explicit_ids] if explicit_ids else inputs

    allowed = []
    for item in pool:
        matching = [field for field, value in requested if value == item['value']]
        if not matching:
            matching = [field for field, _ in requested]
        if matching and not any(field_matches_label(field, label) for field in matching):
            if target.get('role') != 'spinbutton' and target.get('field', {}).get('type') != 'number':
                continue
        allowed.append(item['id'])
    return allowed or [item['id'] for item in inputs]


def numeric_input_goals(intent):
    matches = re.findall(
        r'\b(?:set|enter|change|update|add|type)\s+(?:the\s+)?([\w\s]+?)\s+(?:to\s+)?[\'"]?([A-Za-z0-9_.\-]+)[\'"]?(?:\s+(?:and|then|with|to|\&)|$|,)',
        intent,
        re.I,
    )
    return [{'field': field.strip(), 'value': value.strip()} for field, value in matches]


def input_goal_observed(goal, targets):
    from decimal import Decimal, InvalidOperation
    for target in targets:
        meta = target.get('field', {})
        label = ' '.join([target.get('name', ''), *(str(v) for k,v in meta.items() if k != 'value')]).casefold()
        if not field_matches_label(goal['field'], label):
            continue
        val_str = str(meta.get('value', '')).strip().casefold()
        goal_str = str(goal['value']).strip().casefold()
        if val_str and val_str == goal_str:
            return True
        try:
            if Decimal(meta.get('value', '')) == Decimal(goal['value']):
                return True
        except (InvalidOperation, TypeError, ValueError):
            pass
    return False


def observed_link_recovery(before, after, destination):
    """Only an interrupted, same-origin observed link; never infer a route."""
    from urllib.parse import urlsplit, urljoin
    source, current = urlsplit(before), urlsplit(after)
    target = urlsplit(urljoin(before, destination))
    def origin(url):
        return url.scheme, url.hostname, url.port or (443 if url.scheme == 'https' else 80)
    return (source.scheme in ('http', 'https') and not target.username and not target.password
        and origin(source) == origin(current) == origin(target)
        and source.path == current.path and source.query == current.query
        and source.fragment != current.fragment and target.path != source.path)


def destructive_control_forbidden(target, intent):
    purpose = re.sub(r'[_-]+', ' ', target.get('name', '') + ' ' + target.get('purpose_evidence', ''))
    positive = re.split(r'\bdo not\b', intent, flags=re.I)[0]
    return bool(re.search(r'\b(delete|trash|remove)\b', purpose, re.I)
                and not re.search(r'\b(delete|remove)\b', positive, re.I))


class FilterObligations:
    """Track requested, live-labelled filter inputs and apply/reset actions."""
    def __init__(self, intent):
        self.intent = re.split(r'\bdo not\b', intent, flags=re.I)[0]
        self.enabled = bool(re.search(r'\bfilter\b', self.intent, re.I))
        self.reset_required = bool(re.search(r'\b(clear|reset)\s+(?:the\s+)?filters\b', self.intent, re.I))
        self.required, self.observed, self.initial, self.expected = {}, set(), {}, {}
        self.applied = self.reset = False
        self.active = None

    def observe(self, targets, authentication_form):
        if not self.enabled or authentication_form:
            return
        if not any(t['role'] == 'button' and re.search(r'\b(search|apply|filter)\b', t['name'], re.I) for t in targets):
            return
        if self.active:
            matches = [t['name'] for t in targets if t['role'] == 'option' and re.search(r'\b'+re.escape(t['name'])+r'\b', self.intent, re.I)]
            if len(matches) == 1:
                self.expected[self.active] = matches[0].casefold()
        for target in targets:
            if target['role'] not in ('textbox', 'searchbox', 'generic'):
                continue
            meta = target.get('field', {})
            label = meta.get('label') or meta.get('placeholder') or target.get('context', '')
            label = label.strip().rstrip('*').strip()
            if not label or not re.search(r'\b'+re.escape(label)+r'\b', self.intent, re.I):
                continue
            key = label.casefold()
            self.required[key] = label
            value = meta.get('value', '') if target['role'] != 'generic' else target.get('dom_text', target['name'])
            value = re.sub(r'[\ue000-\uf8ff]', '', value).strip()
            self.initial.setdefault(key, value)
            if value and value != self.initial[key] and (key not in self.expected or value.casefold() == self.expected[key]):
                self.observed.add(key)

    def action(self, target):
        if not self.enabled:
            return
        if target['role'] == 'generic':
            key = target.get('context', '').strip().casefold()
            if key in self.required:
                self.active = key
        if target['role'] == 'button':
            if re.search(r'\b(search|apply|filter)\b', target['name'], re.I) and self.required and set(self.required) <= self.observed:
                self.applied = True
            if re.search(r'\b(reset|clear)\b', target['name'], re.I) and self.applied:
                self.reset = True

    def premature_action(self, target):
        if not self.enabled or not self.required or target['role'] != 'button':
            return False
        if re.search(r'\b(search|apply|filter)\b', target['name'], re.I):
            return not set(self.required) <= self.observed and not self.applied
        if re.search(r'\b(reset|clear)\b', target['name'], re.I):
            return self.reset_required and not self.applied
        return False

    def complete(self):
        return not self.enabled or (bool(self.required) and self.applied and (not self.reset_required or self.reset))

    def state(self):
        pending = [label for key,label in self.required.items() if key not in self.observed]
        next_step = ('set_fields' if pending else 'apply_filters' if not self.applied else
                     'clear_filters' if self.reset_required and not self.reset else 'complete')
        return {'required_fields': list(self.required.values()), 'observed_fields': sorted(self.observed),
                'applied': self.applied, 'clear_after_apply_required': self.reset_required, 'reset_observed': self.reset,
                'pending_fields': pending, 'next_obligation': next_step}
