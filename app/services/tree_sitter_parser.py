import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_html
import tree_sitter_javascript
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from app.schemas.code_intelligence import ApiFlow, CodeLocation, CodeSymbol, StateFinding
from app.services.repository_scanner import SourceDocument


logger = logging.getLogger(__name__)
LANGUAGES = {
    ".js": Language(tree_sitter_javascript.language()),
    ".jsx": Language(tree_sitter_javascript.language()),
    ".ts": Language(tree_sitter_typescript.language_typescript()),
    ".tsx": Language(tree_sitter_typescript.language_tsx()),
}
HTML_LANGUAGE = Language(tree_sitter_html.language())
HTML_TAGS = {
    "a", "abbr", "article", "aside", "audio", "b", "body", "br", "button",
    "canvas", "caption", "code", "dd", "div", "dl", "dt", "em", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "head",
    "header", "hr", "html", "i", "iframe", "img", "input", "label", "li",
    "main", "nav", "ol", "option", "p", "picture", "pre", "section", "select",
    "small", "source", "span", "strong", "style", "svg", "table", "tbody",
    "td", "template", "textarea", "th", "thead", "title", "tr", "ul", "video",
}


@dataclass(frozen=True)
class ImportReference:
    file_path: str
    module: str
    imported_name: str
    local_name: str
    line: int


@dataclass(frozen=True)
class ComponentUse:
    file_path: str
    component_name: str
    line: int


@dataclass(frozen=True)
class StateDeclaration:
    state_name: str
    setter: str | None
    library: str
    initial_value: str | None
    caller: str | None
    location: CodeLocation


@dataclass(frozen=True)
class StateUpdate:
    state_name: str
    setter: str
    caller: str | None
    value_expression: str | None
    reads_state: list[str]
    location: CodeLocation


@dataclass(frozen=True)
class HookDependency:
    hook_name: str
    derived_variable: str | None
    dependencies: list[str]
    caller: str | None
    location: CodeLocation


@dataclass(frozen=True)
class StateUse:
    state_name: str
    owner_component: str | None
    consumer_component: str | None
    use_kind: str
    target_component: str | None
    prop_name: str | None
    location: CodeLocation


@dataclass(frozen=True)
class EventHandler:
    event_name: str
    handler: str
    component: str | None
    location: CodeLocation


@dataclass(frozen=True)
class JSXPropBinding:
    component_name: str
    prop_name: str
    expression: str
    referenced_names: list[str]
    line: int


@dataclass
class ParsedFile:
    file_path: str
    symbols: list[CodeSymbol] = field(default_factory=list)
    imports: list[ImportReference] = field(default_factory=list)
    component_uses: list[ComponentUse] = field(default_factory=list)
    api_flows: list[ApiFlow] = field(default_factory=list)
    state_findings: list[StateFinding] = field(default_factory=list)
    state_declarations: list[StateDeclaration] = field(default_factory=list)
    state_updates: list[StateUpdate] = field(default_factory=list)
    hook_dependencies: list[HookDependency] = field(default_factory=list)
    state_uses: list[StateUse] = field(default_factory=list)
    event_handlers: list[EventHandler] = field(default_factory=list)
    jsx_prop_bindings: list[JSXPropBinding] = field(default_factory=list)
    input_control_locations: list[CodeLocation] = field(default_factory=list)
    parse_error: bool = False
    limitations: list[str] = field(default_factory=list)


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", errors="replace") if node else ""


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


def _location(path: str, node: Node, line_offset: int = 0) -> CodeLocation:
    return CodeLocation(
        file_path=path,
        start_line=node.start_point.row + line_offset + 1,
        end_line=node.end_point.row + line_offset + 1,
    )


def _string_value(node: Node | None) -> str | None:
    if node is None:
        return None
    value = _text(node).strip()
    if node.type == "string" and len(value) >= 2:
        if value.startswith('"'):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value[1:-1]
        return value[1:-1]
    if node.type == "template_string" and "${" not in value:
        return value[1:-1]
    return None


def _member_name(node: Node | None) -> str:
    if node is None:
        return ""
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        return f"{_member_name(obj)}.{_text(prop)}".strip(".")
    return _text(node)


def _ancestor(node: Node, types: set[str]) -> Node | None:
    current: Node | None = node
    while current is not None:
        if current.type in types:
            return current
        current = current.parent
    return None


