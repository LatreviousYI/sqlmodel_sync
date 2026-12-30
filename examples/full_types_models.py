"""Comprehensive SQLModel models for manual MySQL / PostgreSQL schema-sync testing.

This module intentionally covers as many SQLModel / SQLAlchemy column types,
constraints, indexes and relationship styles as possible while staying
compatible with BOTH MySQL and PostgreSQL (generic SQLAlchemy types only).

Dialect-specific types (e.g. PostgreSQL JSONB / ARRAY / INET / TIMESTAMPTZ-only
features, MySQL SET / YEAR / UNSIGNED / ON UPDATE CURRENT_TIMESTAMP) are NOT
included here because a single shared MetaData must compile on both backends.

Run ``python examples/full_types_manual_test.py`` to create these tables on a
real PostgreSQL or MySQL database, keep them for inspection, and print the
cleanup SQL.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKeyConstraint,
    Index,
    JSON,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlmodel import Field, Relationship, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Parent: one-to-many + many-to-many + unique constraint / unique index
# ---------------------------------------------------------------------------

class AllTypesParent(SQLModel, table=True):
    __tablename__ = "alltypes_parent"

    # Single integer PK, auto-increment / SERIAL
    id: Optional[int] = Field(default=None, primary_key=True)

    # unique + index => SQLModel creates a UNIQUE INDEX
    name: str = Field(index=True, unique=True, max_length=64)

    # unique (no index) => SQLModel creates a UNIQUE CONSTRAINT
    code: str = Field(unique=True, max_length=32)

    # server_default + comment + timezone-aware timestamp (naive on MySQL)
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            comment="row created time (DB default)",
        ),
    )

    # server_default + Python-side ORM onupdate (not DDL ON UPDATE)
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            onupdate=func.now(),
            comment="updated time (ORM onupdate)",
        ),
    )

    children: List["AllTypesChild"] = Relationship(back_populates="parent")


# ---------------------------------------------------------------------------
# Many-to-many link model: composite PK + two FKs (must be defined before use)
# ---------------------------------------------------------------------------

class AllTypesChildTagLink(SQLModel, table=True):
    __tablename__ = "alltypes_child_tag_link"

    child_id: Optional[int] = Field(
        default=None, foreign_key="alltypes_child.id", primary_key=True
    )
    tag_id: Optional[int] = Field(
        default=None, foreign_key="alltypes_tag.id", primary_key=True
    )


# ---------------------------------------------------------------------------
# Tag for many-to-many relationship
# ---------------------------------------------------------------------------

class AllTypesTag(SQLModel, table=True):
    __tablename__ = "alltypes_tag"

    id: Optional[int] = Field(default=None, primary_key=True)
    label: str = Field(index=True, unique=True, max_length=32)

    children: List["AllTypesChild"] = Relationship(
        back_populates="tags", link_model=AllTypesChildTagLink
    )


# ---------------------------------------------------------------------------
# Child: all generic column types + attributes + constraints + indexes
# ---------------------------------------------------------------------------

class AllTypesChild(SQLModel, table=True):
    __tablename__ = "alltypes_child"
    __table_args__ = (
        # Composite unique constraint (explicit name)
        UniqueConstraint("name", "nullable_text", name="uq_alltypes_child_name_note"),
        # CHECK using IS NULL + comparison
        CheckConstraint("price IS NULL OR price >= 0", name="ck_alltypes_child_price"),
        # CHECK using IN (...): exercises MySQL _utf8mb4 / PG = ANY(ARRAY) normalization
        CheckConstraint(
            "status IN ('draft', 'active', 'archived')",
            name="ck_alltypes_child_status",
        ),
        # Composite index across two columns
        Index("ix_alltypes_child_status_created", "status", "created_at"),
        # Named FK via ForeignKeyConstraint style (instead of Field(foreign_key=...))
        ForeignKeyConstraint(
            ["parent_id"],
            ["alltypes_parent.id"],
            name="fk_alltypes_child_parent",
            ondelete="CASCADE",
        ),
        # Table comment (SQLAlchemy table kwarg)
        {"comment": "comprehensive child table for type coverage"},
    )

    id: Optional[int] = Field(default=None, primary_key=True)

    # --- Foreign keys ------------------------------------------------------
    # Plain int + ForeignKeyConstraint in __table_args__ (NOT NULL FK + index)
    parent_id: int = Field(index=True, nullable=False)

    # SQLModel Field(foreign_key=..., ondelete=...) style, nullable + SET NULL
    optional_parent_id: Optional[int] = Field(
        default=None, foreign_key="alltypes_parent.id", ondelete="SET NULL"
    )

    # --- Integer family ----------------------------------------------------
    small_int: Optional[int] = Field(
        default=None, sa_column=Column(SmallInteger, nullable=True)
    )
    big_int: Optional[int] = Field(
        default=None, sa_column=Column(BigInteger, nullable=True)
    )

    # --- Numeric family ----------------------------------------------------
    # SQLModel Decimal -> NUMERIC(max_digits, decimal_places)
    amount: Optional[Decimal] = Field(default=None, max_digits=12, decimal_places=2)

    # Explicit NUMERIC column (used by CHECK ck_alltypes_child_price)
    price: Optional[Decimal] = Field(
        default=None, sa_column=Column(Numeric(12, 2), nullable=True)
    )

    # SQLAlchemy Float (SQLModel float)
    float_val: Optional[float] = Field(default=None)

    # --- Boolean -----------------------------------------------------------
    bool_flag: bool = Field(default=False, nullable=False)

    # --- Strings / text ----------------------------------------------------
    # sa_column style with comment; part of composite unique constraint
    name: str = Field(
        sa_column=Column(String(100), nullable=False, comment="display name")
    )
    # nullable string via max_length
    nullable_text: Optional[str] = Field(default=None, max_length=200)
    # TEXT type
    notes: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    # fixed-length CHAR
    char_code: Optional[str] = Field(
        default=None, sa_column=Column(CHAR(8), nullable=True)
    )

    # server_default via text + index + comment; Python default "draft" is only for object creation
    status: str = Field(
        default="draft",
        sa_column=Column(
            String(16),
            nullable=False,
            server_default=text("'draft'"),
            index=True,
            comment="workflow status",
        ),
    )

    # server_default via sa_column_kwargs style (string is wrapped as SQL default)
    server_default_text: str = Field(
        default="default-value",
        max_length=32,
        sa_column_kwargs={"server_default": "default-value"},
    )

    # unique constraint (no index)
    unique_text: Optional[str] = Field(default=None, max_length=40, unique=True)

    # unique + index => unique index
    unique_index_text: Optional[str] = Field(
        default=None, max_length=40, index=True, unique=True
    )

    # --- Other scalar types ------------------------------------------------
    json_data: Optional[dict] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    binary_data: Optional[bytes] = Field(
        default=None, sa_column=Column(LargeBinary, nullable=True)
    )
    uuid_val: Optional[uuid.UUID] = Field(
        default=None, sa_column=Column(Uuid, nullable=True)
    )
    enum_val: Optional[str] = Field(
        default=None,
        sa_column=Column(
            Enum("draft", "active", "archived", name="alltypes_status_enum"),
            nullable=True,
            server_default=text("'draft'"),
        ),
    )

    # --- Date / time -------------------------------------------------------
    date_val: Optional[date] = Field(
        default=None, sa_column=Column(Date, nullable=True)
    )
    time_val: Optional[time] = Field(
        default=None, sa_column=Column(Time, nullable=True)
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True), nullable=False, server_default=func.now()
        ),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            onupdate=func.now(),
        ),
    )

    # --- Relationships -----------------------------------------------------
    parent: Optional["AllTypesParent"] = Relationship(
        back_populates="children",
        # Two FKs from child to parent => disambiguate with foreign_keys
        sa_relationship_kwargs={"foreign_keys": "[AllTypesChild.parent_id]"},
    )
    profile: Optional["AllTypesProfile"] = Relationship(
        back_populates="child",
        sa_relationship_kwargs={"uselist": False},
    )
    tags: List["AllTypesTag"] = Relationship(
        back_populates="children", link_model=AllTypesChildTagLink
    )


# ---------------------------------------------------------------------------
# One-to-one: unique FK
# ---------------------------------------------------------------------------

class AllTypesProfile(SQLModel, table=True):
    __tablename__ = "alltypes_profile"

    id: Optional[int] = Field(default=None, primary_key=True)
    child_id: int = Field(
        foreign_key="alltypes_child.id", ondelete="CASCADE", unique=True
    )
    bio: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )

    child: Optional["AllTypesChild"] = Relationship(back_populates="profile")


ALL_TYPES_MODELS = [
    AllTypesParent,
    AllTypesChild,
    AllTypesProfile,
    AllTypesTag,
    AllTypesChildTagLink,
]

# Resolve forward references / relationship strings after all classes exist.
for _model in ALL_TYPES_MODELS:
    _model.model_rebuild()
