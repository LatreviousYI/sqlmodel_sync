"""V2 models for the manual "alter existing tables" test.

These models have the same five table names as ``full_types_models.py`` but
change a broad set of column attributes: lengths, numeric precision, comments,
server defaults, nullability relax, enum default, table comments and one added
column.  Keep this module in a separate process from ``full_types_models`` -
both register the same table names on ``SQLModel.metadata``.

Run ``python examples/full_types_alter_test.py`` after
``python examples/full_types_manual_test.py`` has created the v1 tables.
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
# Parent: length 64->128 (+ comment), unique-constraint column comment,
# comments changed, table comment added
# ---------------------------------------------------------------------------

class AllTypesParent(SQLModel, table=True):
    __tablename__ = "alltypes_parent"
    __table_args__ = ({"comment": "alltypes parent table v2"},)

    id: Optional[int] = Field(default=None, primary_key=True)

    # v1: String(64), unique index, no comment
    # v2: String(128), unique index, comment
    name: str = Field(
        sa_column=Column(
            String(128),
            nullable=False,
            unique=True,
            index=True,
            comment="parent name v2",
        )
    )

    # v1: String(32), unique constraint, no comment
    # v2: same length, comment added
    code: str = Field(
        sa_column=Column(
            String(32),
            nullable=False,
            unique=True,
            comment="parent code v2",
        )
    )

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            comment="parent created v2",
        ),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            onupdate=func.now(),
            comment="parent updated v2",
        ),
    )

    children: List["AllTypesChild"] = Relationship(back_populates="parent")


# ---------------------------------------------------------------------------
# Link model / Tag (label 32->64 + comment)
# ---------------------------------------------------------------------------

class AllTypesChildTagLink(SQLModel, table=True):
    __tablename__ = "alltypes_child_tag_link"

    child_id: Optional[int] = Field(
        default=None, foreign_key="alltypes_child.id", primary_key=True
    )
    tag_id: Optional[int] = Field(
        default=None, foreign_key="alltypes_tag.id", primary_key=True
    )


class AllTypesTag(SQLModel, table=True):
    __tablename__ = "alltypes_tag"

    id: Optional[int] = Field(default=None, primary_key=True)
    label: str = Field(
        sa_column=Column(
            String(64),
            nullable=False,
            unique=True,
            index=True,
            comment="tag label v2",
        )
    )

    children: List["AllTypesChild"] = Relationship(
        back_populates="tags", link_model=AllTypesChildTagLink
    )


# ---------------------------------------------------------------------------
# Child: a broad set of column attribute modifications
# ---------------------------------------------------------------------------

class AllTypesChild(SQLModel, table=True):
    __tablename__ = "alltypes_child"
    __table_args__ = (
        UniqueConstraint("name", "nullable_text", name="uq_alltypes_child_name_note"),
        CheckConstraint("price IS NULL OR price >= 0", name="ck_alltypes_child_price"),
        CheckConstraint(
            "status IN ('draft', 'active', 'archived')",
            name="ck_alltypes_child_status",
        ),
        Index("ix_alltypes_child_status_created", "status", "created_at"),
        ForeignKeyConstraint(
            ["parent_id"],
            ["alltypes_parent.id"],
            name="fk_alltypes_child_parent",
            ondelete="CASCADE",
        ),
        # v1: "comprehensive child table for type coverage"
        {"comment": "comprehensive child table v2"},
    )

    id: Optional[int] = Field(default=None, primary_key=True)

    parent_id: int = Field(index=True, nullable=False)
    optional_parent_id: Optional[int] = Field(
        default=None, foreign_key="alltypes_parent.id", ondelete="SET NULL"
    )

    # --- Integer family (comments added) ----------------------------------
    small_int: Optional[int] = Field(
        default=None,
        sa_column=Column(SmallInteger, nullable=True, comment="small int v2"),
    )
    big_int: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, nullable=True, comment="big int v2"),
    )

    # --- Numeric family (width increased 12 -> 14) ------------------------
    amount: Optional[Decimal] = Field(default=None, max_digits=14, decimal_places=2)
    price: Optional[Decimal] = Field(
        default=None,
        sa_column=Column(Numeric(14, 2), nullable=True, comment="price v2"),
    )

    # --- Float (comment added; type unchanged) ----------------------------
    float_val: Optional[float] = Field(
        default=None,
        sa_column=Column(Float, nullable=True, comment="float value v2"),
    )

    # --- Boolean: NOT NULL -> NULL (relaxed) + comment --------------------
    bool_flag: Optional[bool] = Field(
        default=None,
        sa_column=Column(Boolean, nullable=True, comment="boolean flag v2"),
    )

    # --- Strings (lengths and comments changed) ---------------------------
    name: str = Field(
        sa_column=Column(String(200), nullable=False, comment="display name v2")
    )  # v1: String(100)
    nullable_text: Optional[str] = Field(
        default=None,
        sa_column=Column(
            String(300), nullable=True, comment="optional text v2"
        ),
    )  # v1: String(200), no comment
    notes: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True, comment="long text v2"),
    )
    char_code: Optional[str] = Field(
        default=None,
        sa_column=Column(CHAR(12), nullable=True, comment="char code v2"),
    )  # v1: CHAR(8), no comment

    # --- server default changed 'draft' -> 'active'; comment changed ------
    status: str = Field(
        default="active",
        sa_column=Column(
            String(16),
            nullable=False,
            server_default=text("'active'"),
            index=True,
            comment="workflow status v2",
        ),
    )

    # --- length 32 -> 64, server default changed, comment added -----------
    server_default_text: str = Field(
        default="new-default",
        sa_column=Column(
            String(64),
            nullable=False,
            server_default=text("'new-default'"),
            comment="server default text v2",
        ),
    )

    # --- unique constraint: length 40 -> 60 + comment ---------------------
    unique_text: Optional[str] = Field(
        default=None,
        sa_column=Column(
            String(60), nullable=True, unique=True, comment="unique text v2"
        ),
    )

    # --- unique index: length 40 -> 80 + comment --------------------------
    unique_index_text: Optional[str] = Field(
        default=None,
        sa_column=Column(
            String(80),
            nullable=True,
            unique=True,
            index=True,
            comment="unique index text v2",
        ),
    )

    # --- Other scalar types: comments added (types unchanged) -------------
    json_data: Optional[dict] = Field(
        default=None,
        sa_column=Column(JSON, nullable=True, comment="json payload v2"),
    )
    binary_data: Optional[bytes] = Field(
        default=None,
        sa_column=Column(LargeBinary, nullable=True, comment="binary payload v2"),
    )
    uuid_val: Optional[uuid.UUID] = Field(
        default=None,
        sa_column=Column(Uuid, nullable=True, comment="uuid value v2"),
    )

    # --- Enum: default 'draft' -> 'active', comment added -----------------
    enum_val: Optional[str] = Field(
        default="active",
        sa_column=Column(
            Enum("draft", "active", "archived", name="alltypes_status_enum"),
            nullable=True,
            server_default=text("'active'"),
            comment="enum value v2",
        ),
    )

    date_val: Optional[date] = Field(
        default=None,
        sa_column=Column(Date, nullable=True, comment="date value v2"),
    )
    time_val: Optional[time] = Field(
        default=None,
        sa_column=Column(Time, nullable=True, comment="time value v2"),
    )

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            comment="child created v2",
        ),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            onupdate=func.now(),
            comment="child updated v2",
        ),
    )

    # --- NEW nullable column (additive) -----------------------------------
    remarks: Optional[str] = Field(
        default=None,
        sa_column=Column(
            String(120), nullable=True, comment="extra remarks v2"
        ),
    )

    # --- Relationships -----------------------------------------------------
    parent: Optional["AllTypesParent"] = Relationship(
        back_populates="children",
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
# Profile (bio comment added)
# ---------------------------------------------------------------------------

class AllTypesProfile(SQLModel, table=True):
    __tablename__ = "alltypes_profile"

    id: Optional[int] = Field(default=None, primary_key=True)
    child_id: int = Field(
        foreign_key="alltypes_child.id", ondelete="CASCADE", unique=True
    )
    bio: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True, comment="profile bio v2"),
    )

    child: Optional["AllTypesChild"] = Relationship(back_populates="profile")


ALL_TYPES_MODELS_V2 = [
    AllTypesParent,
    AllTypesChild,
    AllTypesProfile,
    AllTypesTag,
    AllTypesChildTagLink,
]

for _model in ALL_TYPES_MODELS_V2:
    _model.model_rebuild()