def _is_exported(node: Node) -> bool:
    return _ancestor(node, {"export_statement"}) is not None


def _first_object_pattern(node: Node | None) -> Node | None:
    if node is None:
        return None
    return next((child for child in _walk(node) if child.type == "object_pattern"), None)


def _pattern_names(node: Node | None) -> list[str]:
    if node is None:
        return []
    names = []
    for child in _walk(node):
        if child.type == "shorthand_property_identifier_pattern":
            names.append(_text(child))
        elif child.type == "pair_pattern":
            name = child.child_by_field_name("key")
            if name:
                names.append(_text(name))
    return list(dict.fromkeys(names))


def _import_references(path: str, statement: Node) -> list[ImportReference]:
    source = _string_value(statement.child_by_field_name("source"))
    if source is None:
        return []
    clause = next((child for child in statement.named_children if child.type == "import_clause"), None)
    if clause is None:
        return []
    result = []
    for child in clause.named_children:
        if child.type == "identifier":
            result.append(ImportReference(path, source, "default", _text(child), statement.start_point.row + 1))
        elif child.type == "named_imports":
            for specifier in child.named_children:
                if specifier.type != "import_specifier":
                    continue
                imported = _text(specifier.child_by_field_name("name"))
                alias = _text(specifier.child_by_field_name("alias"))
                result.append(ImportReference(
                    path, source, imported, alias or imported, statement.start_point.row + 1
                ))
        elif child.type == "namespace_import":
            identifiers = [node for node in child.named_children if node.type == "identifier"]
            if identifiers:
                local = _text(identifiers[-1])
                result.append(ImportReference(path, source, "*", local, statement.start_point.row + 1))
    return result


def _callee(call: Node) -> str:
    return _member_name(call.child_by_field_name("function"))


def _arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return list(arguments.named_children) if arguments else []


def _object_property(node: Node | None, key_name: str) -> Node | None:
    if node is None or node.type != "object":
        return None
    for child in node.named_children:
        if child.type == "pair" and _text(child.child_by_field_name("key")).strip("'\"") == key_name:
            return child.child_by_field_name("value")
    return None


def _containing_symbol(
    node: Node, symbols: list[CodeSymbol], line_offset: int = 0
) -> str | None:
    line = node.start_point.row + line_offset + 1
    containing = [
        symbol for symbol in symbols
        if symbol.start_line <= line <= symbol.end_line
    ]
    return min(containing, key=lambda symbol: symbol.end_line - symbol.start_line).name if containing else None


def _extract_symbols(path: str, root: Node, line_offset: int, vue: bool) -> list[CodeSymbol]:
    symbols: list[CodeSymbol] = []
    exported_names = _exported_names(root)
    for node in _walk(root):
        name_node = node.child_by_field_name("name")
        kind = None
        name = _text(name_node)
        if node.type in {"function_declaration", "generator_function_declaration"} and name:
            kind = "function"
        elif node.type == "class_declaration" and name:
            kind = "class"
        elif node.type == "method_definition" and name:
            kind = "method"
        elif node.type in {"interface_declaration", "type_alias_declaration", "enum_declaration"} and name:
            kind = "type"
        elif node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            variable_name = _text(node.child_by_field_name("name"))
            if (
                variable_name and value
                and value.type in {"arrow_function", "function_expression"}
            ):
                kind = "function"
                name = variable_name
                node = value
            elif (
                variable_name and value and value.type == "call_expression"
                and _callee(value).split(".")[-1] == "defineStore"
            ):
                kind = "composable"
                name = variable_name
        if kind is None or not name:
            continue
        if any(s.file_path == path and s.name == name and s.start_line == node.start_point.row + line_offset + 1 for s in symbols):
            continue
        if kind == "function" and name.startswith("use"):
            kind = "composable" if vue else "hook"
        if kind == "function" and name[:1].isupper() and any(
            child.type in {"jsx_element", "jsx_self_closing_element"}
            for child in _walk(node)
        ):
            kind = "component"
        if kind == "class" and name[:1].isupper() and any(
            child.type in {"jsx_element", "jsx_self_closing_element"}
            for child in _walk(node)
        ):
            kind = "component"
        parameters = node.child_by_field_name("parameters")
        props = _pattern_names(_first_object_pattern(parameters))
        hooks = []
        for child in _walk(node):
            if child.type == "call_expression":
                call_name = _callee(child).split(".")[-1]
                if call_name.startswith("use"):
                    hooks.append(call_name)
        symbols.append(CodeSymbol(
            file_path=path,
            start_line=node.start_point.row + line_offset + 1,
            end_line=node.end_point.row + line_offset + 1,
            name=name,
            kind=kind,
            exported=_is_exported(node) or name in exported_names,
            props=props,
            hooks=list(dict.fromkeys(hooks)),
        ))
    if vue:
        component_name = re.sub(
            r"(^|[-_])([a-z])",
            lambda match: match.group(2).upper(),
            Path(path).stem,
        )
        if not any(symbol.name == component_name for symbol in symbols):
            symbols.append(CodeSymbol(
                file_path=path,
                start_line=1,
                end_line=max((node.end_point.row for node in _walk(root)), default=0) + line_offset + 1,
                name=component_name,
                kind="component",
                exported=True,
            ))
    return symbols


