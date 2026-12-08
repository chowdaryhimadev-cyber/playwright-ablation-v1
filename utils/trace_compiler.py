"""Compile observed actions and state transitions; never invent application code."""
import json
from urllib.parse import urlsplit


def find_parent_role(node, target_roles=('listitem', 'article', 'region', 'row', 'group', 'navigation', 'menubar', 'banner', 'header', 'contentinfo', 'dialog', 'main')):
    """Walk up the AX tree to find the nearest container with a target role."""
    current = getattr(node, 'parent', None)
    while current:
        if getattr(current, 'role', None) in target_roles:
            return current
        current = getattr(current, 'parent', None)
    return None


def get_unique_anchor_in_container(container, exclude_name=None):
    """
    Find a unique, stable identifier within the container.
    Priority: accessible name > inline text > descendant text
    """
    if not container:
        return None
    import unicodedata
    def readable(value):
        if not value:
            return None
        value = ''.join(c for c in value if unicodedata.category(c) != 'Co').strip()
        if not 1 < len(value) < 80 or not any(c.isalnum() for c in value):
            return None
        excluded = ''.join(c for c in (exclude_name or '') if unicodedata.category(c) != 'Co').strip()
        if value.casefold() == excluded.casefold():
            return None
        return value

    def find_descendant_anchor(node, depth=0):
        if depth > 4:
            return None
        for child in getattr(node, 'children', []):
            leaf_cell = getattr(child, 'role', '') == 'cell' and not getattr(child, 'children', [])
            if leaf_cell or getattr(child, 'role', '') not in ('button', 'checkbox', 'radio', 'switch', 'img', 'cell', 'generic', 'link'):
                child_name = readable(getattr(child, 'name', None) or getattr(child, 'inline_text', None))
                if child_name:
                    return child_name
            desc = find_descendant_anchor(child, depth + 1)
            if desc:
                return desc
        return None

    anchor = find_descendant_anchor(container)
    if anchor:
        return anchor
    return readable(getattr(container, 'inline_text', None))


def derive_locator_with_context(target_info: dict, container: dict = None, index: int = None) -> str:
    """
    Generate locators that are scoped to their semantic container or disambiguated.
    This prevents button ambiguity when multiple identical buttons exist (e.g. Remove / Delete).
    """
    q = lambda value: json.dumps(value, ensure_ascii=True)
    role = target_info.get("role")
    name = target_info.get("name")
    if role == 'generic' and name and target_info.get('interactive_text'):
        text = target_info.get('dom_text', name)
        root = f'this.root.getByRole({q(container["role"])}).filter({{ hasText: {q(container["anchor"])} }})' if container and container.get('role') and container.get('anchor') else 'this.root'
        expression = f'{root}.getByText({q(text)}, {{ exact: true }})'
        if index is not None:
            expression += f'.nth({index})'
        return expression
    if not role or role in ("text", "generic"):
        raise ValueError("TRACE_COMPILER_GAP: semantic target required")

    if not container and target_info.get("container"):
        container = target_info.get("container")

    import re
    badge_match = re.match(r'^(.+?)\s*\(\d[\d,.kKmM]*\)$', name) if isinstance(name, str) and role in ('link', 'tab', 'menuitem', 'button') else None
    if badge_match:
        base_esc = re.escape(badge_match.group(1).strip()).replace('/', '\\/')
        name_opt = f'name: /^{base_esc}(?:\\s*\\(\\d[\\d,.kKmM]*\\))?$/i'
    elif name:
        name_opt = f'name: {q(name)}, exact: true'
    else:
        name_opt = ''

    if container and container.get("role") and container.get("anchor"):
        c_role = container["role"]
        c_anchor = container["anchor"]
        if name_opt:
            expr = f'this.root.getByRole({q(c_role)}).filter({{ hasText: {q(c_anchor)} }}).getByRole({q(role)}, {{ {name_opt} }})'
        else:
            expr = f'this.root.getByRole({q(c_role)}).filter({{ hasText: {q(c_anchor)} }}).getByRole({q(role)})'
    elif name_opt:
        expr = f'this.root.getByRole({q(role)}, {{ {name_opt} }})'
    else:
        expr = f'this.root.getByRole({q(role)})'

    if index is not None and not container:
        expr = f'{expr}.nth({index})'
    elif not container and target_info.get("observed_count", 1) > 1:
        idx = target_info.get("observed_index", 0)
        expr = f'{expr}.nth({idx})'

    return expr


