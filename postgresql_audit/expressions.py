from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql import expression
from sqlalchemy.sql.compiler import SQLCompiler


class jsonb_change_key_name(
    expression.FunctionElement  # type: ignore[type-arg]
):
    """
    Provides jsonb_change_key_name as a SQLAlchemy FunctionElement.

    ::


        import sqlalchemy as sa
        from postgresql_audit import jsonb_change_key_name


        data = {'key1': 1, 'key3': 4}
        query = sa.select(jsonb_merge(data, 'key1', 'key2'))
        session.execute(query).scalar()  # {'key2': 1, 'key3': 4}
    """
    type = JSONB()
    name = 'jsonb_change_key_name'
    inherit_cache = False


@compiles(jsonb_change_key_name)
def compile_jsonb_change_key_name(
    element: jsonb_change_key_name, compiler: SQLCompiler, **kw: Any
) -> str:
    arg1, arg2, arg3 = list(element.clauses)
    arg1.type = JSONB()
    return (
        'jsonb_change_key_name('
        f'{compiler.process(arg1)}, '
        f'{compiler.process(arg2)}, '
        f'{compiler.process(arg3)})'
    )