def _exported_names(root: Node) -> set[str]:
    names = set()
    for node in _walk(root):
        if node.type != "export_statement":
            continue
        for child in node.named_children:
            if child.type == "identifier":
                names.add(_text(child))
            elif child.type == "export_clause":
                for specifier in child.named_children:
                    if specifier.type == "export_specifier":
                        exported = specifier.child_by_field_name("name")
                        if exported:
                            names.add(_text(exported))
    return names


def _imports(path: str, root: Node, line_offset: int = 0) -> list[ImportReference]:
    references = []
    for node in _walk(root):
        if node.type != "import_statement":
            continue
        references.extend(
            ImportReference(
                item.file_path, item.module, item.imported_name, item.local_name,
                item.line + line_offset,
            )
            for item in _import_references(path, node)
        )
    return references


def _jsx_uses(path: str, root: Node, line_offset: int = 0) -> list[ComponentUse]:
    uses = []
    for node in _walk(root):
        if node.type not in {"jsx_opening_element", "jsx_self_closing_element"}:
            continue
        name = _member_name(node.child_by_field_name("name")).split(".")[0]
        if name and name[:1].isupper():
            uses.append(ComponentUse(path, name, node.start_point.row + line_offset + 1))
    return uses


def _html_parts(root: Node):
    script_nodes = []
    template_nodes = []
    for node in _walk(root):
        if node.type not in {"element", "script_element"}:
            continue
        tag = next((child for child in _walk(node) if child.type == "tag_name"), None)
        if tag is None:
            continue
        tag_name = _text(tag).lower()
        if tag_name == "script" or node.type == "script_element":
            script_nodes.append(node)
        elif tag_name == "template" and node.type == "element":
            template_nodes.append(node)
    return script_nodes, template_nodes


def _script_configuration(script_node: Node) -> tuple[str, bool]:
    start = next((child for child in script_node.named_children if child.type == "start_tag"), None)
    lang = "js"
    setup = False
    if start:
        for attribute in start.named_children:
            if attribute.type != "attribute":
                continue
            name_node = next(
                (child for child in attribute.named_children if child.type == "attribute_name"), None
            )
            value_node = next(
                (child for child in attribute.named_children if child.type == "attribute_value"), None
            )
            name = _text(name_node).lower()
            if name == "setup":
                setup = True
            elif name == "lang" and value_node:
                lang = _text(value_node).strip("'\"").lower()
    return lang, setup


def _vue_template_uses(path: str, template_nodes: list[Node]) -> list[ComponentUse]:
    uses = []
    for template in template_nodes:
        for node in _walk(template):
            if node.type not in {"start_tag", "self_closing_tag"}:
                continue
            tag = next((child for child in node.named_children if child.type == "tag_name"), None)
            name = _text(tag)
            if name and name.lower() not in HTML_TAGS and (
                "-" in name or name[:1].isupper()
            ):
                uses.append(ComponentUse(path, name, node.start_point.row + 1))
    return uses


