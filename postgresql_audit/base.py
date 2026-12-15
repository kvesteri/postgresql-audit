from __future__ import annotations

import os
import string
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, cast
from weakref import WeakSet

import sqlalchemy as sa
from sqlalchemy import orm, text
from sqlalchemy.dialects.postgresql import array, INET, insert, JSONB
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.types import UserDefinedType
from sqlalchemy_utils import get_class_by_table

HERE = os.path.dirname(os.path.abspath(__file__))


class XID8(UserDefinedType):  # type: ignore[type-arg]
    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "XID8"

    def bind_processor(self, dialect: Dialect) -> Callable[[Any], Any]:
        def process(value: Any) -> Any:
            return value

        return process

    def result_processor(
        self, dialect: Dialect, coltype: object
    ) -> Callable[[Any], Any]:
        def process(value: Any) -> Any:
            return value

        return process


class ImproperlyConfigured(Exception):
    pass


class ClassNotVersioned(Exception):
    pass


def read_file(file_: str) -> str:
    with open(os.path.join(HERE, file_)) as f:
        s = f.read()
    return s


def _ddl(statement: str) -> sa.schema.DDL:
    return sa.schema.DDL(statement)  # type: ignore[no-untyped-call]


def assign_actor(base: Any, cls: Any, actor_cls: Any) -> None:
    if hasattr(cls, 'actor_id'):
        return
    if actor_cls:
        primary_key = sa.inspect(actor_cls).primary_key[0]

        cls.actor_id = sa.Column('actor_id', primary_key.type)
        cls.actor = orm.relationship(
            actor_cls,
            primaryjoin=cls.actor_id == (
                getattr(
                    actor_cls,
                    primary_key.name
                )
            ),
            foreign_keys=[cls.actor_id]
        )
    else:
        cls.actor_id = sa.Column(sa.Text)


def transaction_base(Base: Any, schema: str | None) -> Any:
    class Transaction(Base):  # type: ignore[misc]
        __abstract__ = True
        id = sa.Column(sa.BigInteger, primary_key=True)
        native_transaction_id = sa.Column(XID8())
        issued_at = sa.Column(sa.DateTime)
        client_addr = sa.Column(INET)

        @declared_attr
        def __table_args__(cls) -> Any:
            return (
                sa.UniqueConstraint(
                    cls.native_transaction_id,
                    name='transaction_unique_native_tx_id'
                ),
                {'schema': schema}
            )

        def __repr__(self) -> str:
            return '<{cls} id={id!r} issued_at={issued_at!r}>'.format(
                cls=self.__class__.__name__,
                id=self.id,
                issued_at=self.issued_at
            )

    return Transaction


def activity_base(
    Base: Any, schema: str | None, transaction_cls: Any
) -> Any:

    class ActivityBase(Base):  # type: ignore[misc]
        __abstract__ = True
        __table_args__ = {'schema': schema}
        id = sa.Column(sa.BigInteger, primary_key=True)
        schema_name = sa.Column(sa.Text)
        table_name = sa.Column(sa.Text)
        relid = sa.Column(sa.Integer)
        issued_at = sa.Column(sa.DateTime)
        native_transaction_id = sa.Column(XID8(), index=True)
        verb = sa.Column(sa.Text)
        old_data = sa.Column(JSONB, default={}, server_default='{}')
        changed_data = sa.Column(JSONB, default={}, server_default='{}')

        @declared_attr
        def transaction_id(cls) -> orm.Mapped[int]:
            # SQLAlchemy 1.4 has no mapped_column(), so return a Column.
            return sa.Column(  # type: ignore[return-value]
                sa.BigInteger,
                sa.ForeignKey(transaction_cls.id)
            )

        @declared_attr
        def transaction(cls) -> orm.Mapped[Any]:
            return sa.orm.relationship(transaction_cls, backref='activities')

        @hybrid_property
        def data(self) -> dict[str, Any]:
            data = self.old_data.copy() if self.old_data else {}
            if self.changed_data:
                data.update(self.changed_data)
            return data

        @data.expression  # type: ignore[no-redef]
        def data(cls) -> Any:
            return cls.old_data + cls.changed_data

        @property
        def object(self) -> Any:
            table = Base.metadata.tables[self.table_name]
            cls = get_class_by_table(Base, table, self.data)
            return cls(**self.data)

        def __repr__(self) -> str:
            return (
                '<{cls} table_name={table_name!r} '
                'id={id!r}>'
            ).format(
                cls=self.__class__.__name__,
                table_name=self.table_name,
                id=self.id
            )
    return ActivityBase


def convert_callables(values: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value() if callable(value) else value
        for key, value in values.items()
    }


