from django.db import migrations


REVERTED_REQUIRED_COLUMNS = {
    "source": 16,
    "media_filename": 255,
    "reply_to_wamid": 255,
}


def repair_reverted_inbox_columns(apps, schema_editor):
    """Make a deployed-then-reverted migration safe for the restored model."""
    model = apps.get_model("Events", "WhatsAppMessageLog")
    table = model._meta.db_table
    connection = schema_editor.connection
    quote = schema_editor.quote_name

    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(cursor, table)
        }

    present = [name for name in REVERTED_REQUIRED_COLUMNS if name in columns]
    if not present:
        return

    if connection.vendor == "postgresql":
        # The reverted model no longer includes these fields, so INSERTs omit
        # them. Keep any brief-deployment data, but allow restored code to write.
        for name in present:
            schema_editor.execute(
                f"ALTER TABLE {quote(table)} ALTER COLUMN {quote(name)} DROP NOT NULL"
            )
            schema_editor.execute(
                f"ALTER TABLE {quote(table)} ALTER COLUMN {quote(name)} SET DEFAULT ''"
            )
    elif connection.vendor == "mysql":
        for name in present:
            size = REVERTED_REQUIRED_COLUMNS[name]
            schema_editor.execute(
                f"ALTER TABLE {quote(table)} MODIFY COLUMN {quote(name)} "
                f"varchar({size}) NULL DEFAULT ''"
            )
    elif connection.vendor == "sqlite":
        # SQLite cannot alter a column's nullability in place. These columns
        # are absent from the reverted model, so removing only those columns
        # restores the intended schema without rebuilding unrelated data.
        for name in present:
            schema_editor.execute(
                f"ALTER TABLE {quote(table)} DROP COLUMN {quote(name)}"
            )


class Migration(migrations.Migration):
    dependencies = [("Events", "0042_add_check_in_counts")]

    operations = [
        migrations.RunPython(repair_reverted_inbox_columns, migrations.RunPython.noop),
    ]