def _input_controls(
    path: str, roots: list[tuple[Node, int]], vue_templates: list[Node] | None = None,
) -> list[CodeLocation]:
    locations = []
    for root, line_offset in roots:
        for node in _walk(root):
            if node.type not in {"jsx_opening_element", "jsx_self_closing_element"}:
                continue
            tag = _member_name(node.child_by_field_name("name")).lower()
            if tag in {"input", "textarea", "select"}:
                locations.append(_location(path, node, line_offset))
    for template in vue_templates or []:
        for node in _walk(template):
            if node.type not in {"start_tag", "self_closing_tag"}:
                continue
            tag = next((child for child in node.named_children if child.type == "tag_name"), None)
            if _text(tag).lower() in {"input", "textarea", "select"}:
                locations.append(_location(path, node))
    return locations


def _api_flows(
    path: str, root: Node, symbols: list[CodeSymbol], line_offset: int = 0
) -> list[ApiFlow]:
    flows = []
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        callee = _callee(node)
        lower = callee.lower()
        method = None
        library = None
        endpoint_node = None
        args = _arguments(node)
        if lower == "fetch":
            library = "fetch"
            endpoint_node = args[0] if args else None
            method_node = _object_property(args[1] if len(args) > 1 else None, "method")
            method = _string_value(method_node) or "GET"
        elif lower in {"axios", "axios.request", "api.request", "client.request"}:
            library = lower.split(".")[0]
            config = args[0] if args else None
            endpoint_node = _object_property(config, "url") or _object_property(config, "baseURL")
            method = _string_value(_object_property(config, "method"))
        elif "." in lower:
            obj, property_name = lower.rsplit(".", 1)
            if property_name in {"get", "post", "put", "patch", "delete"} and obj in {
                "axios", "ky", "api", "client", "http", "httpclient", "request",
            }:
                library = "axios" if obj == "axios" else "ky" if obj == "ky" else obj
                method = property_name.upper()
                endpoint_node = args[0] if args else None
        if library is None:
            continue
        endpoint = _string_value(endpoint_node)
        response_variable = None
        declarator = _ancestor(node, {"variable_declarator"})
        if declarator:
            response_variable = _text(declarator.child_by_field_name("name")) or None
        request_parameters = []
        config = args[1] if len(args) > 1 else None
        if config and config.type == "object":
            request_parameters = [
                _text(child.child_by_field_name("key"))
                for child in config.named_children if child.type == "pair"
            ]
        caller = _containing_symbol(node, symbols, line_offset)
        flows.append(ApiFlow(
            library=library,
            method=method.upper() if method else None,
            endpoint=endpoint,
            caller=caller,
            response_variable=response_variable,
            request_parameters=request_parameters,
            location=_location(path, node, line_offset),
            evidence="static_call" if endpoint else "inferred_endpoint",
        ))
    return flows


def _state_findings(
    path: str,
    root: Node,
    symbols: list[CodeSymbol],
    imports: list[ImportReference],
    vue: bool,
    line_offset: int = 0,
) -> list[StateFinding]:
    imported_from = {item.local_name: item.module for item in imports}
    findings = []
    patterns = {
        "useState": ("React", "useState"),
        "useReducer": ("React", "useReducer"),
        "useContext": ("React", "useContext"),
        "useSelector": ("Redux", "useSelector"),
        "useDispatch": ("Redux", "useDispatch"),
        "createSlice": ("Redux Toolkit", "createSlice"),
        "configureStore": ("Redux Toolkit", "configureStore"),
        "create": ("Zustand", "create"),
        "useStore": ("Zustand", "useStore"),
        "mapState": ("Vuex", "mapState"),
        "mapGetters": ("Vuex", "mapGetters"),
        "mapActions": ("Vuex", "mapActions"),
        "mapMutations": ("Vuex", "mapMutations"),
        "ref": ("Vue", "ref"),
        "reactive": ("Vue", "reactive"),
        "computed": ("Vue", "computed"),
        "watch": ("Vue", "watch"),
        "watchEffect": ("Vue", "watchEffect"),
        "provide": ("Vue", "provide"),
        "inject": ("Vue", "inject"),
        "defineStore": ("Pinia", "defineStore"),
        "storeToRefs": ("Pinia", "storeToRefs"),
        "createStore": ("Vuex", "createStore"),
        "useQuery": ("TanStack Query", "useQuery"),
        "useMutation": ("TanStack Query", "useMutation"),
    }
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        call_name = _callee(node).split(".")[-1]
        if call_name not in patterns:
            continue
        library, pattern = patterns[call_name]
        module = imported_from.get(call_name, "")
        if call_name in {"useState", "useReducer", "useContext"} and module and module != "react":
            continue
        if call_name in {"ref", "reactive", "computed", "watch", "watchEffect", "provide", "inject"}:
            if not vue and module != "vue":
                continue
        if call_name == "defineStore" and module and "pinia" not in module:
            continue
        if call_name == "storeToRefs" and module and "pinia" not in module:
            continue
        if call_name in {"createStore", "mapState", "mapGetters", "mapActions", "mapMutations"}:
            if module and "vuex" not in module and "pinia" not in module:
                continue
            if "pinia" in module:
                library = "Pinia"
        if call_name == "useStore" and "vuex" in module:
            library = "Vuex"
        if call_name == "useStore" and module and "zustand" not in module and "vuex" not in module:
            continue
        if call_name in {"useQuery", "useMutation"}:
            library = "Vue Query" if module == "@tanstack/vue-query" or module == "vue-query" else "React Query"
        declarator = _ancestor(node, {"variable_declarator"})
        variable_node = declarator.child_by_field_name("name") if declarator else None
        state_name = None
        updater = None
        if variable_node:
            if variable_node.type == "array_pattern":
                parts = [_text(child) for child in variable_node.named_children]
                state_name = parts[0] if parts else None
                updater = parts[1] if len(parts) > 1 else None
            elif variable_node.type == "identifier":
                state_name = _text(variable_node)
        findings.append(StateFinding(
            library=library,
            pattern=pattern,
            state_name=state_name,
            updater=updater,
            caller=_containing_symbol(node, symbols, line_offset),
            location=_location(path, node, line_offset),
            evidence="static_declaration" if declarator else "static_call",
        ))
    return findings