class VersioningManager(object):
    _actor_cls: type[Any] | str | None = None
    base: Any
    transaction_cls: Any
    activity_cls: Any

    def __init__(
        self,
        actor_cls: type[Any] | str | None = None,
        schema_name: str | None = None,
        use_statement_level_triggers: bool = True
    ) -> None:
        if actor_cls is not None:
            self._actor_cls = actor_cls
        self.values: dict[str, Any] = {}
        self.listeners: tuple[tuple[Any, str, Callable[..., Any]], ...] = (
            (
                orm.Mapper,
                'instrument_class',
                self.instrument_versioned_classes
            ),
            (
                orm.Mapper,
                'after_configured',
                self.configure_versioned_classes
            ),
            (
                orm.session.Session,
                'before_flush',
                self.receive_before_flush,
            ),
        )
        self.schema_name = schema_name
        self.table_listeners = self.get_table_listeners()
        self.pending_classes: WeakSet[type[Any]] = WeakSet()
        self.use_statement_level_triggers = use_statement_level_triggers

    def get_transaction_values(self) -> dict[str, Any]:
        return self.values

    @contextmanager
    def disable(self, session: orm.Session | Connection) -> Iterator[None]:
        session.execute(
            text(
                "SET LOCAL postgresql_audit.enable_versioning = 'false'"
            )
        )
        try:
            yield
        finally:
            session.execute(
                text(
                    "SET LOCAL postgresql_audit.enable_versioning = 'true'"
                )
            )

    def render_tmpl(self, tmpl_name: str) -> str:
        file_contents = read_file(
            'templates/{}'.format(tmpl_name)
        ).replace('$$', '$$$$')
        tmpl = string.Template(file_contents)
        context: dict[str, Any] = dict(schema_name=self.schema_name)

        if self.schema_name is None:
            context['schema_prefix'] = ''
            context['revoke_cmd'] = ''
        else:
            context['schema_prefix'] = '{}.'.format(self.schema_name)
            context['revoke_cmd'] = (
                'REVOKE ALL ON {schema_prefix}activity FROM public;'
            ).format(**context)

        temp = tmpl.substitute(**context)
        return temp

    def create_operators(
        self, target: sa.Table, bind: Connection, **kwargs: Any
    ) -> None:
        bind.execute(text(self.render_tmpl('operators.sql')))

    def create_audit_table(
        self, target: sa.Table, bind: Connection, **kwargs: Any
    ) -> None:
        sql = ''
        if self.use_statement_level_triggers:
            sql += self.render_tmpl('create_activity_stmt_level.sql')
            sql += self.render_tmpl('audit_table_stmt_level.sql')
        else:
            sql += self.render_tmpl('create_activity_row_level.sql')
            sql += self.render_tmpl('audit_table_row_level.sql')
        bind.execute(text(sql))

    def get_table_listeners(self) -> dict[str, list[tuple[str, Any]]]:
        listeners: dict[str, list[tuple[str, Any]]] = {'transaction': []}

        listeners['activity'] = [
            ('after_create', _ddl(
                self.render_tmpl('jsonb_change_key_name.sql')
            )),
            ('after_create', self.create_audit_table),
            ('after_create', self.create_operators)
        ]
        if self.schema_name is not None:
            listeners['transaction'] = [
                ('before_create', _ddl(
                    self.render_tmpl('create_schema.sql')
                )),
                ('after_drop', _ddl(
                    self.render_tmpl('drop_schema.sql')
                )),
            ]
        return listeners

    def build_audit_table_query(
        self,
        table: sa.Table,
        exclude_columns: Sequence[str] | None = None
    ) -> sa.Select[Any]:
        args: list[Any] = [table.name]
        if exclude_columns:
            for column in exclude_columns:
                if column not in table.c:
                    raise ImproperlyConfigured(
                        "Could not configure versioning. Table '{}'' does "
                        "not have a column named '{}'.".format(
                            table.name, column
                        )
                    )
            args.append(array(exclude_columns))

        func: Any
        if self.schema_name is None:
            func = sa.func.audit_table
        else:
            func = getattr(getattr(sa.func, self.schema_name), 'audit_table')
        return sa.select(func(*args))

    def audit_table(
        self,
        table: sa.Table,
        exclude_columns: Sequence[str] | None = None
    ) -> None:
        query = self.build_audit_table_query(
            table=table, exclude_columns=exclude_columns
        )

        @sa.event.listens_for(table, 'after_create')
        def receive_after_create(
            target: sa.Table, connection: Connection, **kw: Any
        ) -> None:
            connection.execute(query)

    def set_activity_values(self, session: orm.Session) -> None:
        transaction_mapper = sa.inspect(self.transaction_cls)
        engine = session.get_bind(transaction_mapper)
        dialect = engine.dialect
        table = self.transaction_cls.__table__

        if not isinstance(dialect, PGDialect):
            warnings.warn(
                '"{0}" is not a PostgreSQL dialect. No versioning data will '
                'be saved.'.format(dialect.__class__),
                RuntimeWarning
            )
            return

        values = convert_callables(self.get_transaction_values())
        if values:
            values['native_transaction_id'] = sa.func.pg_current_xact_id()
            values['issued_at'] = sa.text("now() AT TIME ZONE 'UTC'")
            stmt = (
                insert(table)
                .values(**values)
                .on_conflict_do_nothing(
                    constraint='transaction_unique_native_tx_id'
                )
            )
            session.execute(stmt)

    def modified_columns(self, obj: Any) -> set[sa.ColumnElement[Any]]:
        columns: set[sa.ColumnElement[Any]] = set()
        mapper = sa.inspect(obj.__class__)
        for key, attr in sa.inspect(obj).attrs.items():
            if key in mapper.synonyms.keys():
                continue
            prop = getattr(obj.__class__, key).property
            if attr.history.has_changes():
                columns |= set(
                    prop.columns
                    if isinstance(prop, sa.orm.ColumnProperty)
                    else
                    [local for local, remote in prop.local_remote_pairs]
                )
        return columns

    def is_modified(self, obj_or_session: Any) -> bool:
        if hasattr(obj_or_session, '__mapper__'):
            if not hasattr(obj_or_session, '__versioned__'):
                raise ClassNotVersioned(obj_or_session.__class__.__name__)
            excluded = obj_or_session.__versioned__.get('exclude', [])
            return bool(
                set([
                    column.name
                    for column in self.modified_columns(obj_or_session)
                ]) - set(excluded)
            )
        else:
            return any(
                self.is_modified(entity) or entity in obj_or_session.deleted
                for entity in obj_or_session
                if hasattr(entity, '__versioned__')
            )

    def receive_before_flush(
        self,
        session: orm.Session,
        flush_context: Any,
        instances: Any
    ) -> None:
        if self.is_modified(session):
            self.set_activity_values(session)

    def instrument_versioned_classes(
        self, mapper: orm.Mapper[Any], cls: type[Any]
    ) -> None:
        """
        Collect versioned class and add it to pending_classes list.

        :mapper mapper: SQLAlchemy mapper object
        :cls cls: SQLAlchemy declarative class
        """
        if hasattr(cls, '__versioned__') and cls not in self.pending_classes:
            self.pending_classes.add(cls)

    def configure_versioned_classes(self) -> None:
        """
        Configures all versioned classes that were collected during
        instrumentation process.
        """
        for cls in self.pending_classes:
            self.audit_table(cls.__table__, cls.__versioned__.get('exclude'))
        assign_actor(self.base, self.transaction_cls, self.actor_cls)

    def attach_table_listeners(self) -> None:
        for values in self.table_listeners['transaction']:
            sa.event.listen(self.transaction_cls.__table__, *values)
        for values in self.table_listeners['activity']:
            sa.event.listen(self.activity_cls.__table__, *values)

    def remove_table_listeners(self) -> None:
        for values in self.table_listeners['transaction']:
            sa.event.remove(self.transaction_cls.__table__, *values)
        for values in self.table_listeners['activity']:
            sa.event.remove(self.activity_cls.__table__, *values)

    @property
    def actor_cls(self) -> type[Any] | None:
        if isinstance(self._actor_cls, str):
            if not self.base:
                raise ImproperlyConfigured(
                    'This manager does not have declarative base set up yet. '
                    'Call init method to set up this manager.'
                )
            registry = self.base.registry._class_registry
            try:
                return cast(type[Any], registry[self._actor_cls])
            except KeyError:
                raise ImproperlyConfigured(
                    'Could not build relationship between Activity'
                    ' and %s. %s was not found in declarative class '
                    'registry. Either configure VersioningManager to '
                    'use different actor class or disable this '
                    'relationship by setting it to None.' % (
                        self._actor_cls,
                        self._actor_cls
                    )
                )
        return self._actor_cls

    def attach_listeners(self) -> None:
        self.attach_table_listeners()
        for listener in self.listeners:
            sa.event.listen(*listener)

    def remove_listeners(self) -> None:
        self.remove_table_listeners()
        for listener in self.listeners:
            sa.event.remove(*listener)

    def activity_model_factory(self, base: Any, transaction_cls: Any) -> Any:
        class Activity(
            activity_base(  # type: ignore[misc]
                base, self.schema_name, transaction_cls
            )
        ):
            __tablename__ = 'activity'

        return Activity

    def transaction_model_factory(self, base: Any) -> Any:
        class Transaction(
            transaction_base(  # type: ignore[misc]
                base, self.schema_name
            )
        ):
            __tablename__ = 'transaction'

        return Transaction

    def init(self, base: Any) -> None:
        self.base = base
        self.transaction_cls = self.transaction_model_factory(base)
        self.activity_cls = self.activity_model_factory(
            base,
            self.transaction_cls
        )
        self.attach_listeners()


versioning_manager = VersioningManager()
