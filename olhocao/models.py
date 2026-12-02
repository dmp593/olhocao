from django.db import models
from django.db.models.deletion import ProtectedError


def unique_when(condition):
    """A nullable index component for conditional uniqueness on SQLite and MariaDB."""
    return models.GeneratedField(
        expression=models.Case(models.When(condition, then=models.Value(1))),
        output_field=models.IntegerField(),
        db_persist=True,
    )


class ImmutableFinancialQuerySet(models.QuerySet):
    def delete(self):
        raise ProtectedError(
            "Financial and audit records cannot be deleted; create a corrective record instead.",
            (),
        )


class ImmutableFinancialRecord(models.Model):
    """Application-level deletion guard for append-only financial records."""

    objects = ImmutableFinancialQuerySet.as_manager()

    class Meta:
        abstract = True

    def delete(self, *args, **kwargs):
        raise ProtectedError(
            "Financial and audit records cannot be deleted; create a corrective record instead.",
            (self,),
        )