def _state_declarations(
    path: str,
    root: Node,
    symbols: list[CodeSymbol],
    imports: list[ImportReference],
    vue: bool,
    line_offset: int,
) -> list[StateDeclaration]:
    imported_from = {item.local_name: item.module for item in imports}
    declarations = []
    supported = {"useState", "useReducer", "ref", "reactive"}
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        hook_name = _callee(node).split(".")[-1]
        if hook_name not in supported:
            continue
        module = imported_from.get(hook_name, "")
        if hook_name in {"useState", "useReducer"} and module and module != "react":
            continue
        if hook_name in {"ref", "reactive"} and not vue and module != "vue":
            continue
        declarator = _ancestor(node, {"variable_declarator"})
        name_node = declarator.child_by_field_name("name") if declarator else None
        if name_node is None:
            continue
        args = _arguments(node)
        if hook_name in {"useState", "useReducer"} and name_node.type == "array_pattern":
            names = [_text(child) for child in name_node.named_children]
            state_name = names[0] if names else ""
            setter = names[1] if len(names) > 1 else None
            initial_node = args[1] if hook_name == "useReducer" and len(args) > 1 else (
                args[0] if args else None
            )
            library = "React"
        elif hook_name in {"ref", "reactive"} and name_node.type == "identifier":
            state_name = _text(name_node)
            setter = None
            initial_node = args[0] if args else None
            library = "Vue"
        else:
            continue
        declarations.append(StateDeclaration(
            state_name=state_name,
            setter=setter,
            library=library,
            initial_value=_text(initial_node) or None,
            caller=_containing_symbol(node, symbols, line_offset),
            location=_location(path, declarator, line_offset),
        ))
    return declarations


def _state_updates(
    path: str,
    root: Node,
    symbols: list[CodeSymbol],
    declarations: list[StateDeclaration],
    line_offset: int,
) -> list[StateUpdate]:
    setter_to_state: dict[str, str] = {}
    for declaration in declarations:
        if declaration.setter:
            setter_to_state.setdefault(declaration.setter, declaration.state_name)
    state_names = {item.state_name for item in declarations}
    updates = []
    for node in _walk(root):
        state_name = None
        setter = ""
        value_node = None
        if node.type == "call_expression":
            setter = _callee(node).split(".")[-1]
            state_name = setter_to_state.get(setter)
            if state_name is None:
                continue
            args = _arguments(node)
            value_node = args[0] if args else None
        elif node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            setter = _text(left)
            state_name = setter if setter in state_names else None
            if state_name is None:
                continue
            value_node = node.child_by_field_name("right")
            setter = "direct_assignment"
        else:
            continue
        value_expression = _text(value_node) or None
        reads_state = []
        if value_node:
            reads_state = list(dict.fromkeys(
                _text(child) for child in _walk(value_node)
                if child.type == "identifier" and _text(child) in state_names
            ))
        updates.append(StateUpdate(
            state_name=state_name,
            setter=setter,
            caller=_containing_symbol(node, symbols, line_offset),
            value_expression=value_expression,
            reads_state=reads_state,
            location=_location(path, node, line_offset),
        ))
    return updates


