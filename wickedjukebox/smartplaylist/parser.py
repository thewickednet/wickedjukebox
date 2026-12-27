# pylint: disable=invalid-name
#
# ply has a naming convention which is not PEP8 compliant. Which is why the
# invalid-name message is disabled.
"""
Methods to convert a simplified filter string into an SQL condition.

The words of a filter never become SQL: the condition only holds column
names, operators and placeholders, and the values come back separately, to
be passed to the database as bound parameters.
"""

import logging
from typing import Dict, NamedTuple, Optional

import ply.lex
import ply.yacc

LOG = logging.getLogger(__name__)


class ParserSyntaxError(Exception):
    pass


class Filter(NamedTuple):
    """
    A parsed filter: *sql* is a condition with ``:name`` placeholders,
    *values* maps each of those names to the value it stands for.
    """

    sql: str
    values: Dict[str, str]


#: The database column behind each field name of a filter.
COLUMNS = {
    "artist": "artist.name",
    "album": "album.name",
    "title": "song.title",
    "genre": "genre.name",
    "dirty": "dirty",
}


# list of tokens
tokens = (
    "FIELD",
    "AND",
    "OR",
    "NOT",
    "EQUALS",
    "LIKE",
    "VALUE",
    "LPAREN",
    "RPAREN",
    "QUOTE",
)

# reserved words
reserved = {
    "and": "AND",
    "or": "OR",
    "is": "EQUALS",
    "contains": "LIKE",
    "artist": "FIELD",
    "album": "FIELD",
    "title": "FIELD",
    "genre": "FIELD",
    "dirty": "FIELD",
}

# regexps
t_AND = r"&"
t_OR = r"\|"
t_EQUALS = r"="
t_LIKE = r"~"
t_LPAREN = r"\(|\[|\{"
t_RPAREN = r"\)|\]|\}"
t_QUOTE = r'"|\''
t_ignore = " \t\n\r"


def t_error(t):
    LOG.debug("Skipping illegal character %r", t.value[0])
    t.lexer.skip(1)


def t_value(t):
    r'["\'].*?["\']'
    t.type = "VALUE"
    t.value = t.value[1:-1]
    return t


def t_ID(t):
    r"\w+"
    t.type = reserved.get(t.value, "VALUE")
    return t


ply.lex.lex()

# ----------------------------------------------------------------------


# The grammar rules below build a small tree, which _render() turns into SQL:
#
#   ("compare", column, operator, value)
#   ("AND" | "OR", left, right)
#   ("group", inner)


def p_statement(p):
    """statement : expression
    | statement OR expression
    | statement AND expression
    | LPAREN statement RPAREN"""
    if len(p) == 2:
        p[0] = p[1]
    elif len(p) == 4 and p[2] in ["and", "&"]:
        p[0] = ("AND", p[1], p[3])
    elif len(p) == 4 and p[2] in ["or", "|"]:
        p[0] = ("OR", p[1], p[3])
    elif len(p) == 4 and p[1] in ["(", "{", "["]:
        p[0] = ("group", p[2])
    return p[0]


def p_expression(p):
    """expression : FIELD EQUALS VALUE
    | FIELD LIKE VALUE"""
    if p[2] in ["is", "="]:
        p[0] = ("compare", COLUMNS[p[1]], "=", p[3])
    elif p[2] in ["contains", "~"]:
        p[0] = ("compare", COLUMNS[p[1]], "LIKE", p[3].replace("*", "%"))


def p_error(t):
    raise ParserSyntaxError("Syntax error at '%s'" % t.value)


ply.yacc.yacc(debug=False)

# ----------------------------------------------------------------------


def get_tokens(data):
    """
    Helper function to retrieve the tokens from a query input.

    Useful for debugging
    """
    ply.lex.input(data)
    while True:
        tok = ply.lex.token()
        if not tok:
            break
        yield tok


def _render(node, values: Dict[str, str]) -> str:
    """
    Turn a parsed tree into SQL. Each value is stored in *values* and only
    its placeholder goes into the SQL, so no text of the filter ever does.
    """
    kind = node[0]
    if kind == "compare":
        _, column, operator, value = node
        name = "dpl_%d" % len(values)
        values[name] = value
        return "%s %s :%s" % (column, operator, name)
    if kind == "group":
        return "(%s)" % _render(node[1], values)
    _, left, right = node
    return "%s %s %s" % (_render(left, values), kind, _render(right, values))


def parse_query(data) -> Optional[Filter]:
    """
    Convert a filter string into a :py:class:`Filter`. ``None`` if *data*
    holds no condition.
    """
    tree = ply.yacc.parse(data)
    if not tree:
        return None
    values: Dict[str, str] = {}
    return Filter(_render(tree, values), values)
