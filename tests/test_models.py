from app.db.base import Base
from app.db.models import Category, Department


def test_only_reference_tables_are_registered() -> None:
    assert set(Base.metadata.tables) == {"departments", "categories"}


def test_departments_has_dataset_guide_columns() -> None:
    columns = Department.__table__.columns
    assert "service_scope" in columns
    assert "contact_email_demo" in columns


def test_department_foreign_key_is_indexed() -> None:
    indexed = {
        column.name
        for index in Category.metadata.tables["categories"].indexes
        for column in index.columns
    }
    assert "responsible_department_id" in indexed