def _hook_dependencies(
    path: str, root: Node, symbols: list[CodeSymbol], line_offset: int
) -> list[HookDependency]:
    supported = {
        "useEffect", "useLayoutEffect", "useMemo", "useCallback",
        "computed", "watch", "watchEffect",
    }
    results = []
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        name = _callee(node).split(".")[-1]
        if name not in supported:
            continue
        args = _arguments(node)
        dependency_array = args[-1] if args and args[-1].type == "array" else None
        dependencies = list(dict.fromkeys(
            _text(child) for child in _walk(dependency_array)
            if child.type == "identifier"
        )) if dependency_array else []
        declarator = _ancestor(node, {"variable_declarator"})
        result_node = declarator.child_by_field_name("name") if declarator else None
        results.append(HookDependency(
            hook_name=name,
            derived_variable=_text(result_node) or None,
            dependencies=dependencies,
            caller=_containing_symbol(node, symbols, line_offset),
            location=_location(path, node, line_offset),
        ))
    return results


def _jsx_bindings(
    path: str,
    root: Node,
    symbols: list[CodeSymbol],
    declarations: list[StateDeclaration],
    line_offset: int,
) -> tuple[list[StateUse], list[EventHandler], list[JSXPropBinding]]:
    state_names = {item.state_name for item in declarations}
    owners = {item.state_name: item.caller for item in declarations}
    symbol_names = {item.name for item in symbols}
    state_uses: list[StateUse] = []
    events: list[EventHandler] = []
    props: list[JSXPropBinding] = []
    seen_uses = set()
    for node in _walk(root):
        if node.type == "jsx_attribute":
            attribute_name = _text(node.named_children[0]) if node.named_children else ""
            expression = next(
                (child for child in node.named_children if child.type == "jsx_expression"),
                None,
            )
            if expression is None:
                continue
            expression_names = list(dict.fromkeys(
                _text(child) for child in _walk(expression) if child.type == "identifier"
            ))
            opening = node.parent
            target_component = _member_name(
                opening.child_by_field_name("name")
            ) if opening else ""
            referenced_handlers = [
                name for name in expression_names if name in symbol_names
            ]
            if attribute_name.lower().startswith("on"):
                for handler in referenced_handlers:
                    events.append(EventHandler(
                        event_name=attribute_name,
                        handler=handler,
                        component=_containing_symbol(opening or node, symbols, line_offset),
                        location=_location(path, node, line_offset),
                    ))
            props.append(JSXPropBinding(
                component_name=target_component,
                prop_name=attribute_name,
                expression=_text(expression),
                referenced_names=expression_names,
                line=node.start_point.row + line_offset + 1,
            ))
            if attribute_name.lower().startswith("on"):
                continue
            for name in expression_names:
                if name not in state_names:
                    continue
                use_kind = "prop"
                key = (name, node.start_point.row, use_kind, target_component, attribute_name)
                if key in seen_uses:
                    continue
                seen_uses.add(key)
                state_uses.append(StateUse(
                    state_name=name,
                    owner_component=owners.get(name),
                    consumer_component=_containing_symbol(node, symbols, line_offset),
                    use_kind=use_kind,
                    target_component=target_component or None,
                    prop_name=attribute_name,
                    location=_location(path, expression, line_offset),
                ))
        elif node.type == "jsx_expression" and not _ancestor(node, {"jsx_attribute"}):
            names = list(dict.fromkeys(
                _text(child) for child in _walk(node) if child.type == "identifier"
            ))
            for name in names:
                if name not in state_names:
                    continue
                key = (name, node.start_point.row, "render", None, None)
                if key in seen_uses:
                    continue
                seen_uses.add(key)
                state_uses.append(StateUse(
                    state_name=name,
                    owner_component=owners.get(name),
                    consumer_component=_containing_symbol(node, symbols, line_offset),
                    use_kind="render",
                    target_component=None,
                    prop_name=None,
                    location=_location(path, node, line_offset),
                ))
    return state_uses, events, props


