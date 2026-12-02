"""Small Boolean query parser shared by providers and local screening."""
import re

LEX = re.compile(r'\s*(?:(?P<phrase>(?:[A-Za-z_]+:)?"[^"\n]+")|(?P<paren>[()])|(?P<word>[^\s()"]+))')


def parse(query):
    parts, at = [], 0
    while at < len(query.strip()):
        match = LEX.match(query.strip(), at)
        if not match:
            raise ValueError("检索式含未闭合的引号")
        parts.append(match.group(0).strip())
        at = match.end()
    index = 0

    def atom():
        nonlocal index
        if index >= len(parts):
            raise ValueError("检索式缺少操作数")
        token = parts[index]; index += 1
        if token == '(':
            node = expression()
            if index >= len(parts) or parts[index] != ')':
                raise ValueError("检索式括号不完整")
            index += 1
            return node
        if token == 'NOT':
            return ('NOT', atom())
        if token in {')', 'AND', 'OR'}:
            raise ValueError("检索式操作符位置错误")
        return ('TERM', token)

    def conjunction():
        nonlocal index
        node = atom()
        while index < len(parts) and parts[index] not in {')', 'OR'}:
            if parts[index] == 'AND':
                index += 1
            node = ('AND', node, atom())
        return node

    def expression():
        nonlocal index
        node = conjunction()
        while index < len(parts) and parts[index] == 'OR':
            index += 1
            node = ('OR', node, conjunction())
        return node

    if not parts:
        raise ValueError("检索词不能为空")
    tree = expression()
    if index != len(parts):
        raise ValueError("检索式括号不完整")
    return tree


def term_text(token):
    return re.sub(r'^[A-Za-z_]+:', '', token).strip('"')


def render(node, arxiv=False):
    if node[0] == 'TERM':
        token = node[1]
        if arxiv and not re.match(r'^[A-Za-z_]+:', token):
            return 'all:"' + term_text(token) + '"'
        return token
    if node[0] == 'NOT':
        return 'NOT (' + render(node[1], arxiv) + ')'
    return '(' + render(node[1], arxiv) + ' ' + node[0] + ' ' + render(node[2], arxiv) + ')'


def normalize_query(query):
    query = str(query).strip()
    if len(query) > 2000:
        raise ValueError("单条检索式最多2000字符，请拆成多条完整检索式")
    parse(query)  # Validate without slicing quoted phrases or parentheses.
    return query


def matches(node, text, contains, generic):
    """Ignore generic leaves, preserving OR groups and NOT semantics."""
    kind = node[0]
    if kind == 'TERM':
        term = term_text(node[1]).casefold()
        if term in generic:
            return None
        return contains(text, term)
    if kind == 'NOT':
        value = matches(node[1], text, contains, generic)
        return None if value is None else not value
    left, right = (matches(child, text, contains, generic) for child in node[1:])
    if left is None:
        return right
    if right is None:
        return left
    return (left and right) if kind == 'AND' else (left or right)