def compile_trace(trace: dict, class_name: str, requirements: list, numeric_plan=None) -> dict:
    q = lambda value: json.dumps(value, ensure_ascii=True)
    actions = trace.get("actions", [])
    if trace.get("status") != "observed" or not actions:
        raise ValueError("TRACE_COMPILER_GAP: complete interactive trace required")
    getters, body = [], []
    checks = 0
    if any(a.get('target', {}).get('role') == 'link' and a.get('target', {}).get('url') for a in actions):
        getters.append('''  async clickObservedLink(locator: import('@playwright/test').Locator): Promise<void> {
    const source = new URL(this.page.url());
    const href = await locator.getAttribute('href');
    const destination = href ? new URL(href, source) : null;
    await locator.click();
    const current = new URL(this.page.url());
    if (destination && destination.origin === source.origin && !destination.username && !destination.password &&
        destination.pathname !== source.pathname && current.pathname === source.pathname &&
        current.search === source.search && current.hash !== source.hash) {
      await this.page.goto(destination.href, { waitUntil: 'domcontentloaded' });
    }
  }''')

    def locator(target, prop, container=None, index=None):
        expression = derive_locator_with_context(target, container=container, index=index)
        getters.append(f'  get {prop}() {{ return {expression}; }}')
        return f'pageObj.{prop}'

    if numeric_plan:
        from utils.trace_numeric_plan import validate_plan
        validate_plan(numeric_plan, check_observed=False)
        getters.append("""  async numericValue(locator: import('@playwright/test').Locator, index: number, input: boolean): Promise<number> {
    const text = input ? await locator.inputValue() : await locator.textContent();
    const values = (text ?? '').match(/-?\\d+(?:,\\d{3})*(?:\\.\\d+)?/g);
    if (!values || index >= values.length) throw new Error('Required numeric evidence missing');
    const value = Number(values[index].replace(/,/g, ''));
    if (!Number.isFinite(value)) throw new Error('Invalid numeric evidence');
    return value;
  }""")
    for i, action in enumerate(actions):
        if action['action'] == 'reload':
            baseline = action.get('persistence_baseline', [])
            if not baseline:
                raise ValueError('TRACE_COMPILER_GAP: reload lacks persistence evidence')
            body.append('  await page.reload({ waitUntil: "domcontentloaded" });')
            identities = {}
            for row in baseline:
                identity = (row['role'], row['name'])
                identities[identity] = identities.get(identity, 0) + 1
            for n, ((role, name), count) in enumerate(identities.items()):
                persisted = locator({'role': role, 'name': name}, f'persisted{i}_{n}')
                body += ['  // [PROVENANCE: GENERAL_PROPERTY] pre-reload observed state must persist',
                         f'  await expect({persisted}).toHaveCount({count});']
                checks += 1
            continue
        target = action["target"]
        container = target.get("container")
        count, index = target.get("observed_count", 1), target.get("observed_index", 0)
        if count < 1 or not 0 <= index < count:
            raise ValueError("TRACE_COMPILER_GAP: invalid target occurrence")
        if container:
            loc = locator(target, f'action{i}', container=container)
            target_loc = loc
        else:
            loc = locator(target, f'action{i}')
            target_loc = f'{loc}.nth({index})' if count > 1 else loc
        body += ['  // [PROVENANCE: OBSERVED_BASELINE] observed target availability',
                 f'  await expect({target_loc}).toBeVisible();']
        if count > 1 and not container:
            loc = target_loc
        transitions = []
        delta = action.get("rendered_control_delta", {})
        semantic = action.get("semantic_delta", {})
        for old in delta.get("removed", []):
            candidates = [new for new in delta.get("added", [])
                          if all(old.get(k) == new.get(k) for k in ("role", "ariaLabel", "title"))]
            if len(candidates) != 1:
                continue
            new = candidates[0]
            if sum(all(other.get(k) == old.get(k) for k in ("role", "ariaLabel", "title"))
                   for other in delta.get("removed", [])) != 1:
                continue
            def bound(control, side):
                name = control.get("ariaLabel") or control.get("text", "").strip()
                matches = [row for row in semantic.get(side, [])
                           if row.get("role") == control.get("role") and row.get("name") == name]
                return matches[0] if len(matches) == 1 else None
            old_target, new_target = bound(old, "removed"), bound(new, "added")
            if not old_target or not new_target or old.get("textContent") == new.get("textContent"):
                continue
            if not old.get("textContent") or not new.get("textContent"):
                continue

            is_target_mutation = (old_target.get("role") == target.get("role") and old_target.get("name") == target.get("name"))

            if container:
                before = locator(old_target, f'before{i}_{len(transitions)}', container=container)
                after = locator(new_target, f'after{i}_{len(transitions)}', container=container)
            else:
                before = locator(old_target, f'before{i}_{len(transitions)}')
                if is_target_mutation and count > 1:
                    after = locator(new_target, f'after{i}_{len(transitions)}', index=index)
                else:
                    after = locator(new_target, f'after{i}_{len(transitions)}')

                if old_target.get("role") == target.get("role") and old_target.get("name") == target.get("name") and count > 1:
                    before = f'{before}.nth({index})'
                if not is_target_mutation and new_target.get("role") == target.get("role") and new_target.get("name") == target.get("name") and count > 1:
                    after = f'{after}.nth({index})'
            transitions.append((before, after, old["textContent"], new["textContent"]))
        for before, after, old_text, new_text in transitions:
            body += ['  // [PROVENANCE: OBSERVED_BASELINE] recorded pre-action content',
                     f'  await expect({before}).toHaveText({q(old_text)});']
        numeric_checks = []
        if numeric_plan and i == len(actions) - 1:
            fields = {field["id"]: field for field in numeric_plan["fields"]}
            used = {ref for check in numeric_plan["checks"] for term in check["terms"] for ref in term}
            for ref in sorted(used):
                field = fields[ref]
                field_loc = locator(field["target"], f'numericBefore{ref}')
                body.append(f'  const value{ref} = await pageObj.numericValue({field_loc}, {field["index"]}, {str(field["input"]).lower()});')
            for n, check in enumerate(numeric_plan["checks"]):
                field = fields[check["after"]]
                field_loc = locator(field["target"], f'numericAfter{n}')
                expected = " + ".join("(" + " * ".join(f'value{ref}' for ref in term) + ")" for term in check["terms"])
                numeric_checks += ['  // [PROVENANCE: GENERAL_PROPERTY] inferred arithmetic relationship; evidence and rationale in assertion plan',
                    f'  await expect.poll(() => pageObj.numericValue({field_loc}, {field["index"]}, {str(field["input"]).lower()})).toBeCloseTo({expected}, 2);']
        kind = action["action"]
        if kind == "click":
            body.append('  // [PROVENANCE: OBSERVED_BASELINE] client-side hydration readiness before interaction')
            body.append(f'  await expect({loc}).toBeEnabled();')
            if target.get('role') == 'link' and target.get('url'):
                body.append(f'  await pageObj.clickObservedLink({loc});')
            else:
                body.append(f'  await {loc}.click();')
        elif kind == "type":
            body.append(f'  await {loc}.clear();')
            val = action["value"]
            import re
            if action.get('credential_env') in ('TEST_USERNAME', 'TEST_PASSWORD'):
                body.append(f'  await {loc}.fill(process.env.{action["credential_env"]} ?? "");')
            elif re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', val):
                body.append(f'  await {loc}.fill(process.env.TEST_EMAIL ?? "");')
            else:
                body.append(f'  await {loc}.fill({q(val)});')
            if action.get("submit"):
                body.append(f'  await {loc}.press("Enter");')
        elif kind == "select":
            body.append(f'  await {loc}.selectOption({q(action["option_value"])});')
        else:
            raise ValueError("TRACE_COMPILER_GAP: unsupported action " + kind)
        body.extend(numeric_checks)
        for before, after, old_text, new_text in transitions:
            body += ['  // [PROVENANCE: OBSERVED_BASELINE] actual recorded post-action state change; not independent business correctness',
                     f'  await expect({after}).toHaveText({q(new_text)});']
            checks += 1
        for h, heading in enumerate(action.get("observed_primary_headings", [])):
            heading_loc = locator(heading, f'heading{i}_{h}')
            body += ['  // [PROVENANCE: OBSERVED_BASELINE] observed destination identity',
                     f'  await expect({heading_loc}).toHaveText({q(heading["name"])});']
            checks += 1
        if action.get("before_url") != action.get("after_url"):
            dest_url = action.get("after_url", "")
            parsed_dest = urlsplit(dest_url)
            dest_path = parsed_dest.path
            before_path = urlsplit(action.get("before_url", "")).path
            if dest_path and dest_path != "/" and dest_path != before_path:
                clean_path = dest_path.strip("/")
                if clean_path:
                    import re
                    body += ['  // [PROVENANCE: OBSERVED_BASELINE] observed route destination continuity',
                             f'  await expect(page).toHaveURL(new RegExp({q(re.escape(clean_path))}));']
                    checks += 1
        if not transitions and not delta.get("removed") and not action.get("observed_primary_headings"):
            added_candidates = []
            for a_idx, added_ctrl in enumerate(delta.get("added", [])):
                name = added_ctrl.get("ariaLabel") or added_ctrl.get("text", "").strip()
                role = added_ctrl.get("role")
                if role and name and role not in ("text", "generic") and len(name) <= 60:
                    matches = [row for row in semantic.get("added", [])
                               if row.get("role") == role and row.get("name") == name]
                    if len(matches) == 1:
                        added_candidates.append((a_idx, added_ctrl, matches[0]))

            def candidate_priority(c):
                ctrl_name = (c[1].get("ariaLabel") or c[1].get("text", "")).strip().lower()
                is_ambiguous = ctrl_name in ("delete", "remove", "close", "cancel")
                return (1 if is_ambiguous else 0, c[0])

            added_candidates.sort(key=candidate_priority)
            for a_idx, added_ctrl, added_target in added_candidates:
                added_container = added_target.get("container")
                added_loc = locator(added_target, f'added{i}_{a_idx}', container=added_container)
                body += ['  // [PROVENANCE: OBSERVED_BASELINE] observed newly appeared element',
                         f'  await expect({added_loc}).toBeVisible();']
                checks += 1
                break
        if not checks and semantic.get("added"):
            for s_idx, added_sem in enumerate(semantic.get("added", [])):
                s_role = added_sem.get("role")
                s_name = (added_sem.get("name") or "").strip()
                if not s_name or len(s_name) > 100:
                    continue
                if s_role in ("heading", "alert", "status"):
                    loc_prop = f'appeared_{s_role}{i}_{s_idx}'
                    loc_expr = f'this.root.getByRole({q(s_role)}, {{ name: {q(s_name)}, exact: true }})'
                    getters.append(f'  get {loc_prop}() {{ return {loc_expr}; }}')
                    body += ['  // [PROVENANCE: OBSERVED_BASELINE] observed newly appeared element',
                             f'  await expect(pageObj.{loc_prop}).toHaveText({q(s_name)});']
                    checks += 1
                    break
                elif s_role in ("paragraph", "text", "generic") and len(s_name) >= 10:
                    loc_prop = f'appeared_text{i}_{s_idx}'
                    loc_expr = f'this.root.getByText({q(s_name)})'
                    getters.append(f'  get {loc_prop}() {{ return {loc_expr}; }}')
                    body += ['  // [PROVENANCE: OBSERVED_BASELINE] observed newly appeared element',
                             f'  await expect(pageObj.{loc_prop}).toHaveText({q(s_name)});']
                    checks += 1
                    break
    if not checks:
        raise ValueError("TRACE_COMPILER_GAP: no unambiguous observed control transition")
    entry = urlsplit(actions[0]["before_url"])
    path = entry.path or "/"
    if entry.query:
        path += "?" + entry.query
    pom = "import { BasePage } from './BasePage';\n" + f'export class {class_name} extends BasePage {{\n  public readonly path = {q(path)};\n' + "\n".join(getters) + "\n}\n"
    ids = [r.get("req_id", r.get("id")) for r in requirements if isinstance(r, dict)]
    if len(ids) != 1 or not ids[0]:
        raise ValueError("TRACE_COMPILER_GAP: one connected requirement required")
    spec = "import { test, expect } from '@playwright/test';\n" + f"import {{ {class_name} }} from '../pages/{class_name}';\n"
    spec += f'test({q(ids[0] + ": observed workflow regression")}, async ({{ page }}) => {{\n  const pageObj = new {class_name}(page);\n  await pageObj.goto();\n' + "\n".join(body) + "\n});\n"
    return {"pom_code": pom, "playwright_code": spec}
