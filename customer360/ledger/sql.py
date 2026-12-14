"""Explicit native statements during the SQLite-to-MySQL transition.

SQLite remains available for reading pre-cutover workspaces and migration tests.
MySQL statements are supplied by their owning component, never inferred by a
runtime SQL dialect translator.
"""


class Statement(str):
    def __new__(cls, sqlite: str, mysql: str):
        result = super().__new__(cls, sqlite)
        result.mysql = mysql
        return result


def mysql_parameters(statement: str) -> str:
    """Convert DB-API parameter markers, leaving quoted literals untouched."""
    result = []
    quote = None
    escaped = False
    for char in statement:
        if escaped:
            result.append(char)
            escaped = False
        elif char == "\\" and quote:
            result.append(char)
            escaped = True
        elif quote:
            result.append(char)
            if char == quote:
                quote = None
        elif char in "'\"`":
            quote = char
            result.append(char)
        else:
            result.append("%s" if char == "?" else char)
    return "".join(result)