def parse_source(document: SourceDocument) -> ParsedFile:
    path = document.file_path
    parsed = ParsedFile(path)
    source_bytes = document.content.encode("utf-8")
    extension = Path(path).suffix.lower()
    vue = extension == ".vue"
    if vue:
        html_tree = Parser(HTML_LANGUAGE).parse(source_bytes)
        if html_tree.root_node.has_error:
            parsed.parse_error = True
            parsed.limitations.append("Vue SFC HTML/template syntax contains parse errors.")
        script_nodes, templates = _html_parts(html_tree.root_node)
        parsed.component_uses.extend(_vue_template_uses(path, templates))
        script_roots = []
        for script in script_nodes:
            raw = next((child for child in script.named_children if child.type == "raw_text"), None)
            if raw is None:
                continue
            lang, _ = _script_configuration(script)
            parser_language = (
                Language(tree_sitter_typescript.language_typescript())
                if lang in {"ts", "tsx"}
                else Language(tree_sitter_javascript.language())
            )
            script_bytes = raw.text
            script_tree = Parser(parser_language).parse(script_bytes)
            line_offset = raw.start_point.row
            if script_tree.root_node.has_error:
                parsed.parse_error = True
                parsed.limitations.append("Vue SFC script syntax contains parse errors.")
            script_roots.append((script_tree.root_node, line_offset))
    else:
        language = LANGUAGES.get(extension)
        if language is None:
            parsed.limitations.append(f"Unsupported source extension: {extension}")
            return parsed
        tree = Parser(language).parse(source_bytes)
        if tree.root_node.has_error:
            parsed.parse_error = True
            parsed.limitations.append("Source syntax contains Tree-sitter parse errors.")
        script_roots = [(tree.root_node, 0)]

    parsed.input_control_locations.extend(
        _input_controls(path, script_roots, templates if vue else None)
    )
    for root, line_offset in script_roots:
        symbols = _extract_symbols(path, root, line_offset, vue)
        imports = _imports(path, root, line_offset)
        parsed.symbols.extend(symbols)
        parsed.imports.extend(imports)
        if not vue:
            parsed.component_uses.extend(_jsx_uses(path, root, line_offset))
        parsed.api_flows.extend(_api_flows(path, root, symbols, line_offset))
        parsed.state_findings.extend(_state_findings(
            path, root, symbols, imports, vue, line_offset,
        ))
        declarations = _state_declarations(
            path, root, symbols, imports, vue, line_offset,
        )
        parsed.state_declarations.extend(declarations)
        parsed.state_updates.extend(_state_updates(
            path, root, symbols, declarations, line_offset,
        ))
        parsed.hook_dependencies.extend(_hook_dependencies(
            path, root, symbols, line_offset,
        ))
        if not vue:
            uses, events, bindings = _jsx_bindings(
                path, root, symbols, declarations, line_offset,
            )
            parsed.state_uses.extend(uses)
            parsed.event_handlers.extend(events)
            parsed.jsx_prop_bindings.extend(bindings)

    if vue:
        component = next((s for s in parsed.symbols if s.kind == "component"), None)
        if component:
            props = []
            emits = []
            for root, _ in script_roots:
                for node in _walk(root):
                    if node.type == "call_expression":
                        call_name = _callee(node).split(".")[-1]
                        if call_name in {"defineProps", "defineEmits"}:
                            values = [
                                _text(child.child_by_field_name("name"))
                                for child in _walk(node) if child.type == "property_signature"
                            ]
                            (props if call_name == "defineProps" else emits).extend(filter(None, values))
                    if node.type == "pair":
                        key = _text(node.child_by_field_name("key")).strip("'\"")
                        if key in {"props", "emits"}:
                            value = node.child_by_field_name("value")
                            values = [
                                _string_value(child) or _text(child.child_by_field_name("key"))
                                for child in _walk(value) if child.type in {"string", "pair"}
                            ] if value else []
                            (props if key == "props" else emits).extend(filter(None, values))
            component.props = list(dict.fromkeys(props))
            component.emits = list(dict.fromkeys(emits))
    return parsed
